"""
Entrypoint resolution: what each content type runs, and the directory it runs from.

Import the module as a namespace and call `resolve`. It is the one place that knows how each
content type reads the path and `--entrypoint` a command was given.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
from collections.abc import Callable, Sequence
from functools import partial
from mimetypes import guess_type
from os.path import abspath, basename, dirname, exists, isdir, isfile, join
from pathlib import Path
from typing import Any, NamedTuple

import click

from .exception import RSConnectException
from .models import AppMode, AppModes
from .shiny_express import escape_to_var_name, is_express_app

mimetypes.add_type("text/ipynb", ".ipynb")

MULTI_NOTEBOOK_EXC_MSG = """
Unable to infer entrypoint.
Multi-notebook deployments need to be specified with the following:
1) A directory as the path
2) Set multi_notebook=True,
    i.e. include --multi-notebook (or -m) in the CLI command.
"""


class Resolved(NamedTuple):
    directory: str
    """The directory the content is bundled from."""

    entrypoint: str
    """What the content type runs: the reference or file Connect is given for Python apps, a file
    relative to `directory` for Node.js, and a path for documents and landing pages. A Quarto project
    is run as a whole, so its entrypoint is its directory."""


def resolve(app_mode: AppMode, path: str | None, entrypoint: str | None = None) -> Resolved:
    """Resolve the path and `--entrypoint` given to a command, the way `app_mode` content reads them.

    :param app_mode: the content type. Quarto content resolves the same way in either Quarto mode,
        so `AppModes.STATIC_QUARTO` serves before the project has been inspected.
    :param path: the positional path. Only documents may omit it, and only with an entrypoint.
    :param entrypoint: the `--entrypoint` value. Without it, the content type's default applies.
    :raises click.UsageError: for a document that the path and entrypoint do not name.
    :raises RSConnectException: for any other entrypoint that cannot be resolved.
    """
    resolver = _RESOLVERS.get(app_mode)
    if resolver is None:
        raise RSConnectException(f"{app_mode.desc()} content does not take an entrypoint.")
    return resolver(path, entrypoint)


def split_path_argument(
    path: str | None, extra_files: Sequence[str], entrypoint: str | None
) -> tuple[str | None, tuple[str, ...]]:
    """Undo Click's reading of `deploy quarto -e doc.qmd extra.txt`, where it takes the first extra
    file for the optional path.

    With an entrypoint, the first positional is the path only when it is a directory or the
    entrypoint document itself. Otherwise it is the first extra file and no path was given.
    """
    extra_files = tuple(extra_files)
    if entrypoint is None or path is None or isdir(path) or _is_document(path, entrypoint):
        return path, extra_files
    return None, (path, *extra_files)


def shiny_express(entrypoint: str, directory: str) -> str:
    """Rewrite a Shiny entrypoint to its Shiny Express module form when needed.

    Connect runs Shiny Express apps through the `shiny.express.app:<var>` module rather than a
    plain file, so every command that deploys a Shiny app must apply this rewrite.

    :param entrypoint: a bare module name (`app`) or a filename (`app.py`).
    :param directory: the directory containing the app file.
    :return: `shiny.express.app:<escaped>` for a Shiny Express app, otherwise `entrypoint` unchanged.
    """
    app_file = entrypoint if entrypoint.lower().endswith(".py") else entrypoint + ".py"
    if is_express_app(app_file, directory):
        return "shiny.express.app:" + escape_to_var_name(app_file)
    return entrypoint


def deploy_dir(path: str | Path, entrypoint: str | None) -> str:
    """The absolute directory a landing page is bundled from, given the path and entrypoint as typed.

    :raises RSConnectException: when the path or entrypoint does not exist, or they disagree.
    """
    if path and not exists(path):
        raise RSConnectException(f"Path {path} does not exist.")
    if entrypoint and not exists(entrypoint) and not (path and isfile(_beside(path, entrypoint))):
        raise RSConnectException(f"Entrypoint {entrypoint} does not exist.")
    if not path:
        raise RSConnectException("A path needs to be provided." if entrypoint else "No path or entrypoint provided.")

    absolute = abspath(path)
    if not entrypoint:
        return dirname(absolute) if isfile(path) else absolute
    if isfile(path):
        if isdir(entrypoint):
            raise RSConnectException("Entrypoint cannot be a directory while the path is a file.")
        if not isfile(entrypoint):
            raise RSConnectException("Entrypoint cannot be a special file.")
        if absolute != abspath(entrypoint):
            raise RSConnectException("Path and entrypoint need to match if they are both files.")
        return dirname(absolute)
    if isdir(path):
        if isdir(entrypoint):
            raise RSConnectException("Path and entrypoint cannot both be directories.")
        if isfile(_beside(path, entrypoint)):
            return absolute
        if isfile(entrypoint):
            return dirname(abspath(entrypoint))
        raise RSConnectException("Can't find entrypoint.")
    return absolute


_Resolver = Callable[[str | None, str | None], Resolved]


def _required(path: str | None) -> str:
    if path is None:
        raise RSConnectException("A path needs to be provided.")
    return path


def _in_directory(find: Callable[[str, str | None], str]) -> _Resolver:
    """A resolver for content whose path is always its directory; `find` picks the entrypoint in it."""

    def resolver(path: str | None, entrypoint: str | None) -> Resolved:
        directory = _required(path)
        return Resolved(directory, find(directory, entrypoint))

    return resolver


# Python apps: the entrypoint goes to Connect as given, and Connect reads it differently by app mode.
# API, FastAPI, Dash, Gradio, and Shiny import it as a `module` or `module:object` reference; given
# only a module, Connect tries the objects `app`, `application`, and `demo`, then the factories
# `create_app` and `make_app`. Streamlit, Bokeh, and Panel run it as a file relative to the directory,
# adding `.py` when it is missing, so `module:object` and dotted modules do not work for them.
# The default is a bare module name because that is the one form every mode accepts.

_DEFAULT_MODULES = ("app", "application", "main", "api")
_APP_MODULE = re.compile(r"app[-_].+|.+[-_]app")


def _default_module(directory: str) -> str:
    modules = {name.removesuffix(".py") for name in os.listdir(directory) if name.endswith(".py")}
    app_modules = [module for module in modules if _APP_MODULE.fullmatch(module)]

    for module in _DEFAULT_MODULES:
        if module in modules:
            return module
    if len(modules) == 1:
        return modules.pop()
    if len(app_modules) == 1:
        return app_modules[0]
    raise RSConnectException(f"Could not determine default entrypoint file in directory '{directory}'")


def _module(directory: str, entrypoint: str | None) -> str:
    reference = entrypoint or _default_module(directory)
    if reference.count(":") > 1:
        raise RSConnectException('Entry point is not in "module:object" format.')
    return reference


# Node.js: the entrypoint is a file in the application directory.

_DEFAULT_NODE_FILES = ("app.js", "index.js", "server.js", "main.js", "app.ts", "index.ts", "server.ts", "main.ts")


def _default_node_file(directory: str) -> str:
    package_json = join(directory, "package.json")
    if isfile(package_json):
        try:
            package: dict[str, Any] = json.loads(Path(package_json).read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            package = {}

        main: str | None = package.get("main")
        if main and isfile(join(directory, main)):
            return main

        scripts: dict[str, str] = package.get("scripts") or {}
        start = re.match(r"node\s+(\S+)", scripts.get("start", ""))
        if start and isfile(join(directory, start[1])):
            return start[1]

    files = set(os.listdir(directory))
    for file in _DEFAULT_NODE_FILES:
        if file in files:
            return file
    raise RSConnectException(f"Could not determine default entrypoint file in directory '{directory}'")


def _node_file(directory: str, entrypoint: str | None) -> str:
    file = entrypoint or _default_node_file(directory)
    if not isfile(join(directory, file)):
        raise RSConnectException(f"The entry point file '{file}' does not exist in '{directory}'.")
    return file


# Documents (Quarto, notebooks): the entrypoint is a document relative to the positional path.


def _is_document(path: str, entrypoint: str) -> bool:
    candidates = [join(dirname(path), entrypoint), entrypoint]
    return any(isfile(each) and os.path.samefile(each, path) for each in candidates)


def _document(path: str | None, entrypoint: str | None, *, argument: str, allow_directory: bool) -> Resolved:
    """`DIR --entrypoint doc.qmd` is the same as `DIR/doc.qmd`, and DIR defaults to the current directory.

    :param argument: the positional argument's name in help, for messages.
    :param allow_directory: whether the path may be a directory without an entrypoint.
    """
    if entrypoint is None:
        if path is None:
            raise click.UsageError(f"Missing argument '{argument}'.")
        if isdir(path):
            if allow_directory:
                return Resolved(path, path)
            raise click.UsageError(
                f"'{path}' is a directory. Give the document as {argument}, or name it with --entrypoint."
            )
        document = path
    elif path is None or isdir(path):
        directory = path or "."
        if not isfile(join(directory, entrypoint)):
            raise click.UsageError(
                f"The entrypoint '{entrypoint}' does not exist in '{directory}'. "
                f"Give --entrypoint as the path of the document relative to {argument}."
            )
        document = os.path.normpath(join(directory, entrypoint))
    elif _is_document(path, entrypoint):
        document = path
    else:
        raise click.UsageError(
            f"'{path}' is not the entrypoint '{entrypoint}'. "
            f"Give {argument} as the directory containing the entrypoint, or leave it out."
        )
    return Resolved(dirname(document), document)


# Landing pages (HTML, Voila): the entrypoint is a file, inferred from the directory when it holds
# only one candidate.

_INDEX_FILES = {"text/html": "index.html"}


def _beside(path: str | Path, entrypoint: str) -> str:
    return join(abspath(path), basename(entrypoint))


def _candidates(path: str, mimetype: str) -> list[str]:
    if isfile(path):
        return [path]
    if not isdir(path):
        return []

    index = _INDEX_FILES.get(mimetype, "")
    candidates: list[str] = []
    for name in os.listdir(path):
        file = join(path, name)
        if not isfile(file):
            continue
        if name in index:
            return [file]
        if guess_type(name)[0] == mimetype:
            candidates.append(file)
    return candidates


def _landing_file(path: str | None, entrypoint: str | None, *, mimetype: str, cannot_infer: str) -> Resolved:
    path = _required(path)
    candidates = _candidates(abspath(path), mimetype)
    directory = deploy_dir(path, entrypoint)
    if len(candidates) == 1 and not entrypoint:
        return Resolved(directory, candidates[0])
    if entrypoint is None:
        raise RSConnectException(cannot_infer)

    for file in (entrypoint, _beside(path, entrypoint)):
        if isfile(file):
            return Resolved(directory, abspath(file))
    raise RSConnectException("Can't find entrypoint.")


_PYTHON_APPS = (
    AppModes.PYTHON_API,
    AppModes.PYTHON_FASTAPI,
    AppModes.DASH_APP,
    AppModes.STREAMLIT_APP,
    AppModes.BOKEH_APP,
    AppModes.PYTHON_SHINY,
    AppModes.PYTHON_GRADIO,
    AppModes.PYTHON_PANEL,
)
_QUARTO = (AppModes.STATIC_QUARTO, AppModes.SHINY_QUARTO)

_RESOLVERS: dict[AppMode, _Resolver] = {
    **dict.fromkeys(_PYTHON_APPS, _in_directory(_module)),
    AppModes.NODE_JS: _in_directory(_node_file),
    **dict.fromkeys(_QUARTO, partial(_document, argument="FILE_OR_DIRECTORY", allow_directory=True)),
    AppModes.JUPYTER_NOTEBOOK: partial(_document, argument="FILE", allow_directory=False),
    AppModes.STATIC: partial(_landing_file, mimetype="text/html", cannot_infer="No valid entrypoint found."),
    AppModes.JUPYTER_VOILA: partial(_landing_file, mimetype="text/ipynb", cannot_infer=MULTI_NOTEBOOK_EXC_MSG),
}
