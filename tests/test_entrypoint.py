import os
import re

import click
import pytest

from rsconnect.entrypoint import MULTI_NOTEBOOK_EXC_MSG, resolve_entrypoint, split_path_argument
from rsconnect.exception import RSConnectException
from rsconnect.models import AppModes

PYTHON_APP_MODES = [
    AppModes.PYTHON_API,
    AppModes.PYTHON_FASTAPI,
    AppModes.DASH_APP,
    AppModes.STREAMLIT_APP,
    AppModes.BOKEH_APP,
    AppModes.PYTHON_SHINY,
    AppModes.PYTHON_GRADIO,
    AppModes.PYTHON_PANEL,
]


@pytest.fixture
def content(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ["doc.qmd", "other.qmd", "nb.ipynb"]:
        (tmp_path / name).write_text("{}")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "doc.qmd").write_text("{}")
    (tmp_path / "sub" / "nb.ipynb").write_text("{}")
    return tmp_path


@pytest.mark.parametrize("app_mode", PYTHON_APP_MODES, ids=str)
def test_python_app_defaults_to_the_conventional_module(tmp_path, app_mode):
    (tmp_path / "main.py").write_text("")
    (tmp_path / "helpers.py").write_text("")

    assert resolve_entrypoint(app_mode, str(tmp_path)) == (str(tmp_path), "main")


def test_python_app_keeps_a_module_object_reference(tmp_path):
    assert resolve_entrypoint(AppModes.PYTHON_FASTAPI, str(tmp_path), "pkg.api:app") == (str(tmp_path), "pkg.api:app")


def test_python_app_rejects_a_malformed_reference(tmp_path):
    with pytest.raises(RSConnectException, match='not in "module:object" format'):
        resolve_entrypoint(AppModes.PYTHON_API, str(tmp_path), "a:b:c")


def test_python_app_without_a_default_module_is_an_error(tmp_path):
    with pytest.raises(RSConnectException, match="Could not determine default entrypoint"):
        resolve_entrypoint(AppModes.PYTHON_API, str(tmp_path))


def test_nodejs_reads_the_default_from_package_json(tmp_path):
    (tmp_path / "package.json").write_text('{"main": "server/start.js"}')
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "start.js").write_text("")

    assert resolve_entrypoint(AppModes.NODE_JS, str(tmp_path)) == (str(tmp_path), "server/start.js")


def test_nodejs_entrypoint_must_be_a_file_in_the_directory(tmp_path):
    with pytest.raises(RSConnectException, match="'missing.js' does not exist"):
        resolve_entrypoint(AppModes.NODE_JS, str(tmp_path), "missing.js")


@pytest.mark.parametrize(
    ("path", "entrypoint", "expected"),
    [
        pytest.param("doc.qmd", None, ("", "doc.qmd"), id="document-only"),
        pytest.param("sub", None, ("sub", "sub"), id="project-directory"),
        pytest.param(None, "doc.qmd", ("", "doc.qmd"), id="entrypoint-only"),
        pytest.param(".", "doc.qmd", ("", "doc.qmd"), id="current-directory"),
        pytest.param("sub", "doc.qmd", ("sub", os.path.join("sub", "doc.qmd")), id="subdirectory"),
        pytest.param(None, os.path.join("sub", "doc.qmd"), ("sub", os.path.join("sub", "doc.qmd")), id="nested"),
        pytest.param("doc.qmd", "doc.qmd", ("", "doc.qmd"), id="same-document"),
        pytest.param(
            os.path.join("sub", "doc.qmd"), "doc.qmd", ("sub", os.path.join("sub", "doc.qmd")), id="same-in-directory"
        ),
        pytest.param(
            os.path.join("sub", "doc.qmd"),
            os.path.join("sub", "doc.qmd"),
            ("sub", os.path.join("sub", "doc.qmd")),
            id="same-from-cwd",
        ),
    ],
)
@pytest.mark.parametrize("app_mode", [AppModes.STATIC_QUARTO, AppModes.SHINY_QUARTO], ids=str)
def test_quarto_document(content, app_mode, path, entrypoint, expected):
    assert resolve_entrypoint(app_mode, path, entrypoint) == expected


@pytest.mark.parametrize(
    ("path", "entrypoint", "message"),
    [
        pytest.param(None, None, "Missing argument 'FILE_OR_DIRECTORY'", id="neither"),
        pytest.param(".", "missing.qmd", "The entrypoint 'missing.qmd' does not exist in '.'", id="missing"),
        pytest.param(".", "sub", "The entrypoint 'sub' does not exist in '.'", id="entrypoint-is-directory"),
        pytest.param("other.qmd", "doc.qmd", "'other.qmd' is not the entrypoint 'doc.qmd'", id="another-document"),
    ],
)
def test_quarto_document_errors(content, path, entrypoint, message):
    with pytest.raises(click.UsageError, match=re.escape(message)):
        resolve_entrypoint(AppModes.STATIC_QUARTO, path, entrypoint)


def test_notebook_in_a_directory(content):
    assert resolve_entrypoint(AppModes.JUPYTER_NOTEBOOK, "sub", "nb.ipynb") == ("sub", os.path.join("sub", "nb.ipynb"))


def test_notebook_directory_needs_an_entrypoint(content):
    with pytest.raises(click.UsageError, match=re.escape("'sub' is a directory. Give the document as FILE")):
        resolve_entrypoint(AppModes.JUPYTER_NOTEBOOK, "sub")


@pytest.mark.parametrize(
    ("app_mode", "name"), [(AppModes.STATIC, "index.html"), (AppModes.JUPYTER_VOILA, "nb.ipynb")], ids=str
)
class TestLandingFile:
    def test_inferred_when_the_directory_has_one_candidate(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")

        assert resolve_entrypoint(app_mode, str(tmp_path)) == (str(tmp_path), str(tmp_path / name))

    def test_named_by_basename_in_the_directory(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")
        (tmp_path / ("other" + os.path.splitext(name)[1])).write_text("")

        assert resolve_entrypoint(app_mode, str(tmp_path), name) == (str(tmp_path), str(tmp_path / name))

    def test_file_path_is_its_own_entrypoint(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")

        assert resolve_entrypoint(app_mode, str(tmp_path / name)) == (str(tmp_path), str(tmp_path / name))

    def test_missing_entrypoint_is_an_error(self, tmp_path, app_mode, name):
        with pytest.raises(RSConnectException, match="Entrypoint missing does not exist"):
            resolve_entrypoint(app_mode, str(tmp_path), "missing")


def test_html_with_several_pages_prefers_index(tmp_path):
    (tmp_path / "about.html").write_text("")
    (tmp_path / "index.html").write_text("")

    assert resolve_entrypoint(AppModes.STATIC, str(tmp_path)) == (str(tmp_path), str(tmp_path / "index.html"))


def test_html_that_cannot_be_inferred_is_an_error(tmp_path):
    (tmp_path / "a.html").write_text("")
    (tmp_path / "b.html").write_text("")

    with pytest.raises(RSConnectException, match="No valid entrypoint found."):
        resolve_entrypoint(AppModes.STATIC, str(tmp_path))


def test_voila_that_cannot_be_inferred_explains_multi_notebook_mode(tmp_path):
    (tmp_path / "a.ipynb").write_text("")
    (tmp_path / "b.ipynb").write_text("")

    with pytest.raises(RSConnectException, match=re.escape(MULTI_NOTEBOOK_EXC_MSG)):
        resolve_entrypoint(AppModes.JUPYTER_VOILA, str(tmp_path))


@pytest.mark.parametrize("app_mode", [AppModes.PYTHON_API, AppModes.NODE_JS, AppModes.STATIC], ids=str)
def test_path_is_required_except_for_documents(app_mode):
    with pytest.raises(RSConnectException, match="A path needs to be provided."):
        resolve_entrypoint(app_mode, None, "app")


def test_content_type_without_an_entrypoint_is_an_error(tmp_path):
    with pytest.raises(RSConnectException, match="TensorFlow Model content does not take an entrypoint."):
        resolve_entrypoint(AppModes.TENSORFLOW, str(tmp_path))


@pytest.mark.parametrize(
    ("path", "extra_files", "entrypoint", "expected"),
    [
        pytest.param("doc.qmd", ("other.qmd",), None, ("doc.qmd", ("other.qmd",)), id="no-entrypoint"),
        pytest.param(None, (), "doc.qmd", (None, ()), id="no-positionals"),
        pytest.param("sub", ("other.qmd",), "doc.qmd", ("sub", ("other.qmd",)), id="directory"),
        pytest.param("doc.qmd", ("other.qmd",), "doc.qmd", ("doc.qmd", ("other.qmd",)), id="entrypoint-itself"),
        pytest.param(os.path.join("sub", "doc.qmd"), (), "doc.qmd", (os.path.join("sub", "doc.qmd"), ()), id="in-dir"),
        pytest.param("other.qmd", (), "doc.qmd", (None, ("other.qmd",)), id="first-is-extra"),
        pytest.param("other.qmd", ("nb.ipynb",), "doc.qmd", (None, ("other.qmd", "nb.ipynb")), id="all-extra"),
        pytest.param("doc.qmd", (), "missing.qmd", (None, ("doc.qmd",)), id="missing-entrypoint"),
    ],
)
def test_split_path_argument(content, path, extra_files, entrypoint, expected):
    assert split_path_argument(path, extra_files, entrypoint) == expected


def test_shiny_express_app_is_not_rewritten(tmp_path):
    # Commands apply resolve_shiny_express_entrypoint as their own step, after inspecting the environment.
    (tmp_path / "app.py").write_text("from shiny.express import ui\n")

    assert resolve_entrypoint(AppModes.PYTHON_SHINY, str(tmp_path)) == (str(tmp_path), "app")
