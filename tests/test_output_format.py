"""Tests for `--format [text|json]` and its `--json` alias on commands that print text by default."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from typing import Any
from unittest import mock

import httpretty
import pytest
from click.testing import CliRunner

from rsconnect import VERSION
from rsconnect.api import RSConnectServer
from rsconnect.main import cli
from rsconnect.metadata import AppStore, ServerStore

from .utils import apply_common_args

CONNECT_SERVER = "http://localhost:3939"
API_KEY = "testapikey123"


@pytest.fixture(autouse=True)
def store(tmp_path: Any) -> Iterator[ServerStore]:
    """An empty server store in a temporary directory, so no test reads the user's saved servers."""
    server_store = ServerStore(str(tmp_path / "config"))
    with (
        mock.patch("rsconnect.main.server_store", server_store),
        mock.patch("rsconnect.api.ServerStore", return_value=server_store),
        mock.patch("rsconnect.metadata.ServerStore", return_value=server_store),
    ):
        yield server_store


def _runner() -> CliRunner:
    options = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
    return CliRunner(**options)


def _invoke(args: list[str]) -> Any:
    return _runner().invoke(cli, args, env={"CONNECT_SERVER": None, "CONNECT_API_KEY": None})


def _register(path: str, fixture: str | None = None, body: str | None = None) -> None:
    if fixture is not None:
        body = open("tests/testdata/connect-responses/%s" % fixture).read()
    httpretty.register_uri(
        httpretty.GET,
        f"{CONNECT_SERVER}/__api__/{path}",
        body=body,
        adding_headers={"Content-Type": "application/json"},
    )


def _register_server() -> None:
    _register("server_settings", "server_settings.json")
    _register("v1/user", "me.json")


class TestFlag:
    @pytest.mark.parametrize("args", [["--json"], ["--format", "json"], ["--format", "json", "--json"]])
    def test_json(self, args: list[str]):
        result = _invoke(["version", *args])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == {"version": VERSION}

    def test_text_is_the_default(self):
        result = _invoke(["version"])
        assert result.exit_code == 0, result.stderr
        assert result.stdout == VERSION + "\n"

    def test_verbose_log_credits_json_flag_to_command_line(self, caplog: pytest.LogCaptureFixture):
        _invoke(["environment", "list", "--json", "-v", "-s", "http://127.0.0.1:9", "-k", "key"])
        assert "output_format:    json (from COMMANDLINE)" in caplog.text

    def test_json_conflicts_with_format_text(self):
        result = _invoke(["version", "--format", "text", "--json"])
        assert result.exit_code == 2
        assert result.stdout == ""
        assert "--json cannot be used with --format text" in result.stderr


class TestList:
    @pytest.mark.parametrize("command", [["list"], ["server", "list"]])
    def test_json(self, store: ServerStore, command: list[str]):
        store.set("a-key", "https://a.example.com", api_key="SECRET-KEY", insecure=True, set_as_default=True)
        store.set("b-oauth", "https://b.example.com", oauth_client_id="cid", oauth_access_token="SECRET-AT")
        store.set(
            "c-cloud",
            "https://api.connect.posit.cloud",
            connect_cloud_account_name="acct",
            connect_cloud_account_id="acct-id",
        )
        store.set("d-shiny", "https://api.shinyapps.io", account_name="me", token="tok", secret="SECRET-S")
        store.set("e-snow", "https://snow.example.com", snowflake_connection_name="conn")

        result = _invoke([*command, "--json"])

        assert result.exit_code == 0, result.stderr
        assert "SECRET" not in result.stdout
        assert json.loads(result.stdout) == [
            {
                "name": "a-key",
                "url": "https://a.example.com",
                "kind": "api_key",
                "default": True,
                "insecure": True,
                "ca_cert": False,
            },
            {
                "name": "b-oauth",
                "url": "https://b.example.com",
                "kind": "oauth",
                "default": False,
                "insecure": False,
                "ca_cert": False,
            },
            {
                "name": "c-cloud",
                "url": "https://api.connect.posit.cloud",
                "kind": "connect_cloud",
                "default": False,
                "insecure": False,
                "ca_cert": False,
                "account": "acct",
                "account_id": "acct-id",
            },
            {
                "name": "d-shiny",
                "url": "https://api.shinyapps.io",
                "kind": "shinyapps",
                "default": False,
                "insecure": False,
                "ca_cert": False,
                "account": "me",
            },
            {
                "name": "e-snow",
                "url": "https://snow.example.com",
                "kind": "snowflake",
                "default": False,
                "insecure": False,
                "ca_cert": False,
                "snowflake_connection_name": "conn",
            },
        ]

    def test_json_unrecognized_entry(self, store: ServerStore):
        store._set("odd", {"name": "odd", "url": "https://odd.example.com"})  # pyright: ignore[reportPrivateUsage]

        result = _invoke(["list", "--json"])

        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout)[0]["kind"] == "unknown"

    def test_json_empty(self):
        result = _invoke(["list", "--format", "json"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == []


class TestInfo:
    def test_json(self, tmp_path: Any):
        app = tmp_path / "app.py"
        app.write_text("")
        AppStore(str(app)).set(
            "https://connect.example.com",
            str(app),
            "https://connect.example.com/content/abc/",
            "42",
            "abc",
            "Hi",
            "python-api",
        )

        result = _invoke(["info", str(app), "--json"])

        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == [
            {
                "server_url": "https://connect.example.com",
                "account": None,
                "app_url": "https://connect.example.com/content/abc/",
                "app_id": "42",
                "app_guid": "abc",
                "title": "Hi",
                "filename": str(app),
                "entry_point": None,
                "primary_document": None,
                "app_mode": "python-api",
                "metadata_path": AppStore(str(app)).get_path(),
            }
        ]

    def test_json_connect_cloud(self, tmp_path: Any):
        app = tmp_path / "app.py"
        app.write_text("")
        AppStore(str(app)).set(
            "https://api.connect.posit.cloud#acct-id",
            str(app),
            "https://connect.posit.cloud/acct/content/42",
            "42",
            None,
            "Hi",
            "python-api",
        )

        result = _invoke(["info", str(app), "--json"])

        assert result.exit_code == 0, result.stderr
        [deployment] = json.loads(result.stdout)
        assert deployment["server_url"] == "https://api.connect.posit.cloud"
        assert deployment["account"] == "acct-id"

    def test_json_without_server_url(self, tmp_path: Any):
        app = tmp_path / "app.py"
        app.write_text("")
        store = AppStore(str(app))
        store._set("x", {"filename": str(app), "app_mode": "python-api"})  # pyright: ignore[reportPrivateUsage]
        store.save()

        result = _invoke(["info", str(app), "--json"])

        assert result.exit_code == 0, result.stderr
        [deployment] = json.loads(result.stdout)
        assert deployment["server_url"] is None
        assert deployment["account"] is None

    def test_json_without_deployments(self, tmp_path: Any):
        result = _invoke(["info", str(tmp_path), "--json"])
        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == []


class TestDetails:
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_json(self):
        _register_server()
        _register(
            "v1/server_settings/python",
            body=json.dumps({"api_enabled": True, "installations": [{"version": "3.12.1"}, {"version": "3.9.2"}]}),
        )

        result = _invoke(apply_common_args(["details", "--json"], server=CONNECT_SERVER, key=API_KEY))

        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == {
            "url": CONNECT_SERVER,
            "connect_version": "2023.11.0-dev+103-g11242ee129",
            "python_versions": ["3.9.2", "3.12.1"],
            "python_api_enabled": True,
        }

    def test_json_without_credentials_is_an_error(self):
        result = _invoke(["details", "-s", CONNECT_SERVER, "--json"])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "Error:" in result.stderr

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_json_with_oauth_login(self, store: ServerStore):
        store.set("myserver", CONNECT_SERVER, oauth_client_id="cid", oauth_access_token="stored-at")
        _register_server()
        _register(
            "v1/server_settings/python",
            body=json.dumps({"api_enabled": False, "installations": [{"version": "3.12.1"}]}),
        )

        with mock.patch("rsconnect.oauth.keyring_get_tokens", return_value=(None, None)):
            result = _invoke(["details", "-n", "myserver", "--json"])

        assert result.exit_code == 0, result.stderr
        assert json.loads(result.stdout) == {
            "url": CONNECT_SERVER,
            "connect_version": "2023.11.0-dev+103-g11242ee129",
            "python_versions": ["3.12.1"],
            "python_api_enabled": False,
        }
        assert httpretty.last_request().headers["Authorization"] == "Bearer stored-at"

    def test_json_error_goes_to_stderr(self):
        result = _invoke(["details", "-n", "no-such-server", "--json"])
        assert result.exit_code != 0
        assert result.stdout == ""


class TestConnectLists:
    @pytest.mark.parametrize(
        "command, path, fixture",
        [
            (["environment", "list"], "v1/environments", "list-environments.json"),
            (["integration", "list"], "v1/oauth/integrations", "list-integrations.json"),
            (["integration", "templates", "list"], "v1/oauth/templates", "list-templates.json"),
        ],
    )
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_json(self, command: list[str], path: str, fixture: str):
        _register_server()
        _register(path, fixture)

        result = _invoke(apply_common_args([*command, "--json"], server=CONNECT_SERVER, key=API_KEY))

        assert result.exit_code == 0, result.stderr
        expected = json.loads(open("tests/testdata/connect-responses/%s" % fixture).read())
        assert json.loads(result.stdout) == expected
        assert result.stdout.endswith("}\n]\n") or result.stdout == "[]\n"


class TestBuildLogFormat:
    @pytest.mark.parametrize("args", [["--json"], ["-f", "json"], ["--format", "json"]])
    def test_build_logs_json(self, args: list[str]):
        with (
            mock.patch("rsconnect.main.RSConnectExecutor") as executor,
            mock.patch("rsconnect.main.emit_build_log", return_value=iter([])) as emit,
        ):
            executor.return_value.validate_server.return_value.remote_server = mock.MagicMock(spec=RSConnectServer)
            result = _invoke(["content", "build", "logs", "-s", CONNECT_SERVER, "-k", API_KEY, "-g", "abc", *args])

        assert result.exit_code == 0, result.stderr
        assert emit.call_args.args[2] == "json"
