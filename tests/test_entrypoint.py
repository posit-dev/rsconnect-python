import json
import os
import re

import click
import pytest

from rsconnect import entrypoint as entrypoints
from rsconnect.exception import RSConnectException
from rsconnect.models import AppModes
from rsconnect.shiny_express import escape_to_var_name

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

    assert entrypoints.resolve(app_mode, str(tmp_path)) == (str(tmp_path), "main")


@pytest.mark.parametrize(
    "module", ["app", "application", "main", "api", "app-example", "app_example", "example-app", "example_app"]
)
def test_python_app_default_module_names(tmp_path, module):
    (tmp_path / "helper.py").write_text("")
    (tmp_path / f"{module}.py").write_text("")

    assert entrypoints.resolve(AppModes.PYTHON_API, str(tmp_path)).entrypoint == module


def test_python_app_defaults_to_the_only_module(tmp_path):
    (tmp_path / "onlysource.py").write_text("")

    assert entrypoints.resolve(AppModes.PYTHON_API, str(tmp_path)).entrypoint == "onlysource"


@pytest.mark.parametrize("files", [["one.py", "two.py"], ["app-one.py", "app-two.py"]], ids=["unrelated", "two-apps"])
def test_python_app_without_one_default_module_is_an_error(tmp_path, files):
    for name in files:
        (tmp_path / name).write_text("")

    with pytest.raises(RSConnectException, match="Could not determine default entrypoint"):
        entrypoints.resolve(AppModes.PYTHON_API, str(tmp_path))


@pytest.mark.parametrize("reference", ["app", "app:app", "foo:bar", "pkg.api:app"])
def test_python_app_keeps_the_reference_it_is_given(tmp_path, reference):
    (tmp_path / "helper.py").write_text("")
    (tmp_path / "app.py").write_text("")

    assert entrypoints.resolve(AppModes.PYTHON_FASTAPI, str(tmp_path), reference) == (str(tmp_path), reference)


def test_python_app_rejects_a_malformed_reference(tmp_path):
    (tmp_path / "app.py").write_text("")

    with pytest.raises(RSConnectException, match='not in "module:object" format'):
        entrypoints.resolve(AppModes.PYTHON_API, str(tmp_path), "x:y:z")


@pytest.mark.parametrize(
    ("package", "files", "expected"),
    [
        pytest.param({"main": "server/start.js"}, ["server/start.js", "app.js"], "server/start.js", id="main"),
        pytest.param({"scripts": {"start": "node server.js"}}, ["server.js", "app.js"], "server.js", id="start-script"),
        pytest.param({"main": "gone.js"}, ["index.js"], "index.js", id="main-missing"),
        pytest.param(None, ["index.js"], "index.js", id="common-js"),
        pytest.param(None, ["app.ts"], "app.ts", id="common-ts"),
        pytest.param("not json", ["server.js"], "server.js", id="unreadable-package-json"),
    ],
)
def test_nodejs_default_file(tmp_path, package, files, expected):
    if package is not None:
        (tmp_path / "package.json").write_text(package if isinstance(package, str) else json.dumps(package))
    for name in files:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("")

    assert entrypoints.resolve(AppModes.NODE_JS, str(tmp_path)) == (str(tmp_path), expected)


def test_nodejs_without_a_default_file_is_an_error(tmp_path):
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "utils.js").write_text("")

    with pytest.raises(RSConnectException, match="Could not determine"):
        entrypoints.resolve(AppModes.NODE_JS, str(tmp_path))


def test_nodejs_keeps_the_file_it_is_given(tmp_path):
    (tmp_path / "index.js").write_text("")
    (tmp_path / "worker.js").write_text("")

    assert entrypoints.resolve(AppModes.NODE_JS, str(tmp_path), "worker.js").entrypoint == "worker.js"


def test_nodejs_entrypoint_must_be_a_file_in_the_directory(tmp_path):
    with pytest.raises(RSConnectException, match="'missing.js' does not exist"):
        entrypoints.resolve(AppModes.NODE_JS, str(tmp_path), "missing.js")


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
    assert entrypoints.resolve(app_mode, path, entrypoint) == expected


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
        entrypoints.resolve(AppModes.STATIC_QUARTO, path, entrypoint)


def test_notebook_in_a_directory(content):
    assert entrypoints.resolve(AppModes.JUPYTER_NOTEBOOK, "sub", "nb.ipynb") == ("sub", os.path.join("sub", "nb.ipynb"))


def test_notebook_directory_needs_an_entrypoint(content):
    with pytest.raises(click.UsageError, match=re.escape("'sub' is a directory. Give the document as FILE")):
        entrypoints.resolve(AppModes.JUPYTER_NOTEBOOK, "sub")


@pytest.mark.parametrize(
    ("app_mode", "name"), [(AppModes.STATIC, "index.html"), (AppModes.JUPYTER_VOILA, "nb.ipynb")], ids=str
)
class TestLandingFile:
    def test_inferred_when_the_directory_has_one_candidate(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")

        assert entrypoints.resolve(app_mode, str(tmp_path)) == (str(tmp_path), str(tmp_path / name))

    def test_named_by_basename_in_the_directory(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")
        (tmp_path / ("other" + os.path.splitext(name)[1])).write_text("")

        assert entrypoints.resolve(app_mode, str(tmp_path), name) == (str(tmp_path), str(tmp_path / name))

    def test_file_path_is_its_own_entrypoint(self, tmp_path, app_mode, name):
        (tmp_path / name).write_text("")

        assert entrypoints.resolve(app_mode, str(tmp_path / name)) == (str(tmp_path), str(tmp_path / name))

    def test_missing_entrypoint_is_an_error(self, tmp_path, app_mode, name):
        with pytest.raises(RSConnectException, match="Entrypoint missing does not exist"):
            entrypoints.resolve(app_mode, str(tmp_path), "missing")


def test_html_with_several_pages_prefers_index(tmp_path):
    (tmp_path / "about.html").write_text("")
    (tmp_path / "index.html").write_text("")

    assert entrypoints.resolve(AppModes.STATIC, str(tmp_path)) == (str(tmp_path), str(tmp_path / "index.html"))


def test_html_that_cannot_be_inferred_is_an_error(tmp_path):
    (tmp_path / "a.html").write_text("")
    (tmp_path / "b.html").write_text("")

    with pytest.raises(RSConnectException, match="No valid entrypoint found."):
        entrypoints.resolve(AppModes.STATIC, str(tmp_path))


def test_voila_that_cannot_be_inferred_explains_multi_notebook_mode(tmp_path):
    (tmp_path / "a.ipynb").write_text("")
    (tmp_path / "b.ipynb").write_text("")

    with pytest.raises(RSConnectException, match=re.escape(entrypoints.MULTI_NOTEBOOK_EXC_MSG)):
        entrypoints.resolve(AppModes.JUPYTER_VOILA, str(tmp_path))


@pytest.mark.parametrize("app_mode", [AppModes.PYTHON_API, AppModes.NODE_JS, AppModes.STATIC], ids=str)
def test_path_is_required_except_for_documents(app_mode):
    with pytest.raises(RSConnectException, match="A path needs to be provided."):
        entrypoints.resolve(app_mode, None, "app")


def test_content_type_without_an_entrypoint_is_an_error(tmp_path):
    with pytest.raises(RSConnectException, match="TensorFlow Model content does not take an entrypoint."):
        entrypoints.resolve(AppModes.TENSORFLOW, str(tmp_path))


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
    assert entrypoints.split_path_argument(path, extra_files, entrypoint) == expected


def test_shiny_express_app_is_not_rewritten(tmp_path):
    # Commands apply entrypoints.shiny_express as their own step, after inspecting the environment.
    (tmp_path / "app.py").write_text("from shiny.express import ui\n")

    assert entrypoints.resolve(AppModes.PYTHON_SHINY, str(tmp_path)) == (str(tmp_path), "app")


@pytest.mark.parametrize(
    ("entrypoint", "expected"),
    [
        pytest.param("app", "shiny.express.app:" + escape_to_var_name("app.py"), id="bare-name"),
        pytest.param("app.py", "shiny.express.app:" + escape_to_var_name("app.py"), id="filename"),
    ],
)
def test_shiny_express_rewrites_an_express_app(tmp_path, entrypoint, expected):
    (tmp_path / "app.py").write_text("from shiny.express import ui\n")

    assert entrypoints.shiny_express(entrypoint, str(tmp_path)) == expected


def test_shiny_express_leaves_a_core_app_unchanged(tmp_path):
    (tmp_path / "app.py").write_text("from shiny import App\n")

    assert entrypoints.shiny_express("app.py", str(tmp_path)) == "app.py"


@pytest.fixture
def notebook_dir(tmp_path, monkeypatch):
    # The working directory is elsewhere, so a bare entrypoint name is only found beside the path.
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    project = tmp_path / "project"
    project.mkdir()
    (project / "nb.ipynb").write_text("{}")
    return project


@pytest.mark.parametrize(
    ("path", "entrypoint"),
    [
        pytest.param("", None, id="directory"),
        pytest.param("nb.ipynb", None, id="file"),
        pytest.param("nb.ipynb", "nb.ipynb", id="file-and-same-file"),
        pytest.param("", "nb.ipynb", id="directory-and-file"),
    ],
)
def test_deploy_dir(notebook_dir, path, entrypoint):
    entrypoint = entrypoint and str(notebook_dir / entrypoint)

    assert entrypoints.deploy_dir(str(notebook_dir / path), entrypoint) == str(notebook_dir)


def test_deploy_dir_finds_a_bare_entrypoint_beside_the_path(notebook_dir):
    assert entrypoints.deploy_dir(str(notebook_dir), "nb.ipynb") == str(notebook_dir)


@pytest.mark.parametrize(
    ("path", "entrypoint", "message"),
    [
        pytest.param("", "", "Path and entrypoint cannot both be directories.", id="both-directories"),
        pytest.param("missing", None, "does not exist.", id="missing-path"),
        pytest.param("", "missing.ipynb", "Entrypoint missing.ipynb does not exist.", id="missing-entrypoint"),
        pytest.param("nb.ipynb", "", "Entrypoint cannot be a directory while the path is a file.", id="file-and-dir"),
    ],
)
def test_deploy_dir_errors(notebook_dir, path, entrypoint, message):
    if entrypoint == "":
        entrypoint = str(notebook_dir)

    with pytest.raises(RSConnectException, match=re.escape(message)):
        entrypoints.deploy_dir(str(notebook_dir / path), entrypoint)
