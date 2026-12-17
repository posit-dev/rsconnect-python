import re
import socket
import ssl
import tempfile
from http.client import HTTPException
from unittest import TestCase
from unittest.mock import patch
import pytest
import json
import jwt

from datetime import datetime, timedelta, UTC
import os
from rsconnect.exception import RSConnectException

from rsconnect.http_support import HTTPResponse, HTTPServer

from rsconnect.json_web_token import (
    BOOTSTRAP_EXP,
    BOOTSTRAP_SCOPE,
    DEFAULT_ISSUER,
    DEFAULT_AUDIENCE,
    SECRET_KEY_ENV,
    read_secret_key,
    produce_bootstrap_output,
    parse_client_response,
    TokenGenerator,
    JWTEncoder,
    validate_hs256_secret_key,
)

from tests.utils import (
    JWTDecoder,
    has_jwt_structure,
)


def are_unix_timestamps_approx_equal(a, b):
    """
    Assume that +/- 1 second is approximately equal, since we can't precisely
    know when the token generator gets the current timestamp.

    Timestamps are recorded as the number of seconds since the epoch
    """
    return abs(a - b) <= 1


@pytest.mark.parametrize(
    "exception_type, expected_message",
    [
        (
            ssl.SSLCertVerificationError,
            "TLS certificate verification failed. Check the server certificate and trust settings.",
        ),
        (ssl.SSLError, "The TLS connection failed. Check the server TLS configuration."),
        (
            TimeoutError,
            "The connection to the bootstrap server timed out. Check the server address and network connection.",
        ),
        (
            socket.gaierror,
            "Unable to resolve the bootstrap server hostname. Check the server address and DNS configuration.",
        ),
        (
            socket.herror,
            "Unable to resolve the bootstrap server hostname. Check the server address and DNS configuration.",
        ),
        (
            ConnectionRefusedError,
            "The bootstrap server refused the connection. Check the server address and that Connect is running.",
        ),
        (
            HTTPException,
            "Unable to complete the bootstrap HTTP request. Check the server address and Connect configuration.",
        ),
        (OSError, "Unable to connect to the bootstrap server. Check the server address and network connection."),
    ],
)
def test_bootstrap_transport_failure(exception_type, expected_message):
    secret = "user:secret@example.test/?token=private"
    server = HTTPServer(f"http://{secret}")
    with patch("http.client.HTTPConnection.request", side_effect=exception_type(secret)):
        response = server.post("/bootstrap")

    assert isinstance(response, HTTPResponse)
    with pytest.raises(RSConnectException) as excinfo:
        parse_client_response(response)
    assert excinfo.value.message == expected_message
    assert secret not in str(excinfo.value)


def test_bootstrap_unknown_transport_failure_is_scrubbed():
    secret = "user:secret@example.test/?token=private"
    response = HTTPResponse(f"https://{secret}", exception=RuntimeError(secret))
    with pytest.raises(RSConnectException) as excinfo:
        parse_client_response(response)
    assert excinfo.value.message == (
        "Unable to connect to the bootstrap server. Check the server address and network connection."
    )
    assert secret not in str(excinfo.value)


class TestJsonWebToken(TestCase):
    def setUp(self):
        # decoded copy of the base64-encoded key in testdata/jwt/secret.key
        self.secret_key = b"12345678901234567890123456789012345"
        self.secret_key_b64 = b"MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU="
        # the environment variable version of the secret key will be stored as a string
        self.secret_key_b64_env = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU="

    def assert_bootstrap_jwt_is_valid(self, payload, current_datetime):
        """
        Helper to verify state of decoded initial admin jwt
        """
        expected_exp = int((current_datetime + BOOTSTRAP_EXP).timestamp())
        expected_iat = int(current_datetime.timestamp())

        self.assertEqual(payload.keys(), {"exp", "iss", "aud", "iat", "scope", "jti"})
        self.assertIsInstance(payload["jti"], str)
        self.assertTrue(payload["jti"])

        self.assertTrue(are_unix_timestamps_approx_equal(payload["exp"], expected_exp))
        self.assertEqual(payload["iss"], DEFAULT_ISSUER)
        self.assertEqual(payload["aud"], DEFAULT_AUDIENCE)
        self.assertTrue(are_unix_timestamps_approx_equal(payload["iat"], expected_iat))
        self.assertEqual(payload["scope"], BOOTSTRAP_SCOPE)

    def test_are_unix_timestamps_approx_equal(self):
        """
        Verify that our unix timestamp verification helper works as expected
        """

        self.assertTrue(are_unix_timestamps_approx_equal(1, 1))
        self.assertTrue(are_unix_timestamps_approx_equal(1, 0))
        self.assertTrue(are_unix_timestamps_approx_equal(0, 1))
        self.assertFalse(are_unix_timestamps_approx_equal(0, 2))
        self.assertFalse(are_unix_timestamps_approx_equal(2, 0))

    def test_read_secret_key(self):
        # file is base64-encoded - is decoded when read from file
        valid = read_secret_key("tests/testdata/jwt/secret.key")
        self.assertEqual(valid, self.secret_key)

        # technically parseable - will get caught by validation
        empty = read_secret_key("tests/testdata/jwt/empty_secret.key")
        self.assertEqual(empty, b"")

        # might pass 'None' if we're using an environment variable
        with pytest.raises(RSConnectException):
            read_secret_key(None)

        with pytest.raises(RSConnectException):
            read_secret_key("invalid/path.key")

        with pytest.raises(RSConnectException):
            read_secret_key("tests/testdata/jwt/invalid_secret.key")

        # environment variable replaces the need for a filepath
        os.environ[SECRET_KEY_ENV] = self.secret_key_b64_env

        valid_env = read_secret_key(None)
        self.assertEqual(valid_env, self.secret_key)

        # with env variable set, can't also attempt to read from file
        with pytest.raises(RSConnectException):
            read_secret_key("tests/testdata/jwt/secret.key")

        with pytest.raises(RSConnectException):
            read_secret_key("tests/testdata/jwt/empty_secret.key")

        os.environ[SECRET_KEY_ENV] = "this_is_not_base64"

        # env variable must also be a base64-encoded secret
        with pytest.raises(RSConnectException):
            read_secret_key(None)

        # cleanup
        del os.environ[SECRET_KEY_ENV]

    def test_validate_hs256_secret_key(self):

        with pytest.raises(RSConnectException):
            validate_hs256_secret_key(b"")

        with pytest.raises(RSConnectException):
            validate_hs256_secret_key(b"tooshort")

        # success
        validate_hs256_secret_key(self.secret_key)

        # very long key is also fine
        validate_hs256_secret_key(b"12345678901234567890123456789012345678901234567890")

    def test_parse_client_response(self):
        server_url = "http://uri"

        # a 200 response keeps its status and parsed JSON body
        ok_response = HTTPResponse(server_url)
        ok_response.status = 200
        ok_response.json_data = {"api_key": "apikey123"}
        self.assertEqual(parse_client_response(ok_response), (200, {"api_key": "apikey123"}))

        # a 2xx response other than 200 keeps its own status, so produce_bootstrap_output can reject it
        created_response = HTTPResponse(server_url)
        created_response.status = 201
        created_response.json_data = {"api_key": "apikey123"}
        self.assertEqual(parse_client_response(created_response), (201, {"api_key": "apikey123"}))

        # a response without a JSON body has no JSON data
        not_found_response = HTTPResponse(server_url)
        not_found_response.status = 404
        self.assertEqual(parse_client_response(not_found_response), (404, None))

        unauthorized_response = HTTPResponse(server_url)
        unauthorized_response.status = 401
        unauthorized_response.json_data = {}
        self.assertEqual(parse_client_response(unauthorized_response), (401, {}))

    def test_jwt_encoder_constructor(self):
        encoder = JWTEncoder("issuer", "audience", self.secret_key)

        self.assertEqual(encoder.issuer, "issuer")
        self.assertEqual(encoder.audience, "audience")
        self.assertEqual(encoder.secret, self.secret_key)

    def test_produce_bootstrap_output(self):

        api_key = "testapikey123"

        # if we get a 200 response without a valid API key, something is messed up

        with pytest.raises(RSConnectException):
            produce_bootstrap_output(200, None)

        with pytest.raises(RSConnectException):
            produce_bootstrap_output(200, {})

        with pytest.raises(RSConnectException):
            produce_bootstrap_output(200, {"api_key": ""})

        with pytest.raises(RSConnectException):
            produce_bootstrap_output(200, {"something": "else"})

        # a 200 response whose body is not a JSON object is an unexpected body
        unexpected_body = (
            "Bootstrap failed. The server returned an unexpected response body (expected a JSON object with api_key)."
        )
        for json_data in [[], "abc", 123, None]:
            with pytest.raises(RSConnectException, match=f"^{re.escape(unexpected_body)}$"):
                produce_bootstrap_output(200, json_data)

        expected_successful_result = json.loads(open("tests/testdata/initial-admin-responses/success.json").read())
        self.assertEqual(produce_bootstrap_output(200, {"api_key": api_key}), expected_successful_result)

        # any non-200 response is a failure, with or without an API key
        non_200_cases = [
            (400, {"api_key": api_key}, "Bootstrap failed with HTTP 400. Unexpected response status."),
            (401, None, "Bootstrap failed with HTTP 401. JWT authorization failed."),
            (401, {}, "Bootstrap failed with HTTP 401. JWT authorization failed."),
            (
                403,
                {},
                "Bootstrap failed with HTTP 403. Unable to provision initial admin. "
                "Please check status of Connect database.",
            ),
            (
                404,
                {"api_key": ""},
                "Bootstrap failed with HTTP 404. Bootstrap endpoint not found. "
                "Check the server address and Connect configuration.",
            ),
            (500, {"something": "else"}, "Bootstrap failed with HTTP 500. Unexpected response status."),
            (500, {"api_key": api_key}, "Bootstrap failed with HTTP 500. Unexpected response status."),
            (302, {}, "Bootstrap failed with HTTP 302. Unexpected response status."),
            (201, {"api_key": api_key}, "Bootstrap failed with HTTP 201. Unexpected response status."),
        ]
        for status, json_data, expected_message in non_200_cases:
            with pytest.raises(RSConnectException, match=f"^{re.escape(expected_message)}$"):
                produce_bootstrap_output(status, json_data)

    def test_encoder_generate_standard_claims(self):
        """
        Test production of common claims that will be consistent across all JWTs
        """

        encoder = JWTEncoder("issuer", "audience", self.secret_key)

        current_datetime = datetime(2022, 1, 1, 1, 1, 1)
        exp = timedelta(hours=5)

        standard_claims = encoder.generate_standard_claims(current_datetime, exp)

        # verify we have all the expected standard claims
        self.assertEqual(standard_claims.keys(), set(["exp", "iss", "aud", "iat"]))

        self.assertEqual(standard_claims["exp"], int((current_datetime + exp).timestamp()))
        self.assertEqual(datetime.fromtimestamp(standard_claims["exp"]), datetime(2022, 1, 1, 6, 1, 1))

        self.assertEqual(standard_claims["iss"], "issuer")
        self.assertEqual(standard_claims["aud"], "audience")

        self.assertEqual(standard_claims["iat"], int(current_datetime.timestamp()))
        self.assertEqual(datetime.fromtimestamp(standard_claims["iat"]), current_datetime)

    def test_generate_standard_claims_invalid_exp(self):
        """
        The exp timedelta needs to be nonnegative
        """

        encoder = JWTEncoder("issuer", "audience", self.secret_key)

        current_datetime = datetime(2022, 1, 1, 1, 1, 1)
        exp = timedelta(seconds=-1)

        with pytest.raises(RSConnectException):
            encoder.generate_standard_claims(current_datetime, exp)

    def test_new_token_empty_custom_claims(self):
        encoder = JWTEncoder("issuer", "audience", self.secret_key)
        decoder = JWTDecoder("audience", self.secret_key)

        exp = timedelta(hours=5)
        current_datetime = datetime.now(tz=UTC)
        expected_exp = int((current_datetime + exp).timestamp())
        expected_iat = int(current_datetime.timestamp())

        # empty custom claims
        new_token = encoder.new_token({}, exp)
        self.assertTrue(has_jwt_structure(new_token))

        payload = decoder.decode_token(new_token)

        self.assertEqual(payload.keys(), set(["exp", "iss", "aud", "iat"]))

        self.assertTrue(are_unix_timestamps_approx_equal(payload["exp"], expected_exp))
        self.assertEqual(payload["iss"], "issuer")
        self.assertEqual(payload["aud"], "audience")
        self.assertTrue(are_unix_timestamps_approx_equal(payload["iat"], expected_iat))

    def test_new_token_populated_custom_claims(self):
        encoder = JWTEncoder("issuer", "audience", self.secret_key)
        decoder = JWTDecoder("audience", self.secret_key)

        exp = timedelta(hours=5)
        current_datetime = datetime.now(tz=UTC)
        expected_exp = int((current_datetime + exp).timestamp())
        expected_iat = int(current_datetime.timestamp())

        # populated custom claims
        custom_claims = {"scope": "bootstrap"}
        new_token = encoder.new_token(custom_claims, exp)
        self.assertTrue(has_jwt_structure(new_token))

        payload = decoder.decode_token(new_token)

        self.assertEqual(payload.keys(), set(["exp", "iss", "aud", "iat", "scope"]))

        self.assertTrue(are_unix_timestamps_approx_equal(payload["exp"], expected_exp))
        self.assertEqual(payload["iss"], "issuer")
        self.assertEqual(payload["aud"], "audience")
        self.assertTrue(are_unix_timestamps_approx_equal(payload["iat"], expected_iat))
        self.assertEqual(payload["scope"], "bootstrap")

    def test_token_generator_constructor(self):
        generator = TokenGenerator(self.secret_key)

        # Assert that the encoder is instantiated properly
        self.assertEqual(generator.encoder.issuer, DEFAULT_ISSUER)
        self.assertEqual(generator.encoder.audience, DEFAULT_AUDIENCE)
        self.assertEqual(generator.encoder.secret, self.secret_key)

    def test_bootstrap_tokens_issued_in_same_second_have_distinct_ids(self):
        generator = TokenGenerator(self.secret_key)
        decoder = JWTDecoder(DEFAULT_AUDIENCE, self.secret_key)
        issued_at = datetime.now(tz=UTC)
        with patch("rsconnect.json_web_token.datetime") as clock:
            clock.now.return_value = issued_at
            first = decoder.decode_token(generator.bootstrap())
            second = decoder.decode_token(generator.bootstrap())

        self.assert_bootstrap_jwt_is_valid(first, issued_at)
        self.assert_bootstrap_jwt_is_valid(second, issued_at)
        self.assertEqual(first["iat"], second["iat"])
        self.assertNotEqual(first["jti"], second["jti"])

    def test_token_generator_invalid_verification_secret(self):
        """
        If our signing / verification keys don't match, we should not be able to validate the token
        """
        generator = TokenGenerator(self.secret_key)

        decoder = JWTDecoder(DEFAULT_AUDIENCE, "someRandomValue")

        bootstrap_token = generator.bootstrap()

        with pytest.raises(jwt.InvalidSignatureError):
            decoder.decode_token(bootstrap_token)

    def test_token_workflow(self):

        # Gold standard - we can generate, sign, and verify the token using in-memory data

        generator = TokenGenerator(self.secret_key)
        bootstrap_token = generator.bootstrap()

        decoder = JWTDecoder(DEFAULT_AUDIENCE, self.secret_key)
        payload = decoder.decode_token(bootstrap_token)

        current_datetime = datetime.now(tz=UTC)
        self.assert_bootstrap_jwt_is_valid(payload, current_datetime)

        # BEGIN ACTUAL TEST

        # Write the byte representation of the private key into a file
        with tempfile.TemporaryDirectory() as td:
            secret_keyfile = os.path.join(td, "secret_key")
            with open(secret_keyfile, "wb") as f:
                f.write(self.secret_key_b64)

            # load the private key
            loaded_private_key = read_secret_key(secret_keyfile)

            # generate a token
            test_generator = TokenGenerator(loaded_private_key)
            test_bootstrap_token = test_generator.bootstrap()

            # decode the token
            test_payload = decoder.decode_token(test_bootstrap_token)

            test_datetime = datetime.now(tz=UTC)

            # assert we have a valid token
            self.assert_bootstrap_jwt_is_valid(test_payload, test_datetime)


class TestBootstrapContract(TestCase):
    """
    Pin the bootstrap JWT contract to the literal values the Connect server
    validates. Connect rejects the token unless these match exactly, so a
    change here is a breaking cross-repo change and must be deliberate.
    """

    def test_contract_constants_match_connect(self):
        self.assertEqual(DEFAULT_ISSUER, "rsconnect-python")
        self.assertEqual(DEFAULT_AUDIENCE, "rsconnect")
        self.assertEqual(BOOTSTRAP_SCOPE, "bootstrap")
