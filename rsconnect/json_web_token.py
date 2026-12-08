"""
Json Web Token (JWT) utilities
"""

from __future__ import annotations

import base64
import binascii
import os
from datetime import datetime, timedelta, UTC
from typing import Any

import jwt

from .exception import RSConnectException
from .http_support import HTTPResponse, JsonData
from .models import BootstrapOutputDTO

DEFAULT_ISSUER = "rsconnect-python"
DEFAULT_AUDIENCE = "rsconnect"

BOOTSTRAP_SCOPE = "bootstrap"
BOOTSTRAP_EXP = timedelta(minutes=15)

SECRET_KEY_ENV = "CONNECT_BOOTSTRAP_SECRETKEY"


def read_secret_key(keypath: str | None) -> bytes:
    """
    Reads a secret key as bytes given a path to a file containing a base64-encoded key.

    The secret key can optionally be set with an environment variable.
    """

    env_raw_data = os.getenv(SECRET_KEY_ENV)

    if keypath is not None and env_raw_data is not None:
        raise RSConnectException("Cannot specify secret key using both a keyfile and environment variable.")

    if keypath is None and env_raw_data is None:
        raise RSConnectException("Must specify secret key using either a keyfile or environment variable.")

    # check if secret key was specified using an env variable first
    if env_raw_data is not None:
        try:
            return base64.b64decode(env_raw_data.encode("utf-8"))
        except binascii.Error:
            raise RSConnectException("Unable to decode base64 data from environment variable: " + SECRET_KEY_ENV)

    if keypath is None:
        raise RSConnectException("Keypath must not be None.")

    if not os.path.exists(keypath):
        raise RSConnectException("Keypath does not exist.")

    with open(keypath) as f:
        raw_data = f.read()
        if raw_data is None:
            raise RSConnectException("Secret key cannot be 'None'")
        try:
            return base64.b64decode(raw_data)
        except binascii.Error:
            raise RSConnectException("Unable to decode base64 data from keyfile: " + keypath)


# https://www.ibm.com/docs/vi/sva/9.0.6?topic=jwt-support
def validate_hs256_secret_key(key: bytes):
    if len(key) < 32:
        raise RSConnectException("Secret key expected to be at least 32 bytes in length")


def parse_client_response(
    response: BootstrapOutputDTO | HTTPResponse, server_url: str
) -> tuple[int, BootstrapOutputDTO | JsonData]:
    """
    Helper to handle the response type from RSConnectClient, because
    it can have different types depending on the response
    """

    if isinstance(response, dict):
        return 200, response
    elif isinstance(response, HTTPResponse):
        # fail fast if a non-http exception occurred
        if hasattr(response, "exception") and response.exception is not None:
            raise RSConnectException(f"Unable to connect to {server_url}: {response.exception}")

        status = response.status if response.status is not None else 500

        json_data: JsonData = {}
        if hasattr(response, "json_data"):
            json_data = response.json_data

        return status, json_data

    raise RSConnectException("Unrecognized response type: " + str(type(response)))


def produce_bootstrap_output(status: int, json_data: BootstrapOutputDTO | JsonData) -> dict[str, int | str]:
    """
    Returns the output of a successful request to the bootstrap endpoint.

    Raises RSConnectException for any response other than HTTP 200 with an API key, so the
    CLI exits with status 1. The error message never includes the API key or the JWT.
    """

    if status != 200:
        raise RSConnectException(_bootstrap_failure_message(status))

    # Parse the returned API key if one is provided
    api_key = ""
    if isinstance(json_data, dict) and "api_key" in json_data:
        api_key = json_data["api_key"]
        if not isinstance(api_key, str):
            raise RSConnectException("Connect returned a non-string value for api_key.")

    if api_key == "":
        raise RSConnectException("Connect returned a successful HTTP response but no API key.")

    # "status" and "message" stay in the output for compatibility with existing scripts.
    return {"status": 200, "api_key": api_key, "message": "Success."}


def _bootstrap_failure_message(status: int) -> str:
    """
    Returns the error message for a non-200 response from the bootstrap endpoint.
    """

    if status == 401:
        detail = "JWT authorization failed."
    elif status == 403:
        detail = "Unable to provision initial admin. Please check status of Connect database."
    elif status == 404:
        detail = (
            "Unable to find provisioning endpoint. Connect 2022.10.0 or later provides it. "
            "Check your 'rsconnect bootstrap --server' parameter and your Connect configuration."
        )
    else:
        detail = "Unexpected response status."

    return f"Bootstrap failed with HTTP {status}. {detail}"


class JWTEncoder:
    def __init__(self, issuer: str, audience: str, secret: str | bytes):
        self.issuer = issuer
        self.audience = audience
        self.secret = secret

    def generate_standard_claims(self, current_datetime: datetime, exp: timedelta):

        if exp < timedelta(0):
            raise RSConnectException("Unable to generate a token with a negative exp claim.")

        return {
            "exp": int((current_datetime + exp).timestamp()),
            "iss": self.issuer,
            "aud": self.audience,
            "iat": int(current_datetime.timestamp()),
        }

    def new_token(self, custom_claims: dict[str, Any], exp: timedelta) -> str:

        standard_claims = self.generate_standard_claims(datetime.now(tz=UTC), exp)

        claims: dict[str, Any] = {}
        for c in [standard_claims, custom_claims]:
            claims.update(c)

        return jwt.encode(claims, self.secret, algorithm="HS256")  # pyright: ignore[reportUnknownMemberType]


# Uses a generic encoder to create JWTs with specific custom scopes / expiration times
class TokenGenerator:
    """
    Generates 'typed' JWTs with specific custom scopes / expiration times to serve a specific purpose.
    """

    def __init__(self, secret: str | bytes):
        self.encoder = JWTEncoder(DEFAULT_ISSUER, DEFAULT_AUDIENCE, secret)

    def bootstrap(self):
        custom_claims = {"scope": BOOTSTRAP_SCOPE}
        return self.encoder.new_token(custom_claims, BOOTSTRAP_EXP)
