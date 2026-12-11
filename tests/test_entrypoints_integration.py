"""
How a live Connect server reads `--entrypoint` for each Python app mode.

Every test deploys one tiny app and asks it for its output. The bundle holds two apps, `app.py`
and `pkg/app.py`, that answer with different text, so the response shows which file Connect ran.
The tests are skipped unless `CONNECT_SERVER` and `CONNECT_API_KEY` are set.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

import pytest
from click.testing import CliRunner

from rsconnect.api import RSConnectClient, RSConnectServer
from rsconnect.main import cli

from .utils import apply_common_args, optional_ca_data, require_api_key, require_connect, require_connect_version

WSGI = """
def respond(text):
    def wsgi(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [text]
    return wsgi

app = respond(b"{marker}")
alt = respond(b"{marker}-alt")
"""

ASGI = """
def respond(text):
    async def asgi(scope, receive, send):
        if scope["type"] != "http":
            return
        await send({{"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]}})
        await send({{"type": "http.response.body", "body": text}})
    return asgi

app = respond(b"{marker}")
alt = respond(b"{marker}-alt")
"""

SHINY = """
from shiny import App, ui

app = App(ui.page_fluid("{marker}"), None)
alt = App(ui.page_fluid("{marker}-alt"), None)
"""

GRADIO = """
import gradio as gr

app = gr.Blocks(title="{marker}")
alt = gr.Blocks(title="{marker}-alt")
"""

STREAMLIT = """
import streamlit as st

st.write("{marker}")
"""

BOKEH = """
from bokeh.io import curdoc

curdoc().title = "{marker}"
"""

PANEL = """
import panel as pn

pn.pane.Markdown("{marker}").servable(title="{marker}")
"""


# Streamlit serves the same page whatever script it was given, and runs the script only for a
# session. This turns on its HTTP endpoint for starting one.
STREAMLIT_CONFIG = """
[server]
enableAgentApi = true
"""


class Mode(NamedTuple):
    source: str
    requirements: str
    min_version: str = "2025.03.0"
    files: dict[str, str] = {}
    session_path: str | None = None
    """Where to POST to start a session, for a framework that does not run the app on a GET."""


# Connect imports the entrypoint as `module` or `module:object` for these modes.
IMPORT_MODES = {
    "api": Mode(WSGI, ""),
    "dash": Mode(WSGI, ""),
    "fastapi": Mode(ASGI, ""),
    "shiny": Mode(SHINY, "shiny\n"),
    "gradio": Mode(GRADIO, "gradio\n"),
}

# Connect runs the entrypoint as a file for these modes. The minimum versions are the first Connect
# releases that run the current frameworks: Streamlit 1.57 and Bokeh 3.10, which Panel installs too.
FILE_MODES = {
    "streamlit": Mode(
        STREAMLIT,
        "streamlit\n",
        min_version="2026.04.1",
        files={".streamlit/config.toml": STREAMLIT_CONFIG},
        session_path="_stcore/agent/interact",
    ),
    "bokeh": Mode(BOKEH, "bokeh\n", min_version="2026.09.0"),
    "panel": Mode(PANEL, "panel\n", min_version="2026.09.0"),
}

MODES = {**IMPORT_MODES, **FILE_MODES}

# No marker is part of another, or likely to turn up in a framework's own page.
TOP = "ran-top-app"
TOP_ALT = "ran-top-app-alt"
NESTED = "ran-nested-app"
MARKERS = (TOP, TOP_ALT, NESTED)

# What each entrypoint spelling runs, or None when the content must fail to start.
IMPORT_ENTRYPOINTS = {
    "app": TOP,
    "app.py": TOP,
    "app:alt": TOP_ALT,
    "pkg.app": NESTED,
    "missing": None,
}
FILE_ENTRYPOINTS = {
    "app": TOP,
    "app.py": TOP,
    "pkg/app.py": NESTED,
    "app:app": None,
    "missing": None,
}

CASES = [
    pytest.param(alias, entrypoint, expected, id=f"{alias}-{entrypoint}")
    for modes, entrypoints in ((IMPORT_MODES, IMPORT_ENTRYPOINTS), (FILE_MODES, FILE_ENTRYPOINTS))
    for alias in modes
    for entrypoint, expected in entrypoints.items()
]


def write_bundle(directory: Path, mode: Mode) -> None:
    (directory / "pkg").mkdir()
    (directory / "pkg" / "__init__.py").write_text("")
    (directory / "app.py").write_text(mode.source.format(marker=TOP))
    (directory / "pkg" / "app.py").write_text(mode.source.format(marker=NESTED))
    (directory / "requirements.txt").write_text(mode.requirements)
    for name, content in mode.files.items():
        (directory / name).parent.mkdir(exist_ok=True)
        (directory / name).write_text(content)


@pytest.fixture(scope="module")
def server_python() -> str:
    """A Python the server has, so the tests do not depend on the Python that runs them."""
    client = RSConnectClient(RSConnectServer(require_connect(), require_api_key()))
    versions = [
        installation["version"]
        for installation in client.python_settings()["installations"]
        if re.fullmatch(r"\d+\.\d+\.\d+", installation["version"])
    ]
    return max(versions, key=lambda version: tuple(map(int, version.split("."))))


def deploy(alias: str, directory: Path, entrypoint: str, python: str, caplog: pytest.LogCaptureFixture) -> str:
    args = ["deploy", alias]
    apply_common_args(args, server=require_connect(), key=require_api_key(), cacert=optional_ca_data())
    args.extend(["--entrypoint", entrypoint, "--override-python-version", python])
    args.extend(["--no-verify", "--exclude-renv", str(directory)])
    with caplog.at_level("INFO"):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output

    url = re.search(r"Direct content URL: (\S+)", caplog.text)
    assert url is not None, caplog.text
    return url[1].rstrip("/")


def fetch(url: str, data: bytes | None = None) -> tuple[int, str]:
    headers = {"Authorization": f"Key {require_api_key()}", "Content-Type": "application/json"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=180) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def output(url: str, mode: Mode) -> str | None:
    """What the deployed app answers with, or None when Connect could not start it."""
    status, body = fetch(f"{url}/")
    if status >= 500:
        return None
    assert status == 200, body

    if mode.session_path:
        status, body = fetch(f"{url}/{mode.session_path}", b"{}")
        assert status == 200, body
        if json.loads(body)["status"] == "error":
            return None
    return body


@pytest.mark.parametrize("alias, entrypoint, expected", CASES)
def test_connect_runs_the_entrypoint(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    server_python: str,
    alias: str,
    entrypoint: str,
    expected: str | None,
):
    mode = MODES[alias]
    require_connect_version(mode.min_version)
    write_bundle(tmp_path, mode)

    answer = output(deploy(alias, tmp_path, entrypoint, server_python, caplog), mode)

    if expected is None:
        assert answer is None
    else:
        assert answer is not None
        assert [marker for marker in MARKERS if re.search(rf"{marker}(?!-)", answer)] == [expected]
