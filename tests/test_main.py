import hashlib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import venv
from os.path import join
from unittest import TestCase, mock

import click
import httpretty
import pytest
from click.testing import CliRunner
from packaging.specifiers import SpecifierSet

from rsconnect import VERSION
from rsconnect.api import RSConnectClient, RSConnectServer
from rsconnect.bundle import file_checksum
from rsconnect.exception import RSConnectException
from rsconnect.json_web_token import SECRET_KEY_ENV
from rsconnect.log import console_logger, logger as rs_logger
from rsconnect.main import cli, env_management_callback, make_notebook_html_bundle

from .utils import (
    apply_common_args,
    get_api_path,
    get_dir,
    get_manifest_path,
    has_jwt_structure,
    optional_ca_data,
    optional_target,
    require_api_key,
    require_connect,
    require_connect_version,
)


def _error_to_response(error):
    """
    HTTPretty is unable to show errors resulting from callbacks, so this method attempts to raise failure visibility by
    passing the return back through HTTP.
    """
    return [555, {}, str(error)]


def _load_json(data):
    if isinstance(data, bytes):
        return json.loads(data.decode())
    return json.loads(data)


@pytest.mark.parametrize("command", [["deploy", "notebook"], ["deploy", "api"], ["write-manifest", "notebook"]])
def test_python_option_help_does_not_require_rsconnect_in_target_environment(command):
    result = CliRunner().invoke(cli, [*command, "--help"])
    assert result.exit_code == 0
    assert "--python" in result.output
    assert "must have the rsconnect" not in result.output


@pytest.mark.parametrize(
    "filename,contents,requirement",
    [
        (".python-version", "2.7\n", "~=2.7.0"),
        ("pyproject.toml", '[project]\nrequires-python = "<3"\n', "<3"),
        ("setup.cfg", "[options]\npython_requires = <3\n", "<3"),
    ],
)
def test_write_manifest_warns_when_frozen_python_does_not_match_project(tmp_path, filename, contents, requirement):
    (tmp_path / "app.py").write_text("app = object()\n")
    (tmp_path / filename).write_text(contents)
    result = CliRunner().invoke(cli, ["write-manifest", "api", str(tmp_path), "--force-generate"])

    version = ".".join(map(str, sys.version_info[:3]))
    warning = (
        f"Local Python {version} does not satisfy the project requirement {requirement}; "
        "dependency compatibility has not been tested."
    )
    assert result.exit_code == 0, result.output
    assert warning in result.output
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["python"]["version"] == version
    assert manifest["environment"]["python"]["requires"] == requirement


@pytest.mark.parametrize("source", ["compatible", "file", "invalid"])
def test_write_manifest_does_not_warn_without_a_valid_frozen_mismatch(tmp_path, source):
    (tmp_path / "app.py").write_text("app = object()\n")
    requirement = ">=3" if source == "compatible" else ("invalid" if source == "invalid" else "<3")
    (tmp_path / "pyproject.toml").write_text(f'[project]\nrequires-python = "{requirement}"\n')
    args = ["write-manifest", "api", str(tmp_path)]
    if source == "file":
        (tmp_path / "requirements.txt").write_text("flask\n")
    else:
        args.append("--force-generate")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    assert "does not satisfy the project requirement" not in result.output


def test_deploy_warns_before_server_connection_when_freezing_incompatible_python(tmp_path, monkeypatch):
    from rsconnect.exception import RSConnectException

    (tmp_path / "app.py").write_text("app = object()\n")
    (tmp_path / ".python-version").write_text("2.7\n")

    def stop_before_server_connection(*args, **kwargs):
        raise RSConnectException("Stopped before server connection")

    monkeypatch.setattr("rsconnect.main.RSConnectExecutor", stop_before_server_connection)
    try:
        result = CliRunner().invoke(cli, ["deploy", "api", str(tmp_path), "--force-generate", "--quiet"])
    finally:
        rs_logger.set_quiet(False)
        rs_logger.setLevel(logging.INFO)
        console_logger.setLevel(logging.DEBUG)

    version = ".".join(map(str, sys.version_info[:3]))
    assert result.exit_code != 0
    assert "Stopped before server connection" in result.output
    assert f"Local Python {version} does not satisfy the project requirement ~=2.7.0" in result.output


def test_override_warns_using_frozen_python_before_manifest_version_override(tmp_path):
    (tmp_path / "app.py").write_text("app = object()\n")
    result = CliRunner().invoke(
        cli, ["write-manifest", "api", str(tmp_path), "--force-generate", "--override-python-version", "2.7.1"]
    )

    version = ".".join(map(str, sys.version_info[:3]))
    assert result.exit_code == 0, result.output
    assert f"Local Python {version} does not satisfy the project requirement ==2.7.1" in result.output
    assert json.loads((tmp_path / "manifest.json").read_text())["python"]["version"] == "2.7.1"


class TestMain:
    # Every env var ``metadata.config_dirname()`` consults. ``HOME`` alone only
    # isolates macOS: Linux prefers ``XDG_CONFIG_HOME`` and Windows prefers
    # ``APPDATA``, so on those platforms the app store would escape ``test-home``
    # and leak saved deployment metadata (app IDs) between tests.
    _config_home_vars = ("HOME", "XDG_CONFIG_HOME", "APPDATA")

    def setup_method(self):
        # Isolate from any real ``~/.rsconnect-python/`` on the host.
        # ``teardown_method`` restores these so the relative path does not
        # leak into later tests that invoke ``uv`` and would otherwise create
        # ``<cwd>/test-home/.cache/uv/`` inside their working directory.
        self._saved_config_home = {var: os.environ.get(var) for var in self._config_home_vars}
        shutil.rmtree("test-home", ignore_errors=True)
        for var in self._config_home_vars:
            os.environ[var] = "test-home"

    def teardown_method(self):
        for var, value in self._saved_config_home.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
        shutil.rmtree("test-home", ignore_errors=True)

    @pytest.fixture(autouse=True)
    def _reset_logger_state(self):
        # ``--quiet`` mutates module-global logger levels that would otherwise
        # leak across CliRunner invocations and silence later tests.
        yield
        rs_logger.set_quiet(False)
        rs_logger.setLevel(logging.INFO)
        console_logger.setLevel(logging.DEBUG)

    @staticmethod
    def optional_target(default):
        return os.environ.get("CONNECT_DEPLOY_TARGET", default)

    @staticmethod
    def optional_ca_data(default=None):
        # noinspection SpellCheckingInspection
        return os.environ.get("CONNECT_CADATA_FILE", default)

    # noinspection SpellCheckingInspection
    def create_deploy_args(self, deploy_command, target):
        connect_server = require_connect()
        api_key = require_api_key()
        cadata_file = optional_ca_data(None)
        args = ["deploy", deploy_command]
        apply_common_args(args, server=connect_server, key=api_key, cacert=cadata_file)
        args.append(target)
        return args

    def test_version(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["version"])
        assert result.exit_code == 0, result.output
        assert VERSION in result.output

    def test_ping(self):
        connect_server = require_connect()
        runner = CliRunner()
        result = runner.invoke(cli, ["details", "-s", connect_server])
        assert result.exit_code == 0, result.output
        assert "OK" in result.output

    def test_ping_api_key(self):
        connect_server = require_connect()
        api_key = require_api_key()
        runner = CliRunner()
        args = ["details"]
        apply_common_args(args, server=connect_server, key=api_key)
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "OK" in result.output

    def test_deploy(self):
        require_connect_version("2025.03.0")
        target = optional_target(get_dir(join("pip1", "dummy.ipynb")))
        runner = CliRunner()
        args = self.create_deploy_args("notebook", target)
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output

    @pytest.mark.parametrize(
        "command, target,expected_activate",
        [
            args + [flag]
            for flag in [True, False]
            for args in [
                ["notebook", get_dir(join("pip1", "dummy.ipynb"))],
                ["html", get_manifest_path("pyshiny_with_manifest", "")],
                ["manifest", get_manifest_path("pyshiny_with_manifest", "")],
                ["quarto", get_manifest_path("pyshiny_with_manifest", "")],
                ["tensorflow", get_api_path("pyshiny_with_manifest", "")],
                ["voila", get_dir(join("pip1", "dummy.ipynb"))],
                # This covers all deploys generated by generate_deploy_python
                ["fastapi", get_api_path("stock-api-fastapi", "")],
            ]
        ],
    )
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_draft(self, command, target, expected_activate, caplog):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "9999.99.99"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        # Mock v1/content search for unique name checking
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app5",
            body=json.dumps([]),  # Empty array means name is available
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content",
            body=json.dumps(
                {
                    "id": "1234",
                    "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "title": "app5",
                    "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                }
            ),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.PATCH,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=json.dumps(
                {
                    "id": "1234",
                    "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "title": "app5",
                    "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                }
            ),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=json.dumps(
                {
                    "id": "1234",
                    "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "title": "app5",
                    "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                    "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                }
            ),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/bundles",
            body=json.dumps(
                {
                    "id": "FAKE_BUNDLE_ID",
                }
            ),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # This is the important part for the draft deployment
        # We can check that the process actually submits the draft
        deploy_api_invoked = []

        def post_application_deploy_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            expectation = {"bundle_id": "FAKE_BUNDLE_ID"}
            if not expected_activate:
                expectation["activate"] = False
            assert parsed_request == expectation
            deploy_api_invoked.append(True)
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )

        # Fake deploy task completion
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=json.dumps(
                {
                    "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                }
            ),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        expected_content_url = "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        expected_draft_url = (
            "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/draft/FAKE_BUNDLE_ID"
        )
        try:
            runner = CliRunner()
            args = apply_common_args(["deploy", command, target], server="http://fake_server", key="FAKE_API_KEY")
            args.append("--no-verify")
            if not expected_activate:
                args.append("--draft")
            with (
                mock.patch("rsconnect.main.which_quarto", return_value=None),
                mock.patch("rsconnect.main.quarto_inspect", return_value={}),
                mock.patch(
                    # Do not validate app mode, so that the "target" content doesn't matter.
                    "rsconnect.api.RSConnectExecutor.validate_app_mode",
                    new=lambda self_, *args, **kwargs: self_,
                ),
                caplog.at_level("INFO"),
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert "Deployment completed successfully." in caplog.text
            if expected_activate:
                assert f"Direct content URL: {expected_content_url}" in caplog.text
            else:
                assert f"Draft content URL: {expected_draft_url}" in caplog.text
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @pytest.mark.parametrize(
        "extra_files",
        [
            pytest.param({}, id="notebook-only"),
            # An renv.lock that R dependency detection rejects. requirements.txt is present
            # so this case fails on R detection, not on the missing requirements file.
            pytest.param(
                {"requirements.txt": "", "renv.lock": json.dumps({"R": {"Version": "4.4.1"}})},
                id="incompatible-renv-lock",
            ),
        ],
    )
    def test_deploy_notebook_static_needs_no_environment(self, tmp_path, extra_files):
        # Regression test for #923: the static bundle holds only the rendered HTML, so
        # deploying it must not require a requirements file or resolve Python or R
        # dependencies. Also covers #721: make_notebook_html_bundle gets the local
        # interpreter *path* (used to run nbconvert), not a Python version string.
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        for name, contents in extra_files.items():
            (tmp_path / name).write_text(contents)

        with mock.patch("rsconnect.main.RSConnectExecutor") as mock_executor:
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify"],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        # make_bundle(make_notebook_html_bundle, file, <python>, hide_all, hide_tagged)
        bundle_args = mock_executor.return_value.make_bundle.call_args.args
        assert bundle_args[0] is make_notebook_html_bundle
        assert bundle_args[2] == sys.executable
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(["nb.ipynb", *extra_files])
        assert "--static deploys only the rendered HTML" not in result.output

    def test_deploy_notebook_static_renders_with_python_option(self, tmp_path):
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        # Never run: make_bundle is mocked. --python only has to name an executable file.
        python = tmp_path / "python"
        python.write_text("")
        python.chmod(0o755)

        with mock.patch("rsconnect.main.RSConnectExecutor") as mock_executor:
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify", "--python", str(python)],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        bundle_args = mock_executor.return_value.make_bundle.call_args.args
        assert bundle_args[0] is make_notebook_html_bundle
        assert bundle_args[2] == str(python)

    def test_deploy_notebook_static_rejects_invalid_python_option(self, tmp_path):
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        # click rejects a missing --python path, and every existing file is executable on
        # Windows. A directory is the invalid value that reaches which_python everywhere.
        python = tmp_path / "not-python"
        python.mkdir()

        with mock.patch("rsconnect.main.RSConnectExecutor") as mock_executor:
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify", "--python", str(python)],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 1
        assert f"The path '{python}' is a directory. Expected a Python executable." in result.output
        mock_executor.return_value.make_bundle.assert_not_called()

    def test_deploy_notebook_static_renders_with_notebook_project_venv(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        notebook = project / "nb.ipynb"
        project.mkdir()
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        # Never run: make_bundle is mocked. Discovery only needs an executable file.
        python = project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir(parents=True)
        python.write_text("")
        python.chmod(0o755)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        monkeypatch.delenv("CONDA_PREFIX", raising=False)

        with mock.patch("rsconnect.main.RSConnectExecutor") as mock_executor:
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify"],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        bundle_args = mock_executor.return_value.make_bundle.call_args.args
        assert bundle_args[0] is make_notebook_html_bundle
        assert bundle_args[2] == str(python)

    @pytest.mark.parametrize(
        ("options", "ignored"),
        [
            (["--requirements-file", "requirements.txt"], ["--requirements-file"]),
            (["--force-generate"], ["--force-generate"]),
            (["--package-installer", "uv"], ["--package-installer"]),
            (["--override-python-version", "3.12"], ["--override-python-version"]),
            (["--image", "rstudio/content-base"], ["--image"]),
            (["--disable-env-management"], ["--disable-env-management"]),
            (["--disable-env-management-py"], ["--disable-env-management-py"]),
            (["--disable-env-management-r"], ["--disable-env-management-r"]),
            (["--exclude-renv"], ["--exclude-renv"]),
            (["-r", "requirements.txt", "-g"], ["--requirements-file", "--force-generate"]),
        ],
    )
    def test_deploy_notebook_static_warns_on_ignored_options(self, tmp_path, options, ignored):
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)

        with mock.patch("rsconnect.main.RSConnectExecutor"):
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify", *options],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        prefix = "Warning: --static deploys only the rendered HTML, so these options have no effect: "
        [warning] = [line for line in result.output.splitlines() if prefix in line]
        # The warning lists options in declaration order, which isn't part of the contract.
        assert sorted(warning.split(prefix, 1)[1].split(", ")) == sorted(ignored)
        assert "extra files" not in result.output

    def test_deploy_notebook_without_static_does_not_warn_on_static_ignored_options(self, tmp_path):
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        data_file = tmp_path / "data.csv"
        data_file.write_text("")

        with (
            mock.patch("rsconnect.main.Environment.create_python_environment"),
            mock.patch("rsconnect.main.RSConnectExecutor"),
        ):
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), str(data_file), "--no-verify", "-r", "requirements.txt", "-g"],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        assert "Warning: --static deploys only the rendered HTML" not in result.output

    def test_deploy_notebook_static_warns_on_extra_files(self, tmp_path):
        notebook = tmp_path / "nb.ipynb"
        shutil.copy(get_dir(join("pip1", "dummy.ipynb")), notebook)
        data_files = [tmp_path / "data.csv", tmp_path / "helpers.py"]
        for data_file in data_files:
            data_file.write_text("")

        with mock.patch("rsconnect.main.RSConnectExecutor"):
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), *map(str, data_files), "--static", "--no-verify"],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        assert result.exit_code == 0, result.output
        assert (
            "Warning: --static deploys only the rendered HTML, so these extra files are not included: "
            f"{data_files[0]}, {data_files[1]}\n" in result.output
        )
        assert "have no effect" not in result.output

    @pytest.mark.parametrize(
        ("contents", "diagnostic", "missing_nbconvert"),
        [
            ("not json", "NotJSONError", False),
            ("not json", "No module named nbconvert", True),
            (
                json.dumps(
                    {
                        "cells": [
                            {
                                "cell_type": "code",
                                "execution_count": None,
                                "metadata": {},
                                "outputs": [],
                                "source": ["raise ValueError('boom')"],
                            }
                        ],
                        "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3"}},
                        "nbformat": 4,
                        "nbformat_minor": 5,
                    }
                ),
                "ValueError: boom",
                False,
            ),
        ],
    )
    def test_deploy_static_notebook_render_failure(self, tmp_path, capfd, contents, diagnostic, missing_nbconvert):
        notebook = tmp_path / "broken.ipynb"
        notebook.write_text(contents)
        interpreter = sys.executable
        if missing_nbconvert:
            env_dir = tmp_path / "empty-env"
            venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(env_dir)
            interpreter = str(env_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))

        with mock.patch("rsconnect.main.RSConnectExecutor") as mock_executor:
            mock_executor.return_value.make_bundle.side_effect = lambda func, *args: func(*args)
            args = apply_common_args(
                ["deploy", "notebook", str(notebook), "--static", "--no-verify", "--python", interpreter],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            result = CliRunner().invoke(cli, args)

        stderr = capfd.readouterr().err
        assert result.exit_code == 1
        assert diagnostic in re.sub(r"\x1b\[[0-9;]*m", "", stderr)
        if missing_nbconvert:
            assert f"nbconvert is not installed in the selected Python environment ({interpreter})" in result.output
        else:
            assert f"Error: Rendering {notebook} with nbconvert failed (see output above)" in result.output
        assert "Traceback (most recent call last)" not in result.output
        assert "Internal error" not in result.output + stderr
        assert "subprocess.CalledProcessError" not in result.output + stderr

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_verify_before_activate(self, caplog):
        # Without --draft or --no-verify, the default flow deploys the bundle as a
        # draft (activate=false), verifies the draft bundle's preview URL, and only
        # then activates it. The active bundle should never receive an unverified build.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "9999.99.99"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app5",
            body=json.dumps([]),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        content_body = json.dumps(
            {
                "id": "1234",
                "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "title": "app5",
                "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            }
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/bundles",
            body=json.dumps({"id": "FAKE_BUNDLE_ID"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # Record the body of each deploy call so we can assert the draft-then-activate
        # ordering.
        deploy_bodies = []

        def post_application_deploy_callback(request, uri, response_headers):
            deploy_bodies.append(_load_json(request.body))
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # The verify step accesses the draft bundle's preview URL. A 200 confirms it runs.
        verify_invoked = []

        def get_bundle_preview_callback(request, uri, response_headers):
            verify_invoked.append(uri)
            return [200, {"Content-Type": "text/html"}, "<html></html>"]

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/_bundleFAKE_BUNDLE_ID/",
            body=get_bundle_preview_callback,
        )

        try:
            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            with (
                mock.patch(
                    "rsconnect.api.RSConnectExecutor.validate_app_mode",
                    new=lambda self_, *args, **kwargs: self_,
                ),
                caplog.at_level("INFO"),
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            # First deploy is a draft, then verify, then a second deploy that activates it.
            assert deploy_bodies == [
                {"bundle_id": "FAKE_BUNDLE_ID", "activate": False},
                {"bundle_id": "FAKE_BUNDLE_ID"},
            ]
            assert len(verify_invoked) == 1
            assert "Verifying deployed content..." in caplog.text
            assert "Activating deployed content..." in caplog.text
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @pytest.mark.parametrize("draft", [False, True])
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_rendered_content_without_verifying(self, caplog, draft):
        # #872: Connect renders a draft and renders it again on activation, so rendered
        # content is deployed and activated in one step, without verifying a draft.
        # With --draft it is deployed as a draft, but still not verified: the draft
        # URL only serves what the deploy task already rendered.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        self._register_quiet_deploy_routes(
            json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0})
        )
        deploy_bodies = []

        def post_application_deploy_callback(request, uri, response_headers):
            deploy_bodies.append(_load_json(request.body))
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )
        verify_invoked = []

        def get_content_callback(request, uri, response_headers):
            verify_invoked.append(uri)
            return [200, {"Content-Type": "text/html"}, "<html></html>"]

        httpretty.register_uri(
            httpretty.GET,
            re.compile(r"http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/"),
            body=get_content_callback,
        )

        try:
            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "notebook", get_dir(join("pip1", "dummy.ipynb"))],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            if draft:
                args.append("--draft")
            with (
                mock.patch(
                    "rsconnect.api.RSConnectExecutor.validate_app_mode",
                    new=lambda self_, *args, **kwargs: self_,
                ),
                caplog.at_level("INFO"),
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            if draft:
                assert deploy_bodies == [{"bundle_id": "FAKE_BUNDLE_ID", "activate": False}]
            else:
                # A single deploy that activates: no "activate" field is sent.
                assert deploy_bodies == [{"bundle_id": "FAKE_BUNDLE_ID"}]
            assert verify_invoked == []
            assert "Verifying deployed content..." not in caplog.text
            assert "Activating deployed content..." not in caplog.text
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_verify_before_activate_unsupported_server(self, caplog):
        # Servers older than 2025.06.0 reject the "activate" field, so we must not deploy
        # a draft. Instead we deploy + activate in one step (no "activate" field sent) and
        # verify the active content, as before draft support existed.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "2025.03.0"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app5",
            body=json.dumps([]),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        content_body = json.dumps(
            {
                "id": "1234",
                "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "title": "app5",
                "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            }
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/bundles",
            body=json.dumps({"id": "FAKE_BUNDLE_ID"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        deploy_bodies = []

        def post_application_deploy_callback(request, uri, response_headers):
            deploy_bodies.append(_load_json(request.body))
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # On an old server the verify step hits the *active* content URL, not a draft.
        verify_invoked = []

        def get_active_content_callback(request, uri, response_headers):
            verify_invoked.append(uri)
            return [200, {"Content-Type": "text/html"}, "<html></html>"]

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/",
            body=get_active_content_callback,
        )

        try:
            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            with (
                mock.patch(
                    "rsconnect.api.RSConnectExecutor.validate_app_mode",
                    new=lambda self_, *args, **kwargs: self_,
                ),
                caplog.at_level("INFO"),
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            # A single deploy that activates immediately: no "activate" field is sent,
            # and there is no second (activation) deploy call.
            assert deploy_bodies == [{"bundle_id": "FAKE_BUNDLE_ID"}]
            # The active content was verified, and nothing was separately activated.
            assert len(verify_invoked) == 1
            assert "Verifying deployed content..." in caplog.text
            assert "Activating deployed content..." not in caplog.text
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_draft_unsupported_server(self):
        # --draft cannot be honored on servers that reject the "activate" field, and
        # silently activating would be the opposite of the user's intent, so the deploy
        # fails with a clear error instead of sending an unsupported request.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "2025.03.0"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app5",
            body=json.dumps([]),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # The deploy endpoint must never be called: we should fail before sending it.
        deploy_invoked = []

        def post_application_deploy_callback(request, uri, response_headers):
            deploy_invoked.append(uri)
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )

        try:
            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", "--draft", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            with mock.patch(
                "rsconnect.api.RSConnectExecutor.validate_app_mode",
                new=lambda self_, *args, **kwargs: self_,
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code != 0
            assert "Deploying as a draft requires Posit Connect 2025.06.0 or later." in result.output
            assert deploy_invoked == []
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def _register_quiet_deploy_routes(self, task_body):
        """Register httpretty routes for a standard Connect notebook deploy.

        ``task_body`` is the JSON body returned by the task-status endpoint and
        controls whether the deploy succeeds (``code`` 0) or fails.
        """
        content_body = json.dumps(
            {
                "id": "1234",
                "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "title": "app5",
                "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            }
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "9999.99.99"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app5",
            body=json.dumps([]),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.PATCH,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/bundles",
            body=json.dumps({"id": "FAKE_BUNDLE_ID"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=json.dumps({"task_id": "FAKE_TASK_ID"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=task_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

    @pytest.mark.parametrize("draft", [False, True])
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_quiet(self, draft):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        self._register_quiet_deploy_routes(
            json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0})
        )
        target = get_dir(join("pip1", "dummy.ipynb"))
        expected_url = (
            "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/draft/FAKE_BUNDLE_ID"
            if draft
            else "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        )
        try:
            runner = CliRunner()
            args = apply_common_args(["deploy", "notebook", target], server="http://fake_server", key="FAKE_API_KEY")
            args += ["--no-verify", "--quiet"]
            if draft:
                args.append("--draft")
            with mock.patch(
                "rsconnect.api.RSConnectExecutor.validate_app_mode",
                new=lambda self_, *a, **k: self_,
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            # Only the content URL is written to stdout.
            assert result.stdout.strip() == expected_url
            # Step lines and the streamed task log are suppressed.
            assert "FAKE_OUTPUT" not in result.output
            assert "Deployment completed successfully." not in result.output
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_quiet_failure_shows_task_log(self):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        self._register_quiet_deploy_routes(
            json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 1})
        )
        target = get_dir(join("pip1", "dummy.ipynb"))
        try:
            runner = CliRunner(mix_stderr=False)
            args = apply_common_args(["deploy", "notebook", target], server="http://fake_server", key="FAKE_API_KEY")
            args += ["--no-verify", "--quiet"]
            with mock.patch(
                "rsconnect.api.RSConnectExecutor.validate_app_mode",
                new=lambda self_, *a, **k: self_,
            ):
                result = runner.invoke(cli, args)
            assert result.exit_code == 1
            # On failure the buffered task log and the error are flushed to stderr.
            assert "FAKE_OUTPUT" in result.stderr
            assert "Error:" in result.stderr
            # stdout stays clean so `URL=$(...)` never captures an error.
            assert result.stdout.strip() == ""
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_quiet_verify_failure_keeps_stdout_clean(self):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        self._register_quiet_deploy_routes(
            json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0})
        )
        httpretty.register_uri(
            httpretty.GET,
            re.compile(r"http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/"),
            body="",
            status=502,
        )
        # Rendered content such as a notebook isn't verified, so deploy an app.
        target = get_manifest_path("pyshiny_with_manifest", "")
        try:
            runner = CliRunner(mix_stderr=False)
            args = apply_common_args(["deploy", "manifest", target], server="http://fake_server", key="FAKE_API_KEY")
            args += ["--quiet"]
            with mock.patch(
                "rsconnect.api.RSConnectExecutor.validate_app_mode",
                new=lambda self_, *a, **k: self_,
            ):
                result = runner.invoke(cli, args)
            # A failed verification must not leave a URL on stdout.
            assert result.exit_code == 1
            assert result.stdout.strip() == ""
            assert "Error:" in result.stderr
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_deploy_quiet_verbose_conflict(self):
        target = get_dir(join("pip1", "dummy.ipynb"))
        runner = CliRunner(mix_stderr=False)
        args = apply_common_args(["deploy", "notebook", target], server="http://fake_server", key="FAKE_API_KEY")
        args += ["--quiet", "-v"]
        result = runner.invoke(cli, args)
        assert result.exit_code != 0
        assert "--quiet cannot be used together with -v/--verbose." in result.stderr
        # Even the flag-conflict error must not pollute stdout in quiet mode.
        assert result.stdout.strip() == ""

    def test_every_deploy_subcommand_accepts_quiet(self):
        # Guard against adding a new `deploy` subcommand that performs a real
        # deployment but forgets `@quiet_arg` (and the matching
        # ``set_verbosity(verbose, quiet)`` / ``emit_content_url()`` wiring).
        # ``other-content`` is only a help stub, so it is exempt. Hidden
        # commands (e.g. the ``_version_check_test_*`` stubs registered by the
        # test suite) are not real deploy commands and are likewise exempt.
        deploy_group = cli.commands["deploy"]
        exempt = {"other-content"}
        missing = [
            name
            for name, command in deploy_group.commands.items()
            if name not in exempt and not command.hidden and not any(param.name == "quiet" for param in command.params)
        ]
        assert missing == [], f"deploy subcommands missing --quiet: {missing}"

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_bundle(self, caplog):
        # Deploying a downloaded bundle should upload the tarball as-is (no
        # re-bundling) and run the standard Connect deploy flow.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        bundle_path = join("tests", "testdata", "bundle.tar.gz")
        with open(bundle_path, "rb") as f:
            original_bundle_bytes = f.read()

        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "9999.99.99"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        # Unique-name check: the bundle's title defaults to "app", so the name
        # derived from it is "app", which is available.
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content?name=app",
            body=json.dumps([]),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        content_body = json.dumps(
            {
                "id": "1234",
                "guid": "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "title": "app",
                "content_url": "http://fake_server/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
                "dashboard_url": "http://fake_server/connect/#/apps/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            }
        )
        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.PATCH,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        # Capture the uploaded bundle to verify it is uploaded unchanged.
        uploaded_bundle = []

        def post_bundle_callback(request, uri, response_headers):
            uploaded_bundle.append(request.body)
            return [200, {"Content-Type": "application/json"}, json.dumps({"id": "FAKE_BUNDLE_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/bundles",
            body=post_bundle_callback,
        )

        deploy_api_invoked = []

        def post_application_deploy_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            assert parsed_request == {"bundle_id": "FAKE_BUNDLE_ID"}
            deploy_api_invoked.append(True)
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            "http://fake_server/__api__/v1/content/f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b/deploy",
            body=post_application_deploy_callback,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        try:
            runner = CliRunner()
            args = apply_common_args(["deploy", "bundle", bundle_path], server="http://fake_server", key="FAKE_API_KEY")
            args.append("--no-verify")
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert "Deployment completed successfully." in caplog.text
            # The bundle was uploaded as-is: the original tarball bytes appear
            # unchanged within the (chunk-encoded) upload body.
            assert len(uploaded_bundle) == 1
            assert original_bundle_bytes in uploaded_bundle[0]
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def _register_deploy_endpoints(self, guid, existing_title, patch_calls, app_mode_ordinal=15, new_name=None):
        # Common Connect endpoints for a deploy targeting content ``guid``, whose
        # title Connect currently reports as ``existing_title``.
        # app_mode_ordinal defaults to AppModes.PYTHON_SHINY (15), matching
        # pyshiny_with_manifest; the bundle test overrides it to
        # AppModes.PYTHON_API (8) to match bundle.tar.gz's manifest.
        # Pass ``new_name`` to also register the two endpoints only brand new
        # content hits: the uniqueness check (GET /v1/content?name=...) and
        # creation (POST /v1/content).
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/server_settings",
            body=json.dumps({"version": "9999.99.99"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/user",
            body=open("tests/testdata/connect-responses/me.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        content_body = json.dumps(
            {
                "id": "1234",
                "guid": guid,
                "title": existing_title,
                "app_mode": app_mode_ordinal,
                "content_url": f"http://fake_server/content/{guid}",
                "dashboard_url": f"http://fake_server/connect/#/apps/{guid}",
            }
        )
        httpretty.register_uri(
            httpretty.GET,
            f"http://fake_server/__api__/v1/content/{guid}",
            body=content_body,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        if new_name:
            httpretty.register_uri(
                httpretty.GET,
                f"http://fake_server/__api__/v1/content?name={new_name}",
                body=json.dumps([]),
                adding_headers={"Content-Type": "application/json"},
                status=200,
            )
            # content_create only ever sends {"name": ...}, so the created
            # content comes back carrying the server-assigned ``existing_title``
            # rather than the caller's derived default.
            httpretty.register_uri(
                httpretty.POST,
                "http://fake_server/__api__/v1/content",
                body=content_body,
                adding_headers={"Content-Type": "application/json"},
                status=200,
            )

        def patch_callback(request, uri, response_headers):
            patch_calls.append(_load_json(request.body))
            return [200, {"Content-Type": "application/json"}, content_body]

        httpretty.register_uri(
            httpretty.PATCH,
            f"http://fake_server/__api__/v1/content/{guid}",
            body=patch_callback,
        )
        httpretty.register_uri(
            httpretty.POST,
            f"http://fake_server/__api__/v1/content/{guid}/bundles",
            body=json.dumps({"id": "FAKE_BUNDLE_ID"}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        deploy_api_invoked = []

        def post_application_deploy_callback(request, uri, response_headers):
            deploy_api_invoked.append(True)
            return [201, {"Content-Type": "application/json"}, json.dumps({"task_id": "FAKE_TASK_ID"})]

        httpretty.register_uri(
            httpretty.POST,
            f"http://fake_server/__api__/v1/content/{guid}/deploy",
            body=post_application_deploy_callback,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://fake_server/__api__/v1/tasks/FAKE_TASK_ID?wait=1",
            body=json.dumps({"output": ["FAKE_OUTPUT"], "last": "FAKE_LAST", "finished": True, "code": 0}),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        return deploy_api_invoked

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_manifest_redeploy_preserves_title(self, caplog):
        # Regression test for #835: redeploying existing content via
        # `deploy manifest --app-id` without `--title` must not PATCH the
        # content's title, even though `title` is pre-resolved to the
        # manifest-derived default ("app5") before RSConnectExecutor is
        # constructed. Under trusted publishing, PATCH /v1/content/{guid} is
        # forbidden outright, so a spurious PATCH here would 403 the whole
        # deploy; under an API key it would silently rename the content.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        guid = "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        patch_calls = []

        try:
            deploy_api_invoked = self._register_deploy_endpoints(guid, "My Curated Title", patch_calls)

            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            args += ["--app-id", guid, "--no-verify"]
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert patch_calls == []
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_manifest_redeploy_with_explicit_title_still_updates(self, caplog):
        # When the user does pass --title, an existing app with a different
        # title should still be updated (the pre-#835-fix behavior, preserved).
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        guid = "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        patch_calls = []

        try:
            deploy_api_invoked = self._register_deploy_endpoints(guid, "My Curated Title", patch_calls)

            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            args += ["--app-id", guid, "--title", "Explicit New Title", "--no-verify"]
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert patch_calls == [{"title": "Explicit New Title"}]
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_bundle_redeploy_preserves_title(self, caplog):
        # Same regression as test_deploy_manifest_redeploy_preserves_title, but
        # for `deploy bundle --app-id`.
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        guid = "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        patch_calls = []
        bundle_path = join("tests", "testdata", "bundle.tar.gz")

        try:
            deploy_api_invoked = self._register_deploy_endpoints(
                guid, "My Curated Title", patch_calls, app_mode_ordinal=8
            )

            runner = CliRunner()
            args = apply_common_args(["deploy", "bundle", bundle_path], server="http://fake_server", key="FAKE_API_KEY")
            args += ["--app-id", guid, "--no-verify"]
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert patch_calls == []
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_manifest_new_content_uses_manifest_derived_title(self, caplog):
        # New content (no --app-id) must still default its title from the
        # manifest ("app5", derived from the entrypoint), not the executor's
        # generic path-based fallback ("manifest").
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        guid = "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        patch_calls = []

        try:
            deploy_api_invoked = self._register_deploy_endpoints(guid, "Untitled", patch_calls, new_name="app5")

            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            args.append("--no-verify")
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
            assert patch_calls == [{"title": "app5"}]
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_manifest_redeploy_with_guid(self, caplog):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        guid = "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b"
        patch_calls = []

        try:
            deploy_api_invoked = self._register_deploy_endpoints(guid, "My Curated Title", patch_calls)

            runner = CliRunner()
            args = apply_common_args(
                ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
                server="http://fake_server",
                key="FAKE_API_KEY",
            )
            args += ["--guid", guid, "--no-verify"]
            with caplog.at_level("INFO"):
                result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
            assert deploy_api_invoked == [True]
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @pytest.mark.parametrize(
        ("extra_args", "message"),
        [
            (["--guid", "1234"], "is not a content GUID"),
            (["--guid", "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b", "--app-id", "other"], "--guid or --app-id"),
            (["--guid", "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b", "--new"], "--new or --guid"),
        ],
    )
    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_guid_usage_errors(self, extra_args, message):
        args = apply_common_args(
            ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
            server="http://fake_server",
            key="FAKE_API_KEY",
        )
        result = CliRunner().invoke(cli, args + extra_args)
        assert result.exit_code == 2, result.output
        assert message in result.output

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_rejects_numeric_app_id_for_connect(self):
        args = apply_common_args(
            ["deploy", "manifest", get_manifest_path("pyshiny_with_manifest", "")],
            server="http://fake_server",
            key="FAKE_API_KEY",
        )
        result = CliRunner().invoke(cli, args + ["--app-id", "1234"])
        assert result.exit_code == 1, result.output
        assert "numeric content IDs are no longer supported" in result.output

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_deploy_rejects_guid_for_shinyapps(self):
        args = [
            "deploy",
            "manifest",
            get_manifest_path("shinyapp"),
            "--account",
            "some-account",
            "--token",
            "someToken",
            "--secret",
            "c29tZVNlY3JldAo=",
            "--guid",
            "f0a1b2c3-d4e5-4f60-8a9b-0c1d2e3f4a5b",
        ]
        # Integration CI exports CONNECT_API_KEY/CONNECT_SERVER, which would trip the
        # Connect-vs-shinyapps option conflict check before the --guid check.
        result = CliRunner().invoke(cli, args, env={"CONNECT_API_KEY": None, "CONNECT_SERVER": None})
        assert result.exit_code == 1, result.output
        assert "--guid applies only to Posit Connect" in result.output

    # noinspection SpellCheckingInspection
    @pytest.mark.skip(reason="Skipping R manifest test (requires R 3.5, docker containers have moved on).")
    def test_deploy_manifest(self):
        target = optional_target(get_manifest_path("shinyapp"))
        runner = CliRunner()
        args = self.create_deploy_args("manifest", target)
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output

    # noinspection SpellCheckingInspection
    @httpretty.activate(verbose=True, allow_net_connect=False)
    @mock.patch("rsconnect.api.webbrowser.open_new")
    def test_deploy_manifest_shinyapps(self, mock_open_browser):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/users/me",
            body=open("tests/testdata/rstudio-responses/get-user.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/applications"
            "?filter=name:like:shinyapp&offset=0&count=100&use_advanced_filters=true",
            body=open("tests/testdata/rstudio-responses/get-applications.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/accounts/",
            body=open("tests/testdata/rstudio-responses/get-accounts.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        def post_application_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"account": 82069, "name": "myapp", "template": "shiny"}
            except AssertionError as e:
                return _error_to_response(e)
            return [
                201,
                {"Content-Type": "application/json"},
                open("tests/testdata/rstudio-responses/application.json").read(),
            ]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/applications/",
            body=post_application_callback,
            status=200,
        )

        def post_application_property_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"value": "private"}
            except AssertionError as e:
                return _error_to_response(e)
            return [
                201,
                {},
                b"",
            ]

        httpretty.register_uri(
            httpretty.PUT,
            "https://api.shinyapps.io/v1/applications/8442/properties/application.visibility",
            body=post_application_property_callback,
            status=200,
        )

        def post_bundle_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            del parsed_request["checksum"]
            del parsed_request["content_length"]
            try:
                assert parsed_request == {
                    "application": 8442,
                    "content_type": "application/x-tar",
                }
            except AssertionError as e:
                return _error_to_response(e)
            return [
                201,
                {"Content-Type": "application/json"},
                open("tests/testdata/rstudio-responses/create-bundle.json").read(),
            ]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/bundles",
            body=post_bundle_callback,
        )

        httpretty.register_uri(
            httpretty.PUT,
            "https://lucid-uploads-staging.s3.amazonaws.com/bundles/application-8442/"
            "6c9ed0d91ee9426687d9ac231d47dc83.tar.gz"
            "?AWSAccessKeyId=theAccessKeyId"
            "&Signature=dGhlU2lnbmF0dXJlCg%3D%3D"
            "&content-md5=D1blMI4qTiI3tgeUOYXwkg%3D%3D"
            "&content-type=application%2Fx-tar"
            "&x-amz-security-token=dGhlVG9rZW4K"
            "&Expires=1656715153",
            body="",
        )

        def post_bundle_status_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"status": "ready"}
            except AssertionError as e:
                return _error_to_response(e)
            return [303, {"Location": "https://api.shinyapps.io/v1/bundles/12640"}, ""]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/bundles/12640/status",
            body=post_bundle_status_callback,
        )

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/bundles/12640",
            body=open("tests/testdata/rstudio-responses/get-accounts.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        def post_deploy_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"bundle": 12640, "rebuild": False}
            except AssertionError as e:
                return _error_to_response(e)
            return [
                303,
                {"Location": "https://api.shinyapps.io/v1/tasks/333"},
                open("tests/testdata/rstudio-responses/post-deploy.json").read(),
            ]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/applications/8442/deploy",
            body=post_deploy_callback,
        )

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/tasks/333",
            body=open("tests/testdata/rstudio-responses/get-task.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        runner = CliRunner()
        args = [
            "deploy",
            "manifest",
            get_manifest_path("shinyapp"),
            "--account",
            "some-account",
            "--token",
            "someToken",
            "--secret",
            "c29tZVNlY3JldAo=",
            "--title",
            "myApp",
            "--visibility",
            "private",
        ]
        try:
            result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    @httpretty.activate(verbose=True, allow_net_connect=False)
    @mock.patch("rsconnect.api.webbrowser.open_new")
    def test_redeploy_manifest_shinyapps(self, mock_open_browser):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/users/me",
            body=open("tests/testdata/rstudio-responses/get-user.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/applications"
            "?filter=name:like:shinyapp&offset=0&count=100&use_advanced_filters=true",
            body=open("tests/testdata/rstudio-responses/get-applications.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/accounts/",
            body=open("tests/testdata/rstudio-responses/get-accounts.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/applications/8442",
            body=open("tests/testdata/rstudio-responses/application.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        def post_application_property_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"value": "private"}
            except AssertionError as e:
                return _error_to_response(e)
            return [
                201,
                {},
                b"",
            ]

        httpretty.register_uri(
            httpretty.PUT,
            "https://api.shinyapps.io/v1/applications/8442/properties/application.visibility",
            body=post_application_property_callback,
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        def post_bundle_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            del parsed_request["checksum"]
            del parsed_request["content_length"]
            try:
                assert parsed_request == {
                    "application": 8442,
                    "content_type": "application/x-tar",
                }
            except AssertionError as e:
                return _error_to_response(e)
            return [
                201,
                {"Content-Type": "application/json"},
                open("tests/testdata/rstudio-responses/create-bundle.json").read(),
            ]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/bundles",
            body=post_bundle_callback,
        )

        httpretty.register_uri(
            httpretty.PUT,
            "https://lucid-uploads-staging.s3.amazonaws.com/bundles/application-8442/"
            "6c9ed0d91ee9426687d9ac231d47dc83.tar.gz"
            "?AWSAccessKeyId=theAccessKeyId"
            "&Signature=dGhlU2lnbmF0dXJlCg%3D%3D"
            "&content-md5=D1blMI4qTiI3tgeUOYXwkg%3D%3D"
            "&content-type=application%2Fx-tar"
            "&x-amz-security-token=dGhlVG9rZW4K"
            "&Expires=1656715153",
            body="",
        )

        def post_bundle_status_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"status": "ready"}
            except AssertionError as e:
                return _error_to_response(e)
            return [303, {"Location": "https://api.shinyapps.io/v1/bundles/12640"}, ""]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/bundles/12640/status",
            body=post_bundle_status_callback,
        )

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/bundles/12640",
            body=open("tests/testdata/rstudio-responses/get-accounts.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        def post_deploy_callback(request, uri, response_headers):
            parsed_request = _load_json(request.body)
            try:
                assert parsed_request == {"bundle": 12640, "rebuild": False}
            except AssertionError as e:
                return _error_to_response(e)
            return [
                303,
                {"Location": "https://api.shinyapps.io/v1/tasks/333"},
                open("tests/testdata/rstudio-responses/post-deploy.json").read(),
            ]

        httpretty.register_uri(
            httpretty.POST,
            "https://api.shinyapps.io/v1/applications/8442/deploy",
            body=post_deploy_callback,
        )

        httpretty.register_uri(
            httpretty.GET,
            "https://api.shinyapps.io/v1/tasks/333",
            body=open("tests/testdata/rstudio-responses/get-task.json").read(),
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        runner = CliRunner()
        args = [
            "deploy",
            "manifest",
            get_manifest_path("shinyapp"),
            "--account",
            "some-account",
            "--token",
            "someToken",
            "--secret",
            "c29tZVNlY3JldAo=",
            "--title",
            "myApp",
            "--visibility",
            "private",
            "--app-id",
            "8442",
        ]
        try:
            result = runner.invoke(cli, args)
            assert result.exit_code == 0, result.output
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_deploy_api(self):
        require_connect_version("2025.03.0")
        target = optional_target(get_api_path("flask"))
        runner = CliRunner()
        args = self.create_deploy_args("api", target)
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output

    @pytest.mark.parametrize("minor_only", [False, True])
    def test_deploy_api_with_python_override(self, tmp_path, minor_only):
        require_connect_version("2025.03.0")
        client = RSConnectClient(RSConnectServer(require_connect(), require_api_key()))
        installations = client.python_settings()["installations"]
        candidates = []
        for item in installations:
            version = item["version"]
            match = re.fullmatch(r"(3)\.(\d+)\.(\d+)", version)
            if not match or item.get("publishable") is False:
                continue
            major, minor, patch = map(int, match.groups())
            if minor >= 8 and patch > 0:
                candidates.append((major, minor, patch))

        if not candidates:
            pytest.skip("Connect needs a publishable Python >= 3.8 with a nonzero patch")

        major, minor, patch = max(candidates)
        version = f"{major}.{minor}" if minor_only else f"{major}.{minor}.{patch}"

        source = get_api_path("flask")
        (tmp_path / "app.py").write_text(
            "import sys\n"
            "from flask import Flask\n"
            f"assert sys.version_info[:3] == ({major}, {minor}, {patch}), sys.version\n"
            "app = Flask(__name__)\n"
            "@app.route('/ping')\n"
            "def ping():\n"
            "    return 'ok'\n"
        )
        shutil.copy(join(source, "requirements.txt"), tmp_path)
        args = self.create_deploy_args("api", str(tmp_path))
        args.extend(["--entrypoint", "app:app", "--exclude-renv", "--override-python-version", version])
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output

    def test_deploy_api_fail_verify(self):
        target = optional_target(get_api_path("flask-bad"))
        runner = CliRunner()
        args = self.create_deploy_args("api", target)
        args.extend(["-e", "badapp"])
        result = runner.invoke(cli, args)
        assert result.exit_code == 1, result.output

    def test_deploy_api_fail_no_verify(self):
        require_connect_version("2025.03.0")
        target = optional_target(get_api_path("flask-bad"))
        runner = CliRunner()
        args = self.create_deploy_args("api", target)
        args.extend(["--no-verify", "-e", "badapp"])
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output

    @staticmethod
    def _deployed_content_guid(caplog):
        # The deploy flow logs "Direct content URL: <server>/content/<guid>".
        match = re.search(r"/content/([0-9a-fA-F-]+)", caplog.text)
        assert match is not None, "Could not find deployed content URL in:\n" + caplog.text
        return match.group(1)

    def test_deploy_static_content_with_bootstrapped_credential(self, tmp_path, caplog):
        entrypoint = tmp_path / "index.html"
        entrypoint.write_text("<h1>Bootstrap deployment test</h1>", encoding="utf-8")
        args = self.create_deploy_args("html", str(entrypoint))
        with caplog.at_level("INFO"):
            deployed = CliRunner().invoke(cli, args)
        assert deployed.exit_code == 0, deployed.output

        client = RSConnectClient(RSConnectServer(require_connect(), require_api_key()))
        content = client.content_get(self._deployed_content_guid(caplog))
        assert content["owner_guid"] == client.me()["guid"]

    def test_default_deploy_does_not_activate_broken_bundle(self, caplog):
        # #769: the default flow deploys a draft, verifies it, and only then activates
        # it. A broken redeploy must fail AND leave the previously-active (working)
        # bundle serving. Without verify-before-activate, the broken bundle is activated
        # before verification, so the active bundle becomes the broken one.
        # Draft deploys (the activate field) require Connect 2025.06.0+.
        require_connect_version("2025.06.0")
        client = RSConnectClient(RSConnectServer(require_connect(), require_api_key()))
        runner = CliRunner()

        # 1. Deploy a working app. It is verified and becomes the active bundle.
        with caplog.at_level("INFO"):
            good = runner.invoke(cli, self.create_deploy_args("api", get_api_path("flask")))
        assert good.exit_code == 0, good.output
        guid = self._deployed_content_guid(caplog)
        good_bundle_id = client.content_get(guid)["bundle_id"]
        assert good_bundle_id is not None

        # 2. Redeploy a broken app to the SAME content with the default flow.
        bad_args = self.create_deploy_args("api", get_api_path("flask-bad"))
        bad_args.extend(["-e", "badapp", "--app-id", guid])
        bad = runner.invoke(cli, bad_args)

        # The command fails because the draft bundle does not start...
        assert bad.exit_code == 1, bad.output
        # ...and crucially, the active bundle is still the working one.
        assert client.content_get(guid)["bundle_id"] == good_bundle_id

    def test_draft_deploy_verifies_the_draft_not_the_active_bundle(self, caplog):
        # #768: with --draft, verification must target the draft bundle, not the
        # currently-active content. Deploying a broken draft over a working active
        # bundle must fail. Without the fix, --draft verified the still-good active
        # content and reported success.
        # Draft deploys (the activate field) require Connect 2025.06.0+.
        require_connect_version("2025.06.0")
        client = RSConnectClient(RSConnectServer(require_connect(), require_api_key()))
        runner = CliRunner()

        # 1. Deploy a working app; it becomes the active bundle.
        with caplog.at_level("INFO"):
            good = runner.invoke(cli, self.create_deploy_args("api", get_api_path("flask")))
        assert good.exit_code == 0, good.output
        guid = self._deployed_content_guid(caplog)
        good_bundle_id = client.content_get(guid)["bundle_id"]

        # 2. Deploy a broken app as a draft to the same content.
        draft_args = self.create_deploy_args("api", get_api_path("flask-bad"))
        draft_args.extend(["-e", "badapp", "--app-id", guid, "--draft"])
        draft = runner.invoke(cli, draft_args)

        # Verification of the broken draft fails...
        assert draft.exit_code == 1, draft.output
        # ...and the draft was never activated, so the active bundle is unchanged.
        assert client.content_get(guid)["bundle_id"] == good_bundle_id

    def test_add_connect(self):
        connect_server = require_connect()
        api_key = require_api_key()
        runner = CliRunner()
        result = runner.invoke(cli, ["add", "--name", "my-connect", "--server", connect_server, "--api-key", api_key])
        assert result.exit_code == 0, result.output
        assert "OK" in result.output

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_add_shinyapps(self):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        try:
            httpretty.register_uri(
                httpretty.GET,
                "https://api.shinyapps.io/v1/users/me",
                body='{"id": 1000}',
                adding_headers={"Content-Type": "application/json"},
                status=200,
            )

            runner = CliRunner()
            result = runner.invoke(
                cli,
                [
                    "add",
                    "--account",
                    "some-account",
                    "--name",
                    "my-shinyapps",
                    "--token",
                    "someToken",
                    "--secret",
                    "c29tZVNlY3JldAo=",
                ],
            )
            assert result.exit_code == 0, result.output
            assert "shinyapps.io credential" in result.output

        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_add_name_only_missing_server_and_credentials(self):
        """Regression test: `rsconnect add -n x` should produce a validation error, not a TypeError."""
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        try:
            runner = CliRunner()
            result = runner.invoke(
                cli,
                [
                    "add",
                    "--name",
                    "some-name",
                ],
            )
            assert result.exit_code == 1, result.output
            assert "`rsconnect server add` requires" in result.output
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_add_shinyapps_missing_options(self):
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        try:
            runner = CliRunner()
            result = runner.invoke(
                cli,
                [
                    "add",
                    "--name",
                    "my-shinyapps",
                    "--token",
                    "someToken",
                ],
            )
            assert result.exit_code == 1, result.output
            assert (
                "-A/--account, -T/--token, and -S/--secret must all be provided for shinyapps.io. \
See command help for further details."
                in result.output
            )
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_env_management_callback(self):
        ctx = click.Context(cli)

        # env_management is always False when --disable-env-management is True
        ctx.params = {"disable_env_management": True}
        assert env_management_callback(ctx, None, None) is False
        assert env_management_callback(ctx, None, True) is False
        assert env_management_callback(ctx, None, False) is False

        # (env_management == not value) when --disable-env-management is None
        ctx.params = {"disable_env_management": None}
        assert env_management_callback(ctx, None, None) is None
        assert env_management_callback(ctx, None, True) is False
        assert env_management_callback(ctx, None, False) is True


def _bootstrap_args(server: str) -> list[str]:
    return ["bootstrap", "--server", server, "--jwt-keypath", "tests/testdata/jwt/secret.key", "--insecure"]


def _bootstrap_responder(status: int, body: str | bytes, content_type: str, seen_tokens: list[str]):
    """
    Returns an httpretty callback that records the JWT of each request and sends a fixed response.
    """

    def request_callback(request, uri, response_headers):
        scheme, token = request.headers["Authorization"].split(" ")
        assert scheme == "Connect-Bootstrap"
        seen_tokens.append(token)
        return [status, {"Content-Type": content_type}, body]

    return request_callback


_JSON = "application/json"


class TestBootstrap(TestCase):
    def setUp(self):
        self.mock_server = "http://localhost:8080"
        self.mock_uri = "http://localhost:8080/__api__/v1/bootstrap"
        self.jwt_keypath = "tests/testdata/jwt/secret.key"
        self.jwt_env_secret = "MTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU="

        self.default_cli_args = [
            "bootstrap",
            "--server",
            self.mock_server,
            "--jwt-keypath",
            self.jwt_keypath,
            "--insecure",
        ]

    def create_bootstrap_mock_callback(self, status, json_data):

        def request_callback(request, uri, response_headers):
            # verify auth header is sent correctly
            authorization = request.headers.get("Authorization")
            auth_split = authorization.split(" ")
            self.assertEqual(len(auth_split), 2)
            self.assertEqual(auth_split[0], "Connect-Bootstrap")
            self.assertTrue(has_jwt_structure(auth_split[1]))

            # verify uri
            self.assertEqual(uri, self.mock_uri)

            return [status, {"Content-Type": "application/json"}, json.dumps(json_data)]

        return request_callback

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_bootstrap(self):
        """
        Normal initial-admin operation
        """

        callback = self.create_bootstrap_mock_callback(200, {"api_key": "testapikey123"})

        httpretty.register_uri(
            httpretty.POST,
            self.mock_uri,
            body=callback,
        )

        runner = CliRunner()
        result = runner.invoke(cli, self.default_cli_args)

        self.assertEqual(result.exit_code, 0, result.output)

        json_output = json.loads(result.output)
        expected_output = json.loads(open("tests/testdata/initial-admin-responses/success.json").read())
        self.assertEqual(json_output, expected_output)

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_bootstrap_env_var(self):
        """
        Normal initial-admin operation if secret key is configured using an environment variable
        """
        cli_args = [
            "bootstrap",
            "--server",
            self.mock_server,
            "--insecure",
        ]

        callback = self.create_bootstrap_mock_callback(200, {"api_key": "testapikey123"})

        httpretty.register_uri(
            httpretty.POST,
            self.mock_uri,
            body=callback,
        )

        os.environ[SECRET_KEY_ENV] = self.jwt_env_secret

        runner = CliRunner()
        result = runner.invoke(cli, cli_args)

        self.assertEqual(result.exit_code, 0, result.output)

        json_output = json.loads(result.output)
        expected_output = json.loads(open("tests/testdata/initial-admin-responses/success.json").read())
        self.assertEqual(json_output, expected_output)

        del os.environ[SECRET_KEY_ENV]

    def test_bootstrap_help(self):
        """
        Help parameter should complete without erroring
        """

        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--help"])
        self.assertEqual(result.exit_code, 0, result.output)

    def test_boostrap_invalid_jwt_path(self):
        """
        Fail reasonably if jwt does not exist at provided path
        """

        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--server", "http://host:port", "--jwt-keypath", "this/is/invalid"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertGreater(result.output.find("Error: Keypath does not exist."), -1)

    def test_bootstrap_invalid_server(self):
        """
        Fail reasonably if server URL is formatted incorrectly
        """

        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--server", "123.some.ip.address", "--jwt-keypath", self.jwt_keypath])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertGreater(
            result.output.find("Error: Server URL expected to begin with transfer protocol (ex. http/https).\n"), -1
        )

    def test_boostrap_missing_jwt_option(self):
        """
        If jwt keyfile is not specified, it needs to be set using an environment variable
        """
        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--server", "http://a_server"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertGreater(
            result.output.find("Error: Must specify secret key using either a keyfile or environment variable.\n"), -1
        )

    def test_bootstrap_conflicting_jwt_option(self):
        """
        If jwt keyfile is specified, it cannot also be set using an environment variable
        """

        os.environ[SECRET_KEY_ENV] = "a_value"
        runner = CliRunner()
        result = runner.invoke(cli, self.default_cli_args)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertGreater(
            result.output.find("Error: Cannot specify secret key using both a keyfile and environment variable."), -1
        )

        del os.environ[SECRET_KEY_ENV]

    def test_bootstrap_invalid_env_secret_key(self):
        """
        If jwt env variable is specified, it needs to be a valid base64-encoded value
        """

        os.environ[SECRET_KEY_ENV] = "a_value"
        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--server", "http://a_server"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertGreater(
            result.output.find(
                "Error: Unable to decode base64 data from environment variable: CONNECT_BOOTSTRAP_SECRETKEY\n"
            ),
            -1,
        )

        del os.environ[SECRET_KEY_ENV]

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_bootstrap_raw_output(self):
        """
        Verify we can get the API key as raw output
        """

        expected_api_key = "apikey123"
        callback = self.create_bootstrap_mock_callback(200, {"api_key": expected_api_key})

        httpretty.register_uri(
            httpretty.POST,
            self.mock_uri,
            body=callback,
        )

        runner = CliRunner()
        result = runner.invoke(cli, self.default_cli_args + ["--raw"])

        self.assertEqual(result.exit_code, 0, result.output)

        self.assertEqual(result.output, expected_api_key + "\n")

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_boostrap_raw_output_nonsuccess(self):
        """
        Verify behavior on non-200 response
        """

        callback = self.create_bootstrap_mock_callback(500, {})

        httpretty.register_uri(httpretty.POST, self.mock_uri, body=callback)

        runner = CliRunner(mix_stderr=False)
        result = runner.invoke(cli, self.default_cli_args + ["--raw"])

        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "Error: Bootstrap failed with HTTP 500. Unexpected response status.\n")


UNEXPECTED_BODY = (
    "Error: Bootstrap failed. The server returned an unexpected response body (expected a JSON object with api_key).\n"
)


class TestBootstrapFailure:
    """
    `rsconnect bootstrap` exits 1 and prints only the error when it does not get an API key.
    """

    SERVER = "http://localhost:8080"
    ENDPOINT = "http://localhost:8080/__api__/v1/bootstrap"

    @pytest.mark.parametrize(
        "status, body, content_type, expected_stderr",
        [
            pytest.param(
                401, "{}", _JSON, "Error: Bootstrap failed with HTTP 401. JWT authorization failed.\n", id="401"
            ),
            pytest.param(
                403,
                "{}",
                _JSON,
                "Error: Bootstrap failed with HTTP 403. Unable to provision initial admin. "
                "Please check status of Connect database.\n",
                id="403",
            ),
            pytest.param(
                404,
                "{}",
                _JSON,
                "Error: Bootstrap failed with HTTP 404. Bootstrap endpoint not found. "
                "Check the server address and Connect configuration.\n",
                id="404",
            ),
            pytest.param(
                500, "{}", _JSON, "Error: Bootstrap failed with HTTP 500. Unexpected response status.\n", id="500"
            ),
            pytest.param(
                500,
                b"\xff",
                _JSON,
                "Error: Bootstrap failed with HTTP 500. Unexpected response status.\n",
                id="500-invalid-utf8",
            ),
            pytest.param(
                500,
                json.dumps({"api_key": "leaked-key-456"}),
                _JSON,
                "Error: Bootstrap failed with HTTP 500. Unexpected response status.\n",
                id="500-with-api-key",
            ),
            pytest.param(
                201,
                json.dumps({"api_key": "leaked-key-201"}),
                _JSON,
                "Error: Bootstrap failed with HTTP 201. Unexpected response status.\n",
                id="201-with-api-key",
            ),
            pytest.param(
                201, "", _JSON, "Error: Bootstrap failed with HTTP 201. Unexpected response status.\n", id="201-no-body"
            ),
            pytest.param(
                204, "", "text/plain", "Error: Bootstrap failed with HTTP 204. Unexpected response status.\n", id="204"
            ),
            pytest.param(
                200,
                "{}",
                _JSON,
                "Error: Connect returned a successful HTTP response but no API key.\n",
                id="200-no-api-key",
            ),
            pytest.param(
                200,
                json.dumps({"api_key": ""}),
                _JSON,
                "Error: Connect returned a successful HTTP response but no API key.\n",
                id="200-empty-api-key",
            ),
            pytest.param(
                200,
                json.dumps({"api_key": 123}),
                _JSON,
                "Error: Connect returned a non-string value for api_key.\n",
                id="200-non-string-api-key",
            ),
            pytest.param(200, "<html><body>Connect</body></html>", "text/html", UNEXPECTED_BODY, id="200-html-body"),
            pytest.param(200, b'{"api_key": "\xff"}', _JSON, UNEXPECTED_BODY, id="200-invalid-utf8"),
            pytest.param(200, "[]", _JSON, UNEXPECTED_BODY, id="200-json-list"),
            pytest.param(200, json.dumps("abc"), _JSON, UNEXPECTED_BODY, id="200-json-string"),
            pytest.param(200, "123", _JSON, UNEXPECTED_BODY, id="200-json-number"),
        ],
    )
    def test_response_without_api_key_exits_1(self, status, body, content_type, expected_stderr):
        seen_tokens: list[str] = []

        with httpretty.enabled(allow_net_connect=False):
            httpretty.register_uri(
                httpretty.POST, self.ENDPOINT, body=_bootstrap_responder(status, body, content_type, seen_tokens)
            )
            result = CliRunner(mix_stderr=False).invoke(cli, _bootstrap_args(self.SERVER))

        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert result.stderr == expected_stderr
        assert len(seen_tokens) == 1, "bootstrap should send one authenticated request"
        for token in seen_tokens:
            assert token not in result.stdout
            assert token not in result.stderr

    @pytest.mark.parametrize(
        "status, body, secrets",
        [
            pytest.param(500, "{}", (), id="500"),
            pytest.param(200, json.dumps({"api_key": "abc123"}), (), id="200"),
            pytest.param(200, json.dumps("unexpected-secret"), ("unexpected-secret",), id="bare-secret"),
            pytest.param(201, json.dumps({"api_key": "leaked-key-201"}), ("leaked-key-201",), id="201-with-api-key"),
        ],
    )
    def test_verbose_output_does_not_include_jwt(self, status, body, secrets, caplog):
        caplog.set_level(logging.DEBUG)
        seen_tokens: list[str] = []

        with httpretty.enabled(allow_net_connect=False):
            httpretty.register_uri(
                httpretty.POST, self.ENDPOINT, body=_bootstrap_responder(status, body, _JSON, seen_tokens)
            )
            result = CliRunner(mix_stderr=False).invoke(cli, _bootstrap_args(self.SERVER) + ["-vv"])

        # httpretty logs each raw request at DEBUG, so only rsconnect records are checked here.
        rsconnect_log = "\n".join(
            record.getMessage() for record in caplog.records if record.name.startswith("rsconnect")
        )
        assert len(seen_tokens) == 1, "bootstrap should send one authenticated request"
        for token in seen_tokens:
            assert token not in result.stdout
            assert token not in result.stderr
            assert token not in rsconnect_log
        for secret in secrets:
            assert secret not in result.stdout
            assert secret not in result.stderr
            assert secret not in rsconnect_log

    def test_connection_refused_exits_1(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        # The listener is closed, so nothing accepts the connection.
        server = f"http://127.0.0.1:{port}"
        result = CliRunner(mix_stderr=False).invoke(cli, _bootstrap_args(server))

        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert (
            result.stderr == "Error: The bootstrap server refused the connection. "
            "Check the server address and that Connect is running.\n"
        )


class TestDeployNodeJS:
    def test_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["deploy", "nodejs", "--help"])
        assert result.exit_code == 0
        assert "Node.js application" in result.output
        assert "--entrypoint" in result.output
        assert "--node" in result.output
        assert "--exclude" in result.output
        assert "--disable-env-management-node" in result.output

    def test_missing_directory(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["deploy", "nodejs", "/nonexistent/path"])
        assert result.exit_code != 0

    def test_no_package_json(self, tmp_path):
        (tmp_path / "app.js").write_text("// app")
        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["deploy", "nodejs", "-s", "https://connect.example.com", "-k", "fakekey", str(tmp_path)],
        )
        assert result.exit_code == 1
        assert "package.json" in result.output

    def test_bad_entrypoint(self, tmp_path):
        (tmp_path / "package.json").write_text('{"dependencies":{}}')
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "deploy",
                "nodejs",
                "-s",
                "https://connect.example.com",
                "-k",
                "fakekey",
                "-e",
                "nonexistent.js",
                str(tmp_path),
            ],
        )
        assert result.exit_code == 1
        assert "does not exist" in result.output


@pytest.mark.parametrize(
    ("command", "filename"),
    [
        (["write-manifest", "notebook"], "nb.ipynb"),
        (["deploy", "notebook"], "nb.ipynb"),
        (["deploy", "quarto"], "doc.qmd"),
    ],
)
@pytest.mark.parametrize("path_kind", ["bare", "relative", "absolute"])
@pytest.mark.parametrize("requirements_file", [None, "custom.txt"])
def test_missing_requirements_reports_content_directory(
    tmp_path, monkeypatch, command, filename, path_kind, requirements_file
):
    monkeypatch.chdir(tmp_path)
    content_dir = tmp_path if path_kind == "bare" else tmp_path / "content"
    content_dir.mkdir(exist_ok=True)
    content = content_dir / filename
    content.write_text('{"cells":[],"metadata":{},"nbformat":4,"nbformat_minor":5}')
    path = str(content) if path_kind == "absolute" else str(content.relative_to(tmp_path))
    expected_directory = str(content_dir) if path_kind == "absolute" else os.path.dirname(path) or "."

    requirements_option = ["--requirements-file", requirements_file] if requirements_file else []
    with (
        mock.patch("rsconnect.main.which_quarto", return_value="quarto"),
        mock.patch("rsconnect.main.quarto_inspect", return_value={"engines": ["jupyter"]}),
    ):
        result = CliRunner().invoke(cli, [*command, *requirements_option, path])

    assert result.exit_code == 1
    expected_file = requirements_file or "requirements.txt"
    assert f"The requirements file '{expected_file}' does not exist in '{expected_directory}'." in result.output


@pytest.mark.parametrize(
    ("command", "filename"),
    [
        (["write-manifest", "notebook"], "nb.ipynb"),
        (["write-manifest", "quarto"], "doc.qmd"),
        (["deploy", "notebook"], "nb.ipynb"),
        (["deploy", "quarto"], "doc.qmd"),
    ],
)
@pytest.mark.parametrize("prefix", ["", "./"])
def test_document_commands_export_uv_lock_for_bare_and_relative_paths(tmp_path, monkeypatch, command, filename, prefix):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.0.0'\n")
    (tmp_path / filename).write_text('{"cells":[],"metadata":{},"nbformat":4,"nbformat_minor":5}')
    subprocess.run([sys.executable, "-m", "uv", "lock", "--offline"], check=True)

    with (
        mock.patch("rsconnect.main.which_quarto", return_value="quarto"),
        mock.patch("rsconnect.main.quarto_inspect", return_value={"engines": ["jupyter"]}),
        mock.patch(
            "rsconnect.main.RSConnectExecutor", side_effect=RSConnectException("deployment reached")
        ) as executor,
    ):
        result = CliRunner().invoke(cli, [*command, "-r", "uv.lock", "--exclude-renv", prefix + filename])

    if command[0] == "deploy":
        assert "deployment reached" in result.output
        executor.assert_called_once()
    else:
        assert result.exit_code == 0, result.output
        assert (tmp_path / "manifest.json").exists()
        assert (tmp_path / "requirements.txt.lock").exists()


@pytest.mark.parametrize("command", ["notebook", "voila", "quarto", "api", "pyproject"])
@pytest.mark.parametrize("requirements_file", ["uv.lock", "requirements.txt.lock", "custom.txt"])
def test_write_manifest_requirements_overwrite(tmp_path, monkeypatch, command, requirements_file):
    monkeypatch.chdir(tmp_path)
    filename = {"notebook": "nb.ipynb", "voila": "nb.ipynb", "quarto": "doc.qmd"}.get(command, "app.py")
    (tmp_path / filename).write_text('{"cells":[],"metadata":{},"nbformat":4,"nbformat_minor":5}')
    generated = requirements_file == "uv.lock"
    project = "[project]\nname='demo'\nversion='0.0.0'\n"
    if command == "pyproject":
        project += '\n[tool.rsconnect]\napp_mode = "python-api"\nentrypoint = "app:app"\n'
    (tmp_path / "pyproject.toml").write_text(project)
    if generated:
        subprocess.run([sys.executable, "-m", "uv", "lock", "--offline"], check=True)
        lock = tmp_path / "uv.lock"
        lock.write_text(
            lock.read_text()
            + '\ndependencies = [{name = "example"}]\n'
            + '\n[[package]]\nname = "example"\nversion = "1.0"\n'
            + 'source = { registry = "https://pypi.org/simple" }\n'
        )
    else:
        supplied_contents = b"# Publisher requirements\r\nexample==1.0\r\n"
        (tmp_path / requirements_file).write_bytes(supplied_contents)

    args = ["write-manifest", command, "-r", requirements_file, "." if filename == "app.py" else filename]
    runner = CliRunner()
    with (
        mock.patch("rsconnect.main.which_quarto", return_value="quarto"),
        mock.patch("rsconnect.main.quarto_inspect", return_value={"engines": ["jupyter"]}),
    ):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        manifest_path = tmp_path / "manifest.json"
        original_manifest = manifest_path.read_bytes()
        output = tmp_path / ("requirements.txt.lock" if generated else requirements_file)
        original_contents = output.read_bytes()
        if generated:
            assert b"example==1.0" in original_contents
            lock.write_text(lock.read_text().replace('version = "1.0"', 'version = "2.0"'))

        result = runner.invoke(cli, args)
        assert result.exit_code != 0
        assert "Use --overwrite" in result.output
        assert manifest_path.read_bytes() == original_manifest
        assert output.read_bytes() == original_contents

        for _ in range(2):
            result = runner.invoke(cli, [*args, "--overwrite"])
            assert result.exit_code == 0, result.output
            manifest = json.loads(manifest_path.read_bytes())
            package_file = manifest["python"]["package_manager"]["package_file"]
            assert package_file == output.name
            contents = (tmp_path / package_file).read_bytes()
            assert manifest["files"][package_file]["checksum"] == hashlib.md5(contents).hexdigest()
            if generated:
                assert b"example==2.0" in contents
            else:
                assert contents == supplied_contents


class TestWriteManifestNodeJS:
    def test_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "nodejs", "--help"])
        assert result.exit_code == 0
        assert "Node.js application" in result.output
        assert "--entrypoint" in result.output
        assert "--node" in result.output
        assert "--overwrite" in result.output

    def test_missing_directory(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "nodejs", "/nonexistent/path"])
        assert result.exit_code != 0

    def test_no_package_json(self, tmp_path):
        (tmp_path / "app.js").write_text("// app")
        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "nodejs", str(tmp_path)])
        assert result.exit_code == 1
        assert "package.json" in result.output


class TestWriteManifestFramework:
    @pytest.mark.parametrize(
        "version, expected_requirement, matching, nonmatching",
        [
            ("3.11", "==3.11.*", "3.11.15", "3.12.0"),
            ("3.11.0", "==3.11.0", "3.11.0", "3.11.15"),
            ("3.11.15", "==3.11.15", "3.11.15", "3.11.14"),
        ],
    )
    def test_override_python_version(self, tmp_path, version, expected_requirement, matching, nonmatching):
        (tmp_path / "app.py").write_text("app = object()\n")
        (tmp_path / "requirements.txt").write_text("flask\n")

        result = CliRunner().invoke(
            cli,
            [
                "write-manifest",
                "api",
                "--entrypoint",
                "app:app",
                "--exclude-renv",
                "--override-python-version",
                version,
                str(tmp_path),
            ],
        )
        assert result.exit_code == 0, result.output

        manifest = json.loads((tmp_path / "manifest.json").read_text())
        expected_version = ".".join(str(part) for part in sys.version_info[:3]) if version == "3.11" else version
        assert manifest["python"]["version"] == expected_version
        requirement = manifest["environment"]["python"]["requires"]
        assert requirement == expected_requirement
        assert matching in SpecifierSet(requirement)
        assert nonmatching not in SpecifierSet(requirement)

    def test_invalid_python_override_is_rejected(self, tmp_path):
        result = CliRunner().invoke(cli, ["write-manifest", "api", "--override-python-version", "3", str(tmp_path)])
        assert result.exit_code != 0
        assert "expected major.minor or major.minor.patch" in result.output
        assert not (tmp_path / "manifest.json").exists()

    def test_dangling_symlink_reports_clear_error(self, tmp_path):
        (tmp_path / "app.py").write_text("app = object()\n")
        (tmp_path / "requirements.txt").write_text("flask\n")
        link = tmp_path / "data.csv"
        try:
            link.symlink_to("missing-target")
        except OSError:
            pytest.skip("symlinks are unavailable")

        result = CliRunner().invoke(cli, ["write-manifest", "api", str(tmp_path)])

        assert result.exit_code == 1
        assert str(link) in result.output
        assert "dangling symlink" in result.output
        assert "Traceback" not in result.output
        assert "Internal error" not in result.output

    def test_malformed_pyproject_with_requirements_file(self, tmp_path):
        (tmp_path / "app.py").write_text("app = object()\n")
        (tmp_path / "requirements.txt").write_text("flask\n")
        (tmp_path / "pyproject.toml").write_text('[project\nname = "x"\n')

        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "api", str(tmp_path)])

        assert result.exit_code == 1
        assert "Error: Error reading pyproject.toml:" in result.output
        assert "line 1" in result.output
        assert "Traceback" not in result.output
        assert "Internal error" not in result.output
        assert not (tmp_path / "manifest.json").exists()

    @pytest.mark.parametrize("existing_requirements", [False, True])
    def test_force_generate_requirements(self, tmp_path, existing_requirements):
        (tmp_path / "app.py").write_text("app = object()\n")
        requirements = tmp_path / "requirements.txt"
        if existing_requirements:
            requirements.write_text("old-package==1.0\n")

        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "api", "-g", str(tmp_path)])
        assert result.exit_code == 0, result.output

        manifest = json.loads((tmp_path / "manifest.json").read_text())
        assert requirements.read_text().startswith("# requirements.txt generated by rsconnect-python")
        assert manifest["files"]["requirements.txt"]["checksum"] == file_checksum(requirements)

    @pytest.mark.parametrize("path_kind", ["relative", "absolute", "normalized"])
    def test_explicit_requirements_file(self, tmp_path, path_kind):
        (tmp_path / "app.py").write_text("app = object()\n")
        (tmp_path / "dependencies").mkdir()
        requirements = tmp_path / "dependencies" / "custom-requirements.txt"
        requirements.write_text("example-package==1.0\n")
        relative_path = os.path.join("dependencies", requirements.name)
        requirement_paths = {
            "relative": relative_path,
            "absolute": str(requirements),
            "normalized": os.path.join("dependencies", "..", relative_path),
        }

        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "api", "-r", requirement_paths[path_kind], str(tmp_path)])
        assert result.exit_code == 0, result.output

        manifest = json.loads((tmp_path / "manifest.json").read_text())
        assert requirements.read_text() == "example-package==1.0\n"
        assert manifest["python"]["package_manager"]["package_file"] == relative_path
        assert manifest["files"][relative_path]["checksum"] == file_checksum(requirements)
        assert set(manifest["files"]) == {"app.py", relative_path}
        assert f"{relative_path} already exists and will not be overwritten" in result.output

    @pytest.mark.parametrize("path_kind", ["absolute", "relative", "symlink"])
    def test_requirements_file_outside_project_is_rejected(self, tmp_path, path_kind):
        project = tmp_path / "project"
        project.mkdir()
        (project / "app.py").write_text("app = object()\n")
        outside = tmp_path / "requirements.txt"
        outside.write_text("example-package==1.0\n")
        if path_kind == "symlink":
            (project / "linked.txt").symlink_to(outside)
        requirement_paths = {
            "absolute": str(outside),
            "relative": os.path.join("..", outside.name),
            "symlink": "linked.txt",
        }

        result = CliRunner().invoke(cli, ["write-manifest", "api", "-r", requirement_paths[path_kind], str(project)])

        assert result.exit_code != 0
        assert "outside of the deployment directory" in result.output
        assert not (project / "manifest.json").exists()

    @pytest.mark.parametrize(
        "dependencies",
        [
            "['flask', 3, {a = 'b'}]",
            "[3]",
            "[{a = 'b'}]",
            "['flask']",
        ],
    )
    def test_pyproject_requirements_file(self, tmp_path, dependencies):
        (tmp_path / "app.py").write_text("app = object()\n")
        (tmp_path / "pyproject.toml").write_text(f"[project]\ndependencies = {dependencies}\n")

        result = CliRunner().invoke(cli, ["write-manifest", "api", "-r", "pyproject.toml", str(tmp_path)])
        requirements = tmp_path / "requirements.txt"
        if dependencies == "['flask']":
            assert result.exit_code == 0, result.output
            assert requirements.read_text().endswith("\nflask\n")
        else:
            assert result.exit_code != 0
            assert "Invalid project.dependencies in pyproject.toml: expected a list of strings" in result.output
            assert not requirements.exists()


class TestWriteManifestExcludeRenv:
    def test_exclude_renv_omits_r_dependencies(self, tmp_path):
        # A valid renv.lock is present but --exclude-renv must keep R dependencies
        # (the manifest "platform"/"packages" keys) out of the manifest entirely.
        content = tmp_path / "fastapi"
        shutil.copytree(get_api_path("stock-api-fastapi", ""), str(content))
        (content / "renv.lock").write_text(
            json.dumps(
                {
                    "R": {
                        "Version": "4.3.1",
                        "Repositories": [{"Name": "CRAN", "URL": "https://cloud.r-project.org"}],
                    },
                    "Packages": {
                        "R6": {"Package": "R6", "Version": "2.5.1", "Source": "Repository", "Repository": "CRAN"},
                    },
                }
            )
        )

        runner = CliRunner()
        result = runner.invoke(
            cli, ["write-manifest", "fastapi", str(content), "--entrypoint", "main", "--exclude-renv"]
        )
        assert result.exit_code == 0, result.output

        manifest = json.loads((content / "manifest.json").read_text())
        assert "platform" not in manifest
        assert "packages" not in manifest


class TestWriteManifestCRLF:
    def test_checksum_matches_crlf_requirements_file(self, tmp_path):
        (tmp_path / "app.py").write_text("from shiny import App\n")
        (tmp_path / "requirements.txt").write_bytes(b"shiny==1.0.0\r\nnumpy\r\n")

        runner = CliRunner()
        result = runner.invoke(cli, ["write-manifest", "shiny", str(tmp_path)])
        assert result.exit_code == 0, result.output

        manifest = json.loads((tmp_path / "manifest.json").read_text())
        assert manifest["files"]["requirements.txt"]["checksum"] == file_checksum(tmp_path / "requirements.txt")


class TestDefaultServer:
    def test_list_shows_default_marker(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        store.set("s2", "http://s2.local", api_key="key2")

        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0, result.output
        assert "[default]" in result.output
        assert "s1" in result.output

    def test_list_no_default_marker(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")

        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0, result.output
        assert "[default]" not in result.output

    def test_remove_default_shows_note(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        store.set("s2", "http://s2.local", api_key="key2")

        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["remove", "--name", "s1"])
        assert result.exit_code == 0, result.output
        assert "was the default" in result.output

    def test_remove_non_default_no_note(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        store.set("s2", "http://s2.local", api_key="key2")

        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["remove", "--name", "s2"])
        assert result.exit_code == 0, result.output
        assert "was the default" not in result.output

    @httpretty.activate(verbose=True, allow_net_connect=False)
    def test_add_set_default(self, tmp_path):
        from rsconnect.metadata import ServerStore

        httpretty.register_uri(
            httpretty.GET,
            "http://connect.local/__api__/server_settings",
            body='{"version": "2024.01.0"}',
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )
        httpretty.register_uri(
            httpretty.GET,
            "http://connect.local/__api__/v1/user",
            body='{"username": "admin"}',
            adding_headers={"Content-Type": "application/json"},
            status=200,
        )

        store = ServerStore(base_dir=str(tmp_path))
        original_api_key_value = os.environ.pop("CONNECT_API_KEY", None)
        original_server_value = os.environ.pop("CONNECT_SERVER", None)
        try:
            runner = CliRunner()
            with mock.patch("rsconnect.main.server_store", store):
                result = runner.invoke(
                    cli,
                    [
                        "add",
                        "--name",
                        "myserver",
                        "--server",
                        "http://connect.local",
                        "--api-key",
                        "fake-key",
                        "--set-default",
                    ],
                )
            assert result.exit_code == 0, result.output
            assert "is now the default" in result.output
            assert store.get_default() is not None
            assert store.get_default()["name"] == "myserver"
        finally:
            if original_api_key_value:
                os.environ["CONNECT_API_KEY"] = original_api_key_value
            if original_server_value:
                os.environ["CONNECT_SERVER"] = original_server_value

    def test_server_set_default_by_name(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        store.set("s2", "http://s2.local", api_key="key2")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-n", "s2"])
        assert result.exit_code == 0, result.output
        assert 'Server "s2" is now the default.' in result.output
        assert store.get_default()["name"] == "s2"

    def test_server_set_default_by_url_reports_nickname(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-s", "http://s1.local"])
        assert result.exit_code == 0, result.output
        assert 'Server "s1" is now the default.' in result.output
        assert store.get_default()["name"] == "s1"

    def test_server_set_default_unknown_name(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-n", "nope"])
        assert result.exit_code != 0
        assert "does not exist" in result.output

    def test_server_set_default_unknown_url(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-s", "http://absent.local"])
        assert result.exit_code != 0
        assert "was not found" in result.output

    def test_server_set_default_both_options_error(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-n", "s1", "-s", "http://s1.local"])
        assert result.exit_code != 0
        assert "only one of" in result.output

    def test_server_set_default_no_args_shows_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["server", "set-default"])
        assert result.exit_code == 0, result.output
        assert "Usage:" in result.output

    def test_server_set_default_idempotent(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-n", "s1"])
        assert result.exit_code == 0, result.output
        assert 'Server "s1" is now the default.' in result.output
        assert store.get_default()["name"] == "s1"

    def test_server_set_default_shinyapps_entry(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("shiny", "https://api.shinyapps.io", account_name="acct", token="tok", secret="sec")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "set-default", "-n", "shiny"])
        assert result.exit_code == 0, result.output
        assert store.get_default()["name"] == "shiny"

    def test_no_top_level_set_default(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["set-default", "-n", "s1"])
        assert result.exit_code != 0
        assert "No such command" in result.output or "Usage:" in result.output

    def test_set_default_moves_list_marker(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1", set_as_default=True)
        store.set("s2", "http://s2.local", api_key="key2")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            runner.invoke(cli, ["server", "set-default", "-n", "s2"])
            result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0, result.output
        s2_line = next(line for line in result.output.splitlines() if '"s2"' in line)
        assert "[default]" in s2_line


class TestServerGroup:
    def test_server_group_help_lists_subcommands(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["server", "--help"])
        assert result.exit_code == 0, result.output
        for sub in ("add", "list", "remove", "details", "set-default", "bootstrap"):
            assert sub in result.output

    def test_server_bootstrap_alias_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["server", "bootstrap", "--help"])
        assert result.exit_code == 0, result.output
        assert "bootstrap" in result.output

    def test_top_level_bootstrap_still_works(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["bootstrap", "--help"])
        assert result.exit_code == 0, result.output

    def test_server_group_no_args_shows_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["server"])
        assert result.exit_code == 0, result.output
        assert "Usage:" in result.output

    def test_server_list_alias(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["server", "list"])
        assert result.exit_code == 0, result.output
        assert "s1" in result.output

    def test_top_level_list_still_works(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0, result.output
        assert "s1" in result.output

    @staticmethod
    def _command_names(help_output):
        # Click renders each command row with a 2-space indent; wrapped
        # help text is indented further, so match only the command rows.
        section = help_output.split("Commands:", 1)[1]
        return [
            line.strip().split()[0]
            for line in section.splitlines()
            if line.startswith("  ") and not line.startswith("   ") and line.strip()
        ]

    def test_server_aliases_hidden_from_top_level_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0, result.output
        names = self._command_names(result.output)
        assert "server" in names
        for hidden in ("add", "list", "remove", "details", "bootstrap"):
            assert hidden not in names, "%s should be hidden from top-level help" % hidden

    def test_hidden_top_level_alias_still_runs(self, tmp_path):
        from rsconnect.metadata import ServerStore

        store = ServerStore(base_dir=str(tmp_path))
        store.set("s1", "http://s1.local", api_key="key1")
        runner = CliRunner()
        with mock.patch("rsconnect.main.server_store", store):
            result = runner.invoke(cli, ["remove", "--name", "s1"])
        assert result.exit_code == 0, result.output
        assert "Removed" in result.output


class TestDeployGit(TestCase):
    """Tests for deploy git CLI command."""

    def test_deploy_git_help(self):
        """Test that deploy git --help works."""
        runner = CliRunner()
        result = runner.invoke(cli, ["deploy", "git", "--help"])
        assert result.exit_code == 0, result.output
        assert "Deploy content to Posit Connect directly from a remote Git repository" in result.output
        assert "--repository" in result.output
        assert "--branch" in result.output
        assert "--subdirectory" in result.output

    def test_deploy_git_requires_repository(self):
        """Test that --repository is required."""
        runner = CliRunner()
        result = runner.invoke(cli, ["deploy", "git", "-s", "http://example.com", "-k", "key"])
        assert result.exit_code != 0
        assert "Missing option" in result.output or "required" in result.output.lower()

    def test_deploy_git_rejects_new_and_app_id_together(self):
        """Test that --new and --app-id are mutually exclusive."""
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "deploy",
                "git",
                "-s",
                "http://example.com",
                "-k",
                "key",
                "--repository",
                "https://github.com/user/repo",
                "--new",
                "--app-id",
                "some-guid",
            ],
        )
        assert result.exit_code != 0
        assert "mutually exclusive" in result.output.lower()


class TestGenerateGitTitle:
    """Tests for _generate_git_title helper function."""

    def test_simple_repo_url(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo", "")
        assert result == "myrepo"

    def test_repo_url_with_git_suffix(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo.git", "")
        assert result == "myrepo"

    def test_repo_with_subdirectory(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo", "apps/dashboard")
        assert result == "myrepo/apps/dashboard"

    def test_repo_with_subdirectory_leading_slash(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo", "/apps/dashboard/")
        assert result == "myrepo/apps/dashboard"

    def test_repo_with_root_subdirectory(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo", "/")
        assert result == "myrepo"

    def test_repo_url_with_trailing_slash(self):
        from rsconnect.main import _generate_git_title

        result = _generate_git_title("https://github.com/user/myrepo/", "subdir")
        assert result == "myrepo/subdir"


@pytest.fixture
def entrypoint_content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ["doc.qmd", "other.qmd", "nb.ipynb"]:
        (tmp_path / name).write_text("{}")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "doc.qmd").write_text("{}")
    (tmp_path / "sub" / "nb.ipynb").write_text("{}")
    return tmp_path


@pytest.mark.parametrize(
    ("path", "extra_files", "entrypoint", "allow_directory", "expected"),
    [
        pytest.param("doc.qmd", (), None, True, ("doc.qmd", ()), id="document-only"),
        pytest.param("sub", (), None, True, ("sub", ()), id="project-directory"),
        pytest.param(None, (), "doc.qmd", True, ("doc.qmd", ()), id="entrypoint-only"),
        pytest.param(".", (), "doc.qmd", True, ("doc.qmd", ()), id="current-directory"),
        pytest.param("sub", (), "doc.qmd", True, (os.path.join("sub", "doc.qmd"), ()), id="subdirectory"),
        pytest.param("doc.qmd", (), "doc.qmd", True, ("doc.qmd", ()), id="same-document"),
        pytest.param(
            os.path.join("sub", "doc.qmd"), (), "doc.qmd", True, (os.path.join("sub", "doc.qmd"), ()), id="same-in-dir"
        ),
        pytest.param(
            os.path.join("sub", "doc.qmd"),
            (),
            os.path.join("sub", "doc.qmd"),
            True,
            (os.path.join("sub", "doc.qmd"), ()),
            id="same-from-cwd",
        ),
        pytest.param("sub", (), "nb.ipynb", False, (os.path.join("sub", "nb.ipynb"), ()), id="notebook-in-directory"),
        # The first positional is an extra file when it is neither a directory nor the entrypoint.
        pytest.param("other.qmd", (), "doc.qmd", True, ("doc.qmd", ("other.qmd",)), id="first-is-extra"),
        pytest.param(
            "other.qmd", ("nb.ipynb",), "doc.qmd", True, ("doc.qmd", ("other.qmd", "nb.ipynb")), id="all-extra"
        ),
        pytest.param(
            "sub", ("other.qmd",), "doc.qmd", True, (os.path.join("sub", "doc.qmd"), ("other.qmd",)), id="dir"
        ),
    ],
)
def test_resolve_entrypoint_target(entrypoint_content, path, extra_files, entrypoint, allow_directory, expected):
    from rsconnect.main import resolve_entrypoint_target

    assert resolve_entrypoint_target(path, extra_files, entrypoint, "FILE_OR_DIRECTORY", allow_directory) == expected


@pytest.mark.parametrize(
    ("path", "entrypoint", "allow_directory", "message"),
    [
        pytest.param(None, None, True, "Missing argument 'FILE'", id="neither"),
        pytest.param(".", "missing.qmd", True, "The entrypoint 'missing.qmd' does not exist in '.'", id="missing"),
        pytest.param(".", "sub", True, "The entrypoint 'sub' does not exist in '.'", id="entrypoint-is-directory"),
        pytest.param("doc.qmd", "missing.qmd", True, "The entrypoint 'missing.qmd' does not exist in '.'", id="extra"),
        pytest.param("sub", None, False, "'sub' is a directory. Give the document as FILE", id="directory-only"),
    ],
)
def test_resolve_entrypoint_target_errors(entrypoint_content, path, entrypoint, allow_directory, message):
    from rsconnect.main import resolve_entrypoint_target

    with pytest.raises(click.UsageError, match=re.escape(message)):
        resolve_entrypoint_target(path, (), entrypoint, "FILE", allow_directory)


@pytest.mark.parametrize(
    ("command", "document", "reached", "received"),
    [
        pytest.param(["deploy", "quarto"], "doc.qmd", "rsconnect.main.quarto_inspect", 1, id="deploy-quarto"),
        pytest.param(
            ["write-manifest", "quarto"], "doc.qmd", "rsconnect.main.quarto_inspect", 1, id="write-manifest-quarto"
        ),
        pytest.param(
            ["deploy", "notebook", "--static"], "nb.ipynb", "rsconnect.main.RSConnectExecutor", "path", id="deploy-nb"
        ),
        pytest.param(
            ["write-manifest", "notebook"],
            "nb.ipynb",
            "rsconnect.main.validate_file_is_notebook",
            0,
            id="write-manifest-notebook",
        ),
    ],
)
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(["--entrypoint", "{doc}"], "{doc}", id="entrypoint-only"),
        pytest.param(["-e", "{doc}", "sub"], os.path.join("sub", "{doc}"), id="directory-and-entrypoint"),
    ],
)
def test_document_commands_accept_entrypoint(entrypoint_content, command, document, reached, received, args, expected):
    # Regression test for #824: --entrypoint names the document, so callers can pass it to
    # these commands the same way they do to the other deploy commands.
    args = [each.format(doc=document) for each in args]
    with (
        mock.patch("rsconnect.main.which_quarto", return_value="quarto"),
        mock.patch("rsconnect.main.which_python", return_value=sys.executable),
        mock.patch(reached, side_effect=RSConnectException("document reached")) as target,
    ):
        result = CliRunner().invoke(cli, [*command, *args])

    assert "document reached" in result.output, result.output
    call = target.call_args
    actual = call.kwargs[received] if isinstance(received, str) else call.args[received]
    assert actual == expected.format(doc=document)


@pytest.mark.parametrize("command", [["deploy", "notebook"], ["write-manifest", "notebook"]])
def test_notebook_commands_reject_directory_without_entrypoint(entrypoint_content, command):
    result = CliRunner().invoke(cli, [*command, "sub"])

    assert result.exit_code == 2
    assert "'sub' is a directory." in result.output
    assert "Internal error" not in result.output


@pytest.mark.parametrize(
    ("command", "document"),
    [
        (["deploy", "quarto"], "doc.qmd"),
        (["write-manifest", "quarto"], "doc.qmd"),
        (["deploy", "notebook"], "nb.ipynb"),
        (["write-manifest", "notebook"], "nb.ipynb"),
    ],
)
def test_document_commands_report_bad_entrypoint_as_usage_error(entrypoint_content, command, document):
    result = CliRunner().invoke(cli, [*command, "--entrypoint", "missing" + os.path.splitext(document)[1]])

    assert result.exit_code == 2
    assert "does not exist in '.'" in result.output
    assert "Internal error" not in result.output


@pytest.mark.parametrize(
    ("command", "document", "reached"),
    [
        (["deploy", "quarto"], "doc.qmd", "rsconnect.main.validate_extra_files"),
        (["write-manifest", "quarto"], "doc.qmd", "rsconnect.main.quarto_inspect"),
        (["deploy", "notebook"], "nb.ipynb", "rsconnect.main.validate_extra_files"),
        (["write-manifest", "notebook"], "nb.ipynb", "rsconnect.main.validate_file_is_notebook"),
    ],
)
def test_document_commands_take_extra_files_after_entrypoint(entrypoint_content, command, document, reached):
    # With --entrypoint and no path, the positionals are all extra files.
    (entrypoint_content / "extra.txt").write_text("x")
    with (
        mock.patch("rsconnect.main.which_quarto", return_value="quarto"),
        mock.patch("rsconnect.main.validate_extra_files", side_effect=lambda _dir, files: list(files)),
        mock.patch(reached, side_effect=RSConnectException("document reached")) as target,
    ):
        result = CliRunner().invoke(cli, [*command, "--entrypoint", document, "extra.txt"])

    assert "document reached" in result.output, result.output
    if reached.endswith("validate_extra_files"):
        assert target.call_args.args == ("", ("extra.txt",))
    else:
        assert target.call_args.args[-1] == document
