"""
Entrypoint resolution: what each content type runs, and the directory it runs from.

`resolve_entrypoint` is the one place that knows how each content type reads the path and
`--entrypoint` a command was given.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from functools import partial
from mimetypes import guess_type
from os.path import abspath, basename, dirname, exists, isdir, isfile, join
from pathlib import Path
from typing import NamedTuple

import click

from .exception import RSConnectException
from .models import AppMode, AppModes
from .shiny_express import escape_to_var_name, is_express_app

mimetypes.add_type("text/ipynb", ".ipynb")


class ResolvedEntrypoint(NamedTuple):
    directory: str
    """The directory the content is bundled from."""

    entrypoint: str
    """What the content type runs: a `module` or `module:object` reference for Python apps, a file
    relative to `directory` for Node.js, and a path for documents and landing pages. A Quarto project
    is run as a whole, so its entrypoint is its directory."""


def resolve_entrypoint(app_mode: AppMode, path: str | None, entrypoint: str | None = None) -> ResolvedEntrypoint:
    """Resolve the path and `--entrypoint` given to a command, the way `app_mode` content reads them.

    :param app_mode: the content type. Quarto content resolves the same way in either Quarto mode,
        so `AppModes.STATIC_QUARTO` serves before the project has been inspected.
    :param path: the positional path. Only documents may omit it, and only with an entrypoint.
    :param entrypoint: the `--entrypoint` value. Without it, the content type's default applies.
    :raises click.UsageError: for a document that the path and entrypoint do not name.
    :raises RSConnectException: for any other entrypoint that cannot be resolved.
    """
    try:
        resolver = _RESOLVERS[app_mode]
    except KeyError:
        raise RSConnectException(f"{app_mode.desc()} content does not take an entrypoint.") from None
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
    if entrypoint is None or path is None or isdir(path) or _names_document(path, entrypoint):
        return path, extra_files
    return None, (path, *extra_files)


def _require_directory(path: str | None) -> str:
    if path is None:
        raise RSConnectException("A path needs to be provided.")
    return path


# Python apps: the entrypoint is a `module` or `module:object` reference.

re_app_prefix = re.compile(r"^app[-_].+\.py$")
re_app_suffix = re.compile(r".+[-_]app\.py$")


def get_default_entrypoint(directory: str | Path) -> str:
    candidates = ["app", "application", "main", "api"]
    files = set(os.listdir(directory))

    for candidate in candidates:
        filename = candidate + ".py"
        if filename in files:
            return candidate

    # if only one python source file, use it
    python_files = list(filter(lambda s: s.endswith(".py"), files))
    if len(python_files) == 1:
        return python_files[0][:-3]

    # try app-*.py, app_*.py, *-app.py, *_app.py
    app_files = list(filter(lambda s: re_app_prefix.match(s) or re_app_suffix.match(s), python_files))
    if len(app_files) == 1:
        # In these cases, the app should be in the "app" attribute
        return app_files[0][:-3]

    raise RSConnectException(f"Could not determine default entrypoint file in directory '{directory}'")


def validate_entry_point(entry_point: str | None, directory: str) -> str:
    """
    Validates the entry point specified by the user, expanding as necessary.  If the
    user specifies nothing, a module of "app" is assumed.  If the user specifies a
    module only, at runtime the following object names will be tried in order: `app`,
    `application`, `create_app`, and `make_app`.

    :param entry_point: the entry point as specified by the user.
    :return: An entry point, in the form of "module" or "module:app".
    """
    if not entry_point:
        entry_point = get_default_entrypoint(directory)

    parts = entry_point.split(":")

    if len(parts) > 2:
        raise RSConnectException('Entry point is not in "module:object" format.')

    return entry_point


def _resolve_module(path: str | None, entrypoint: str | None) -> ResolvedEntrypoint:
    directory = _require_directory(path)
    return ResolvedEntrypoint(directory, validate_entry_point(entrypoint, directory))


def resolve_shiny_express_entrypoint(entrypoint: str, directory: str) -> str:
    """Rewrite a Shiny entrypoint to its Shiny Express module form when needed.

    Connect runs Shiny Express apps through the ``shiny.express.app:<var>``
    module rather than a plain file, so both ``deploy shiny`` and
    ``deploy pyproject`` must apply this rewrite to deploy a working app.

    Accepts a bare module name (``"app"``) or a filename (``"app.py"``).
    Returns the ``shiny.express.app:<escaped>`` form when the app file is a
    Shiny Express app, otherwise returns ``entrypoint`` unchanged.

    :param str entrypoint: the configured entrypoint, with or without ``.py``.
    :param str directory: directory containing the app file.
    """
    app_file = entrypoint if entrypoint.lower().endswith(".py") else entrypoint + ".py"
    if is_express_app(app_file, directory):
        return "shiny.express.app:" + escape_to_var_name(app_file)
    return entrypoint


# Node.js: the entrypoint is a file in the application directory.


def get_default_node_entrypoint(directory: str | Path) -> str:
    """
    Determine the default entry point for a Node.js application.

    Checks package.json "main" field first, then falls back to common filenames.

    :param directory: the directory containing the Node.js application.
    :return: the entry point filename (e.g., "app.js").
    """
    package_json_path = join(str(directory), "package.json")
    if isfile(package_json_path):
        with open(package_json_path, encoding="utf-8") as f:
            try:
                package_data = json.load(f)
            except json.JSONDecodeError:
                package_data = {}

        # Check "main" field
        main = package_data.get("main")
        if main and isfile(join(str(directory), main)):
            return main

        # Check "scripts.start" for "node <file>" pattern
        start_script = (package_data.get("scripts") or {}).get("start", "")
        match = re.match(r"node\s+(\S+)", start_script)
        if match:
            start_file = match.group(1)
            if isfile(join(str(directory), start_file)):
                return start_file

    # Fall back to common filenames
    files = set(os.listdir(directory))
    for candidate in ["app.js", "index.js", "server.js", "main.js", "app.ts", "index.ts", "server.ts", "main.ts"]:
        if candidate in files:
            return candidate

    raise RSConnectException(f"Could not determine default entrypoint file in directory '{directory}'")


def validate_node_entry_point(entry_point: str | None, directory: str) -> str:
    """
    Validates the entry point for a Node.js application.

    If no entry point is specified, auto-detects from package.json or common filenames.
    Validates that the entry point file exists in the directory.

    :param entry_point: the entry point as specified by the user, or None for auto-detection.
    :param directory: the directory containing the Node.js application.
    :return: the validated entry point filename.
    """
    if not entry_point:
        entry_point = get_default_node_entrypoint(directory)

    entry_path = join(directory, entry_point)
    if not isfile(entry_path):
        raise RSConnectException(f"The entry point file '{entry_point}' does not exist in '{directory}'.")

    return entry_point


def _resolve_node_file(path: str | None, entrypoint: str | None) -> ResolvedEntrypoint:
    directory = _require_directory(path)
    return ResolvedEntrypoint(directory, validate_node_entry_point(entrypoint, directory))


# Documents (Quarto, notebooks): the entrypoint is a document relative to the positional path.


def _names_document(path: str, entrypoint: str) -> bool:
    candidates = [join(dirname(path), entrypoint), entrypoint]
    return any(isfile(each) and os.path.samefile(each, path) for each in candidates)


def _resolve_document(
    path: str | None, entrypoint: str | None, *, argument: str, allow_directory: bool
) -> ResolvedEntrypoint:
    """`DIR --entrypoint doc.qmd` is the same as `DIR/doc.qmd`, and DIR defaults to the current directory.

    :param argument: the positional argument's name in help, for messages.
    :param allow_directory: whether the path may be a directory without an entrypoint.
    """
    if entrypoint is None:
        if path is None:
            raise click.UsageError(f"Missing argument '{argument}'.")
        if not isdir(path):
            return ResolvedEntrypoint(dirname(path), path)
        if not allow_directory:
            raise click.UsageError(
                f"'{path}' is a directory. Give the document as {argument}, or name it with --entrypoint."
            )
        return ResolvedEntrypoint(path, path)

    if path is not None and not isdir(path):
        if not _names_document(path, entrypoint):
            raise click.UsageError(
                f"'{path}' is not the entrypoint '{entrypoint}'. "
                f"Give {argument} as the directory containing the entrypoint, or leave it out."
            )
        return ResolvedEntrypoint(dirname(path), path)

    directory = "." if path is None else path
    document = join(directory, entrypoint)
    if not isfile(document):
        raise click.UsageError(
            f"The entrypoint '{entrypoint}' does not exist in '{directory}'. "
            f"Give --entrypoint as the path of the document relative to {argument}."
        )
    document = os.path.normpath(document)
    return ResolvedEntrypoint(dirname(document), document)


# Landing pages (HTML, Voila): the entrypoint is a file, inferred from the directory when it holds
# only one candidate.

MULTI_NOTEBOOK_EXC_MSG = """
Unable to infer entrypoint.
Multi-notebook deployments need to be specified with the following:
1) A directory as the path
2) Set multi_notebook=True,
    i.e. include --multi-notebook (or -m) in the CLI command.
"""


def infer_entrypoint(path: str, mimetype: str) -> str | None:
    candidates = infer_entrypoint_candidates(path, mimetype)
    return candidates.pop() if len(candidates) == 1 else None


def infer_entrypoint_candidates(path: str, mimetype: str) -> list[str]:
    if not path:
        return []
    if isfile(path):
        return [path]
    if not isdir(path):
        return []

    default_mimetype_entrypoints: defaultdict[str, str] = defaultdict(str)
    default_mimetype_entrypoints["text/html"] = "index.html"

    mimetype_filelist: defaultdict[str | None, list[str]] = defaultdict(list)

    for file in os.listdir(path):
        abs_path = os.path.join(path, file)
        if not isfile(abs_path):
            continue
        file_type = guess_type(file)[0]
        mimetype_filelist[file_type].append(abs_path)
        if file in default_mimetype_entrypoints[mimetype]:
            return [abs_path]
    return mimetype_filelist[mimetype] or []


def guess_deploy_dir(path: str | Path, entrypoint: str | None) -> str:
    if path and not exists(path):
        raise RSConnectException(f"Path {path} does not exist.")
    # The entrypoint is a bare basename meant to be resolved relative to ``path``
    # (the later logic does ``join(abs_path, basename(entrypoint))``). Accept it
    # when it exists relative to the CWD or inside ``path``; only reject when neither.
    if entrypoint and not exists(entrypoint):
        if not (path and isfile(os.path.join(abspath(path), basename(entrypoint)))):
            raise RSConnectException(f"Entrypoint {entrypoint} does not exist.")
    abs_path = abspath(path)
    abs_entrypoint = abspath(entrypoint) if entrypoint else None
    if not path and not entrypoint:
        raise RSConnectException("No path or entrypoint provided.")
    deploy_dir: str
    if path and isfile(path):
        if not entrypoint:
            deploy_dir = dirname(abs_path)
        elif isfile(entrypoint):
            if abs_path == abs_entrypoint:
                deploy_dir = dirname(abs_path)
            else:
                raise RSConnectException("Path and entrypoint need to match if they are both files.")
        elif isdir(entrypoint):
            raise RSConnectException("Entrypoint cannot be a directory while the path is a file.")
        else:
            raise RSConnectException("Entrypoint cannot be a special file.")

    elif path and isdir(path):
        if not entrypoint or not abs_entrypoint:
            deploy_dir = abs_path
        # elif entrypoint and isdir(entrypoint):
        #     raise RSConnectException("Path and entrypoint cannot both be directories.")
        else:
            if isdir(entrypoint):
                raise RSConnectException("Path and entrypoint cannot both be directories.")
            guess_entry_file = os.path.join(abs_path, basename(entrypoint))
            if isfile(guess_entry_file):
                deploy_dir = dirname(guess_entry_file)
            elif isfile(entrypoint):
                deploy_dir = dirname(abs_entrypoint)
            else:
                raise RSConnectException("Can't find entrypoint.")
    elif not path and entrypoint:
        raise RSConnectException("A path needs to be provided.")
    else:
        deploy_dir = abs_path
    return deploy_dir


def abs_entrypoint(path: str | Path, entrypoint: str) -> str | None:
    if isfile(entrypoint):
        return abspath(entrypoint)
    guess_entry_file = os.path.join(abspath(path), basename(entrypoint))
    if isfile(guess_entry_file):
        return guess_entry_file
    return None


def _resolve_landing_file(
    path: str | None, entrypoint: str | None, *, mimetype: str, cannot_infer: str
) -> ResolvedEntrypoint:
    path = _require_directory(path)
    candidates = infer_entrypoint_candidates(abspath(path), mimetype)
    directory = guess_deploy_dir(path, entrypoint)
    if len(candidates) == 1 and not entrypoint:
        return ResolvedEntrypoint(directory, candidates[0])
    if entrypoint is None:
        raise RSConnectException(cannot_infer)
    landing_file = abs_entrypoint(path, entrypoint)
    if landing_file is None:
        raise RSConnectException("Can't find entrypoint.")
    return ResolvedEntrypoint(directory, landing_file)


_Resolver = Callable[[str | None, str | None], ResolvedEntrypoint]

_resolve_quarto = partial(_resolve_document, argument="FILE_OR_DIRECTORY", allow_directory=True)

_RESOLVERS: dict[AppMode, _Resolver] = {
    AppModes.PYTHON_API: _resolve_module,
    AppModes.PYTHON_FASTAPI: _resolve_module,
    AppModes.DASH_APP: _resolve_module,
    AppModes.STREAMLIT_APP: _resolve_module,
    AppModes.BOKEH_APP: _resolve_module,
    AppModes.PYTHON_SHINY: _resolve_module,
    AppModes.PYTHON_GRADIO: _resolve_module,
    AppModes.PYTHON_PANEL: _resolve_module,
    AppModes.NODE_JS: _resolve_node_file,
    AppModes.STATIC_QUARTO: _resolve_quarto,
    AppModes.SHINY_QUARTO: _resolve_quarto,
    AppModes.JUPYTER_NOTEBOOK: partial(_resolve_document, argument="FILE", allow_directory=False),
    AppModes.STATIC: partial(_resolve_landing_file, mimetype="text/html", cannot_infer="No valid entrypoint found."),
    AppModes.JUPYTER_VOILA: partial(_resolve_landing_file, mimetype="text/ipynb", cannot_infer=MULTI_NOTEBOOK_EXC_MSG),
}
