"""OAuth 2.1 authentication support for Posit Connect.

Implements RFC 8414 (discovery), RFC 7591 (DCR), Authorization Code + PKCE,
Device Code flow, token refresh, and keyring integration.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import html
import os
import queue
import secrets
import sys
import threading
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer as _HTTPServer
from typing import Any, cast
from collections.abc import Generator, Iterable, Mapping
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import click

from .exception import RSConnectException
from .http_support import HTTPResponse, HTTPServer, _redacted_uri_for_log
from .log import logger

# pyright: reportMissingTypeStubs=false

_KEYRING_SERVICE = "rsconnect-python"
# Shown to users on the server's OAuth consent screen.
_CLIENT_NAME = "Posit CLI"
_CALLBACK_TIMEOUT_SECONDS = 600
_SAFE_OAUTH_ERROR_CODES = frozenset(
    {
        "access_denied",
        "authorization_pending",
        "expired_token",
        "invalid_client",
        "invalid_grant",
        "invalid_request",
        "invalid_scope",
        "invalid_target",
        "no_code",
        "server_error",
        "slow_down",
        "temporarily_unavailable",
        "unauthorized_client",
        "unsupported_grant_type",
        "unsupported_response_type",
    }
)


def _safe_oauth_error_code(error: str) -> str:
    return error if error in _SAFE_OAUTH_ERROR_CODES else "unknown_error"


class InvalidClientError(RSConnectException):
    """Raised when the OAuth server returns an invalid_client error."""

    def __init__(self) -> None:
        super().__init__("OAuth client_id is invalid or has been deleted on the server.")


class InvalidGrantError(RSConnectException):
    """Raised when the OAuth server returns an invalid_grant error.

    The grant presented — usually a refresh token — has expired, been revoked,
    or was issued to another client. Callers decide what to do about it; the
    server's ``error_description`` is kept in ``description`` when it sends one.
    """

    def __init__(self, description: str | None = None) -> None:
        self.description = description
        super().__init__("The OAuth grant is invalid, expired, or has been revoked.")


class NotLoggedInError(RSConnectException):
    """Raised when no OAuth tokens are stored for a Posit Connect server."""

    def __init__(self, server_url: str) -> None:
        super().__init__("No OAuth credentials are stored for %s." % server_url)


def _check_oauth_error_response(response: HTTPResponse) -> None:
    """Check an HTTPResponse for OAuth error codes and raise appropriately."""
    if response.json_data and isinstance(response.json_data, dict):
        error = str(response.json_data.get("error") or "")
        description = str(response.json_data.get("error_description") or "")
        if error == "invalid_client":
            raise InvalidClientError()
        if error == "invalid_grant":
            raise InvalidGrantError(description or None)
        if description or error:
            raise RSConnectException(f"OAuth error: {_safe_oauth_error_code(error)}")


def _unwrap_json_response(response: Any) -> dict[str, Any]:
    """Extract JSON dict from an HTTPResponse (raw HTTPServer doesn't auto-unwrap).

    Returns the dict if successful, raises RSConnectException on error responses.
    """
    if isinstance(response, HTTPResponse):
        if response.status and 200 <= response.status < 300 and isinstance(response.json_data, dict):
            return cast(dict[str, Any], response.json_data)
        _check_oauth_error_response(response)
        raise RSConnectException(f"OAuth request failed: HTTP {response.status}.")
    if isinstance(response, dict):
        return cast(dict[str, Any], response)
    raise RSConnectException("Unexpected OAuth response format.")


def _oauth_response_data(response: Any) -> tuple[dict[str, Any] | None, int | None]:
    """Return an OAuth response's JSON object and HTTP status when available."""
    if isinstance(response, HTTPResponse):
        data = response.json_data
        return (cast(dict[str, Any], data) if isinstance(data, dict) else None, response.status)
    if isinstance(response, dict):
        return cast(dict[str, Any], response), 200
    return None, None


def _blocking_device_code_response_data(response: Any) -> dict[str, Any]:
    data, status = _oauth_response_data(response)
    if data is not None:
        return data
    if isinstance(response, HTTPResponse):
        raise RSConnectException(f"Device code token request failed: HTTP {status}.")
    raise RSConnectException("Device code token request returned an unexpected response.")


def _post_oauth_form_request(
    base_url: str,
    path: str,
    params: Mapping[str, str],
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    request_timeout: float | None = None,
    request_deadline: float | None = None,
    *,
    suppress_response_logging: bool = False,
) -> Any:
    """POST a form and return the raw response so device polling can inspect pending errors.

    OAuth responses are always private; the suppression keyword remains for compatibility.
    """
    server = HTTPServer(base_url, disable_tls_check=insecure, ca_data=ca_data)
    server._suppress_oauth_response_logging = True
    if request_timeout is not None:
        server.request_timeout = request_timeout
    if request_deadline is not None:
        server.request_deadline = request_deadline
    with server:
        return server.request(
            "POST",
            path,
            body=urlencode(params).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )


def discover_oauth_metadata(
    url: str,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    request_timeout: float | None = None,
    request_deadline: float | None = None,
    *,
    suppress_response_logging: bool = False,
) -> dict[str, Any]:
    """Fetch OAuth 2.0 Authorization Server Metadata (RFC 8414).

    Returns the parsed JSON metadata dict, or raises RSConnectException if
    the server does not support OAuth.
    """
    server = HTTPServer(url, disable_tls_check=insecure, ca_data=ca_data)
    server._suppress_oauth_response_logging = True
    server.request_timeout = request_timeout
    server.request_deadline = request_deadline
    with server:
        response = server.get("/.well-known/oauth-authorization-server")

    if isinstance(response, HTTPResponse):
        if response.status != 200:
            raise RSConnectException(
                f"Server at {url} does not support OAuth 2.1 "
                f"(discovery endpoint returned HTTP {response.status}). "
                f"The server may need to be upgraded, or OAuth may be intentionally disabled by an administrator."
            )
        if isinstance(response.json_data, dict) and "token_endpoint" in response.json_data:
            return response.json_data
        raise RSConnectException(f"Server at {url} returned a non-JSON response from the OAuth discovery endpoint.")

    if not isinstance(response, dict) or "token_endpoint" not in response:
        raise RSConnectException(f"Server at {url} returned invalid OAuth metadata (missing token_endpoint).")

    return response


def register_client(
    metadata: dict[str, Any],
    url: str,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    request_timeout: float | None = None,
    request_deadline: float | None = None,
    *,
    suppress_response_logging: bool = False,
) -> str:
    """Register an OAuth client via Dynamic Client Registration (RFC 7591).

    Returns the client_id.
    """
    registration_endpoint = str(metadata.get("registration_endpoint", ""))
    if not registration_endpoint:
        raise RSConnectException("OAuth metadata does not include a registration_endpoint.")

    parsed = urlparse(registration_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path

    grant_types = ["authorization_code", "refresh_token"]
    if metadata.get("device_authorization_endpoint"):
        grant_types.append("urn:ietf:params:oauth:grant-type:device_code")

    server = HTTPServer(base, disable_tls_check=insecure, ca_data=ca_data)
    server._suppress_oauth_response_logging = True
    server.request_timeout = request_timeout
    server.request_deadline = request_deadline
    with server:
        response = server.post(
            path,
            body={
                "client_name": _CLIENT_NAME,
                "redirect_uris": ["http://127.0.0.1/callback"],
                "token_endpoint_auth_method": "none",
                "grant_types": grant_types,
                "response_types": ["code"],
            },
        )

    data = _unwrap_json_response(response)
    if "client_id" not in data:
        raise RSConnectException("OAuth client registration returned an unexpected response (no client_id).")

    return str(data["client_id"])


def generate_pkce_pair() -> tuple[str, str]:
    """Generate a PKCE code_verifier and code_challenge (S256)."""
    code_verifier = secrets.token_urlsafe(96)[:96]
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def _exchange_code_for_token(
    metadata: dict[str, Any],
    client_id: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
) -> dict[str, Any]:
    """Exchange an authorization code for tokens."""
    token_endpoint = str(metadata["token_endpoint"])
    parsed = urlparse(token_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path

    params = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    response = _post_oauth_form_request(
        base,
        path,
        params,
        insecure,
        ca_data,
    )

    data = _unwrap_json_response(response)
    if "access_token" not in data:
        raise RSConnectException("Token exchange returned an unexpected response.")

    return data


# The page the browser shows after Posit Connect redirects back to the CLI. It
# is self-contained (inline CSS and SVG, no external requests) because the
# local callback server answers only one request. The teal gradient matches
# Connect's restyled consent screen; white text on #297075 meets WCAG AA.
# The page is served before the CLI checks the state and exchanges the code, so
# the success copy sends people back to the terminal rather than claiming they
# are signed in.
_CALLBACK_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} | Posit Connect</title>
<style>
body {{
  margin: 0;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 1.5rem;
  box-sizing: border-box;
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  line-height: 1.5;
  color: #fff;
  background: linear-gradient(135deg, #297075, #1b4a4e);
}}
main {{ width: 100%; max-width: 26rem; }}
.product {{ margin: 0 0 1.5rem; font-size: .875rem; font-weight: 600; letter-spacing: .02em; opacity: .9; }}
.card {{
  display: flex;
  gap: 1rem;
  align-items: flex-start;
  padding: 1.5rem;
  border-radius: .75rem;
  background: #fff;
  color: #374151;
  box-shadow: 0 20px 25px -5px rgb(0 0 0 / .2), 0 8px 10px -6px rgb(0 0 0 / .2);
}}
.icon {{ flex: none; width: 2.5rem; height: 2.5rem; }}
h1 {{ margin: 0 0 .25rem; font-size: 1.125rem; line-height: 1.4; color: #111827; }}
p {{ margin: 0; }}
.card p + p {{ margin-top: .5rem; }}
code {{ font-size: .875em; padding: .1em .3em; border-radius: .25rem; background: #f3f4f6; }}
</style>
</head>
<body>
<main>
<p class="product">Posit Connect</p>
<div class="card">
{icon}
<div>
<h1>{heading}</h1>
{body}
</div>
</div>
</main>
</body>
</html>
"""

_SUCCESS_ICON = (
    '<svg class="icon" viewBox="0 0 40 40" aria-hidden="true">'
    '<circle cx="20" cy="20" r="20" fill="#dcfce7"/>'
    '<path d="M12 20.5l5.5 5.5L28 15" fill="none" stroke="#15803d" stroke-width="3" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)

_FAILURE_ICON = (
    '<svg class="icon" viewBox="0 0 40 40" aria-hidden="true">'
    '<circle cx="20" cy="20" r="20" fill="#fee2e2"/>'
    '<path d="M14 14l12 12M26 14L14 26" fill="none" stroke="#b91c1c" stroke-width="3" '
    'stroke-linecap="round"/></svg>'
)


def _callback_page(title: str, heading: str, paragraphs: Iterable[str], succeeded: bool) -> bytes:
    """Render the callback page. ``paragraphs`` are trusted HTML fragments."""
    return _CALLBACK_PAGE.format(
        title=html.escape(title, quote=False),
        heading=html.escape(heading, quote=False),
        body="\n".join(f"<p>{paragraph}</p>" for paragraph in paragraphs),
        icon=_SUCCESS_ICON if succeeded else _FAILURE_ICON,
    ).encode("utf-8")


def _callback_error_page(error: str) -> bytes:
    if error == "access_denied":
        return _callback_page(
            "Sign-in canceled",
            "Sign-in canceled",
            [
                "You chose Deny, so the CLI was not signed in.",
                "You can close this tab. To try again, run the command again.",
            ],
            succeeded=False,
        )
    # Show only a known OAuth error code: the description and any unknown
    # code come from the redirect URL, which anyone can craft.
    code = html.escape(_safe_oauth_error_code(error))
    return _callback_page(
        "Sign-in failed",
        "Sign-in failed",
        [
            f"Posit Connect returned the error <code>{code}</code>.",
            "You can close this tab. Check your terminal for details.",
        ],
        succeeded=False,
    )


class _CallbackHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the OAuth redirect callback."""

    result_queue: queue.Queue[tuple[str, str | None, str | None]]

    def do_GET(self) -> None:  # noqa: N802
        qs = parse_qs(urlparse(self.path).query)
        code = qs.get("code", [None])[0]
        state = qs.get("state", [None])[0]
        error = qs.get("error", [None])[0]

        if error:
            page = _callback_error_page(error)
            self.result_queue.put(("error", error, qs.get("error_description", [""])[0]))
        elif code:
            page = _callback_page(
                "Return to your terminal",
                "Return to your terminal",
                [
                    "Posit Connect approved the sign-in. The CLI finishes signing you in from here.",
                    "You can close this tab.",
                ],
                succeeded=True,
            )
            self.result_queue.put(("success", code, state))
        else:
            page = _callback_page(
                "Sign-in didn't finish",
                "Sign-in didn't finish",
                [
                    "This page didn't receive an authorization code from Posit Connect.",
                    "You can close this tab. To try again, run the command again.",
                ],
                succeeded=False,
            )
            self.result_queue.put(("error", "no_code", "No authorization code in callback"))

        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, format: str, *args: object) -> None:
        logger.debug("OAuth callback server handled a request.")


def login_with_browser(
    url: str,
    client_id: str,
    metadata: dict[str, Any],
    insecure: bool = False,
    ca_data: str | bytes | None = None,
) -> dict[str, Any]:
    """Perform OAuth Authorization Code + PKCE flow via browser.

    Opens the user's browser to the authorization URL and starts a local
    HTTP server to receive the callback. Returns the token response dict.
    """
    code_verifier, code_challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(32)

    result_queue: queue.Queue[tuple[str, str | None, str | None]] = queue.Queue()

    callback_server = _HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = callback_server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    # Attach queue to the handler class for this server instance
    callback_server.RequestHandlerClass.result_queue = result_queue  # type: ignore[attr-defined]

    auth_endpoint = str(metadata["authorization_endpoint"])
    auth_params = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    auth_url = f"{auth_endpoint}?{auth_params}"

    server_thread = threading.Thread(target=callback_server.handle_request, daemon=True)
    server_thread.start()

    if not webbrowser.open(auth_url):
        click.echo(
            f"Could not open browser automatically. This can happen if no display is available\n"
            f"or localhost is blocked by network rules. Please open this URL manually:\n\n"
            f"  {auth_url}\n\n"
            f"Waiting for authentication callback..."
        )
    else:
        click.echo("Opened browser for authentication. Waiting for callback...")

    server_thread.join(timeout=_CALLBACK_TIMEOUT_SECONDS)
    callback_server.server_close()

    if result_queue.empty():
        raise RSConnectException(f"OAuth browser callback timed out after {_CALLBACK_TIMEOUT_SECONDS} seconds.")

    result = result_queue.get_nowait()
    if result[0] == "error":
        raise RSConnectException(f"OAuth authentication failed: {_safe_oauth_error_code(result[1] or '')}")

    _, code, returned_state = result
    if returned_state != state:
        raise RSConnectException("OAuth state mismatch — possible CSRF attack.")
    if not code:
        raise RSConnectException("OAuth callback did not contain an authorization code.")

    return _exchange_code_for_token(metadata, client_id, code, code_verifier, redirect_uri, insecure, ca_data)


def login_with_device_code(
    url: str,
    client_id: str,
    metadata: dict[str, Any],
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    scope: str | None = None,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Perform OAuth Device Code flow.

    Displays a URL and user code for the user to enter in a browser,
    then polls for token completion.

    :param scope: OAuth scope to request. Connect does not require one; Posit
        Connect Cloud requires "vivid".
    :param open_browser: whether to also try opening the verification URL. Off
        for `rsconnect login --use-device-code`, where asking for the device flow
        usually means there is no usable browser. The URL and code are printed
        either way.
    """
    device_endpoint = str(metadata.get("device_authorization_endpoint", ""))
    if not device_endpoint:
        raise RSConnectException(
            "Server does not support the device code flow. "
            "The server may need to be upgraded, or the device code flow may be "
            "intentionally disabled by an administrator. Try again without --use-device-code."
        )

    parsed = urlparse(device_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path

    params = {"client_id": client_id}
    if scope:
        params["scope"] = scope
    response = _post_oauth_form_request(base, path, params, insecure, ca_data)

    resp = _unwrap_json_response(response)
    device_code = str(resp.get("device_code", ""))
    user_code = str(resp.get("user_code", ""))
    verification_uri = str(resp.get("verification_uri", ""))
    interval = int(resp.get("interval", 5))
    expires_in = int(resp.get("expires_in", 600))

    verification_uri_complete = str(resp.get("verification_uri_complete", "")) or verification_uri

    # Printed whether or not a browser opens: the user needs the code to confirm,
    # and a browser may open somewhere they cannot see it.
    click.echo(f"\nOpen this URL in your browser:\n\n  {verification_uri_complete}\n")
    click.echo(f"Enter the code: {user_code}\n")

    if open_browser and webbrowser.open(verification_uri_complete):
        click.echo("Opened browser for authorization. Waiting...")
    else:
        click.echo("Waiting for authorization...")

    return _poll_for_device_token(metadata, client_id, device_code, interval, expires_in, insecure, ca_data, scope)


def _poll_for_device_token(
    metadata: dict[str, Any],
    client_id: str,
    device_code: str,
    interval: int,
    expires_in: int,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    """Poll the token endpoint for device code completion."""
    token_endpoint = str(metadata["token_endpoint"])
    parsed = urlparse(token_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path

    deadline = time.time() + expires_in
    poll_interval = interval

    while time.time() < deadline:
        time.sleep(poll_interval)

        params = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": client_id,
            "device_code": device_code,
        }
        if scope:
            params["scope"] = scope
        response = _post_oauth_form_request(base, path, params, insecure, ca_data)

        json_data = _blocking_device_code_response_data(response)

        if "access_token" in json_data:
            return json_data

        error = str(json_data.get("error", ""))
        if error == "authorization_pending":
            continue
        elif error == "slow_down":
            poll_interval += 5
            continue
        elif error == "invalid_client":
            raise InvalidClientError()
        elif error == "expired_token":
            raise RSConnectException("Device code expired. Please try again.")
        elif error == "access_denied":
            raise RSConnectException("Authorization was denied by the user.")
        elif error:
            raise RSConnectException(f"Device code flow failed: {_safe_oauth_error_code(error)}")
        else:
            raise RSConnectException("Device code token request returned an unexpected response.")

    raise RSConnectException("Device code authorization timed out. Please try again.")


def refresh_access_token(
    metadata: dict[str, Any],
    client_id: str,
    refresh_token: str,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    scope: str | None = None,
    request_timeout: float | None = None,
    request_deadline: float | None = None,
    *,
    suppress_response_logging: bool = False,
) -> dict[str, Any]:
    """Refresh an OAuth access token using a refresh token.

    Returns the new token response dict. Raises InvalidClientError if the
    client_id has been deleted server-side, or InvalidGrantError if the refresh
    token has expired or been revoked.
    """
    params = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }
    if scope:
        params["scope"] = scope

    request_options: dict[str, Any] = {}
    if request_timeout is not None:
        request_options["request_timeout"] = request_timeout
    if request_deadline is not None:
        request_options["request_deadline"] = request_deadline
    if suppress_response_logging:
        request_options["suppress_response_logging"] = True
    data = _post_token_request(str(metadata["token_endpoint"]), params, insecure, ca_data, **request_options)
    if "access_token" not in data:
        raise RSConnectException("Token refresh returned an unexpected response.")

    return data


def request_client_credentials_token(
    token_endpoint: str,
    client_id: str,
    client_secret: str,
    scope: str | None = None,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
) -> dict[str, Any]:
    """Request an access token using the OAuth client credentials grant (RFC 6749 4.4).

    Used for non-interactive/CI authentication. Per RFC 6749 4.4.3 the response
    is not expected to include a refresh token; callers should keep the client
    credentials so a new access token can be minted when this one expires.
    """
    params = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if scope:
        params["scope"] = scope

    data = _post_token_request(token_endpoint, params, insecure, ca_data)
    if "access_token" not in data:
        raise RSConnectException("Client credentials request returned an unexpected response.")

    return data


def _post_token_request(
    token_endpoint: str,
    params: dict[str, str],
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    request_timeout: float | None = None,
    request_deadline: float | None = None,
    *,
    suppress_response_logging: bool = False,
) -> dict[str, Any]:
    """POST a form-encoded request to an OAuth token endpoint and return the JSON body."""
    parsed = urlparse(token_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"

    logging_options = {"suppress_response_logging": True} if suppress_response_logging else {}
    response = _post_oauth_form_request(
        base,
        parsed.path,
        params,
        insecure,
        ca_data,
        request_timeout,
        request_deadline,
        **logging_options,
    )

    return _unwrap_json_response(response)


_TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
_ID_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:id_token"
_ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"


def exchange_token_for_api_key(
    url: str,
    subject_token: str,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
) -> str:
    """Exchange an OIDC identity token for a short-lived Connect API key (RFC 8693).

    This performs an OAuth token exchange against Connect's token endpoint.
    Connect verifies the OIDC ``subject_token`` and, if it matches a service
    principal that has been granted access (e.g. via trusted publishing or
    identity federation), mints an ephemeral API key.

    The server's OAuth metadata is discovered first; this both confirms that the
    server supports token exchange (rather than discovering that via a failed
    request) and yields the correct token endpoint, honoring any path prefix.

    Returns the API key. Raises RSConnectException with an actionable message
    when the exchange is unsupported or fails.
    """
    metadata = discover_oauth_metadata(url, insecure, ca_data)

    grant_types = metadata.get("grant_types_supported")
    if isinstance(grant_types, list) and _TOKEN_EXCHANGE_GRANT not in grant_types:
        raise RSConnectException(
            f"The server at {url} does not support OIDC token exchange. "
            "It may need to be upgraded, or you can authenticate with an API key instead."
        )

    token_endpoint = str(metadata["token_endpoint"])
    parsed = urlparse(token_endpoint)
    base = f"{parsed.scheme}://{parsed.netloc}"
    # Preserve the full request target (path, params, and query) from the
    # discovered endpoint, not just the path.
    request_target = urlunparse(("", "", parsed.path, parsed.params, parsed.query, ""))

    body = urlencode(
        {
            "grant_type": _TOKEN_EXCHANGE_GRANT,
            "subject_token_type": _ID_TOKEN_TYPE,
            "requested_token_type": _ACCESS_TOKEN_TYPE,
            "subject_token": subject_token,
        }
    ).encode("utf-8")

    server = HTTPServer(base, disable_tls_check=insecure, ca_data=ca_data)
    server._suppress_oauth_response_logging = True
    with server:
        response = server.request(
            "POST",
            request_target,
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    if not isinstance(response, HTTPResponse):
        raise RSConnectException("Unexpected response from the OIDC token exchange.")

    if response.exception:
        raise RSConnectException(
            "Could not connect to %s (%s)" % (_redacted_uri_for_log(url), type(response.exception).__name__),
            cause=response.exception,
        )

    status = response.status
    data = response.json_data if isinstance(response.json_data, dict) else {}

    if status and 200 <= status < 300:
        api_key = data.get("access_token")
        if not api_key:
            raise RSConnectException("Connect returned a successful token exchange but no API key (access_token).")
        return str(api_key)

    raise _token_exchange_error(status, data)


def _token_exchange_error(status: int | None, data: dict[str, Any]) -> RSConnectException:
    """Translate a failed token-exchange response into an actionable exception."""
    error = str(data.get("error", "")) if data else ""
    description = str(data.get("error_description", "")) if data else ""

    if status == 400 and error == "invalid_grant":
        lowered = description.lower()
        if "ambiguous" in lowered:
            return RSConnectException(
                "The identity token matched more than one service principal on Connect. "
                "Resolve the duplicate access grants on the server, or authenticate with an API key."
            )
        if "verif" in lowered:
            return RSConnectException(
                "Connect could not verify the identity token. "
                "Check the server clock and the OIDC issuer configuration, or authenticate with an API key."
            )
        return RSConnectException(
            "Connect did not grant access for this identity token. "
            "Confirm access has been configured for the target content and that the token's "
            "audience matches it, or authenticate with an API key."
        )

    suffix = f" ({_safe_oauth_error_code(error)})" if error else ""
    return RSConnectException(f"OIDC token exchange failed (HTTP {status}){suffix}.")


# ---------------------------------------------------------------------------
# Keyring integration
# ---------------------------------------------------------------------------


ACCESS_TOKEN_FIELD = "access_token"
REFRESH_TOKEN_FIELD = "refresh_token"
CLIENT_SECRET_FIELD = "client_secret"


def _no_keyring_errors() -> tuple[type[BaseException], ...]:
    """The exceptions that mean this machine has no keyring, for an `except` clause.

    keyring raises NoKeyringError from every operation when no backend is usable,
    which is the normal state of a CI runner with the package installed. It is a
    sibling of PasswordSetError and PasswordDeleteError under KeyringError, not a
    subclass of either, so nothing catches it unless it is named here -- and being
    treated as a keyring that failed rather than one that is absent is what broke the
    servers.json fallback. Other KeyringError subclasses stay in the failure bucket:
    a locked or half-initialized backend may well hold credentials.

    Empty, matching nothing, when the errors module will not import: the failure
    bucket is the safe answer when the two cannot be told apart.
    """
    try:
        from keyring.errors import NoKeyringError  # type: ignore[import-untyped]
    except ImportError:
        return ()
    return (NoKeyringError,)


def keyring_store_values(key: str, values: Mapping[str, str | None]) -> bool:
    """Store credential values in the system keyring, deleting the empty ones.

    Entries are named "<key>:<field>". A Posit Connect caller passes the bare
    server URL as the key: that format is frozen, because changing it would make
    every existing `rsconnect login` miss its keychain entry. Callers that share
    one URL across several saved credentials -- Posit Connect Cloud -- pass a key
    that includes the nickname.

    Returns True on success, False if keyring is not available, which is the
    caller's signal to fall back to servers.json.
    """
    # Only the import itself means "no keyring here": keyring imports its backend
    # lazily, so an ImportError from set_password is a failure of one that exists.
    try:
        import keyring  # type: ignore[import-untyped]
    except ImportError:
        return False

    try:
        for field, value in values.items():
            username = f"{key}:{field}"
            if value:
                keyring.set_password(_KEYRING_SERVICE, username, value)
            else:
                try:
                    keyring.delete_password(_KEYRING_SERVICE, username)
                except keyring.errors.PasswordDeleteError:
                    pass
        return True
    except _no_keyring_errors() as e:
        # Nothing was stored, so there is no partial write to clean up below -- and
        # the cleanup would fail the same way, which used to make this raise.
        logger.debug(f"no system keyring available: {e}")
        return False
    except Exception as e:
        logger.warning(f"keyring storage failed: {e}")
        # The caller now writes all of these values to servers.json, and reads
        # prefer the keyring, so a field written before the failure would shadow
        # the file with a value that no longer belongs to the others. Returning
        # False is only safe once they are gone.
        if not keyring_delete_values(key, values):
            raise RSConnectException(
                "Could not store credentials in the system keyring, and the entries written before the "
                "failure could not be removed either. Delete the rsconnect-python entries from your "
                "keyring, then save the credential again."
            ) from e
        return False


def keyring_read_value(key: str, field: str) -> tuple[bool, str | None]:
    """Retrieve one credential value, saying whether the keyring could be read.

    A caller that decides what to write based on what is already stored needs to
    tell "nothing stored" from "could not look": a machine with no keyring, or none
    with a usable backend, knowably has nothing, but a backend that failed could
    have anything.
    """
    try:
        import keyring  # type: ignore[import-untyped]
    except ImportError:
        return True, None

    try:
        return True, keyring.get_password(_KEYRING_SERVICE, f"{key}:{field}")
    except _no_keyring_errors() as e:
        logger.debug(f"no system keyring available: {e}")
        return True, None
    except Exception as e:
        logger.warning(f"keyring retrieval failed: {e}")
        return False, None


def keyring_get_value(key: str, field: str) -> str | None:
    """Retrieve one credential value from the system keyring, or None."""
    return keyring_read_value(key, field)[1]


def keyring_delete_values(key: str, fields: Iterable[str]) -> bool:
    """Delete credential values from the system keyring.

    Returns whether the values are gone, which they also are when there is no
    keyring holding them or they were never stored.
    """
    try:
        import keyring  # type: ignore[import-untyped]
    except ImportError:
        return True

    try:
        # Inside this block, not above: keyring itself imported, so there may be
        # values in it, and without its errors module the "nothing was stored" case
        # cannot be told from a deletion that failed.
        import keyring.errors  # type: ignore[import-untyped]

        no_keyring = _no_keyring_errors()
        deleted = True
        for field in fields:
            username = f"{key}:{field}"
            try:
                keyring.delete_password(_KEYRING_SERVICE, username)
            except keyring.errors.PasswordDeleteError:
                # The deletion did not happen. Usually because there was nothing
                # stored, which is the state the caller is after, so check.
                try:
                    if keyring.get_password(_KEYRING_SERVICE, username) is not None:
                        deleted = False
                except no_keyring:
                    raise
                except Exception as e:
                    logger.warning(f"keyring deletion failed: {e}")
                    deleted = False
            except no_keyring:
                # Answered for every field at once, below.
                raise
            except Exception as e:
                logger.warning(f"keyring deletion failed: {e}")
                deleted = False
        return deleted
    except _no_keyring_errors() as e:
        logger.debug(f"no system keyring available: {e}")
        return True
    except Exception as e:
        logger.warning(f"keyring deletion failed: {e}")
        return False


def keyring_store_token(key: str, access_token: str | None, refresh_token: str | None) -> bool:
    """Store OAuth tokens in the system keyring.

    Returns True on success, False if keyring is not available.
    """
    return keyring_store_values(key, {ACCESS_TOKEN_FIELD: access_token, REFRESH_TOKEN_FIELD: refresh_token})


def keyring_get_tokens(key: str) -> tuple[str | None, str | None]:
    """Retrieve OAuth tokens from the system keyring.

    Returns (access_token, refresh_token), or (None, None) if unavailable.
    """
    return keyring_get_value(key, ACCESS_TOKEN_FIELD), keyring_get_value(key, REFRESH_TOKEN_FIELD)


def keyring_delete_tokens(key: str) -> None:
    """Delete OAuth tokens from the system keyring."""
    keyring_delete_values(key, (ACCESS_TOKEN_FIELD, REFRESH_TOKEN_FIELD))


def stored_tokens(server_url: str, server_name: str | None = None) -> tuple[str | None, str | None]:
    """The (access_token, refresh_token) that `rsconnect login` stored for a Posit Connect server.

    The keyring is where a login stores its tokens; the server's saved entry holds
    them instead on a machine without one.
    """
    access_token, refresh_token = keyring_get_tokens(server_url)
    if access_token is None and refresh_token is None:
        from .metadata import ServerStore

        entry = ServerStore().saved_entry(server_name, server_url)
        if entry:
            access_token = entry.get("oauth_access_token")
            refresh_token = entry.get("oauth_refresh_token")
    return access_token, refresh_token


def refresh_stored_tokens(
    server_url: str,
    client_id: str,
    server_name: str | None = None,
    insecure: bool = False,
    ca_data: str | bytes | None = None,
    *,
    rejected_access_token: str | None,
) -> str:
    """Exchange the stored refresh token for a new access token, store both, and return the access token.

    Pass the access token the server rejected as ``rejected_access_token``. Refresh
    tokens rotate, so two processes refreshing at once would invalidate each
    other's tokens. The exchange therefore happens under a lock shared across
    processes, and if the stored access token no longer matches the rejected one,
    another process has already refreshed and its token is returned as is.

    Raises NotLoggedInError when no refresh token is stored, and InvalidGrantError
    when the server rejects it. Raises InvalidClientError when the OAuth client
    no longer exists on the server, after clearing the stored tokens and
    registering a new client, so the next `rsconnect login` works.
    """
    from .metadata import ServerStore

    with _refresh_lock():
        access_token, refresh_token = stored_tokens(server_url, server_name)
        if access_token and access_token != rejected_access_token:
            return access_token
        if not refresh_token:
            raise NotLoggedInError(server_url)

        try:
            metadata = discover_oauth_metadata(server_url, insecure, ca_data)
            token_response = refresh_access_token(metadata, client_id, refresh_token, insecure, ca_data)
        except InvalidClientError:
            _replace_deleted_client(server_url, server_name, insecure, ca_data)
            raise

        new_access = str(token_response["access_token"])
        new_refresh = token_response.get("refresh_token", refresh_token)
        expires_in = token_response.get("expires_in")
        new_expiry = time.time() + expires_in if expires_in else None

        if not keyring_store_token(server_url, new_access, new_refresh):
            store = ServerStore()
            entry = store.saved_entry(server_name, server_url)
            if entry:
                entry_name = str(entry.get("name", server_name or server_url))
                store.update_oauth_tokens(entry_name, new_access, new_refresh, new_expiry)
        return new_access


def _replace_deleted_client(
    server_url: str, server_name: str | None, insecure: bool, ca_data: str | bytes | None
) -> None:
    """Clear the tokens of an OAuth client the server deleted, and register a new client in its place."""
    from .metadata import ServerStore

    keyring_delete_tokens(server_url)
    store = ServerStore()
    entry = store.saved_entry(server_name, server_url)
    if not entry:
        return
    entry_name = str(entry.get("name", server_name or server_url))
    store.update_oauth_tokens(entry_name, None, None, None)
    try:
        metadata = discover_oauth_metadata(server_url, insecure, ca_data)
        new_client_id = register_client(metadata, server_url, insecure, ca_data)
    except Exception as exc:
        logger.debug("OAuth client re-registration failed (%s)." % type(exc).__name__)
        return
    entry = store.saved_entry(server_name, server_url) or entry
    entry["oauth_client_id"] = new_client_id  # type: ignore[typeddict-unknown-key]
    store._set(entry_name, entry)  # pyright: ignore[reportPrivateUsage]


# Long enough for another process to finish a refresh, which is two HTTP requests.
_REFRESH_LOCK_TIMEOUT = 60.0
_REFRESH_LOCK_POLL_INTERVAL = 0.05


def _refresh_lock_path() -> str:
    from .metadata import config_dirname

    return os.path.join(config_dirname(), "oauth-refresh.lock")


@contextmanager
def _refresh_lock(timeout: float = _REFRESH_LOCK_TIMEOUT) -> Generator[None, None, None]:
    """Hold the lock that serializes OAuth token refreshes across processes.

    One lock covers every server: refreshes are rare and quick. When the lock
    file cannot be created (a read-only config directory, say), the refresh goes
    ahead unlocked, as it would have before the lock existed.
    """
    path = _refresh_lock_path()
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        logger.debug("Could not open the OAuth refresh lock (%s); refreshing without it." % type(exc).__name__)
        yield
        return

    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise RSConnectException("Timed out waiting for another process to refresh the OAuth tokens.")
            time.sleep(_REFRESH_LOCK_POLL_INTERVAL)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)


def _try_lock(descriptor: int) -> bool:
    """Take an exclusive lock on an open file without blocking. Returns whether it was taken."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    import fcntl

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        raise
    return True


def _unlock(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)
