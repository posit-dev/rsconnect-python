from __future__ import annotations

import base64
import hashlib
import http.client
import queue
import threading
from http.server import HTTPServer
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from rsconnect.exception import RSConnectException
from rsconnect.http_support import HTTPResponse
from rsconnect.metadata import ServerData

from .utils import failing_keyring
from rsconnect.oauth import (
    _CallbackHandler,
    InvalidClientError,
    InvalidGrantError,
    _exchange_code_for_token,
    _poll_for_device_token,
    discover_oauth_metadata,
    exchange_token_for_api_key,
    generate_pkce_pair,
    keyring_delete_tokens,
    keyring_delete_values,
    keyring_get_tokens,
    keyring_read_value,
    keyring_store_token,
    login_with_browser,
    login_with_device_code,
    refresh_access_token,
    register_client,
)


FAKE_URL = "https://connect.example.com"
FAKE_METADATA: dict[str, Any] = {
    "issuer": FAKE_URL,
    "authorization_endpoint": f"{FAKE_URL}/oauth/v1/authorize",
    "token_endpoint": f"{FAKE_URL}/oauth/v1/token",
    "registration_endpoint": f"{FAKE_URL}/oauth/v1/register",
    "device_authorization_endpoint": f"{FAKE_URL}/oauth/v1/device",
}


def _make_response(status: int = 200, json_data: Any = None) -> HTTPResponse:
    response = HTTPResponse("", body=b"")
    response.status = status
    response.json_data = json_data
    return response


@pytest.fixture
def mock_http_server():
    with patch("rsconnect.oauth.HTTPServer") as mock_cls:
        mock_server = MagicMock()
        mock_cls.return_value = mock_server
        mock_server.__enter__ = MagicMock(return_value=mock_server)
        mock_server.__exit__ = MagicMock(return_value=False)
        yield mock_server


@pytest.mark.parametrize("suppress_response_logging", [False, True])
@pytest.mark.parametrize(
    ("function_name", "args", "data", "expected"),
    [
        ("discover_oauth_metadata", (FAKE_URL,), FAKE_METADATA, FAKE_METADATA),
        ("register_client", (FAKE_METADATA, FAKE_URL), {"client_id": "client"}, "client"),
        ("_post_oauth_form_request", (FAKE_URL, "/token", {}), {"access_token": "token"}, None),
        (
            "_post_token_request",
            (FAKE_METADATA["token_endpoint"], {}),
            {"access_token": "token"},
            {"access_token": "token"},
        ),
        (
            "refresh_access_token",
            (FAKE_METADATA, "client", "refresh"),
            {"access_token": "token"},
            {"access_token": "token"},
        ),
    ],
)
def test_logging_keyword_remains_accepted_and_oauth_responses_stay_private(
    mock_http_server: MagicMock,
    suppress_response_logging: bool,
    function_name: str,
    args: tuple[Any, ...],
    data: dict[str, Any],
    expected: Any,
):
    from rsconnect import oauth

    response = _make_response(200, data)
    mock_http_server.get.return_value = response
    mock_http_server.post.return_value = response
    mock_http_server.request.return_value = response

    result = getattr(oauth, function_name)(*args, suppress_response_logging=suppress_response_logging)

    assert result == (response if expected is None else expected)
    assert mock_http_server._suppress_oauth_response_logging is True


class TestPKCE:
    def test_generates_valid_pair(self):
        verifier, challenge = generate_pkce_pair()
        assert 43 <= len(verifier) <= 128
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        expected_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        assert challenge == expected_challenge


class TestDiscoverOAuthMetadata:
    def test_success(self, mock_http_server: MagicMock):
        mock_http_server.get.return_value = _make_response(200, FAKE_METADATA)
        result = discover_oauth_metadata(FAKE_URL)
        assert result == FAKE_METADATA
        assert mock_http_server._suppress_oauth_response_logging is True

    def test_client_specific_request_timeout_and_deadline(self, mock_http_server: MagicMock):
        mock_http_server.get.return_value = _make_response(200, FAKE_METADATA)
        assert discover_oauth_metadata(FAKE_URL, request_timeout=0.25, request_deadline=12.5) == FAKE_METADATA
        assert mock_http_server.request_timeout == 0.25
        assert mock_http_server.request_deadline == 12.5

    def test_server_not_supporting_oauth(self, mock_http_server: MagicMock):
        mock_http_server.get.return_value = _make_response(404, None)
        with pytest.raises(RSConnectException, match="does not support OAuth"):
            discover_oauth_metadata(FAKE_URL)

    def test_missing_token_endpoint(self, mock_http_server: MagicMock):
        mock_http_server.get.return_value = {"issuer": FAKE_URL}
        with pytest.raises(RSConnectException, match="invalid OAuth metadata"):
            discover_oauth_metadata(FAKE_URL)


class TestRegisterClient:
    def test_success(self, mock_http_server: MagicMock):
        mock_http_server.post.return_value = _make_response(200, {"client_id": "test-client-123"})
        result = register_client(FAKE_METADATA, FAKE_URL)
        assert result == "test-client-123"
        assert mock_http_server._suppress_oauth_response_logging is True

    def test_registers_human_readable_client_name(self, mock_http_server: MagicMock):
        mock_http_server.post.return_value = _make_response(200, {"client_id": "test-client-123"})
        register_client(FAKE_METADATA, FAKE_URL)
        assert mock_http_server.post.call_args.kwargs["body"]["client_name"] == "Posit CLI"

    def test_client_specific_request_timeout_and_deadline(self, mock_http_server: MagicMock):
        mock_http_server.post.return_value = _make_response(200, {"client_id": "bounded-client"})
        assert register_client(FAKE_METADATA, FAKE_URL, request_timeout=0.25, request_deadline=12.5) == "bounded-client"
        assert mock_http_server.request_timeout == 0.25
        assert mock_http_server.request_deadline == 12.5

    def test_failure(self, mock_http_server: MagicMock):
        mock_http_server.post.return_value = _make_response(
            400, {"error": "invalid_request", "error_description": "refresh-token-secret"}
        )
        with pytest.raises(RSConnectException, match="OAuth error") as raised:
            register_client(FAKE_METADATA, FAKE_URL)
        assert "invalid_request" in str(raised.value)
        assert "refresh-token-secret" not in str(raised.value)

    def test_unknown_oauth_error_code_is_not_echoed(self, mock_http_server: MagicMock):
        secret = "refresh-token-secret"
        mock_http_server.post.return_value = _make_response(400, {"error": secret, "error_description": secret})

        with pytest.raises(RSConnectException) as raised:
            register_client(FAKE_METADATA, FAKE_URL)

        assert "unknown_error" in str(raised.value)
        assert secret not in str(raised.value)

    def test_client_id_response_keeps_legacy_stringification(self, mock_http_server: MagicMock):
        mock_http_server.post.return_value = _make_response(200, {"client_id": "bad\nclient"})
        assert register_client(FAKE_METADATA, FAKE_URL) == "bad\nclient"

    def test_missing_registration_endpoint(self):
        metadata = {k: v for k, v in FAKE_METADATA.items() if k != "registration_endpoint"}
        with pytest.raises(RSConnectException, match="registration_endpoint"):
            register_client(metadata, FAKE_URL)


class TestTokenExchange:
    def test_success(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(
            200, {"access_token": "at-123", "refresh_token": "rt-456", "expires_in": 3600}
        )
        result = _exchange_code_for_token(
            FAKE_METADATA, "client-1", "auth-code", "verifier", "http://127.0.0.1:8080/callback"
        )
        assert result["access_token"] == "at-123"

    def test_invalid_client(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(401, {"error": "invalid_client"})
        with pytest.raises(InvalidClientError):
            _exchange_code_for_token(
                FAKE_METADATA, "bad-client", "auth-code", "verifier", "http://127.0.0.1:8080/callback"
            )


class TestExchangeTokenForApiKey:
    @staticmethod
    def _set_metadata(mock_http_server: MagicMock, metadata: Any = FAKE_METADATA) -> None:
        # exchange_token_for_api_key discovers OAuth metadata (server.get) before
        # POSTing the token exchange (server.request).
        mock_http_server.get.return_value = _make_response(200, metadata)

    def test_success(self, mock_http_server: MagicMock):
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(200, {"access_token": "minted-key"})
        result = exchange_token_for_api_key(FAKE_URL, "oidc-token")
        assert result == "minted-key"
        assert mock_http_server._suppress_oauth_response_logging is True
        # RFC 8693 token-exchange request shape.
        body = mock_http_server.request.call_args.kwargs["body"]
        assert b"grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Atoken-exchange" in body
        assert b"subject_token=oidc-token" in body

    def test_uses_discovered_token_endpoint_with_prefix(self, mock_http_server: MagicMock):
        # The token endpoint (including any path prefix) comes from discovery.
        metadata = {**FAKE_METADATA, "token_endpoint": "https://host.example.com/connect/oauth/v1/token"}
        self._set_metadata(mock_http_server, metadata)
        mock_http_server.request.return_value = _make_response(200, {"access_token": "minted-key"})
        result = exchange_token_for_api_key("https://host.example.com/connect", "oidc-token")
        assert result == "minted-key"
        assert mock_http_server.request.call_args.args[1] == "/connect/oauth/v1/token"

    def test_preserves_token_endpoint_query(self, mock_http_server: MagicMock):
        # A discovered token endpoint with a query component must be posted to verbatim.
        metadata = {**FAKE_METADATA, "token_endpoint": "https://host.example.com/connect/oauth/v1/token?tenant=acme"}
        self._set_metadata(mock_http_server, metadata)
        mock_http_server.request.return_value = _make_response(200, {"access_token": "minted-key"})
        result = exchange_token_for_api_key("https://host.example.com/connect", "oidc-token")
        assert result == "minted-key"
        assert mock_http_server.request.call_args.args[1] == "/connect/oauth/v1/token?tenant=acme"

    def test_grant_type_not_supported(self, mock_http_server: MagicMock):
        # Preflight: the server advertises grants but not token exchange.
        metadata = {**FAKE_METADATA, "grant_types_supported": ["authorization_code", "refresh_token"]}
        self._set_metadata(mock_http_server, metadata)
        with pytest.raises(RSConnectException, match="does not support OIDC token exchange"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")
        mock_http_server.request.assert_not_called()

    def test_server_not_supporting_oauth(self, mock_http_server: MagicMock):
        # Discovery itself fails (e.g. server too old or OAuth disabled).
        mock_http_server.get.return_value = _make_response(404, None)
        with pytest.raises(RSConnectException, match="does not support OAuth"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")

    def test_success_no_access_token(self, mock_http_server: MagicMock):
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(200, {"something_else": "x"})
        with pytest.raises(RSConnectException, match="no API key"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")

    def test_connection_exception(self, mock_http_server: MagicMock):
        # A network/TLS failure returns an exception response with no .status.
        self._set_metadata(mock_http_server)
        error_response = HTTPResponse("", exception=OSError("connection refused"))
        mock_http_server.request.return_value = error_response
        with pytest.raises(RSConnectException, match="Could not connect to"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")

    def test_no_access_granted(self, mock_http_server: MagicMock):
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(
            400, {"error": "invalid_grant", "error_description": "no service principal found"}
        )
        with pytest.raises(RSConnectException, match="did not grant access"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")

    def test_ambiguous_match(self, mock_http_server: MagicMock):
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(
            400, {"error": "invalid_grant", "error_description": "ambiguous match"}
        )
        with pytest.raises(RSConnectException, match="more than one service principal"):
            exchange_token_for_api_key(FAKE_URL, "oidc-token")

    def test_verification_failure(self, mock_http_server: MagicMock):
        secret = "subject-token-secret"
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(
            400, {"error": "invalid_grant", "error_description": f"could not verify token signature {secret}"}
        )
        with pytest.raises(RSConnectException, match="could not verify the identity token") as raised:
            exchange_token_for_api_key(FAKE_URL, "oidc-token")
        assert secret not in str(raised.value)

    def test_generic_failure(self, mock_http_server: MagicMock):
        self._set_metadata(mock_http_server)
        mock_http_server.request.return_value = _make_response(500, {"error": "boom", "error_description": "kaboom"})
        with pytest.raises(RSConnectException, match="HTTP 500") as raised:
            exchange_token_for_api_key(FAKE_URL, "oidc-token")
        assert "boom" not in str(raised.value)
        assert "kaboom" not in str(raised.value)


def test_browser_callback_error_does_not_expose_description():
    secret = "callback-token-secret"
    with patch("rsconnect.oauth._HTTPServer") as server_factory:
        server = server_factory.return_value
        server.server_address = ("127.0.0.1", 0)
        server.RequestHandlerClass = _CallbackHandler
        server.handle_request.side_effect = lambda: _CallbackHandler.result_queue.put(
            ("error", "invalid_request", secret)
        )

        with patch("rsconnect.oauth.webbrowser.open", return_value=True):
            with pytest.raises(RSConnectException) as raised:
                login_with_browser(FAKE_URL, "client-1", FAKE_METADATA)

    assert "invalid_request" in str(raised.value)
    assert secret not in str(raised.value)


class TestCallbackPage:
    """Request the callback handler over HTTP, as the browser does."""

    def _get(self, query: str) -> tuple[http.client.HTTPResponse, str, tuple[str, str | None, str | None]]:
        result_queue: queue.Queue[tuple[str, str | None, str | None]] = queue.Queue()
        handler = type("Handler", (_CallbackHandler,), {"result_queue": result_queue})
        server = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            connection.request("GET", f"/callback?{query}")
            response = connection.getresponse()
            body = response.read().decode("utf-8")
            connection.close()
        finally:
            thread.join(timeout=5)
            server.server_close()
        return response, body, result_queue.get_nowait()

    def test_success_sends_people_back_to_the_terminal(self):
        response, body, result = self._get("code=the-code&state=the-state")

        assert result == ("success", "the-code", "the-state")
        assert response.status == 200
        assert response.getheader("Content-Type") == "text/html; charset=utf-8"
        assert '<html lang="en">' in body
        assert "<title>Return to your terminal | Posit Connect</title>" in body
        assert "<h1>Return to your terminal</h1>" in body
        assert "the-code" not in body
        assert "the-state" not in body

    def test_deny_explains_how_to_try_again(self):
        _, body, result = self._get("error=access_denied")

        assert result[:2] == ("error", "access_denied")
        assert "<h1>Sign-in canceled</h1>" in body
        assert "You chose Deny" in body

    def test_other_errors_show_the_error_code(self):
        _, body, result = self._get("error=server_error&error_description=database+unavailable")

        assert result == ("error", "server_error", "database unavailable")
        assert "<h1>Sign-in failed</h1>" in body
        assert "<code>server_error</code>" in body
        assert "database unavailable" not in body

    def test_errors_from_the_url_are_not_reflected(self):
        _, body, _ = self._get("error=%3Cscript%3Ealert(1)%3C%2Fscript%3E&error_description=%3Cimg+src%3Dx%3E")

        assert "<code>unknown_error</code>" in body
        assert "<script>" not in body
        assert "alert(1)" not in body
        assert "<img" not in body

    def test_missing_code(self):
        _, body, result = self._get("state=the-state")

        assert result[:2] == ("error", "no_code")
        assert "<h1>Sign-in didn't finish</h1>" in body


def test_callback_server_log_does_not_include_request_line():
    request = "GET /callback?code=authorization-secret&state=state-secret HTTP/1.1"
    with patch("rsconnect.oauth.logger.debug") as debug:
        _CallbackHandler.log_message(MagicMock(), "%s", request)
    debug.assert_called_once_with("OAuth callback server handled a request.")


class TestDeviceCodeFlow:
    def test_device_code_not_supported(self):
        metadata = {k: v for k, v in FAKE_METADATA.items() if k != "device_authorization_endpoint"}
        with pytest.raises(RSConnectException, match="does not support the device code flow"):
            login_with_device_code(FAKE_URL, "client-1", metadata)

    @patch("rsconnect.oauth.time.sleep")
    @patch("rsconnect.oauth.webbrowser.open", return_value=True)
    def test_opens_a_browser_by_default(self, mock_open: MagicMock, _, mock_http_server: MagicMock):
        mock_http_server.request.side_effect = [
            _make_response(200, {"device_code": "dc", "user_code": "UC", "verification_uri": "https://verify"}),
            _make_response(200, {"access_token": "at"}),
        ]
        login_with_device_code(FAKE_URL, "client-1", FAKE_METADATA)
        mock_open.assert_called_once_with("https://verify")

    @patch("rsconnect.oauth.time.sleep")
    @patch("rsconnect.oauth.webbrowser.open", return_value=True)
    def test_open_browser_false_does_not_open_one(self, mock_open: MagicMock, _, mock_http_server: MagicMock):
        # `rsconnect login --use-device-code` relies on this: asking for the
        # device flow against Connect usually means there is no usable browser.
        mock_http_server.request.side_effect = [
            _make_response(200, {"device_code": "dc", "user_code": "UC", "verification_uri": "https://verify"}),
            _make_response(200, {"access_token": "at"}),
        ]
        login_with_device_code(FAKE_URL, "client-1", FAKE_METADATA, open_browser=False)
        mock_open.assert_not_called()

    @patch("rsconnect.oauth.time.sleep")
    @patch("rsconnect.oauth.webbrowser.open", return_value=False)
    def test_a_browser_that_will_not_open_is_not_fatal(self, _open: MagicMock, _, mock_http_server: MagicMock):
        mock_http_server.request.side_effect = [
            _make_response(200, {"device_code": "dc", "user_code": "UC", "verification_uri": "https://verify"}),
            _make_response(200, {"access_token": "at"}),
        ]
        result = login_with_device_code(FAKE_URL, "client-1", FAKE_METADATA)
        assert result["access_token"] == "at"

    @patch("rsconnect.oauth.time.sleep")
    def test_poll_success(self, _, mock_http_server: MagicMock):
        mock_http_server.request.side_effect = [
            _make_response(400, {"error": "authorization_pending"}),
            _make_response(200, {"access_token": "at-final", "refresh_token": "rt-final"}),
        ]
        result = _poll_for_device_token(FAKE_METADATA, "client-1", "device-code-1", 5, 600)
        assert result["access_token"] == "at-final"

    @patch("rsconnect.oauth.time.sleep")
    @patch("rsconnect.oauth.webbrowser.open", return_value=False)
    def test_legacy_device_flow_keeps_path_only_when_endpoint_has_query(
        self, _open: MagicMock, _, mock_http_server: MagicMock
    ):
        metadata = {
            **FAKE_METADATA,
            "device_authorization_endpoint": FAKE_METADATA["device_authorization_endpoint"] + "?tenant=acme",
            "token_endpoint": FAKE_METADATA["token_endpoint"] + "?tenant=acme",
        }
        mock_http_server.request.side_effect = [
            _make_response(200, {"device_code": "dc", "user_code": "UC", "verification_uri": "https://verify"}),
            _make_response(200, {"access_token": "at"}),
        ]

        login_with_device_code(FAKE_URL, "client-1", metadata)

        assert [call.args[1] for call in mock_http_server.request.call_args_list] == [
            "/oauth/v1/device",
            "/oauth/v1/token",
        ]

    @patch("rsconnect.oauth.time.sleep")
    def test_poll_expired(self, _, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(400, {"error": "expired_token"})
        with pytest.raises(RSConnectException, match="expired"):
            _poll_for_device_token(FAKE_METADATA, "client-1", "device-code-1", 5, 600)

    @patch("rsconnect.oauth.time.sleep")
    def test_poll_invalid_client(self, _, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(401, {"error": "invalid_client"})
        with pytest.raises(InvalidClientError):
            _poll_for_device_token(FAKE_METADATA, "bad-client", "device-code-1", 5, 600)

    @patch("rsconnect.oauth.time.sleep")
    def test_poll_malformed_response(self, _, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(200, {})
        with pytest.raises(RSConnectException, match="unexpected response"):
            _poll_for_device_token(FAKE_METADATA, "client-1", "device-code-1", 5, 600)

    @patch("rsconnect.oauth.time.sleep")
    def test_poll_error_uses_code_without_description(self, _, mock_http_server: MagicMock):
        secret = "refresh-token-secret"
        mock_http_server.request.return_value = _make_response(
            400, {"error": "server_error", "error_description": secret}
        )

        with pytest.raises(RSConnectException) as raised:
            _poll_for_device_token(FAKE_METADATA, "client-1", "device-code-1", 5, 600)

        assert "server_error" in str(raised.value)
        assert secret not in str(raised.value)

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            (_make_response(502), "Device code token request failed: HTTP 502."),
            (object(), "Device code token request returned an unexpected response."),
        ],
    )
    def test_poll_preserves_raw_response_errors(
        self, monkeypatch: pytest.MonkeyPatch, mock_http_server: MagicMock, response: Any, message: str
    ):
        monkeypatch.setattr("rsconnect.oauth.time.sleep", lambda _interval: None)
        mock_http_server.request.return_value = response

        with pytest.raises(RSConnectException) as raised:
            _poll_for_device_token(FAKE_METADATA, "client-1", "device-code-1", 5, 600)

        assert str(raised.value) == message


class TestRefreshAccessToken:
    def test_client_specific_request_timeout_and_deadline(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(200, {"access_token": "new-at"})
        refresh_access_token(
            FAKE_METADATA,
            "client-1",
            "old-rt",
            request_timeout=0.25,
            request_deadline=12.5,
        )
        assert mock_http_server.request_timeout == 0.25
        assert mock_http_server.request_deadline == 12.5
        assert mock_http_server._suppress_oauth_response_logging is True

    def test_refresh_keeps_legacy_path_only_for_token_query(self, mock_http_server: MagicMock):
        metadata = {**FAKE_METADATA, "token_endpoint": FAKE_METADATA["token_endpoint"] + "?tenant=acme"}
        mock_http_server.request.return_value = _make_response(200, {"access_token": "new-at"})

        refresh_access_token(metadata, "client-1", "old-rt")

        assert mock_http_server.request.call_args.args[1] == "/oauth/v1/token"

    def test_success(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(
            200, {"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 7200}
        )
        result = refresh_access_token(FAKE_METADATA, "client-1", "old-rt")
        assert result["access_token"] == "new-at"

    def test_invalid_client(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(401, {"error": "invalid_client"})
        with pytest.raises(InvalidClientError):
            refresh_access_token(FAKE_METADATA, "bad-client", "old-rt")

    def test_invalid_grant(self, mock_http_server: MagicMock):
        secret = "refresh-token-secret"
        mock_http_server.request.return_value = _make_response(
            400, {"error": "invalid_grant", "error_description": secret}
        )
        with pytest.raises(InvalidGrantError) as raised:
            refresh_access_token(FAKE_METADATA, "client-1", "old-rt")
        assert secret not in str(raised.value)
        assert raised.value.description == secret

    def test_invalid_grant_without_a_description(self, mock_http_server: MagicMock):
        mock_http_server.request.return_value = _make_response(400, {"error": "invalid_grant"})
        with pytest.raises(InvalidGrantError, match="revoked") as raised:
            refresh_access_token(FAKE_METADATA, "client-1", "old-rt")
        assert raised.value.description is None


class _PasswordDeleteError(Exception):
    """Stands in for keyring.errors.PasswordDeleteError, which means "nothing stored"."""


class _NoKeyringError(Exception):
    """Stands in for keyring.errors.NoKeyringError, which means "no usable backend"."""


def _mock_keyring_errors() -> MagicMock:
    """A stand-in for the keyring.errors module.

    The classes it names have to be real exceptions, since the code under test catches
    them.
    """
    errors = MagicMock()
    errors.PasswordDeleteError = _PasswordDeleteError
    errors.NoKeyringError = _NoKeyringError
    return errors


class TestKeyringIntegration:
    def test_store_success(self):
        mock_keyring = MagicMock()
        with patch.dict("sys.modules", {"keyring": mock_keyring}):
            result = keyring_store_token("https://example.com", "at-1", "rt-1")
        assert result is True
        assert mock_keyring.set_password.call_count == 2

    def test_store_no_keyring(self):
        with patch.dict("sys.modules", {"keyring": None}):
            result = keyring_store_token("https://example.com", "at-1", "rt-1")
        assert result is False

    def test_get_success(self):
        mock_keyring = MagicMock()
        mock_keyring.get_password.side_effect = lambda svc, key: "token-value"
        with patch.dict("sys.modules", {"keyring": mock_keyring}):
            access, refresh = keyring_get_tokens("https://example.com")
        assert access == "token-value"
        assert refresh == "token-value"

    def test_get_no_keyring(self):
        with patch.dict("sys.modules", {"keyring": None}):
            access, refresh = keyring_get_tokens("https://example.com")
        assert access is None
        assert refresh is None

    def test_a_failure_partway_through_leaves_nothing_behind(self):
        # The caller falls back to storing every value in servers.json, and reads
        # prefer the keyring, so a field written before the failure would shadow it.
        mock_keyring = MagicMock()
        mock_keyring.set_password.side_effect = [None, Exception("keychain locked")]
        mock_keyring_errors = _mock_keyring_errors()
        with patch.dict("sys.modules", {"keyring": mock_keyring, "keyring.errors": mock_keyring_errors}):
            result = keyring_store_token("https://example.com", "at-1", "rt-1")

        assert result is False
        assert [call.args[1] for call in mock_keyring.delete_password.call_args_list] == [
            "https://example.com:access_token",
            "https://example.com:refresh_token",
        ]

    def test_a_cleanup_that_leaves_the_value_behind_is_reported(self):
        # PasswordDeleteError says the deletion did not happen, which is only the
        # state the caller needs when there was nothing there to delete.
        mock_keyring = MagicMock()
        mock_keyring.set_password.side_effect = [None, Exception("keychain locked")]
        mock_keyring.delete_password.side_effect = _PasswordDeleteError()
        mock_keyring.get_password.return_value = "at-1"
        mock_keyring_errors = _mock_keyring_errors()
        with patch.dict("sys.modules", {"keyring": mock_keyring, "keyring.errors": mock_keyring_errors}):
            with pytest.raises(RSConnectException, match="could not be removed"):
                keyring_store_token("https://example.com", "at-1", "rt-1")

    def test_a_read_failure_is_not_reported_as_an_absent_value(self):
        mock_keyring = MagicMock()
        mock_keyring.get_password.side_effect = Exception("keychain locked")
        with patch.dict("sys.modules", {"keyring": mock_keyring}):
            readable, value = keyring_read_value("https://example.com", "access_token")

        assert (readable, value) == (False, None)

    def test_no_keyring_at_all_reads_as_an_absent_value(self):
        with patch.dict("sys.modules", {"keyring": None}):
            assert keyring_read_value("https://example.com", "access_token") == (True, None)

    def test_deletion_without_the_keyring_errors_module_is_a_failure(self):
        # keyring itself imported, so there may be values in it, and its errors
        # module is what tells "nothing was stored" from a deletion that failed.
        mock_keyring = MagicMock()
        with patch.dict("sys.modules", {"keyring": mock_keyring, "keyring.errors": None}):
            assert keyring_delete_values("https://example.com", ("access_token",)) is False

    def test_deletion_without_a_keyring_at_all_succeeds(self):
        with patch.dict("sys.modules", {"keyring": None}):
            assert keyring_delete_values("https://example.com", ("access_token",)) is True

    def test_a_backend_import_error_is_a_read_failure(self):
        # keyring imports its backend lazily, so an ImportError from get_password
        # comes from a keyring that exists and could hold anything.
        mock_keyring = MagicMock()
        mock_keyring.get_password.side_effect = ImportError("no backend module")
        with patch.dict("sys.modules", {"keyring": mock_keyring}):
            assert keyring_read_value("https://example.com", "access_token") == (False, None)

    def test_a_failure_that_cannot_be_cleaned_up_is_reported(self):
        # Falling back to servers.json would leave the written field shadowing it,
        # so this is not something the caller can carry on from.
        mock_keyring = MagicMock()
        mock_keyring.set_password.side_effect = [None, Exception("keychain locked")]
        mock_keyring.delete_password.side_effect = Exception("keychain locked")
        mock_keyring_errors = _mock_keyring_errors()
        with patch.dict("sys.modules", {"keyring": mock_keyring, "keyring.errors": mock_keyring_errors}):
            with pytest.raises(RSConnectException, match="could not be removed"):
                keyring_store_token("https://example.com", "at-1", "rt-1")

    def test_connect_entries_are_named_by_url_alone(self):
        # Frozen format: any change here makes every existing `rsconnect login` miss
        # its keychain entry and orphans the old one.
        mock_keyring = MagicMock()
        with patch.dict("sys.modules", {"keyring": mock_keyring}):
            keyring_store_token("https://connect.example.com", "at-1", "rt-1")
            keyring_get_tokens("https://connect.example.com")

        assert [call.args for call in mock_keyring.set_password.call_args_list] == [
            ("rsconnect-python", "https://connect.example.com:access_token", "at-1"),
            ("rsconnect-python", "https://connect.example.com:refresh_token", "rt-1"),
        ]
        assert [call.args for call in mock_keyring.get_password.call_args_list] == [
            ("rsconnect-python", "https://connect.example.com:access_token"),
            ("rsconnect-python", "https://connect.example.com:refresh_token"),
        ]

    def test_delete_success(self):
        mock_keyring = MagicMock()
        mock_keyring_errors = MagicMock()
        mock_keyring_errors.PasswordDeleteError = Exception
        with patch.dict("sys.modules", {"keyring": mock_keyring, "keyring.errors": mock_keyring_errors}):
            keyring_delete_tokens("https://example.com")
        assert mock_keyring.delete_password.call_count == 2


class TestNoKeyringBackend:
    """keyring installed with no usable backend is the CI-runner case the servers.json
    fallback exists for. Its fail backend raises NoKeyringError, which sits beside
    PasswordDeleteError under KeyringError rather than under it, so it only counts as
    "no keyring" by being named."""

    def test_storing_falls_back_to_the_file(self):
        with failing_keyring():
            assert keyring_store_token("https://example.com", "at-1", "rt-1") is False

    def test_storing_does_not_try_to_clean_up_after_itself(self):
        # A backend that reports itself absent stored nothing, so there is no partial
        # write to remove -- and the removal would fail the same way, which used to
        # turn the fallback into a hard error.
        with failing_keyring():
            with patch("rsconnect.oauth.keyring_delete_values") as cleanup:
                assert keyring_store_token("https://example.com", "at-1", "rt-1") is False
        cleanup.assert_not_called()

    def test_reading_reports_nothing_stored_rather_than_unreadable(self):
        with failing_keyring():
            assert keyring_read_value("https://example.com", "access_token") == (True, None)

    def test_deleting_has_nothing_to_delete(self):
        with failing_keyring():
            assert keyring_delete_values("https://example.com", ("access_token", "refresh_token")) is True

    @patch("rsconnect.oauth.login_with_browser")
    @patch("rsconnect.oauth.register_client", return_value="new-client-id")
    @patch("rsconnect.oauth.discover_oauth_metadata")
    def test_login_stores_its_tokens_in_the_file(
        self,
        mock_discover: MagicMock,
        mock_register: MagicMock,
        mock_login: MagicMock,
    ):
        import tempfile

        from click.testing import CliRunner

        from rsconnect.main import cli
        from rsconnect.metadata import ServerStore

        mock_discover.return_value = FAKE_METADATA
        mock_login.return_value = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}

        store = ServerStore(base_dir=tempfile.mkdtemp())
        runner = CliRunner()
        with patch("rsconnect.main.server_store", store):
            with failing_keyring():
                result = runner.invoke(cli, ["login", "--server", FAKE_URL, "--name", "test-server"])

        assert result.exit_code == 0, result.output
        assert "keyring not available" in result.output
        entry = store.get_by_name("test-server")
        assert entry is not None
        assert entry["oauth_access_token"] == "at-1"
        assert entry["oauth_refresh_token"] == "rt-1"


class TestLoginWithBrowser:
    @patch("rsconnect.oauth.webbrowser.open", return_value=True)
    @patch("rsconnect.oauth._exchange_code_for_token")
    @patch("rsconnect.oauth._HTTPServer")
    @patch("rsconnect.oauth.secrets.token_urlsafe", return_value="fixed-state")
    def test_success(
        self,
        mock_token_urlsafe: MagicMock,
        mock_httpserver_cls: MagicMock,
        mock_exchange: MagicMock,
        mock_browser: MagicMock,
    ):
        mock_exchange.return_value = {"access_token": "at-browser", "refresh_token": "rt-browser"}

        mock_server_instance = MagicMock()
        mock_server_instance.server_address = ("127.0.0.1", 9999)
        mock_httpserver_cls.return_value = mock_server_instance

        # When handle_request is called in the thread, simulate putting
        # the auth code onto the result_queue that the function created
        def fake_handle_request():
            # The function sets result_queue on RequestHandlerClass before starting the thread
            rq = mock_server_instance.RequestHandlerClass.result_queue
            rq.put(("success", "auth-code-123", "fixed-state"))

        mock_server_instance.handle_request.side_effect = fake_handle_request

        result = login_with_browser(FAKE_URL, "client-1", FAKE_METADATA)

        assert result == {"access_token": "at-browser", "refresh_token": "rt-browser"}
        mock_browser.assert_called_once()


class TestExecutorOAuthSetup:
    @pytest.mark.parametrize(
        "keyring_token,expected_token",
        [
            ("keyring-access-token", "keyring-access-token"),
            (None, "stored-fallback-token"),
        ],
        ids=["keyring-available", "keyring-fallback"],
    )
    def test_setup_remote_server_with_oauth_entry(self, keyring_token, expected_token):
        from rsconnect.api import RSConnectExecutor, RSConnectServer

        with patch("rsconnect.oauth.keyring_get_tokens", return_value=(keyring_token, None)):
            with patch("rsconnect.metadata.ServerStore.resolve") as mock_resolve:
                mock_resolve.return_value = ServerData(
                    name="myserver",
                    url=FAKE_URL,
                    from_store=True,
                    oauth_client_id="client-123",
                    oauth_access_token="stored-fallback-token",
                )

                executor = RSConnectExecutor.__new__(RSConnectExecutor)
                executor.logger = None
                executor.ctx = None
                executor.setup_remote_server(ctx=None, name="myserver")

        assert isinstance(executor.remote_server, RSConnectServer)
        assert executor.remote_server.oauth_access_token == expected_token
        assert executor.remote_server.oauth_client_id == "client-123"


class TestRefreshTokenFallback:
    @pytest.mark.parametrize(
        "server_name,get_by_name_rv,get_by_url_rv",
        [
            ("testserver", {"oauth_refresh_token": "stored-rt"}, None),
            (FAKE_URL, None, {"oauth_refresh_token": "url-rt", "name": "myserver"}),
            (None, None, {"oauth_refresh_token": "url-rt", "name": "resolved-name"}),
        ],
        ids=["name-lookup", "url-fallback", "no-server-name"],
    )
    @patch("rsconnect.oauth.HTTPServer")
    @patch("rsconnect.oauth.keyring_get_tokens", return_value=(None, None))
    @patch("rsconnect.oauth.keyring_store_token", return_value=False)
    def test_refresh_falls_back_to_store(
        self,
        mock_keyring_store: MagicMock,
        mock_keyring_get: MagicMock,
        mock_http_server_cls: MagicMock,
        server_name: str | None,
        get_by_name_rv: Any,
        get_by_url_rv: Any,
    ):
        from rsconnect.api import RSConnectClient, RSConnectServer
        from rsconnect.metadata import ServerStore

        mock_http_server = MagicMock()
        mock_http_server_cls.return_value = mock_http_server
        mock_http_server.__enter__ = MagicMock(return_value=mock_http_server)
        mock_http_server.__exit__ = MagicMock(return_value=False)

        mock_http_server.get.return_value = _make_response(200, FAKE_METADATA)
        mock_http_server.request.return_value = _make_response(
            200, {"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 3600}
        )

        server = RSConnectServer(
            FAKE_URL,
            None,
            False,
            None,
            oauth_access_token="old-at",
            oauth_client_id="client-1",
            server_name=server_name,
        )

        with patch.object(ServerStore, "get_by_name", return_value=get_by_name_rv):
            with patch.object(ServerStore, "get_by_url", return_value=get_by_url_rv):
                with patch.object(ServerStore, "update_oauth_tokens"):
                    client = RSConnectClient(server)
                    result = client._attempt_token_refresh()

        assert result is True


class TestStreamBodyRetry:
    def test_seekable_stream_rewinds_for_retry(self):
        import io

        from rsconnect.api import RSConnectClient, RSConnectServer
        from rsconnect.http_support import HTTPServer as _HTTPServer

        server = RSConnectServer(
            FAKE_URL,
            None,
            False,
            None,
            oauth_access_token="old-at",
            oauth_client_id="client-1",
            server_name="testserver",
        )

        client = RSConnectClient(server)
        stream_body = io.BytesIO(b"bundle-payload-data")
        call_bodies: list[object] = []

        def fake_super_request(
            self_arg, method, path, query_params, body, maximum_redirects=5, decode_response=True, headers=None
        ):
            call_bodies.append(body.read() if hasattr(body, "read") else body)
            return _make_response(401, None) if len(call_bodies) == 1 else _make_response(200, {"result": "ok"})

        with patch.object(_HTTPServer, "request", fake_super_request):
            with patch.object(client, "_attempt_token_refresh", return_value=True):
                client.request("POST", "/v1/content/upload", body=stream_body)

        assert len(call_bodies) == 2
        assert call_bodies[0] == b"bundle-payload-data"
        assert call_bodies[1] == b"bundle-payload-data"

    def test_non_seekable_stream_buffered_for_retry(self):
        import io

        from rsconnect.api import RSConnectClient, RSConnectServer
        from rsconnect.http_support import HTTPServer as _HTTPServer

        class NonSeekableStream(io.RawIOBase):
            def __init__(self, data: bytes):
                self._data = data
                self._pos = 0

            def read(self, size=-1):
                if size == -1:
                    result = self._data[self._pos :]
                else:
                    result = self._data[self._pos : self._pos + size]
                self._pos += len(result)
                return result

            def readable(self):
                return True

            def seekable(self):
                return False

        server = RSConnectServer(
            FAKE_URL,
            None,
            False,
            None,
            oauth_access_token="old-at",
            oauth_client_id="client-1",
            server_name="testserver",
        )

        client = RSConnectClient(server)
        stream_body = NonSeekableStream(b"bundle-payload-data")
        call_bodies: list[object] = []

        def fake_super_request(
            self_arg, method, path, query_params, body, maximum_redirects=5, decode_response=True, headers=None
        ):
            call_bodies.append(body)
            return _make_response(401, None) if len(call_bodies) == 1 else _make_response(200, {"result": "ok"})

        with patch.object(_HTTPServer, "request", fake_super_request):
            with patch.object(client, "_attempt_token_refresh", return_value=True):
                client.request("POST", "/v1/content/upload", body=stream_body)

        assert len(call_bodies) == 2
        assert call_bodies[0] == b"bundle-payload-data"
        assert call_bodies[1] == b"bundle-payload-data"


class TestLoginCommand:
    @pytest.fixture(autouse=True)
    def isolated_server_store(self, tmp_path: Any, monkeypatch: Any):
        from rsconnect import main
        from rsconnect.metadata import ServerStore

        monkeypatch.setattr(main, "server_store", ServerStore(str(tmp_path)))

    @patch("rsconnect.oauth.keyring_store_token", return_value=True)
    @patch("rsconnect.oauth.login_with_browser")
    @patch("rsconnect.oauth.register_client", return_value="new-client-id")
    @patch("rsconnect.oauth.discover_oauth_metadata")
    def test_login_success(
        self,
        mock_discover: MagicMock,
        mock_register: MagicMock,
        mock_login: MagicMock,
        mock_keyring: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_discover.return_value = FAKE_METADATA
        mock_login.return_value = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}

        runner = CliRunner()
        result = runner.invoke(cli, ["login", "--server", FAKE_URL, "--name", "test-server"])

        assert result.exit_code == 0, result.output
        assert "Logged in" in result.output

    @patch("rsconnect.oauth.keyring_store_token", return_value=True)
    @patch("rsconnect.oauth.login_with_browser")
    @patch("rsconnect.oauth.register_client", return_value="new-client-id")
    @patch("rsconnect.oauth.discover_oauth_metadata")
    def test_login_positional_server(
        self,
        mock_discover: MagicMock,
        mock_register: MagicMock,
        mock_login: MagicMock,
        mock_keyring: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_discover.return_value = FAKE_METADATA
        mock_login.return_value = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}

        runner = CliRunner()
        result = runner.invoke(cli, ["login", FAKE_URL, "--name", "test-server"])

        assert result.exit_code == 0, result.output
        assert "Logged in" in result.output

    @patch("rsconnect.oauth.keyring_store_token", return_value=True)
    @patch("rsconnect.oauth.login_with_browser")
    @patch("rsconnect.oauth.register_client", return_value="new-client-id")
    @patch("rsconnect.oauth.discover_oauth_metadata")
    def test_login_positional_server_overrides_connect_server_env(
        self,
        mock_discover: MagicMock,
        mock_register: MagicMock,
        mock_login: MagicMock,
        mock_keyring: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_discover.return_value = FAKE_METADATA
        mock_login.return_value = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600}

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["login", FAKE_URL, "--name", "test-server"],
            env={"CONNECT_SERVER": "https://env-server.example.com"},
        )

        assert result.exit_code == 0, result.output
        assert "Logged in" in result.output
        # The positional argument should win over the CONNECT_SERVER envvar.
        assert mock_discover.call_args.args[0] == FAKE_URL

    @patch("rsconnect.main.server_store")
    @patch("rsconnect.main.test_api_key")
    @patch("rsconnect.main.test_server")
    @patch("rsconnect.oauth.exchange_token_for_api_key", return_value="minted-key")
    def test_login_with_identity_token(
        self,
        mock_exchange: MagicMock,
        mock_test_server: MagicMock,
        mock_test_api_key: MagicMock,
        mock_store: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.api import RSConnectServer
        from rsconnect.main import cli

        real_server = RSConnectServer(FAKE_URL, "minted-key")
        mock_test_server.return_value = (real_server, None)

        runner = CliRunner()
        result = runner.invoke(cli, ["login", FAKE_URL, "--name", "ci-server", "--identity-token", "oidc-token"])

        assert result.exit_code == 0, result.output
        assert "via identity token exchange" in result.output
        mock_exchange.assert_called_once()
        assert mock_exchange.call_args.args[1] == "oidc-token"
        # The minted key is stored as the server's API key.
        assert mock_store.set.call_args.kwargs["api_key"] == "minted-key"

    @patch("rsconnect.main.server_store")
    @patch("rsconnect.main.test_api_key")
    @patch("rsconnect.main.test_server")
    @patch("rsconnect.oauth.exchange_token_for_api_key", return_value="minted-key")
    def test_login_with_identity_token_env_var(
        self,
        mock_exchange: MagicMock,
        mock_test_server: MagicMock,
        mock_test_api_key: MagicMock,
        mock_store: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.api import RSConnectServer
        from rsconnect.main import cli

        real_server = RSConnectServer(FAKE_URL, "minted-key")
        mock_test_server.return_value = (real_server, None)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["login", FAKE_URL, "--name", "ci-server"],
            env={"CONNECT_IDENTITY_TOKEN": "oidc-from-env"},
        )

        assert result.exit_code == 0, result.output
        assert mock_exchange.call_args.args[1] == "oidc-from-env"

    @patch("rsconnect.main.server_store")
    @patch("rsconnect.main.test_api_key")
    @patch("rsconnect.main.test_server")
    @patch("rsconnect.oauth.exchange_token_for_api_key", return_value="minted-key")
    def test_login_with_identity_token_file(
        self,
        mock_exchange: MagicMock,
        mock_test_server: MagicMock,
        mock_test_api_key: MagicMock,
        mock_store: MagicMock,
        tmp_path: Any,
    ):
        from click.testing import CliRunner

        from rsconnect.api import RSConnectServer
        from rsconnect.main import cli

        real_server = RSConnectServer(FAKE_URL, "minted-key")
        mock_test_server.return_value = (real_server, None)

        token_file = tmp_path / "token.jwt"
        token_file.write_text("oidc-from-file\n")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["login", FAKE_URL, "--name", "ci-server", "--identity-token-file", str(token_file)],
        )

        assert result.exit_code == 0, result.output
        assert mock_exchange.call_args.args[1] == "oidc-from-file"

    @patch("rsconnect.main.server_store")
    @patch("rsconnect.main.test_api_key")
    @patch("rsconnect.main.test_server")
    @patch("rsconnect.oauth.exchange_token_for_api_key", return_value="minted-key")
    def test_login_with_identity_token_from_stdin(
        self,
        mock_exchange: MagicMock,
        mock_test_server: MagicMock,
        mock_test_api_key: MagicMock,
        mock_store: MagicMock,
    ):
        from click.testing import CliRunner

        from rsconnect.api import RSConnectServer
        from rsconnect.main import cli

        real_server = RSConnectServer(FAKE_URL, "minted-key")
        mock_test_server.return_value = (real_server, None)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["login", FAKE_URL, "--name", "ci-server", "--identity-token", "-"],
            input="oidc-from-stdin\n",
        )

        assert result.exit_code == 0, result.output
        assert mock_exchange.call_args.args[1] == "oidc-from-stdin"

    def test_login_with_empty_identity_token(self):
        from click.testing import CliRunner

        from rsconnect.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["login", FAKE_URL, "--identity-token", "   "])

        assert result.exit_code != 0
        assert "identity token is empty" in result.output

    def test_login_with_conflicting_identity_token_sources(self, tmp_path: Any):
        from click.testing import CliRunner

        from rsconnect.main import cli

        token_file = tmp_path / "token.jwt"
        token_file.write_text("oidc-from-file\n")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["login", FAKE_URL, "--identity-token", "oidc-token", "--identity-token-file", str(token_file)],
        )

        assert result.exit_code != 0
        assert "only one of --identity-token" in result.output

    def test_login_positional_and_option_server_conflict(self):
        from click.testing import CliRunner

        from rsconnect.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["login", FAKE_URL, "--server", FAKE_URL])

        assert result.exit_code != 0
        assert "only one of SERVER" in result.output

    def test_login_missing_server(self):
        from click.testing import CliRunner

        from rsconnect.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["login"])

        assert "Usage:" in result.output

    @patch("rsconnect.oauth.keyring_delete_tokens")
    @patch("rsconnect.main.server_store")
    def test_logout_non_oauth_entry(self, mock_store: MagicMock, mock_keyring_del: MagicMock):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_store.get_by_name.return_value = {"name": "myserver", "url": FAKE_URL, "api_key": "key-123"}

        runner = CliRunner()
        result = runner.invoke(cli, ["logout", "--name", "myserver"])

        assert result.exit_code != 0
        assert "Use 'rsconnect server remove' to delete it." in result.output

    @patch("rsconnect.oauth.keyring_delete_tokens")
    @patch("rsconnect.main.server_store")
    def test_logout_success(self, mock_store: MagicMock, mock_keyring_del: MagicMock):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_store.get_by_name.return_value = {
            "name": "myserver",
            "url": FAKE_URL,
            "oauth_client_id": "client-123",
        }
        mock_store.update_oauth_tokens = MagicMock()

        runner = CliRunner()
        result = runner.invoke(cli, ["logout", "--name", "myserver"])

        assert result.exit_code == 0, result.output
        mock_keyring_del.assert_called_once()

    @patch("rsconnect.oauth.keyring_delete_tokens")
    @patch("rsconnect.main.server_store")
    def test_logout_positional_server(self, mock_store: MagicMock, mock_keyring_del: MagicMock):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_store.get_by_url.return_value = {
            "name": "myserver",
            "url": FAKE_URL,
            "oauth_client_id": "client-123",
        }
        mock_store.update_oauth_tokens = MagicMock()

        runner = CliRunner()
        result = runner.invoke(cli, ["logout", FAKE_URL])

        assert result.exit_code == 0, result.output
        mock_keyring_del.assert_called_once()


class TestListCommand:
    @patch("rsconnect.oauth.keyring_get_tokens", return_value=("at-from-keyring", None))
    @patch("rsconnect.main.server_store")
    def test_list_oauth_entry_with_keyring(self, mock_store: MagicMock, mock_keyring: MagicMock):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_store.get_all_servers.return_value = [
            {"name": "myserver", "url": FAKE_URL, "oauth_client_id": "client-abc"},
        ]
        mock_store.get_path.return_value = "/tmp/servers.json"

        runner = CliRunner()
        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0, result.output
        assert "OAuth Client ID: client-abc" in result.output
        assert "Credentials stored in system keyring" in result.output

    @patch("rsconnect.oauth.keyring_get_tokens", return_value=(None, None))
    @patch("rsconnect.main.server_store")
    def test_list_oauth_entry_without_keyring(self, mock_store: MagicMock, mock_keyring: MagicMock):
        from click.testing import CliRunner

        from rsconnect.main import cli

        mock_store.get_all_servers.return_value = [
            {"name": "myserver", "url": FAKE_URL, "oauth_client_id": "client-abc"},
        ]
        mock_store.get_path.return_value = "/tmp/servers.json"

        runner = CliRunner()
        result = runner.invoke(cli, ["list"])

        assert result.exit_code == 0, result.output
        assert "OAuth Client ID: client-abc" in result.output
        assert "Credentials stored in system keyring" not in result.output
