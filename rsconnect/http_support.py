"""
HTTP support wrappers and utility functions
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import ssl
import threading
import time
from http import client as http
from http.cookies import SimpleCookie
from typing import IO, Any, Union, cast
from collections.abc import Mapping
from urllib.parse import unquote_plus, urlencode, urljoin, urlparse
from warnings import warn

from . import VERSION
from .log import logger
from .timeouts import get_request_timeout

# A union type that describes types that can be converted to and from JSON.
JsonData = Union[  # noqa: UP007
    str,
    int,
    float,
    bool,
    None,
    list["JsonData"],
    tuple["JsonData"],
    dict[str, "JsonData"],
]

_user_agent = f"RSConnectPython/{VERSION}"

# Credential material must not reach the debug log, which otherwise prints
# requests and responses verbatim. Headers are matched by name; body and query
# fields are matched in both form-encoded and JSON shapes. "value" covers Posit
# Connect Cloud secret payloads ([{"name": ..., "value": ...}]); the X-Amz-*,
# signature, and sig (Azure SAS) names cover presigned upload URLs, whose query
# string carries its own credentials.
_SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    # shinyapps.io request signing and the SPCS API-key header.
    "x-auth-token",
    "x-auth-signature",
    "x-rsc-authorization",
    "location",
}
_SENSITIVE_FIELDS = (
    "client_secret",
    "refresh_token",
    "access_token",
    "device_code",
    "token",
    "secret",
    "password",
    "value",
    "signature",
    "sig",
    "x-amz-signature",
    "x-amz-credential",
    "x-amz-security-token",
    "awsaccesskeyid",
    # OIDC token exchange (RFC 8693); "token" alone does not match it because
    # the underscore is a word character, so \btoken= never fires inside it.
    "subject_token",
    # PKCE (RFC 7636).
    "code_verifier",
    "error_description",
    "user_code",
    # The bootstrap response body carries a freshly minted admin API key.
    "api_key",
    "id_token",
)
_SENSITIVE_FIELD_SET = frozenset(_SENSITIVE_FIELDS)
# The OAuth authorization code is only ever form-encoded (the token endpoint
# POST), so "code" is redacted there but deliberately left out of the JSON
# redaction: in JSON bodies a bare "code" key is an error code (Connect,
# shinyapps.io), which the debug log must keep readable.
_SENSITIVE_FORM_ONLY_FIELDS = _SENSITIVE_FIELDS + ("code",)
_SENSITIVE_QUERY_FIELDS = frozenset(_SENSITIVE_FORM_ONLY_FIELDS)
_SENSITIVE_FORM_FIELD = re.compile(r"\b(%s)=[^&\s'\"]*" % "|".join(_SENSITIVE_FORM_ONLY_FIELDS), re.IGNORECASE)
_SENSITIVE_JSON_FIELD = re.compile(r'"(%s)"\s*:\s*"[^"]*"' % "|".join(_SENSITIVE_FIELDS), re.IGNORECASE)


def _redacted_header_for_log(key: str, value: str) -> str:
    if key.lower() not in _SENSITIVE_HEADERS:
        return value
    # Keep only a leading scheme word ("Bearer", "Key"): in X-Auth-Signature the
    # first token is itself the credential ("<sig>; version=1").
    scheme, _, rest = value.partition(" ")
    return f"{scheme} <redacted>" if rest and scheme.isalpha() else "<redacted>"


def _redacted_uri_for_log(uri: str) -> str:
    """Redact credential fields in query strings and OAuth-style fragments."""
    uri = _SENSITIVE_FORM_FIELD.sub(r"\1=<redacted>", uri)
    before_fragment, fragment_marker, fragment = uri.partition("#")
    suffix = fragment_marker + _redacted_query_for_log(fragment) if fragment_marker else ""
    path, query_marker, query = before_fragment.partition("?")
    if not query_marker:
        return before_fragment + suffix
    return path + query_marker + _redacted_query_for_log(query) + suffix


def _redacted_query_for_log(query: str) -> str:
    """Redact sensitive query values while preserving parameter spelling and order."""
    parameters: list[str] = []
    for parameter in query.split("&"):
        name, separator, _ = parameter.partition("=")
        if separator and unquote_plus(name).casefold() in _SENSITIVE_QUERY_FIELDS:
            parameters.append(name + "=<redacted>")
        else:
            parameters.append(parameter)
    return "&".join(parameters)


def _redact_json_value(value: JsonData) -> JsonData:
    if isinstance(value, dict):
        return {
            key: ("<redacted>" if key.lower() in _SENSITIVE_FIELD_SET else _redact_json_value(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_json_value(item) for item in value]
    if isinstance(value, str):
        # A string under an innocent key can itself carry credentials, e.g. a
        # presigned upload URL's query string in source_bundle_upload_url.
        return _redacted_uri_for_log(value)
    return value


def _redacted_body_for_log(body: object) -> object:
    """Redact known credential fields from a request or response body.

    Only affects what is logged; the body itself is sent untouched. Streams and
    other non-text bodies are logged as their repr, which carries no content.
    JSON bodies are parsed and redacted structurally, since a secret containing
    an escaped quote would leak past a regex. Malformed JSON is logged as a
    placeholder instead of falling back to patterns that may miss escaped data.
    """
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    elif isinstance(body, str):
        text = body
    else:
        return body

    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.dumps(_redact_json_value(json.loads(text)))
        except (json.JSONDecodeError, ValueError):
            return "<invalid JSON>"

    text = _SENSITIVE_FORM_FIELD.sub(r"\1=<redacted>", text)
    return _SENSITIVE_JSON_FIELD.sub(r'"\1": "<redacted>"', text)


# noinspection PyUnusedLocal,PyUnresolvedReferences
def _create_plain_connection(
    host_name: str,
    port: int | None,
    disable_tls_check: bool,
    ca_data: str | bytes | None,
):
    """
    This function is used to create a plain HTTP connection.  Note that the 3rd and 4th
    parameters are ignored; they are present to make the signature match the companion
    function for creating SSL connections.

    :param host_name: the name of the host to connect to.
    :param port:  the port to connect to.
    :param disable_tls_check: notes whether TLS verification should be disabled (ignored).
    :param ca_data: any certificate authority information to use (ignored).
    :return: a plain HTTP connection.
    """
    timeout = get_request_timeout()
    logger.debug(f"The HTTPConnection timeout is set to '{timeout}' seconds")
    return http.HTTPConnection(host_name, port=(port or http.HTTP_PORT), timeout=timeout)


def _get_proxy():
    proxyURL = os.getenv("https_proxy", os.getenv("HTTPS_PROXY"))
    if not proxyURL:
        return None, None, None, None
    parsed = urlparse(proxyURL)
    if parsed.scheme not in ["https"]:
        warn("HTTPS_PROXY scheme is not using https")
    redacted_url = f"{parsed.scheme}://"
    if parsed.username:
        redacted_url += f"{parsed.username}:REDACTED@"
    redacted_url += f"{parsed.hostname}:{parsed.port or 8080}"
    logger.info(f"Using custom proxy server {redacted_url}")
    return parsed.username, parsed.password, parsed.hostname, parsed.port or 8080


def _get_proxy_headers(*args: object, **kwargs: object):
    proxyHeaders = None
    proxyUsername, proxyPassword, _, _ = _get_proxy()
    if proxyUsername and proxyPassword:
        credentials = f"{proxyUsername}:{proxyPassword}"
        credentials = base64.b64encode(credentials.encode("utf-8")).decode("utf-8")
        proxyHeaders = {"Proxy-Authorization": f"Basic {credentials}"}
    return proxyHeaders


# noinspection PyUnresolvedReferences
def _create_ssl_connection(
    host_name: str,
    port: int | None,
    disable_tls_check: bool,
    ca_data: str | bytes | None,
):
    """
    This function is used to create a TLS encrypted HTTP connection (SSL).

    :param host_name: the name of the host to connect to.
    :param port:  the port to connect to.
    :param disable_tls_check: notes whether TLS verification should be disabled.
    :param ca_data: any certificate authority information to use.
    :param timeout: the timeout value to use for socket operations.
    :return: a TLS HTTPS connection.
    """
    if ca_data is not None and disable_tls_check:
        raise ValueError("Cannot both disable TLS checking and provide a custom certificate")

    no_proxy = os.environ.get("no_proxy", os.environ.get("NO_PROXY", "#"))
    if any([host_name.endswith(host) for host in no_proxy.split(",")]):
        proxyHost, proxyPort = None, None
    else:
        _, _, proxyHost, proxyPort = _get_proxy()
    headers = _get_proxy_headers()
    timeout = get_request_timeout()
    logger.debug(f"The HTTPSConnection timeout is set to '{timeout}' seconds")
    if ca_data is not None:
        return http.HTTPSConnection(
            host_name,
            port=(port or http.HTTPS_PORT),
            timeout=timeout,
            context=ssl.create_default_context(cadata=ca_data),
        )
    elif disable_tls_check:
        if proxyHost is not None:
            tmp = http.HTTPSConnection(
                proxyHost,
                port=proxyPort,
                timeout=timeout,
                context=ssl._create_unverified_context(),
            )
            tmp.set_tunnel(host_name, (port or http.HTTPS_PORT), headers=headers)
        else:
            tmp = http.HTTPSConnection(
                host_name,
                port=(port or http.HTTPS_PORT),
                timeout=timeout,
                context=ssl._create_unverified_context(),
            )
        return tmp
    else:
        if proxyHost is not None:
            tmp = http.HTTPSConnection(proxyHost, port=proxyPort, timeout=timeout)
            tmp.set_tunnel(host_name, (port or http.HTTPS_PORT), headers=headers)
        else:
            tmp = http.HTTPSConnection(host_name, port=(port or http.HTTPS_PORT), timeout=timeout)
        return tmp


def append_to_path(uri: str, path: str):
    """
    This is a helper function for appending a path to a URI (i.e, just the path portion
    of a full URL).  The main purpose is to make sure one and only one slash ends up between them.

    :param uri: the URI to append the path to.
    :param path: the path to append.
    :return: the result of the append.
    """
    if uri.endswith("/") and path.startswith("/"):
        uri += path[1:]
    elif not (uri.endswith("/") or path.startswith("/")):
        uri = uri + "/" + path
    else:
        uri += path
    return uri


def create_multipart_form_data(
    fields: dict[str, str | tuple[str, bytes, str]],
    boundary: str | None = None,
) -> tuple[bytes, str]:
    """
    Create multipart/form-data body and content-type header.

    :param fields: Dictionary of field names to values. Values can be:
        - str: Plain text field value
        - Tuple[str, bytes, str]: (filename, file_content, content_type) for file uploads
    :param boundary: Optional boundary string. If not provided, one will be generated.
    :return: Tuple of (body bytes, content-type header value)
    """
    import secrets

    if boundary is None:
        boundary = secrets.token_hex(16)

    body_parts = []

    for field_name, field_value in fields.items():
        body_parts.append(f"--{boundary}".encode())

        if isinstance(field_value, tuple):
            # File field
            filename, file_content, content_type = field_value
            disposition = f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"'
            body_parts.append(disposition.encode("utf-8"))
            body_parts.append(f"Content-Type: {content_type}".encode())
            body_parts.append(b"")
            body_parts.append(file_content)
        else:
            # Plain text field
            disposition = f'Content-Disposition: form-data; name="{field_name}"'
            body_parts.append(disposition.encode("utf-8"))
            body_parts.append(b"")
            body_parts.append(field_value.encode("utf-8"))

    body_parts.append(f"--{boundary}--".encode())
    body_parts.append(b"")

    body = b"\r\n".join(body_parts)
    content_type = f"multipart/form-data; boundary={boundary}"

    return body, content_type


def _interrupt_socket(sock: socket.socket | None) -> None:
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _close_failed_request(
    connection: http.HTTPConnection | http.HTTPSConnection, response: http.HTTPResponse | None
) -> None:
    if response is not None:
        try:
            response.close()
        except OSError:
            pass
    try:
        connection.close()
    except OSError:
        pass


class HTTPResponse:
    """
    This class represents the result of executing an HTTP request.
    """

    def __init__(
        self,
        full_uri: str,
        response: http.HTTPResponse | None = None,
        body: str | bytes | None = None,
        exception: Exception | None = None,
    ):
        """
        This constructs an HTTPResponse object.  One and only one of the arguments will
        be None.

        :param full_uri: the URI being accessed.
        :param response: the response object, if no exception occurred.
        :param body: the body of the response, as a string.
        :param exception: the exception, if one occurred.
        """
        self._response = response
        self.full_uri = full_uri
        self.exception = exception
        self.content_type: str | None = None
        self.json_data: JsonData = None
        self.response_body = body
        # None when the request failed before a response arrived (exception set),
        # so status checks on a connection failure do not raise AttributeError.
        self.status: int | None = None
        self.reason: str | None = None

        if response is not None:
            self.status = response.status
            self.reason = response.reason
            self.content_type = response.getheader("Content-Type")
            if (
                self.content_type
                and self.content_type.startswith("application/json")
                and self.response_body is not None
                and len(self.response_body) > 0
            ):
                try:
                    self.json_data = json.loads(self.response_body)
                # if non-empty response body is described by response headers as JSON but JSON decoding fails
                # return the response body
                except json.decoder.JSONDecodeError:
                    self.response_body

    def getheader(self, name: str) -> str | None:
        """
        This method retrieves a specific header from the response.

        :param name: the name of the header to retrieve.
        :return: the value of the header, or None if not present.
        """
        if self._response is None:
            return None
        return self._response.getheader(name)


class HTTPServer:
    """
    This class provides the means to simply and directly invoke HTTP requests against a
    server.
    """

    def __init__(
        self,
        url: str,
        disable_tls_check: bool = False,
        ca_data: str | bytes | None = None,
        cookies: CookieJar | None = None,
        request_timeout: float | None = None,
        request_deadline: float | None = None,
    ):
        """
        Constructs an HTTPServer object.

        :param url: the base URL to interact with.  This may be just a scheme and server
        or may also include a root path to which all HTTP calls are relative to.
        :param disable_tls_check: notes whether TLS validation should be enforced.  Only
        relevant on HTTPS URLs.
        :param ca_data: any certificate authority data to use in specifying client side
        certificates.
        :param cookies: an optional cookie jar.  Must be of type `CookieJar` defined in this
        same file (i.e., not the one Python provides).
        :param request_timeout: an optional socket timeout for this client, in seconds.
        :param request_deadline: an optional absolute time.monotonic() deadline across requests.
            When omitted, CONNECT_REQUEST_TIMEOUT supplies the timeout.
        """
        self._url = urlparse(url)

        if self._url.scheme not in _connection_factory:
            raise ValueError(f'The "{self._url.scheme}" URL scheme is not supported.')

        self._disable_tls_check = disable_tls_check
        self._ca_data = ca_data
        self._cookies = cookies if cookies is not None else CookieJar()
        self._headers = {"User-Agent": _user_agent}
        self._conn = None
        self.request_timeout = request_timeout
        self.request_deadline = request_deadline
        self._suppress_oauth_response_logging = False
        self._discard_invalid_utf8_response = False
        self._proxy_headers = _get_proxy_headers()

        self._inject_cookies()

    def authorization(self, auth_text: str):
        self._headers["Authorization"] = auth_text

    def get_authorization(self):
        if "Authorization" not in self._headers:
            return None

        return self._headers["Authorization"]

    def key_authorization(self, key: str):
        self.authorization(f"Key {key}")

    def bootstrap_authorization(self, key: str):
        self.authorization(f"Connect-Bootstrap {key}")

    def snowflake_authorization(self, token: str):
        self.authorization(f'Snowflake Token="{token}"')

    def _get_full_path(self, path: str):
        return append_to_path(self._url.path, path)

    def __enter__(self):
        if self._url.hostname is None:
            raise ValueError("The URL does not contain a hostname.")

        factory = _connection_factory[self._url.scheme]
        self._conn = factory(
            self._url.hostname,
            self._url.port,
            self._disable_tls_check,
            self._ca_data,
        )
        if self.request_timeout is not None:
            self._conn.timeout = self.request_timeout
        return self

    def __exit__(self, *args: object):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def get(
        self,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        decode_response: bool = True,
    ) -> JsonData | HTTPResponse:
        return self.request("GET", path, query_params, decode_response=decode_response)

    def post(
        self,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> JsonData | HTTPResponse:
        if headers is None:
            headers = {}
        return self.request("POST", path, query_params, body, headers=headers)

    def patch(
        self,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
    ) -> JsonData | HTTPResponse:
        return self.request("PATCH", path, query_params, body)

    def put(
        self,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
        headers: Mapping[str, str] | None = None,
        decode_response: bool = True,
    ) -> JsonData | HTTPResponse:
        if headers is None:
            headers = {}
        return self.request(
            "PUT", path, query_params=query_params, body=body, headers=headers, decode_response=decode_response
        )

    def delete(
        self,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
        decode_response: bool = True,
    ) -> JsonData | HTTPResponse:
        return self.request("DELETE", path, query_params, body, decode_response=decode_response)

    def request(
        self,
        method: str,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
        maximum_redirects: int = 5,
        decode_response: bool = True,
        headers: Mapping[str, str] | None = None,
    ) -> JsonData | HTTPResponse:
        path = self._get_full_path(path)
        extra_headers = headers or {}
        if isinstance(body, (Mapping, list)):
            body = json.dumps(body).encode("utf-8")
            extra_headers = {"Content-Type": "application/json; charset=utf-8"}
        extra_headers = {**extra_headers, **self.get_extra_headers(path, method, body)}
        return self._do_request(method, path, query_params, body, maximum_redirects, extra_headers, decode_response)

    def get_extra_headers(self, url: str, method: str, body: str | bytes | IO[bytes] | None) -> dict[str, str]:
        return {}

    def _apply_request_deadline(self) -> None:
        if self.request_deadline is None:
            return
        remaining = self.request_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP request deadline exceeded.")
        timeout = self.request_timeout if self.request_timeout is not None else get_request_timeout()
        self.request_timeout = min(timeout, remaining) if timeout else remaining
        if self._conn is not None:
            self._conn.timeout = self.request_timeout
            if self._conn.sock is not None:
                self._conn.sock.settimeout(self.request_timeout)

    def _request_with_deadline(
        self,
        connection: http.HTTPConnection | http.HTTPSConnection,
        method: str,
        full_uri: str,
        body: str | bytes | IO[bytes] | None,
        headers: dict[str, str],
    ) -> tuple[http.HTTPResponse, bytes]:
        deadline = self.request_deadline
        if deadline is None:
            connection.request(method, full_uri, body, headers)
            response = connection.getresponse()
            return response, response.read()

        self._apply_request_deadline()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP request deadline exceeded.")

        # ponytail: shutdown cannot cancel OS DNS or blocked source reads; revisit if either must fit this deadline.
        request_socket = connection.sock
        request_completed = False
        request_lock = threading.Lock()

        def interrupt_request() -> None:
            with request_lock:
                if not request_completed:
                    _interrupt_socket(request_socket if request_socket is not None else connection.sock)

        timer = threading.Timer(remaining, interrupt_request)
        timer.daemon = True
        timer.start()
        response: http.HTTPResponse | None = None
        try:
            connection.request(method, full_uri, body, headers)
            with request_lock:
                request_socket = connection.sock or request_socket
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP request deadline exceeded.")
            response = connection.getresponse()
            with request_lock:
                if time.monotonic() >= deadline:
                    raise TimeoutError("HTTP request deadline exceeded.")
            response_body = response.read()
            with request_lock:
                # A complete token response must reach its checkpoint even after the deadline.
                request_completed = True
            return response, response_body
        except Exception:
            if time.monotonic() >= deadline:
                raise TimeoutError("HTTP request deadline exceeded.") from None
            raise
        finally:
            timer.cancel()
            timer.join()
            if not request_completed:
                _close_failed_request(connection, response)

    def _log_request(
        self,
        method: str,
        full_uri: str,
        headers: dict[str, str],
        body: str | bytes | IO[bytes] | None,
        suppress_uri_logging: bool,
    ) -> None:
        if not logger.is_debugging():
            return
        private_uri = suppress_uri_logging or self._suppress_oauth_response_logging
        logged_uri = "<OAuth endpoint>" if private_uri else _redacted_uri_for_log(full_uri)
        logger.debug(f"Request: {method} {logged_uri}")
        logger.debug("Headers:")
        for key, value in headers.items():
            logger.debug(f"--> {key}: {_redacted_header_for_log(key, value)}")
        logger.debug("Body:")
        logger.debug(f"--> {_redacted_body_for_log(body) if body is not None else '<no body>'}")

    def _log_response(self, response: http.HTTPResponse, response_body: str | bytes) -> None:
        if not logger.is_debugging():
            return
        logger.debug(f"Response: {response.status}")
        logger.debug("Headers:")
        if self._suppress_oauth_response_logging:
            logger.debug("--> <OAuth response headers omitted>")
        else:
            for key, value in response.getheaders():
                logger.debug(f"--> {key}: {_redacted_header_for_log(key, value)}")
        logger.debug("Body:")
        if self._suppress_oauth_response_logging:
            logger.debug("--> <OAuth response body omitted>")
        elif response.getheader("Content-Type", "").startswith("application/json"):
            # Only print JSON responses. Otherwise we end up dumping entire web pages to the log.
            logger.debug(f"--> {_redacted_body_for_log(response_body)}")
        else:
            logger.debug("--> <non-json-response>")

    def _do_request(
        self,
        method: str,
        path: str,
        query_params: Mapping[str, JsonData] | None,
        body: str | bytes | IO[bytes] | None,
        maximum_redirects: int,
        extra_headers: dict[str, str],
        decode_response: bool = True,
        _suppress_uri_logging: bool = False,
    ) -> JsonData | HTTPResponse:
        full_uri = path
        if query_params is not None:
            full_uri = f"{path}?{urlencode(query_params, doseq=True)}"
        headers = self._headers.copy()
        if self._proxy_headers:
            headers.update(self._proxy_headers)
        if extra_headers is not None:
            headers.update(extra_headers)
        local_connection = False

        try:
            self._apply_request_deadline()
            self._log_request(method, full_uri, headers, body, _suppress_uri_logging)

            # if we weren't called under a `with` statement, we'll need to manage the
            # connection here.
            if self._conn is None:
                self.__enter__()
                local_connection = True

            # At this point we know that self._conn is not None.
            conn = cast(http.HTTPConnection | http.HTTPSConnection, self._conn)

            try:
                response, response_body = self._request_with_deadline(conn, method, full_uri, body, headers)
                if decode_response:
                    try:
                        response_body = response_body.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        if not self._discard_invalid_utf8_response:
                            raise
                        logger.debug("Response body is not valid UTF-8.")
                        response_body = ""

                self._log_response(response, response_body)
            finally:
                if local_connection:
                    self.__exit__()

            # Handle any redirects.
            if 300 <= response.status < 400:
                return self._follow_redirect(
                    response,
                    query_params,
                    body,
                    maximum_redirects,
                    extra_headers,
                )

            self._handle_set_cookie(response)

            return self._tweak_response(HTTPResponse(full_uri, response=response, body=response_body))
        except (
            TimeoutError,
            http.HTTPException,
            ssl.CertificateError,
            OSError,
            socket.herror,
            socket.gaierror,
        ) as exception:
            logger.debug("An exception occurred processing the HTTP request (%s)." % type(exception).__name__)
            return HTTPResponse(full_uri, exception=exception)

    def _follow_redirect(
        self,
        response: http.HTTPResponse,
        query_params: Mapping[str, JsonData] | None,
        body: str | bytes | IO[bytes] | None,
        maximum_redirects: int,
        extra_headers: dict[str, str],
    ) -> JsonData | HTTPResponse:
        if maximum_redirects == 0:
            raise http.CannotSendRequest("Too many redirects")

        location = response.getheader("Location")
        if location is None:
            raise http.CannotSendRequest("Redirect response missing Location header")

        # Assume the redirect location will always be on the same domain.
        if location.startswith("http"):
            parsed_location = urlparse(location)
            if parsed_location.query:
                next_url = f"{parsed_location.path}?{parsed_location.query}"
            else:
                next_url = parsed_location.path
        else:
            next_url = location

        if self._suppress_oauth_response_logging:
            logger.debug("--> Following HTTP redirect")
        else:
            logger.debug(f"--> Redirected to: {_redacted_uri_for_log(urljoin(self._url.geturl(), location))}")

        redirect_extra_headers = self.get_extra_headers(next_url, "GET", body)
        return self._do_request(
            "GET",
            next_url,
            query_params,
            body,
            maximum_redirects - 1,
            {**extra_headers, **redirect_extra_headers},
            _suppress_uri_logging=self._suppress_oauth_response_logging,
        )

    # noinspection PyMethodMayBeStatic
    def _tweak_response(self, response: HTTPResponse) -> JsonData | HTTPResponse:
        return response

    def _handle_set_cookie(self, response: http.HTTPResponse):
        if self._suppress_oauth_response_logging:
            self._cookies.store_cookies(response, suppress_logs=True)
        else:
            self._cookies.store_cookies(response)
        self._inject_cookies()

    def _inject_cookies(self):
        if len(self._cookies) > 0:
            self._headers["Cookie"] = (
                self._cookies.get_cookie_header_value(suppress_logs=True)
                if self._suppress_oauth_response_logging
                else self._cookies.get_cookie_header_value()
            )
        elif "Cookie" in self._headers:
            del self._headers["Cookie"]


class BearerTokenHTTPServer(HTTPServer):
    """An HTTPServer whose requests carry an OAuth access token.

    When a token expires the server answers 401, so the response is handled by
    minting a new token and sending the request once more. Subclasses provide the
    minting in `_attempt_token_refresh`, which also applies the new token to this
    client, and say in `_can_refresh_token` whether there is anything to mint from.
    """

    def _can_refresh_token(self) -> bool:
        return True

    def _attempt_token_refresh(self) -> bool:
        """Mint a new access token and apply it to this client.

        Returns whether a new token was obtained. Raises for a credential that no
        retry could fix, rather than leaving the caller with the opaque 401.
        """
        raise NotImplementedError

    def request(
        self,
        method: str,
        path: str,
        query_params: Mapping[str, JsonData] | None = None,
        body: str | bytes | IO[bytes] | Mapping[str, Any] | list[Any] | None = None,
        maximum_redirects: int = 5,
        decode_response: bool = True,
        headers: Mapping[str, str] | None = None,
    ) -> JsonData | HTTPResponse:
        if not self._can_refresh_token():
            return super().request(method, path, query_params, body, maximum_redirects, decode_response, headers)  # pyright: ignore[reportUnknownArgumentType]

        start_pos: int | None = None
        if hasattr(body, "read"):
            # The first attempt consumes a streamed body (a bundle upload), so a
            # retry has to rewind it -- or hold it in memory when it cannot seek.
            if getattr(body, "seekable", lambda: False)():
                start_pos = body.tell()  # type: ignore[union-attr]
            else:
                body = body.read()  # type: ignore[union-attr]

        response = super().request(method, path, query_params, body, maximum_redirects, decode_response, headers)  # pyright: ignore[reportUnknownArgumentType]
        if isinstance(response, HTTPResponse) and response.status == 401:
            if self._attempt_token_refresh():
                if start_pos is not None:
                    body.seek(start_pos)  # type: ignore[union-attr]
                return super().request(method, path, query_params, body, maximum_redirects, decode_response, headers)  # pyright: ignore[reportUnknownArgumentType]
        return response


class CookieJar:
    @staticmethod
    def from_dict(source: dict[str, Any]):
        if not isinstance(source, dict):
            raise ValueError("Input must be a dictionary.")
        keys = source.get("keys", [])
        content = source.get("content", {})
        if len(keys) != len(content):
            raise ValueError("Cookie data is mismatched.")
        for key in keys:
            if key not in content:
                raise ValueError("Cookie data is mismatched.")
        result = CookieJar()
        result._keys = keys
        result._content = content
        return result

    def __init__(self) -> None:
        self._keys: list[str] = []
        self._content: dict[str, str] = {}
        self._reference = SimpleCookie()

    def store_cookies(self, response: http.HTTPResponse, *, suppress_logs: bool = False):
        headers = filter(lambda h: h[0].lower() == "set-cookie", response.getheaders())

        for header in headers:
            cookie = SimpleCookie(header[1])
            for morsel in cookie.values():
                if morsel.key not in self._keys:
                    self._keys.append(morsel.key)
                self._content[morsel.key] = morsel.value

        if not suppress_logs:
            logger.debug("CookieJar contains %d cookie(s).", len(self._keys))

    def get_cookie_header_value(self, *, suppress_logs: bool = False):
        result = "; ".join([f"{key}={self._reference.value_encode(self._content[key])[1]}" for key in self._keys])
        if not suppress_logs:
            logger.debug("Sending Cookie header with %d cookie(s).", len(self._keys))
        return result

    def as_dict(self):
        return {"keys": list(self._keys), "content": self._content.copy()}

    def __len__(self):
        return len(self._keys)


_connection_factory = {
    "http": _create_plain_connection,
    "https": _create_ssl_connection,
}
