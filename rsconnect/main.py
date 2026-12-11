from __future__ import annotations

import functools
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import traceback
from functools import wraps
from os.path import abspath, dirname, exists, isdir, join
from pathlib import Path
from typing import (
    Any,
    Literal,
    Never,
    ParamSpec,
    TypeVar,
    cast,
)
from collections.abc import Callable, ItemsView, Sequence

import click

from rsconnect.certificates import read_certificate_file

from . import VERSION, api, validation
from . import connect_cloud as connect_cloud_auth  # aliased: `connect_cloud` is a CLI flag name
from .version_check import BackgroundVersionCheck
from .actions import (
    cli_feedback,
    create_quarto_deployment_bundle,
    describe_manifest,
    quarto_inputs_from_inspect,
    quarto_inspect,
    set_verbosity,
    test_api_key,
    test_rstudio_server,
    test_server,
    test_spcs_server,
    validate_quarto_engines,
    which_quarto,
)
from .actions_content import (
    build_add_content,
    build_history,
    build_list_content,
    build_remove_content,
    build_start,
    download_bundle,
    download_lockfile,
    emit_build_log,
    get_content,
    search_content,
)
from .actions_environment import (
    create_environment,
    delete_environment,
    get_environment,
    list_environments,
    update_environment,
)
from .actions_integration import (
    create_oauth_integration,
    delete_oauth_integration,
    get_oauth_integration,
    get_oauth_template,
    list_oauth_integrations,
    list_oauth_templates,
    update_oauth_integration,
)
from .models import EnvironmentInstallation, EnvironmentVolumeMount
from .api import (
    ConnectCloudServer,
    RSConnectClient,
    RSConnectExecutor,
    RSConnectServer,
    SPCSConnectServer,
    server_supports_git_metadata,
)
from .bundle import (
    default_title_from_bundle,
    default_title_from_manifest,
    make_api_bundle,
    make_html_bundle,
    make_manifest_bundle,
    make_nodejs_bundle,
    make_notebook_html_bundle,
    write_nodejs_manifest_json,
    make_notebook_source_bundle,
    make_tensorflow_bundle,
    make_voila_bundle,
    open_bundle,
    read_bundle_app_mode,
    read_manifest_app_mode,
    resolve_shiny_express_entrypoint,
    validate_entry_point,
    validate_extra_files,
    validate_file_is_notebook,
    validate_manifest_file,
    validate_node_entry_point,
    write_api_manifest_json,
    write_environment_file,
    write_notebook_manifest_json,
    write_quarto_manifest_json,
    write_tensorflow_manifest_json,
    write_voila_manifest_json,
)
from .environment_node import NodeEnvironment
from .environment_r import REnvironment
from .environment import Environment, PackageInstaller, fake_module_file_from_directory, which_python
from .exception import RSConnectException
from .git_metadata import detect_git_metadata
from .json_web_token import (
    TokenGenerator,
    parse_client_response,
    produce_bootstrap_output,
    read_secret_key,
    validate_hs256_secret_key,
)
from .log import VERBOSE, LogOutputFormat, logger, warn_user
from .metadata import AppMetadata, AppStore, ServerDataDict, ServerStore
from .models import (
    AppMode,
    AppModes,
    BuildStatus,
    ContentGuidParamType,
    ContentGuidWithBundle,
    ContentGuidWithBundleParamType,
    KeyValueParamType,
    StrippedStringParamType,
    VersionSearchFilter,
    VersionSearchFilterParamType,
)
from .pyproject import (
    InvalidPyprojectConfigError,
    UnsupportedAppModeError,
    resolve_pyproject_deploy_target,
)
from .utils_package import fix_starlette_requirements
from .cli_name import RSConnectCommand, RSConnectOption, RSConnectRootGroup, current_cli_command, cli_command

T = TypeVar("T")
P = ParamSpec("P")

server_store = ServerStore()
future_enabled = False


def cli_exception_handler(func: Callable[P, T]) -> Callable[P, T]:
    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        def failed(err: str) -> Never:
            # In quiet mode, keep stdout reserved for the content URL so that
            # `URL=$(rsconnect deploy ... --quiet)` never captures an error.
            click.secho(str(err), fg="bright_red", err=logger.quiet)
            sys.exit(1)

        try:
            result = func(*args, **kwargs)
        except click.ClickException:
            # Click reports usage errors itself, with the usage line and its own exit code.
            raise
        except RSConnectException as exc:
            failed("Error: " + exc.message)
        except Exception as exc:
            traceback.print_exc()
            failed("Internal error: " + str(exc))
        finally:
            logger.set_in_feedback(False)
        return result

    return wrapper


def requires_connect_server() -> RSConnectException:
    """The error for a command that works only with Posit Connect, naming it the way the user invoked it."""
    return RSConnectException("`%s` requires a Posit Connect server." % current_cli_command())


# Parameters whose values are credentials and must not reach the verbose log.
# Both spellings are listed because callers pass click's underscored parameter
# names, while some pass the dashed option name.
_MASKED_PARAMS = {
    "api_key",
    "api-key",
    "token",
    "secret",
    "client_secret",
    "client-secret",
}


def output_params(
    ctx: click.Context,
    vars: ItemsView[str, object],
):
    logger.log(VERBOSE, "Detected the following inputs:")
    for k, v in vars:
        if k in {"ctx", "verbose", "quiet", "kwargs"}:
            continue
        if v is not None:
            val: object = v
            if k in _MASKED_PARAMS:
                val = "**********"
            elif k == "env_vars" and isinstance(v, dict):
                # The values are sent to the server as secrets; log names only.
                val = "%s (values hidden)" % sorted(cast("dict[str, str]", v))
            sourceName = validation.get_parameter_source_name_from_ctx(k, ctx)
            logger.log(VERBOSE, "    %-18s%s (from %s)", (k + ":"), val, sourceName)


def device_login_args(kind: Literal["connect", "cloud"]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Add resumable login options without changing the blocking command path."""

    def decorate(func: Callable[..., Any]) -> Callable[..., Any]:
        @click.option("--no-wait", is_flag=True, help="Start device login, print approval details as JSON, and exit.")
        @click.option("--finish", is_flag=True, help="Finish a pending device login selected by --name.")
        @click.option(
            "--timeout",
            type=click.IntRange(min=1),
            default=120,
            show_default=True,
            help="Maximum seconds for the entire finish invocation, including account lookup. Requires --finish.",
        )
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            no_wait = kwargs.pop("no_wait", False)
            finish = kwargs.pop("finish", False)
            timeout = kwargs.pop("timeout", 120)
            timeout_supplied = (
                validation.get_parameter_source_name_from_ctx("timeout", click.get_current_context()) == "COMMANDLINE"
            )
            resumable = no_wait or finish
            if resumable or timeout_supplied:
                _set_json_verbosity(kwargs.get("verbose", 0))
            if timeout_supplied and not finish:
                raise RSConnectException("--timeout requires --finish.")
            if not resumable:
                return func(*args, **kwargs)
            if no_wait and finish:
                raise RSConnectException("Specify only one of --no-wait or --finish.")
            logger.log(VERBOSE, "Finishing device authentication." if finish else "Starting device authentication.")
            result = _run_device_login(kind, kwargs, finish, timeout)
            click.echo(json.dumps(result))

        return wrapper

    return decorate


def _set_json_verbosity(verbose: int) -> None:
    """Reserve stdout for JSON while allowing diagnostics on stderr."""
    set_verbosity(0, quiet=True)
    if verbose:
        logger.setLevel(VERBOSE if verbose == 1 else logging.DEBUG)


def output_format_option(help: str) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Add `--format [text|json]` and its `--json` alias, passed on as `output_format`.

    Text is the default. In JSON mode a command prints one JSON document on stdout
    and sends everything else, including errors, to stderr.
    """

    def decorate(func: Callable[..., T]) -> Callable[..., T]:
        @click.option("--json", "json_flag", is_flag=True, help="Same as --format json.")
        @click.option(
            "--format",
            "output_format",
            type=click.Choice(["text", "json"]),
            help=help + "  [default: text]",
        )
        @functools.wraps(func)
        def wrapper(*args: Any, json_flag: bool, output_format: str | None, **kwargs: Any) -> T:
            if json_flag:
                if output_format not in (None, "json"):
                    raise click.UsageError("--json cannot be used with --format %s." % output_format)
                output_format = "json"
                # The verbose input log reads each parameter's source, so credit --json to the command line.
                click.get_current_context().set_parameter_source(
                    "output_format", click.core.ParameterSource.COMMANDLINE
                )
            return func(*args, output_format=output_format or "text", **kwargs)

        return wrapper

    return decorate


def preflight_exception_handler(func: Callable[P, T]) -> Callable[P, T]:
    """Report operational preflight failures separately from incompatibility."""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        try:
            return func(*args, **kwargs)
        except click.UsageError as exc:
            exc.show()
            sys.exit(exc.exit_code)
        except RSConnectException as exc:
            click.echo(
                json.dumps(
                    {
                        "status": "error",
                        "runtime": click.get_current_context().params.get("runtime", "python"),
                        "error": exc.message,
                        "changed_files": [],
                        "warnings": [],
                        "actions": ["Resolve the reported error before retrying preflight."],
                    }
                )
            )
            sys.exit(1)
        finally:
            logger.set_in_feedback(False)

    return wrapper


def _resolve_guid_option(new: bool | None, app_id: str | None, guid: str | None) -> str | None:
    """Fold --guid into the app_id that the deploy plumbing understands."""
    if guid is None:
        return app_id
    if app_id:
        raise click.UsageError("Specify only one of --guid or --app-id.")
    if new:
        raise click.UsageError("Specify only one of --new or --guid.")
    return guid


def _validate_preflight_options(ctx: click.Context) -> None:
    params = ctx.params
    if params["new"] and params["app_id"]:
        raise click.UsageError("Specify only one of --new or --app-id.")
    _resolve_guid_option(params["new"], params["app_id"], params["guid"])
    if params["runtime"] == "nodejs":
        if params["fix"]:
            raise click.UsageError("--fix applies only to Python projects; Node.js metadata is left unchanged.")
        if params["python"]:
            raise click.UsageError("--python applies only to --runtime python.")
    elif params["node"]:
        raise click.UsageError("--node requires --runtime nodejs.")


def _run_device_login(
    kind: Literal["connect", "cloud"], params: dict[str, Any], finish: bool, timeout: int
) -> dict[str, Any]:
    validation.require_posix("Resumable device login")
    from .device_login import finish_login

    name = params.get("name")
    if kind == "cloud" and not (
        params.get("connect_cloud") or connect_cloud_auth.is_connect_cloud_url(params.get("server"))
    ):
        raise RSConnectException("--no-wait and --finish on add require --connect-cloud.")
    if finish:
        if not name:
            raise RSConnectException("--finish requires --name to select the pending login.")
        _validate_device_login_finish(params)
        return finish_login(kind, name, timeout)
    if kind == "connect":
        return _start_connect_device_login(params)
    return _start_cloud_device_login(params)


def _validate_device_login_finish(params: dict[str, Any]) -> None:
    ctx = click.get_current_context()
    start_options = (
        "server_arg",
        "server",
        "account",
        "identity_token",
        "identity_token_file",
        "client_id",
        "client_secret",
        "insecure",
        "cacert",
        "set_default",
        "no_set_default",
        "use_device_code",
        "api_key",
        "snowflake_connection_name",
        "token",
        "secret",
    )
    for option in start_options:
        if params.get(option) and validation.get_parameter_source_name_from_ctx(option, ctx) == "COMMANDLINE":
            raise RSConnectException("--finish uses the saved login options; pass only --name and --timeout.")


def _start_connect_device_login(params: dict[str, Any]) -> dict[str, Any]:
    from urllib.parse import urlparse

    from .device_login import start_connect_login

    if params.get("identity_token") or params.get("identity_token_file"):
        raise RSConnectException("--no-wait cannot be combined with identity token authentication.")
    ctx = click.get_current_context()
    server: str | None = params.get("server")
    positional: str | None = params.get("server_arg")
    if positional and validation.get_parameter_source_name_from_ctx("server", ctx) == "COMMANDLINE":
        raise RSConnectException("You must specify only one of SERVER or -s/--server.")
    server = positional or server
    if not server:
        raise RSConnectException("You must specify the server as a SERVER argument or with -s/--server.")
    ca_data = read_certificate_file(params["cacert"]) if params.get("cacert") else None
    return start_connect_login(
        server,
        params.get("name") or urlparse(server).hostname or server,
        insecure=params["insecure"],
        ca_data=ca_data,
        set_default=not params["no_set_default"],
        client_id=params.get("client_id"),
    )


def _start_cloud_device_login(params: dict[str, Any]) -> dict[str, Any]:
    from .device_login import start_cloud_login

    if params.get("client_id") or params.get("client_secret"):
        raise RSConnectException("--no-wait cannot be combined with client credentials.")
    ctx = click.get_current_context()
    account = validation.effective_connect_cloud_account(ctx, params.get("account"))
    if not account:
        raise RSConnectException("--no-wait requires --account for Posit Connect Cloud.")
    server: str | None = params.get("server")
    validation.validate_connection_options(
        ctx=ctx,
        url=server,
        api_key=params.get("api_key"),
        insecure=params["insecure"],
        cacert=params.get("cacert"),
        account_name=account,
        token=params.get("token"),
        secret=params.get("secret"),
        snowflake_connection_name=params.get("snowflake_connection_name"),
        connect_cloud=params["connect_cloud"],
    )
    from_environment = validation.get_parameter_source_name_from_ctx("server", ctx) == "ENVIRONMENT"
    if not connect_cloud_auth.is_connect_cloud_url(server) or (params.get("connect_cloud") and from_environment):
        server = connect_cloud_auth.SERVER_NAME
    return start_cloud_login(
        account,
        params.get("name") or "cloud",
        url=connect_cloud_auth.resolve_url(server),
        set_default=params["set_default"],
    )


def server_args(func: Callable[P, T]) -> Callable[P, T]:
    @click.option("--name", "-n", help="The nickname of the Posit Connect server to deploy to.")
    @click.option(
        "--server",
        "-s",
        envvar="CONNECT_SERVER",
        help="The URL for the Posit Connect server to deploy to. \
(Also settable via CONNECT_SERVER environment variable.)",
    )
    @click.option(
        "--api-key",
        "-k",
        envvar="CONNECT_API_KEY",
        help="The API key to use to authenticate with Posit Connect. \
(Also settable via CONNECT_API_KEY environment variable.)",
    )
    @click.option(
        "--insecure",
        "-i",
        envvar="CONNECT_INSECURE",
        is_flag=True,
        help="Disable TLS certification/host validation. (Also settable via CONNECT_INSECURE environment variable.)",
    )
    @click.option(
        "--cacert",
        "-c",
        envvar="CONNECT_CA_CERTIFICATE",
        # No exists=True: the certificate only applies once the target is known,
        # and a stale CONNECT_CA_CERTIFICATE must not fail a Posit Connect Cloud
        # deploy at parse time. Non-Cloud targets report an unreadable path when
        # the file is read.
        type=click.Path(file_okay=True, dir_okay=False),
        help="The path to trusted TLS CA certificates. (Also settable via \
CONNECT_CA_CERTIFICATE environment variable.)",
    )
    @click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def spcs_args(func: Callable[P, T]) -> Callable[P, T]:
    @click.option("--snowflake-connection-name", help="The name of the Snowflake connection in the configuration file")
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def quiet_arg(func: Callable[P, T]) -> Callable[P, T]:
    @click.option(
        "--quiet",
        is_flag=True,
        help="Print only the final content URL to stdout. "
        "Warnings and errors still go to stderr. Cannot be combined with -v/--verbose.",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def cloud_shinyapps_args(func: Callable[P, T]) -> Callable[P, T]:
    @click.option(
        "--account",
        "-A",
        envvar=["SHINYAPPS_ACCOUNT"],
        help="The shinyapps.io or Posit Connect Cloud account name. (Also settable via the \
SHINYAPPS_ACCOUNT environment variable for shinyapps.io, or CONNECT_CLOUD_ACCOUNT for \
Posit Connect Cloud; each applies only to its own target.) For Posit Connect Cloud this \
is the account to publish to, and may accompany -n/--name to publish to an account other \
than the one the credential was saved with.",
    )
    @click.option(
        "--token",
        "-T",
        envvar=["SHINYAPPS_TOKEN", "RSCLOUD_TOKEN"],
        help="The shinyapps.io token. (Also settable via \
SHINYAPPS_TOKEN or RSCLOUD_TOKEN environment variables.)",
    )
    @click.option(
        "--secret",
        "-S",
        envvar=["SHINYAPPS_SECRET", "RSCLOUD_SECRET"],
        help="The shinyapps.io token secret. \
(Also settable via SHINYAPPS_SECRET or RSCLOUD_SECRET environment variables.)",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def connect_cloud_args(func: Callable[P, T]) -> Callable[P, T]:
    """Options for Posit Connect Cloud.

    The target is selected either with `--server connect.posit.cloud`, mirroring
    how shinyapps.io is selected with `--server shinyapps.io`, or with the
    equivalent `--connect-cloud` shorthand. The remaining options supply the
    client credentials used for non-interactive login.
    """

    @click.option(
        "--connect-cloud",
        is_flag=True,
        default=False,
        help="Target Posit Connect Cloud. Equivalent to `--server connect.posit.cloud`, \
and takes precedence over a CONNECT_SERVER environment variable.",
    )
    @click.option(
        "--client-id",
        envvar="CONNECT_CLOUD_CLIENT_ID",
        help="The client ID of Posit Connect Cloud client credentials, for non-interactive \
authentication. (Also settable via CONNECT_CLOUD_CLIENT_ID environment variable.)",
    )
    @click.option(
        "--client-secret",
        envvar="CONNECT_CLOUD_CLIENT_SECRET",
        help="The client secret of Posit Connect Cloud client credentials, for non-interactive \
authentication. (Also settable via CONNECT_CLOUD_CLIENT_SECRET environment variable.)",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def connect_cloud_account_arg(func: Callable[P, T]) -> Callable[P, T]:
    """-A/--account for commands that support Posit Connect Cloud but not shinyapps.io.

    Commands supporting both get -A from cloud_shinyapps_args instead; this one
    exists because notebook and quarto cannot take the shinyapps options (-S is
    already `deploy notebook --static`) but still need an account for Connect
    Cloud one-shot deploys.
    """

    @click.option(
        "--account",
        "-A",
        help="The Posit Connect Cloud account to deploy to. (Also settable via the \
CONNECT_CLOUD_ACCOUNT environment variable.) May accompany -n/--name to publish to an \
account other than the one the credential was saved with.",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def visibility_arg(func: Callable[P, T]) -> Callable[P, T]:
    @click.option(
        "--visibility",
        "-V",
        type=click.Choice(["public", "private"]),
        help="The visibility of the content being deployed, public (default) or private. \
(shinyapps.io and Posit Connect Cloud only; on Posit Connect Cloud a redeploy without this \
option leaves the existing visibility alone.)",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def validate_env_vars(ctx: click.Context, param: click.Parameter, all_values: tuple[str, ...]) -> dict[str, str]:
    vars: dict[str, str] = {}

    for s in all_values:
        if not isinstance(s, str):
            raise click.BadParameter(f"environment variable must be a string: '{s}'")

        if "=" in s:
            name, value = s.split("=", 1)
            vars[name] = value
        else:
            # inherited value from the environment
            value = os.environ.get(s)
            if value is None:
                raise click.BadParameter(f"'{s}' not found in the environment")
            vars[s] = value

    return vars


def prepare_deploy_metadata(
    directory: str | None,
    metadata_overrides: tuple[str, ...],
    no_metadata: bool,
    server_version: str | None = None,
) -> dict[str, str] | None:
    """
    Prepare metadata for bundle upload.

    :param directory: Directory to auto-detect git metadata from. Pass None to
        skip auto-detection and send only the CLI overrides (e.g. for bundle
        deployments, where the bundle's location on disk is unrelated to the
        content's source).
    :param metadata_overrides: CLI metadata overrides (key=value pairs)
    :param no_metadata: Flag to disable all metadata
    :param server_version: Optional server version to check support
    :return: Metadata dict or None if metadata should not be sent
    """
    if no_metadata:
        return None

    # Parse CLI metadata overrides
    cli_metadata: dict[str, str] = {}
    force_metadata = False
    if metadata_overrides:
        force_metadata = True
        for item in metadata_overrides:
            if "=" in item:
                key, value = item.split("=", 1)
                if value:  # If value is not empty
                    cli_metadata[key] = value
                else:  # Empty value clears the key
                    cli_metadata[key] = ""

    # Auto-detect git metadata, unless the caller opted out by passing None.
    detected_metadata = detect_git_metadata(directory) if directory is not None else {}

    # Merge: CLI overrides take precedence, then remove empty values
    final_metadata = {**detected_metadata, **cli_metadata}
    final_metadata = {k: v for k, v in final_metadata.items() if v}

    # If no metadata collected, return None
    if not final_metadata:
        return None

    # Check if we should send metadata based on server version
    if force_metadata:
        # If CLI metadata was provided, always send it
        return final_metadata

    # Otherwise, only send if server supports it
    if server_supports_git_metadata(server_version):
        return final_metadata

    return None


def _generate_git_title(repository: str, subdirectory: str) -> str:
    """Generate a title from repository URL and subdirectory.

    :param repository: URL of the git repository
    :param subdirectory: Subdirectory within the repository
    :return: Generated title string
    """
    # Extract repo name from URL (e.g., "https://github.com/user/repo" -> "repo")
    repo_name = repository.rstrip("/").split("/")[-1]
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]

    if subdirectory and subdirectory != "/" and subdirectory.strip("/"):
        return f"{repo_name}/{subdirectory.strip('/')}"
    return repo_name


def metadata_args(func: Callable[P, T]) -> Callable[P, T]:
    """Options controlling git metadata attached to a bundle upload.

    Only meaningful for commands that upload a local bundle. Commands that hand
    Connect a repository to clone (e.g. ``deploy git``) do not upload a bundle,
    so they should not advertise these flags.
    """

    @click.option(
        "--metadata",
        multiple=True,
        help=(
            "Include metadata key-value pair with the bundle upload. "
            "Use format: key=value. May be specified multiple times. "
            "Use key= (empty value) to clear a detected value. "
            "Forces metadata upload even on older servers that don't officially support it. [v2025.12.0+]"
        ),
    )
    @click.option(
        "--no-metadata",
        is_flag=True,
        help="Disable automatic git metadata detection and upload.",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


def publish_args(func: Callable[P, T]) -> Callable[P, T]:
    @click.option(
        "--new",
        "-N",
        is_flag=True,
        help=(
            "Force a new deployment, even if there is saved metadata from a "
            "previous deployment. Cannot be used with --guid or --app-id."
        ),
    )
    @click.option(
        "--guid",
        type=ContentGuidParamType(),
        help="GUID of an existing Connect content item to replace. Cannot be used with --new or --app-id.",
    )
    @click.option(
        "--app-id",
        "-a",
        help=(
            "ID of an existing Connect Cloud or shinyapps.io application to replace. "
            "For Posit Connect, use --guid (--app-id also accepts a Connect content GUID). "
            "Cannot be used with --new."
        ),
    )
    @click.option("--title", "-t", help="Title of the content (default is the same as the filename).")
    @click.option(
        "--environment",
        "-E",
        "env_vars",
        multiple=True,
        callback=validate_env_vars,
        help="Set an environment variable. Specify a value with NAME=VALUE, "
        "or just NAME to use the value from the local environment. "
        "May be specified multiple times. [v1.8.6+]",
    )
    @click.option(
        "--no-verify",
        is_flag=True,
        help=(
            "Don't access the deployed content to verify that it started correctly. "
            "Implies activating the new bundle immediately rather than verifying it first. "
            "Rendered and static content is never verified."
        ),
    )
    @click.option(
        "--draft",
        is_flag=True,
        help=(
            "Deploy the application as a draft and verify it (unless it is rendered or static content), "
            "but do not activate it. "
            "The previous bundle will continue to be served until the draft is published."
        ),
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        guid = cast(str | None, kwargs.pop("guid"))
        kwargs["app_id"] = _resolve_guid_option(
            cast(bool | None, kwargs.get("new")), cast(str | None, kwargs.get("app_id")), guid
        )
        return func(*args, **kwargs)

    return wrapper


def content_args(func: Callable[P, T]) -> Callable[P, T]:
    return publish_args(metadata_args(func))


# This callback handles the "shorthand" --disable-env-management option.
# If the shorthand flag is provided, then it takes precendence over the R and Python flags.
# This callback also inverts the --disable-env-management-r and
# --disable-env-management-py boolean flags if they are provided,
# otherwise returns None. This is so that we can pass the
# non-negative (env_management_r, env_management_py) args to our API functions,
# which is more consistent when writing these values to the manifest.
def env_management_callback(ctx: click.Context, param: click.Parameter, value: bool | None) -> bool | None:
    # eval the shorthand flag if it was provided
    disable_env_management = ctx.params.get("disable_env_management")
    if disable_env_management is not None:
        value = disable_env_management

    # invert value if it is defined.
    if value is not None:
        return not value
    return value


def runtime_environment_args(func: Callable[P, T]) -> Callable[P, T]:
    @click.option(
        "--image",
        "-I",
        help="Target image to be used during content build and execution. "
        "This option is only applicable if the Connect server is configured to use off-host execution.",
    )
    @click.option(
        "--disable-env-management",
        is_flag=True,
        is_eager=True,
        default=None,
        help="Shorthand to disable environment management for both Python and R.",
    )
    @click.option(
        "--disable-env-management-py",
        "env_management_py",
        is_flag=True,
        default=None,
        help="Disable Python environment management for this bundle. "
        "Connect will not create an environment or install packages. An administrator must install the "
        "required packages in the correct Python environment on the Connect server.",
        callback=env_management_callback,
    )
    @click.option(
        "--disable-env-management-r",
        "env_management_r",
        is_flag=True,
        default=None,
        help="Disable R environment management for this bundle. "
        "Connect will not create an environment or install packages. An administrator must install the "
        "required packages in the correct R environment on the Connect server.",
        callback=env_management_callback,
    )
    @click.option(
        "--exclude-renv",
        "exclude_renv",
        is_flag=True,
        default=False,
        help="Skip renv.lock detection. R dependencies will not be added to the manifest, "
        "even when an renv.lock file is present (in the content directory or at RENV_PATHS_LOCKFILE).",
    )
    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs):
        return func(*args, **kwargs)

    return wrapper


class ServerAliasHidingGroup(RSConnectRootGroup):
    """Root command group that omits the server-management commands from the
    top-level ``--help`` listing.

    ``add``, ``list``, ``remove``, and ``details`` are also registered under
    the ``server`` group, which is their advertised home. They remain fully
    invokable at the top level (e.g. ``rsconnect add``) and are still offered
    by shell completion; this only declutters ``rsconnect --help``.
    """

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        aliased = set(server_group.commands)
        original = self.commands
        self.commands = {name: cmd for name, cmd in original.items() if name not in aliased}
        try:
            super().format_commands(ctx, formatter)
        finally:
            self.commands = original


@click.group(cls=ServerAliasHidingGroup, no_args_is_help=True)
@click.option("--future", "-u", is_flag=True, hidden=True, help="Enables future functionality.")
def cli(future: bool):
    """
    This command line tool may be used to deploy various types of content to Posit
    Connect, Posit Connect Cloud, and shinyapps.io.

    The tool supports the notion of a simple nickname that represents the
    information needed to interact with a deployment target.  Use the server add,
    server list, and server remove commands to manage these nicknames.

    The information about an instance of Posit Connect includes its URL, the
    API key needed to authenticate against that instance, a flag that notes whether
    TLS certificate/host verification should be disabled and a path to a trusted CA
    certificate file to use for TLS.  The last two items are only relevant if the
    URL specifies the "https" protocol.

    For shinyapps.io, the auth token, auth secret, server ('shinyapps.io'), and account
    are needed.

    For Posit Connect Cloud, the server ('connect.posit.cloud') and account are needed.
    Credentials come from an interactive browser login, or from client
    credentials (a client ID and secret) for non-interactive use.
    """
    global future_enabled
    future_enabled = future


@cli.command(
    help=(
        "Show the version of the rsconnect-python package.\n\n"
        'With --format json, print an object with the key "version".'
    )
)
@output_format_option("Print the bare version, or a JSON object.")
def version(output_format: str):
    if output_format == "json":
        click.echo(json.dumps({"version": VERSION}, indent=2))
    else:
        click.echo(VERSION)


def _test_server_and_api(server: str, api_key: str, insecure: bool, ca_cert: str | None):
    """
    Test the specified server information to make sure it works.  If so, a
    ConnectServer object is returned with the potentially expanded URL.

    :param server: the server URL, which is allowed to be missing its scheme.
    :param api_key: an optional API key to validate.
    :param insecure: a flag noting whether TLS host/validation should be skipped.
    :param ca_cert: the name of a CA certs file containing certificates to use.
    :return: a tuple containing an appropriate ConnectServer object and the username
    of the user the API key represents (or None, if no key was provided).
    """
    ca_data = None
    if ca_cert:
        ca_data = read_certificate_file(ca_cert)
    me = None

    with cli_feedback("Checking %s" % server):
        real_server, _ = test_server(api.RSConnectServer(server, api_key, insecure, ca_data))

    real_server.api_key = api_key

    if api_key:
        with cli_feedback("Checking API key"):
            me = test_api_key(real_server)

    return real_server, me


def _test_rstudio_creds(server: api.PositServer):
    with cli_feedback(f"Checking {server.remote_name} credential"):
        test_rstudio_server(server)


def _test_spcs_creds(server: SPCSConnectServer):
    with cli_feedback(f"Checking {server.remote_name} credential"):
        test_spcs_server(server)


def _connect_cloud_login(
    account: str,
    client_id: str | None,
    client_secret: str | None,
    url: str | None = None,
) -> api.ConnectCloudServer:
    """Authenticate against Posit Connect Cloud and return the resulting server.

    Uses the OAuth client credentials grant when client credentials are
    supplied, and the interactive device code flow otherwise. The server is built
    before logging in because its URL decides which environment's auth host to
    log in against: an explicitly typed staging API URL must not authenticate
    against production just because CONNECT_CLOUD_ENVIRONMENT is unset.
    """
    server = api.ConnectCloudServer(
        account_name=account,
        client_id=client_id,
        client_secret=client_secret,
        url=url,
    )

    if client_id or client_secret:
        if not (client_id and client_secret):
            raise RSConnectException(
                "Both --client-id and --client-secret are required to authenticate with "
                "Posit Connect Cloud client credentials. Omit both to log in interactively."
            )
        tokens = connect_cloud_auth.login_client_credentials(client_id, client_secret, server.environment)
    else:
        tokens = connect_cloud_auth.login_interactive(server.environment)

    server.access_token = tokens.get("access_token")
    server.refresh_token = tokens.get("refresh_token")

    # A token proves the credentials are good but says nothing about the account
    # name, so check it here rather than letting a typo surface at deploy time.
    with cli_feedback(f"Checking {server.remote_name} account"):
        with api.ConnectCloudClient(server) as client:
            # Keep the id: deploys address the account by id, so they neither pay for
            # this lookup again nor break if the account is renamed.
            server.account_id = client.get_account_by_name(account)["id"]

    return server


@cli.command(
    short_help="Create an initial admin user to bootstrap a Connect instance.",
    help="Creates an initial admin user to bootstrap a Connect instance. Returns the provisioned API key.",
    no_args_is_help=True,
)
@click.option(
    "--server",
    "-s",
    envvar="CONNECT_SERVER",
    required=True,
    help="The URL for the RStudio Connect server. (Also settable via CONNECT_SERVER environment variable.)",
)
@click.option(
    "--insecure",
    "-i",
    envvar="CONNECT_INSECURE",
    is_flag=True,
    help="Disable TLS certification/host validation. (Also settable via CONNECT_INSECURE environment variable.)",
)
@click.option(
    "--cacert",
    "-c",
    envvar="CONNECT_CA_CERTIFICATE",
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    help="The path to trusted TLS CA certificates. (Also settable via CONNECT_CA_CERTIFICATE environment variable.)",
)
@click.option(
    "--jwt-keypath",
    "-j",
    help="The path to the file containing the private key used to sign the JWT.",
)
@click.option("--raw", "-r", is_flag=True, help="Return the API key as raw output rather than a JSON object")
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@cli_exception_handler
def bootstrap(
    server: str,
    insecure: bool,
    cacert: str | None,
    jwt_keypath: str | None,
    raw: bool,
    verbose: int,
):
    set_verbosity(verbose)
    if not server.startswith("http"):
        raise RSConnectException("Server URL expected to begin with transfer protocol (ex. http/https).")

    secret_key = read_secret_key(jwt_keypath)
    validate_hs256_secret_key(secret_key)

    token_generator = TokenGenerator(secret_key)

    bootstrap_token = token_generator.bootstrap()
    logger.debug("Generated JWT:\n" + bootstrap_token)

    logger.debug("Insecure: " + str(insecure))

    ca_data = None
    if cacert:
        ca_data = read_certificate_file(cacert)

    with cli_feedback("", stderr=True):
        connect_server = RSConnectServer(
            server, None, insecure=insecure, ca_data=ca_data, bootstrap_jwt=bootstrap_token
        )
        connect_client = RSConnectClient(connect_server)

        response = connect_client.bootstrap()

        # post-processing on response data
        status, json_data = parse_client_response(response)
        output = produce_bootstrap_output(status, json_data)
        if raw:
            click.echo(output["api_key"])
        else:
            json.dump(output, sys.stdout, indent=2)
            sys.stdout.write("\n")


# noinspection SpellCheckingInspection
@cli.command(
    short_help="Define a nickname for a Posit Connect, Posit Connect Cloud, or shinyapps.io credential.",
    help=(
        "Associate a simple nickname with the information needed to interact with a deployment target. "
        "Specifying an existing nickname will cause its stored information to be replaced by what is given "
        "on the command line. Resumable device login requires the nickname to identify the same target."
    ),
    no_args_is_help=True,
)
@cli_exception_handler
@server_args
@spcs_args
@cloud_shinyapps_args
@connect_cloud_args
@device_login_args("cloud")
@click.option(
    "--set-default",
    is_flag=True,
    default=False,
    help=(
        "Mark this server as the default, used when no target is named on the command "
        "line or in the environment. A directory that has been deployed before "
        "redeploys to its previous target instead."
    ),
)
@click.pass_context
def add(
    ctx: click.Context,
    name: str,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    set_default: bool,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    is_connect_cloud = connect_cloud or connect_cloud_auth.is_connect_cloud_url(server)
    if is_connect_cloud:
        # An exported SHINYAPPS_ACCOUNT must not become the Connect Cloud
        # account to register; only a typed -A or CONNECT_CLOUD_ACCOUNT counts.
        account = validation.effective_connect_cloud_account(ctx, account)

    if not server and not connect_cloud and not any([token, secret, account]):
        raise RSConnectException(
            "`%s` requires -s/--server (for Posit Connect or Posit Connect Cloud), "
            "--connect-cloud, or -A/--account, -T/--token, and -S/--secret (for shinyapps.io)."
            % cli_command("server add")
        )

    validation.validate_connection_options(
        ctx=ctx,
        url=server,
        api_key=api_key,
        insecure=insecure,
        cacert=cacert,
        account_name=account,
        token=token,
        secret=secret,
        snowflake_connection_name=snowflake_connection_name,
        client_id=client_id,
        client_secret=client_secret,
        connect_cloud=connect_cloud,
    )
    # The validation.validate_connection_options() function ensures that certain
    # combinations of arguments are present; the cast() calls inside of the
    # if-statements below merely reflect these validations.

    # --connect-cloud is shorthand for --server connect.posit.cloud. Resolve it now
    # that validation has had a chance to see the original --server. An explicitly
    # typed Connect Cloud API URL is kept, because it pins the environment (staging
    # vs production); anything else — the pseudo-name, no server at all, or any
    # CONNECT_SERVER value when the flag is given, even a Connect Cloud URL for
    # another environment — follows CONNECT_CLOUD_ENVIRONMENT.
    if is_connect_cloud:
        keep_url = connect_cloud_auth.is_connect_cloud_url(server) and not (
            connect_cloud and validation.get_parameter_source_name_from_ctx("server", ctx) == "ENVIRONMENT"
        )
        if not keep_url:
            server = connect_cloud_auth.SERVER_NAME
        server = connect_cloud_auth.resolve_url(server)

    old_server = server_store.get_by_name(name)

    if is_connect_cloud:
        account = cast(str, account)
        cloud_server = _connect_cloud_login(account, client_id, client_secret, url=server)

        # The keyring holds the secrets when there is one, and the entry keeps only
        # the account and client id. servers.json (written 0600) carries them
        # otherwise, for machines with no usable keyring such as CI runners.
        in_keyring = connect_cloud_auth.store_credentials_in_keyring(
            cloud_server.url,
            name,
            cloud_server.access_token,
            cloud_server.refresh_token,
            cloud_server.client_secret,
        )
        server_store.set(
            name,
            cloud_server.url,
            connect_cloud_account_name=cloud_server.account_name,
            connect_cloud_account_id=cloud_server.account_id,
            connect_cloud_client_id=cloud_server.client_id,
            connect_cloud_client_secret=None if in_keyring else cloud_server.client_secret,
            connect_cloud_access_token=None if in_keyring else cloud_server.access_token,
            connect_cloud_refresh_token=None if in_keyring else cloud_server.refresh_token,
            set_as_default=set_default,
        )
        verb = "Updated" if old_server else "Added"
        click.echo(f'{verb} {cloud_server.remote_name} credential "{name}" for account "{account}".')
        if not in_keyring:
            click.secho(
                "Note: keyring not available; credentials stored in local file (chmod 600).",
                fg="yellow",
            )
    elif token:
        server = cast(str, server)
        account = cast(str, account)
        secret = cast(str, secret)
        real_server = api.ShinyappsServer(server, account, token, secret)

        _test_rstudio_creds(real_server)

        server_store.set(
            name,
            real_server.url,
            account_name=real_server.account_name,
            token=real_server.token,
            secret=real_server.secret,
            set_as_default=set_default,
        )
        if old_server:
            click.echo(f'Updated {real_server.remote_name} credential "{name}".')
        else:
            click.echo(f'Added {real_server.remote_name} credential "{name}".')
    else:
        if server and ("snowflakecomputing.app" in server or snowflake_connection_name):
            server = cast(str, server)
            api_key = cast(str, api_key)

            real_server_spcs = api.SPCSConnectServer(server, api_key, snowflake_connection_name)

            _test_spcs_creds(real_server_spcs)

            server_store.set(
                name,
                server,
                api_key=api_key,
                snowflake_connection_name=snowflake_connection_name,
                set_as_default=set_default,
            )
            if old_server:
                click.echo(f'Updated {real_server_spcs.remote_name} credential "{name}".')
            else:
                click.echo(f'Added {real_server_spcs.remote_name} credential "{name}".')

        else:
            server = cast(str, server)
            api_key = cast(str, api_key)
            # If we're in this code path
            # Server must be pingable and the API key must work to be added.
            real_server_rsc, _ = _test_server_and_api(server, api_key, insecure, cacert)

            server_store.set(
                name,
                real_server_rsc.url,
                api_key=real_server_rsc.api_key,
                insecure=real_server_rsc.insecure,
                ca_data=real_server_rsc.ca_data,
                set_as_default=set_default,
            )

            if old_server:
                click.echo('Updated Connect server "%s" with URL %s' % (name, real_server_rsc.url))
            else:
                click.echo('Added Connect server "%s" with URL %s' % (name, real_server_rsc.url))

    if set_default:
        click.echo('Server "%s" is now the default.' % name)


def _server_kind(server: ServerDataDict) -> str:
    """Name the kind of a saved server, checking keys in the order ServerStore.set writes them."""
    if server.get("snowflake_connection_name"):
        return "snowflake"
    if server.get("connect_cloud_account_name"):
        return "connect_cloud"
    if server.get("api_key"):
        return "api_key"
    if server.get("oauth_client_id"):
        return "oauth"
    if server.get("account_name") or server.get("token"):
        return "shinyapps"
    return "unknown"


def _server_summary(server: ServerDataDict) -> dict[str, object]:
    """Describe a saved server for `list --format json`, leaving out every secret."""
    kind = _server_kind(server)
    summary: dict[str, object] = {
        "name": server["name"],
        "url": server["url"],
        "kind": kind,
        "default": bool(server.get("default")),
        "insecure": bool(server.get("insecure")),
        "ca_cert": bool(server.get("ca_cert")),
    }
    if kind == "connect_cloud":
        summary["account"] = server.get("connect_cloud_account_name")
        summary["account_id"] = server.get("connect_cloud_account_id")
    elif kind == "shinyapps":
        summary["account"] = server.get("account_name")
    elif kind == "snowflake":
        summary["snowflake_connection_name"] = server.get("snowflake_connection_name")
    return summary


@cli.command(
    "list",
    short_help="List the known Posit Connect servers.",
    help=(
        "Show the stored information about each known server nickname.\n\n"
        "With --format json, print an array with one object per server, with the keys name, url, kind "
        '("api_key", "oauth", "connect_cloud", "shinyapps", "snowflake", or "unknown" for an entry that '
        "matches none of them), default, insecure, and ca_cert "
        "(whether a CA certificate is saved), plus account (the account name) for Posit Connect Cloud and "
        "shinyapps.io servers, account_id for Posit Connect Cloud servers (null when not yet known), "
        "and snowflake_connection_name for Snowflake servers. Secrets are never printed."
    ),
)
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@output_format_option("Print the servers as text, or as a JSON array.")
def list_servers(verbose: int, output_format: str):
    if output_format == "json":
        _set_json_verbosity(verbose)
        with cli_feedback("", stderr=True):
            servers = server_store.get_all_servers()
            click.echo(json.dumps([_server_summary(server) for server in servers], indent=2))
        return

    set_verbosity(verbose)
    with cli_feedback(""):
        servers = server_store.get_all_servers()

        click.echo("Server information from %s" % server_store.get_path())

        if not servers:
            click.echo("No servers are saved. To add a server, see `%s --help`." % cli_command("server add"))
        else:
            click.echo()
            for server in servers:
                default_marker = " [default]" if server.get("default") else ""
                click.echo('Nickname: "%s"%s' % (server["name"], default_marker))
                click.echo("    URL: %s" % server["url"])
                if server.get("connect_cloud_account_name"):
                    click.echo("    Posit Connect Cloud account: %s" % server["connect_cloud_account_name"])
                    if server.get("connect_cloud_client_id"):
                        click.echo("    Client ID: %s" % server["connect_cloud_client_id"])
                    access, _, client_secret = connect_cloud_auth.credentials_from_keyring(
                        server["url"], server["name"]
                    )
                    if access or client_secret:
                        click.echo("    Credentials stored in system keyring")
                    elif server.get("connect_cloud_access_token") or server.get("connect_cloud_client_secret"):
                        click.echo("    Credentials are saved")
                if server.get("api_key"):
                    click.echo("    API key is saved")
                if server.get("oauth_client_id"):
                    click.echo("    OAuth Client ID: %s" % server["oauth_client_id"])
                    from .oauth import keyring_get_tokens

                    access, _ = keyring_get_tokens(server["url"])
                    if access:
                        click.echo("    Credentials stored in system keyring")
                if server.get("insecure"):
                    click.echo("    Insecure mode (TLS host/certificate validation disabled)")
                if server.get("ca_cert"):
                    click.echo("    Client TLS certificate data provided")
                if server.get("snowflake_connection_name"):
                    snowflake_connection_name = server.get("snowflake_connection_name")
                    if snowflake_connection_name:
                        click.echo('    Snowflake Connection Name: "%s"' % snowflake_connection_name)
                click.echo()


# noinspection SpellCheckingInspection
@cli.command(
    short_help="Show details about a Posit Connect server.",
    help=(
        "Show details about a Posit Connect server and installed Python information. "
        "Use this command to verify that a URL refers to a Posit Connect server, optionally, that an "
        "API key is valid for authentication for that server.  It may also be used to verify that the "
        "information stored as a nickname is still valid.\n\n"
        "With --format json, print an object with the keys url, connect_version (null when the server "
        "hides its version), python_versions, and python_api_enabled."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@output_format_option("Print the details as text, or as a JSON object.")
@cli_exception_handler
@click.pass_context
def details(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    output_format: str,
):
    if output_format == "json":
        _set_json_verbosity(verbose)
    else:
        set_verbosity(verbose)

    ce = RSConnectExecutor(ctx, name, server, api_key, snowflake_connection_name, insecure, cacert).validate_server()
    if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
        raise requires_connect_server()

    if output_format == "json":
        with cli_feedback("", stderr=True):
            server_details = ce.server_details()
        result: dict[str, object] = {
            "url": ce.remote_server.url,
            "connect_version": server_details["connect"] or None,
            "python_versions": server_details["python"]["versions"],
            "python_api_enabled": server_details["python"]["api_enabled"],
        }
        click.echo(json.dumps(result, indent=2))
        return

    click.echo("    Posit Connect URL: %s" % ce.remote_server.url)

    with cli_feedback("Gathering details"):
        server_details = ce.server_details()

    connect_version = server_details["connect"]
    apis_allowed = server_details["python"]["api_enabled"]
    python_versions = server_details["python"]["versions"]

    click.echo("    Posit Connect version: %s" % ("<redacted>" if len(connect_version) == 0 else connect_version))

    if len(python_versions) == 0:
        click.echo("    No versions of Python are installed.")
    else:
        click.echo("    Installed versions of Python:")
        for python_version in python_versions:
            click.echo("        %s" % python_version)

    click.echo("    APIs: %sallowed" % ("" if apis_allowed else "not "))


@cli.command(
    short_help="Check a project's runtime availability on Posit Connect.",
    help=(
        "Report server runtime versions and the project's runtime constraint as JSON. "
        "This command supports Posit Connect, including OAuth credentials; it does not support Posit Connect Cloud. "
        "No project files change unless --fix is given. An incompatible constraint exits with status 3; "
        "operational errors exit with status 1."
    ),
)
@server_args
@spcs_args
@click.argument("directory", default=".", type=click.Path(exists=True))
@click.option("--fix", is_flag=True, help="For new content without a constraint, create a suggested .python-version.")
@click.option("--new", is_flag=True, help="Check a new content item even when a deployment record exists.")
@click.option(
    "--guid",
    type=ContentGuidParamType(),
    help="Check an existing content item by GUID. Cannot be used with --new or --app-id.",
)
@click.option("--app-id", "-a", help="Check an existing content item by GUID. Prefer --guid.")
@click.option("--runtime", type=click.Choice(["python", "nodejs"]), default="python", show_default=True)
@click.option("--node", type=click.Path(exists=True, dir_okay=False), help="Node.js executable for --runtime nodejs.")
@click.option(
    "--python",
    type=click.Path(exists=True),
    help="Path to the Python interpreter whose version is checked. Defaults to the project environment.",
)
@cli_exception_handler
@preflight_exception_handler
@click.pass_context
def preflight(
    ctx: click.Context,
    directory: str,
    fix: bool,
    new: bool,
    guid: str | None,
    app_id: str | None,
    runtime: str,
    node: str | None,
    python: str | None,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
):
    from .preflight import load_preflight_app_store, run_preflight

    _set_json_verbosity(verbose)
    validation.require_posix("Deployment preflight")
    logger.log(VERBOSE, "Checking %s runtime availability.", runtime)
    _validate_preflight_options(ctx)
    app_id = _resolve_guid_option(new, app_id, guid)
    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        server=server,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        path=directory,
        app_id=app_id,
        new=new,
        app_store=load_preflight_app_store(directory),
    ).validate_server()
    if runtime == "nodejs":
        from .preflight_node import run_node_preflight

        result = run_node_preflight(ce, directory, node)
    else:
        result = run_preflight(ce, directory, fix, python)
    click.echo(json.dumps(result))
    if result["status"] == "incompatible":
        sys.exit(3)


@cli.command(
    short_help="Remove the information about a Posit Connect server.",
    help=(
        "Remove the information about a Posit Connect server by nickname or URL. One of --name or --server is required."
    ),
    no_args_is_help=True,
)
@click.option("--name", "-n", help="The nickname of the Posit Connect server to remove.")
@click.option("--server", "-s", help="The URL of the Posit Connect server to remove.")
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@click.pass_context
def remove(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    message = None

    with cli_feedback("Checking arguments"):
        if name and server:
            raise RSConnectException("You must specify only one of -n/--name or -s/--server.")

        removed_was_default = False
        if name:
            entry = server_store.get_by_name(name)
            if entry:
                removed_was_default = bool(entry.get("default"))
            if server_store.remove_by_name(name):
                message = 'Removed nickname "%s".' % name
            else:
                raise RSConnectException('Nickname "%s" was not found.' % name)
        elif server:
            entry = server_store.get_by_url(server)
            if entry:
                removed_was_default = bool(entry.get("default"))
            if server_store.remove_by_url(server):
                message = 'Removed URL "%s".' % server
            else:
                raise RSConnectException('URL "%s" was not found.' % server)
        else:
            raise RSConnectException("You must specify one of -n/--name or -s/--server.")

        # Removing the entry leaves any keyring secrets orphaned, since nothing
        # else records the nickname they are keyed by.
        if entry and entry.get("connect_cloud_account_name"):
            connect_cloud_auth.delete_credentials_from_keyring(entry["url"], entry["name"])

    if message:
        click.echo(message)
        if removed_was_default:
            click.echo(
                "Note: the removed server was the default. Use `%s` to set a new one."
                % cli_command("server set-default")
            )


@click.command(
    "set-default",
    cls=RSConnectCommand,
    short_help="Set an already-saved server as the default.",
    help=(
        "Mark an already-saved server as the default. The default is used when no target "
        "is named on the command line or in the environment, except that a directory "
        "that has been deployed before redeploys to its previous target. This only "
        "updates local metadata; the server is not contacted. Prefer -n/--name; "
        "-s/--server must match the stored URL exactly."
    ),
    no_args_is_help=True,
)
@click.option("--name", "-n", help="The nickname of the server to set as the default.")
@click.option("--server", "-s", help="The URL of the server to set as the default.")
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@click.pass_context
def set_default(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    with cli_feedback("Checking arguments"):
        if name and server:
            raise RSConnectException("You must specify only one of -n/--name or -s/--server.")
        if not name and not server:
            raise RSConnectException("You must specify one of -n/--name or -s/--server.")

        if server:
            entry = server_store.get_by_url(server)
            if entry is None:
                raise RSConnectException('URL "%s" was not found.' % server)
            name = entry["name"]

        server_store.set_default(name)

    click.echo('Server "%s" is now the default.' % name)


@cli.group("server", no_args_is_help=True)
def server_group():
    """
    Manage connections with Posit Connect and shinyapps.io servers.
    """


server_group.add_command(add)
server_group.add_command(list_servers)
server_group.add_command(remove)
server_group.add_command(details)
server_group.add_command(set_default)
server_group.add_command(bootstrap)


def _resolve_identity_token(identity_token: str | None, identity_token_file: str | None) -> str | None:
    """Resolve the identity token from the flag/env var or a file.

    Returns the token string, or None if neither source was provided (in which
    case the caller falls back to interactive OAuth login).
    """
    if identity_token is not None and identity_token_file is not None:
        raise RSConnectException("You must specify only one of --identity-token or --identity-token-file.")

    if identity_token_file is not None:
        with open(identity_token_file) as f:
            token = f.read()
    elif identity_token is not None:
        token = sys.stdin.read() if identity_token == "-" else identity_token
    else:
        return None

    token = token.strip()
    if not token:
        raise RSConnectException("The identity token is empty.")
    return token


def _login_with_token_exchange(
    server: str,
    name: str,
    subject_token: str,
    insecure: bool,
    ca_data: str | bytes | None,
    no_set_default: bool,
) -> None:
    """Exchange an identity token for a Connect API key and store it as the server credential."""
    from .oauth import exchange_token_for_api_key

    with cli_feedback("Exchanging identity token for an API key"):
        api_key = exchange_token_for_api_key(server, subject_token, insecure, ca_data)

    # Validate the minted key and normalize the server URL before saving.
    with cli_feedback("Checking %s" % server):
        real_server, _ = test_server(api.RSConnectServer(server, api_key, insecure, ca_data))
    real_server.api_key = api_key
    with cli_feedback("Checking API key"):
        test_api_key(real_server)

    ca_data_str = ca_data.decode("utf-8") if isinstance(ca_data, bytes) else ca_data
    set_as_default = not no_set_default

    server_store.set(
        name,
        real_server.url,
        api_key=real_server.api_key,
        insecure=insecure,
        ca_data=ca_data_str,
        set_as_default=set_as_default,
    )

    click.echo('Logged in to "%s" (%s) via identity token exchange.' % (name, real_server.url))
    if set_as_default:
        click.echo('Server "%s" is now the default.' % name)


@cli.command(
    short_help="Authenticate with a Posit Connect server using OAuth.",
    help=(
        "Authenticate with a Posit Connect server using OAuth 2.1. "
        "This opens a browser for interactive login (or uses --use-device-code for headless environments). "
        "Tokens are stored in the system keyring when available, with fallback to the local credential store.\n\n"
        "Alternatively, pass --identity-token (or --identity-token-file) with an OIDC identity token, such as a "
        "GitHub Actions OIDC token, to exchange it for a short-lived Connect API key without interactive login. "
        "The resulting API key is saved as the server credential."
    ),
    no_args_is_help=True,
)
@click.argument("server_arg", metavar="SERVER", required=False)
@click.option("--server", "-s", envvar="CONNECT_SERVER", help="The URL of the Posit Connect server.")
@click.option("--name", "-n", help="Nickname for the server (defaults to server hostname).")
@click.option("--insecure", "-i", envvar="CONNECT_INSECURE", is_flag=True, help="Disable TLS certificate verification.")
@click.option(
    "--cacert",
    "-c",
    envvar="CONNECT_CA_CERTIFICATE",
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    help="Path to a trusted CA certificate file for TLS.",
)
@click.option(
    "--identity-token",
    envvar="CONNECT_IDENTITY_TOKEN",
    default=None,
    help=(
        "An OIDC identity token to exchange for a Connect API key (RFC 8693), instead of interactive "
        "OAuth login. Use '-' to read the token from stdin. May also be set via the CONNECT_IDENTITY_TOKEN "
        "environment variable."
    ),
)
@click.option(
    "--identity-token-file",
    envvar="CONNECT_IDENTITY_TOKEN_FILE",
    default=None,
    type=click.Path(exists=True, file_okay=True, dir_okay=False),
    help=(
        "Path to a file containing an OIDC identity token to exchange for a Connect API key. "
        "May also be set via the CONNECT_IDENTITY_TOKEN_FILE environment variable. Prefer this over "
        "--identity-token to avoid exposing the token in process arguments or CI/CD logs."
    ),
)
@click.option(
    "--use-device-code",
    is_flag=True,
    default=False,
    help="Use device code flow for headless/non-interactive environments.",
)
@click.option("--client-id", default=None, help="OAuth client ID (skips Dynamic Client Registration).")
@click.option(
    "--no-set-default",
    is_flag=True,
    default=False,
    help="Do not mark this server as the default after login.",
)
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@cli_exception_handler
@device_login_args("connect")
def login(
    server_arg: str | None,
    server: str | None,
    name: str | None,
    insecure: bool,
    cacert: str | None,
    identity_token: str | None,
    identity_token_file: str | None,
    use_device_code: bool,
    client_id: str | None,
    no_set_default: bool,
    verbose: int,
):
    set_verbosity(verbose)

    # Only treat --server as conflicting with the positional argument when it
    # was given explicitly on the command line. A value sourced from the
    # CONNECT_SERVER environment variable should not block the positional form.
    server_source = validation.get_parameter_source_name_from_ctx("server", click.get_current_context())
    server_from_option = server_source == "COMMANDLINE"
    if server_arg and server and server_from_option:
        raise RSConnectException("You must specify only one of SERVER or -s/--server.")
    server = server_arg or server
    if not server:
        raise RSConnectException("You must specify the server as a SERVER argument or with -s/--server.")

    if not server.startswith("http"):
        raise RSConnectException("Server URL must begin with http or https.")

    ca_data = read_certificate_file(cacert) if cacert else None

    if not name:
        from urllib.parse import urlparse as _urlparse

        name = _urlparse(server).hostname or server

    subject_token = _resolve_identity_token(identity_token, identity_token_file)
    if subject_token is not None:
        _login_with_token_exchange(server, name, subject_token, insecure, ca_data, no_set_default)
        return

    from .oauth import (
        InvalidClientError,
        discover_oauth_metadata,
        keyring_store_token,
        login_with_browser,
        login_with_device_code as _login_device,
        register_client,
    )

    with cli_feedback("Discovering OAuth metadata"):
        metadata = discover_oauth_metadata(server, insecure, ca_data)

    # Resolve client_id: flag > stored > DCR
    if not client_id:
        existing = server_store.get_by_name(name) or server_store.get_by_url(server)
        if existing:
            stored_client_id = existing.get("oauth_client_id")
            if stored_client_id:
                client_id = str(stored_client_id)

    if not client_id:
        with cli_feedback("Registering OAuth client"):
            client_id = register_client(metadata, server, insecure, ca_data)

    def _do_login(cid: str) -> dict[str, Any]:
        if use_device_code:
            # Asking for the device flow against Connect usually means there is no
            # usable browser, so do not try to open one.
            return _login_device(server, cid, metadata, insecure, ca_data, open_browser=False)
        else:
            return login_with_browser(server, cid, metadata, insecure, ca_data)

    try:
        token_response = _do_login(client_id)
    except InvalidClientError:
        with cli_feedback("Re-registering OAuth client"):
            client_id = register_client(metadata, server, insecure, ca_data)
        token_response = _do_login(client_id)

    access_token = str(token_response["access_token"])
    refresh_token = str(token_response["refresh_token"]) if "refresh_token" in token_response else None
    expires_in = token_response.get("expires_in")
    import time

    expiry = time.time() + int(expires_in) if expires_in else None

    stored_in_keyring = keyring_store_token(server, access_token, refresh_token)

    ca_data_str = ca_data.decode("utf-8") if isinstance(ca_data, bytes) else ca_data

    set_as_default = not no_set_default

    if stored_in_keyring:
        server_store.set(
            name,
            server,
            oauth_client_id=client_id,
            insecure=insecure,
            ca_data=ca_data_str,
            set_as_default=set_as_default,
        )
    else:
        server_store.set(
            name,
            server,
            oauth_client_id=client_id,
            insecure=insecure,
            ca_data=ca_data_str,
            oauth_access_token=access_token,
            oauth_refresh_token=refresh_token,
            oauth_token_expiry=expiry,
            set_as_default=set_as_default,
        )

    click.echo('Logged in to "%s" (%s)' % (name, server))
    if set_as_default:
        click.echo('Server "%s" is now the default.' % name)
    if not stored_in_keyring:
        click.secho(
            "Note: keyring not available; credentials stored in local file (chmod 600).",
            fg="yellow",
        )


@cli.command(
    short_help="Remove stored OAuth credentials for a Posit Connect server.",
    help=(
        "Remove locally-stored OAuth credentials for a Posit Connect server. "
        "The server is identified by a positional SERVER argument, -s/--server, or -n/--name. "
        "The server entry is preserved (for re-login without re-registration); "
        "use '{cli} server remove' to delete the entry entirely."
    ),
    no_args_is_help=True,
)
@click.argument("server_arg", metavar="SERVER", required=False)
@click.option("--name", "-n", help="The nickname of the Posit Connect server to log out from.")
@click.option("--server", "-s", help="The URL of the Posit Connect server to log out from.")
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@cli_exception_handler
def logout(
    server_arg: str | None,
    name: str | None,
    server: str | None,
    verbose: int,
):
    set_verbosity(verbose)

    if server_arg and server:
        raise RSConnectException("Specify only one of SERVER or -s/--server.")
    server = server_arg or server

    if name and server:
        raise RSConnectException("Specify only one of --name, --server, or SERVER.")
    if not name and not server:
        raise RSConnectException("Specify one of --name, --server, or SERVER.")

    entry = None
    if name:
        entry = server_store.get_by_name(name)
        if entry is None:
            raise RSConnectException('Nickname "%s" was not found.' % name)
    elif server:
        entry = server_store.get_by_url(server)
        if entry is None:
            raise RSConnectException('Server URL "%s" was not found.' % server)

    if not entry or not entry.get("oauth_client_id"):
        raise RSConnectException(
            "This server was not added with '%s'. Use '%s' to delete it."
            % (cli_command("login"), cli_command("server remove"))
        )

    server_url = entry["url"]
    entry_name = entry["name"]

    from .oauth import keyring_delete_tokens

    keyring_delete_tokens(server_url)
    server_store.update_oauth_tokens(entry_name, None, None, None)

    click.echo('Logged out from "%s".' % (name or server))


# `token` exits with this when the user has to log in again: the server has no
# stored OAuth credentials, or it rejected them. Same code as `gh` uses.
TOKEN_EXIT_LOGIN_REQUIRED = 4


@cli.command(
    short_help="Print an OAuth access token for a Posit Connect server.",
    help=(
        "Print the OAuth access token stored by '{cli} login' for a Posit Connect server, so other tools "
        "can make API requests as you with 'Authorization: Bearer <token>'.\n\n"
        "The token is printed as is, without contacting the server. When the server rejects it with a 401, "
        "run the command again with --refresh to get a new one, then retry the request. Concurrent refreshes "
        "are safe: if another process has already refreshed, its token is printed.\n\n"
        "Only tokens from '{cli} login' are printed, never API keys. The command never prompts.\n\n"
        "Output: the bare token, or with --format json an object with the keys access_token, token_type "
        '("Bearer"), and server. Nothing is printed on stdout on failure.\n\n'
        "Exit status: 0 on success; 4 when you need to log in again (no stored OAuth credentials, or the "
        "server rejected them); 1 for other errors, such as an unreachable server."
    ),
)
@click.option("--name", "-n", help="The nickname of the Posit Connect server.")
@click.option("--server", "-s", envvar="CONNECT_SERVER", help="The URL of the Posit Connect server.")
@click.option("--refresh", is_flag=True, help="Get a new access token, after the server rejected the current one.")
@output_format_option("Print the bare token, or a JSON object.")
@click.pass_context
def token(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    refresh: bool,
    output_format: str,
):
    from .oauth import (
        InvalidClientError,
        InvalidGrantError,
        NotLoggedInError,
        refresh_stored_tokens,
        stored_tokens,
    )

    login_command = cli_command("login")

    def fail(message: str, exit_code: int = 1) -> Never:
        click.secho("Error: %s" % message, fg="bright_red", err=True)
        sys.exit(exit_code)

    def login_required(message: str) -> Never:
        fail("%s Run '%s' to log in." % (message, login_command), TOKEN_EXIT_LOGIN_REQUIRED)

    try:
        server_data = server_store.resolve(name, server)
    except RSConnectException as exc:
        fail(exc.message)
    if not server_data.from_store or not server_data.url:
        if not server:
            fail("Specify a server with -s/--server or -n/--name.")
        login_required("No saved credentials for %s." % server)
    url = server_data.url
    client_id = server_data.oauth_client_id
    if not client_id:
        login_required('Server "%s" was not added with OAuth login.' % server_data.name)

    try:
        access_token, _ = stored_tokens(url, server_data.name)
        if refresh or not access_token:
            access_token = refresh_stored_tokens(
                url,
                client_id,
                server_data.name,
                bool(server_data.insecure),
                server_data.ca_data,
                rejected_access_token=access_token,
            )
    except NotLoggedInError:
        login_required("No OAuth credentials are stored for %s." % url)
    except (InvalidGrantError, InvalidClientError):
        login_required("%s rejected the stored OAuth credentials." % url)
    except RSConnectException as exc:
        fail(exc.message)

    if output_format == "json":
        click.echo(json.dumps({"access_token": access_token, "token_type": "Bearer", "server": url}))
    else:
        click.echo(access_token)


def _get_names_to_check(file_or_directory: str) -> list[str]:
    """
    A function to determine a set files to look for in getting information about a
    deployment.

    :param file_or_directory: the file or directory to start with.
    :return: a sequence of file names to try.
    """
    result = [file_or_directory]

    if isdir(file_or_directory):
        result.append(fake_module_file_from_directory(file_or_directory))
        result.append(join(file_or_directory, "manifest.json"))

    return result


def _load_deployments(file_or_directory: str) -> tuple[str | None, list[AppMetadata]]:
    """Find the saved deployments for a file or directory, returning the record's path and its entries.

    The path is None when no deployment is saved.
    """
    for file_name in _get_names_to_check(file_or_directory):
        app_store = AppStore(file_name)
        deployments = app_store.get_all()
        if deployments:
            return abspath(app_store.get_path()), deployments
    return None, []


@cli.command(
    short_help="Show saved information about the specified deployment.",
    help=(
        "Display information about a deployment. For any given file, "
        "information about it"
        "s deployments are saved on a per-server basis.\n\n"
        "With --format json, print an array with one object per deployment, with the keys server_url, "
        "account (for Posit Connect Cloud, the account id, or the account name in older records; "
        "null for other servers), app_url, app_id, app_guid, title, filename, entry_point, primary_document, "
        "app_mode, and "
        "metadata_path (the file the deployment record was read from). "
        "The array is empty when no deployment is saved."
    ),
    no_args_is_help=True,
)
@click.argument("file", type=click.Path(exists=True, dir_okay=True, file_okay=True))
@output_format_option("Print the deployments as text, or as a JSON array.")
def info(file: str, output_format: str):
    if output_format == "json":
        _set_json_verbosity(0)
        with cli_feedback("", stderr=True):
            metadata_path, deployments = _load_deployments(file)
            result: list[dict[str, object]] = []
            for deployment in deployments:
                file_name = deployment.get("filename")
                entry_point, primary_document = describe_manifest(file_name)
                # Connect Cloud records are keyed "URL#account", since all accounts share one API URL.
                server_url, _, account = deployment.get("server_url").partition("#")
                result.append(
                    {
                        "server_url": server_url,
                        "account": account or None,
                        "app_url": deployment.get("app_url"),
                        "app_id": deployment.get("app_id"),
                        "app_guid": deployment.get("app_guid"),
                        "title": deployment.get("title"),
                        "filename": file_name,
                        "entry_point": entry_point,
                        "primary_document": primary_document,
                        "app_mode": deployment.get("app_mode"),
                        "metadata_path": metadata_path,
                    }
                )
            click.echo(json.dumps(result, indent=2))
        return

    with cli_feedback(""):
        metadata_path, deployments = _load_deployments(file)

        if metadata_path is not None:
            click.echo("Loaded deployment information from %s" % metadata_path)

            for deployment in deployments:
                # If this deployment was via a manifest, this will get us extra stuff about that.
                file_name = deployment.get("filename")
                entry_point, primary_document = describe_manifest(file_name)
                label = "Directory:" if isdir(file_name) else "Filename: "
                click.echo()
                click.echo("Server URL: %s" % click.style(deployment.get("server_url")))
                click.echo("    App URL:     %s" % deployment.get("app_url"))
                click.echo("    App ID:      %s" % deployment.get("app_id"))
                click.echo("    App GUID:    %s" % deployment.get("app_guid"))
                click.echo('    Title:       "%s"' % deployment.get("title"))
                click.echo("    %s   %s" % (label, file_name))
                if entry_point:
                    click.echo("    Entry point: %s" % entry_point)
                if primary_document:
                    click.echo("    Primary doc: %s" % primary_document)
                click.echo("    Type:        %s" % AppModes.get_by_name(deployment.get("app_mode"), True).desc())
        else:
            click.echo("No saved deployment information was found for %s." % file)


@cli.command(
    name="quickstart",
    short_help="Scaffold a deployable Posit Connect project.",
    help=(
        "Create a new Posit Connect project of the given TYPE in ./<name>/. "
        "Supported TYPE values: streamlit, shiny, fastapi, api, flask, "
        "notebook, voila, quarto. Writes a pyproject.toml "
        "with a [tool.posit.connect] section, creates a uv-managed virtualenv, "
        "and prints the local-run and deploy commands."
    ),
    no_args_is_help=True,
)
@click.argument(
    "app_type",
    metavar="TYPE",
    # Click accepts the full CLI alias vocabulary; ``run_quickstart``
    # rejects aliases that map to a mode without a scaffold template with
    # a distinct "not yet supported" error, matching the deploy CLI's
    # vocabulary.
    type=click.Choice(AppModes.cli_aliases()),
)
@click.argument("project_name", metavar="NAME")
@server_args
@click.option(
    "--python",
    "python_version",
    default=None,
    metavar="VERSION",
    help=(
        "Python version for 'requires-python' in the generated pyproject.toml. "
        "A bare 'major.minor' like '3.10' means any 3.10.x; a full '3.11.14' is "
        "exact; pass an operator for full control (e.g. '>=3.11' or "
        "'>=3.11,<3.14'). By default, use the newest publishable Python on "
        "the selected Connect server, or the interpreter running rsconnect."
    ),
)
@cli_exception_handler
@click.pass_context
def quickstart(
    ctx: click.Context,
    app_type: str,
    project_name: str,
    python_version: str | None,
    name: str | None,
    server: str | None,
    api_key: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
):
    # Resolve ``run_quickstart`` through the module at call time so tests can
    # monkeypatch ``rsconnect.quickstart.quickstart.run_quickstart`` without
    # binding a stale reference into ``main``'s namespace at import time.
    from .quickstart.quickstart import run_quickstart

    set_verbosity(verbose)

    if python_version is not None:
        ignored_options = [
            option
            for option in ("name", "server", "api_key", "insecure", "cacert")
            if validation.get_parameter_source_name_from_ctx(option, ctx) == "COMMANDLINE"
        ]
        if ignored_options:
            click.echo("Server options are ignored because --python was supplied.")

    def server_python_settings() -> tuple[object, str] | None:
        if name and server and validation.get_parameter_source_name_from_ctx("server", ctx) == "COMMANDLINE":
            raise RSConnectException("-n/--name cannot be specified together with -s/--server.")
        if cacert:
            read_certificate_file(cacert)
        resolved = server_store.resolve(name, server)
        if not resolved.url:
            if server_store.count() > 1:
                warn_user(
                    "Warning: Multiple servers are saved with no default. "
                    "Use --name or --server, or set a default, to check server compatibility."
                )
                return None, "fallback"
            return None

        if not (api_key or resolved.api_key or resolved.oauth_client_id):
            warn_user(
                "Warning: Could not check the Connect server's Python settings: "
                "No Connect credentials are available; use --api-key or log in with %s.\n"
                "Server compatibility was not checked." % cli_command("login")
            )
            return None, "fallback"

        # The executor's validation requires a target even when the store
        # can resolve a single saved server without an explicit default.
        effective_name = name or (resolved.name if not server else None)
        executor = RSConnectExecutor(
            ctx, effective_name, server, api_key, insecure=insecure, cacert=cacert, logger=None
        )
        if not isinstance(executor.remote_server, RSConnectServer) or not isinstance(executor.client, RSConnectClient):
            raise RSConnectException("The selected target is not a Posit Connect server.")
        remote = executor.remote_server
        click.echo(f"Checking Python versions on {remote.url}...")
        try:
            with executor.client:
                return executor.client.python_settings(), remote.url
        except Exception as exc:
            warn_user(
                f"Warning: Could not check the Connect server's Python settings: {exc}\n"
                "Server compatibility was not checked."
            )
            return None, "fallback"

    run_quickstart(
        app_type=app_type,
        name=project_name,
        python_version=python_version,
        server_python_settings=server_python_settings,
    )


@cli.group(no_args_is_help=True, help="Deploy content to Posit Connect, Posit Connect Cloud, or shinyapps.io.")
@click.pass_context
def deploy(ctx: click.Context):
    checker = BackgroundVersionCheck()
    checker.start()

    def _print_version_warning() -> None:
        if logger.quiet:
            return
        message = checker.get_warning_message()
        if message:
            click.secho(message, fg="yellow", err=True)

    # Registered on the context (not as a result callback) so the hint prints on
    # every exit path, including failed deploys that raise or call sys.exit().
    ctx.call_on_close(_print_version_warning)


def _warn_on_ignored_manifest(directory: str):
    """
    Checks for the existence of a file called manifest.json in the given directory.
    If it's there, a warning noting that it will be ignored will be printed.

    :param directory: the directory to check in.
    """
    if exists(join(directory, "manifest.json")):
        warn_user("    Warning: the existing manifest.json file will not be used or considered.")


def _warn_on_ignored_requirements(directory: str, requirements_file_name: str):
    """
    Checks for the existence of a file called manifest.json in the given directory.
    If it's there, a warning noting that it will be ignored will be printed.

    :param directory: the directory to check in.
    :param requirements_file_name: the name of the requirements file.
    """
    if exists(join(directory, requirements_file_name)):
        warn_user("    Warning: the existing %s file will not be used or considered." % requirements_file_name)


# deploy notebook parameters that only affect a source bundle's Python or R environment.
# A static notebook bundle contains only the rendered HTML, so they have no effect.
_STATIC_NOTEBOOK_IGNORED_PARAMS = (
    "requirements_file",
    "force_generate",
    "package_installer",
    "override_python_version",
    "image",
    "disable_env_management",
    "env_management_py",
    "env_management_r",
    "exclude_renv",
)


def _warn_on_options_ignored_by_static_notebook(ctx: click.Context, extra_files: tuple[str, ...]) -> None:
    """Warn about deploy notebook options and extra files that --static ignores."""
    ignored_options = [
        next(opt for opt in param.opts if opt.startswith("--"))
        for param in ctx.command.params
        if param.name in _STATIC_NOTEBOOK_IGNORED_PARAMS
        and validation.get_parameter_source_name_from_ctx(param.name, ctx) not in ("DEFAULT", "<source unknown>")
    ]
    if ignored_options:
        warn_user(
            "    Warning: --static deploys only the rendered HTML, so these options have no effect: %s"
            % ", ".join(ignored_options)
        )
    if extra_files:
        warn_user(
            "    Warning: --static deploys only the rendered HTML, so these extra files are not included: %s"
            % ", ".join(extra_files)
        )


def resolve_entrypoint_target(
    path: str | None,
    extra_files: Sequence[str],
    entrypoint: str | None,
    argument: str,
    allow_directory: bool,
) -> tuple[str, tuple[str, ...]]:
    """The document (or, with allow_directory, the project directory) that a document command acts on,
    and the extra files to include with it.

    `--entrypoint` names a document relative to the positional path (default: the current
    directory), so `deploy quarto DIR --entrypoint doc.qmd` is the same as `deploy quarto DIR/doc.qmd`.
    With `--entrypoint`, the first positional is the path only when it is a directory or the entrypoint
    document itself. Otherwise it is the first extra file, as in `deploy quarto -e doc.qmd extra.txt`.

    :param argument: the positional argument's name in help, for messages.
    :param allow_directory: whether the positional path may be a directory without `--entrypoint`.
    """
    extra_files = tuple(extra_files)
    if entrypoint is None:
        if path is None:
            raise click.UsageError(f"Missing argument '{argument}'.")
        if isdir(path) and not allow_directory:
            raise click.UsageError(
                f"'{path}' is a directory. Give the document as {argument}, or name it with --entrypoint."
            )
        return path, extra_files

    if path is not None and not isdir(path):
        candidates = [join(dirname(path), entrypoint), entrypoint]
        if any(os.path.isfile(each) and os.path.samefile(each, path) for each in candidates):
            return path, extra_files
        # The first positional is an extra file, so the path is the default.
        extra_files = (path, *extra_files)
        path = None

    directory = "." if path is None else path
    document = join(directory, entrypoint)
    if not os.path.isfile(document):
        raise click.UsageError(
            f"The entrypoint '{entrypoint}' does not exist in '{directory}'. "
            f"Give --entrypoint as the path of the document relative to {argument}."
        )
    return os.path.normpath(document), extra_files


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="notebook",
    short_help="Deploy Jupyter notebook to Posit Connect [v1.7.0+] or Posit Connect Cloud.",
    help=(
        "Deploy a Jupyter notebook to Posit Connect or Posit Connect Cloud. This may be done by "
        "source or as a static HTML page. If the notebook is deployed as a static HTML page "
        "(--static), it cannot be scheduled or rerun on the Connect server."
        "\n\n"
        "FILE is the path to the notebook. With --entrypoint, FILE may instead be the directory containing "
        "the notebook, and defaults to the current directory."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@connect_cloud_args
@connect_cloud_account_arg
@runtime_environment_args
@click.option(
    "--entrypoint",
    "-e",
    help=(
        "The notebook to deploy, relative to FILE. "
        "'deploy notebook DIR --entrypoint nb.ipynb' deploys the same content as 'deploy notebook DIR/nb.ipynb'."
    ),
)
@click.option(
    "--static",
    "-S",
    is_flag=True,
    help=(
        "Render the notebook locally and deploy the result as a static "
        "document. Will not include the notebook source. Static notebooks "
        "cannot be re-run on the server."
    ),
)
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(dir_okay=False),
    default="requirements.txt",
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.option("--hide-all-input", is_flag=True, default=False, help="Hide all input cells when rendering output")
@click.option(
    "--hide-tagged-input", is_flag=True, default=False, help="Hide input code cells with the 'hide_input' tag"
)
@click.argument("file", required=False, type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_notebook(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    static: bool,
    new: bool,
    app_id: str | None,
    title: str | None,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    requirements_file: str | None,
    verbose: int,
    file: str | None,
    extra_files: tuple[str, ...],
    hide_all_input: bool,
    hide_tagged_input: bool,
    env_vars: dict[str, str],
    image: str | None,
    disable_env_management: bool | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool,
    draft: bool,
    visibility: str | None = None,
    no_verify: bool = False,
    package_installer: PackageInstaller | None = None,
    entrypoint: str | None = None,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    file, extra_files = resolve_entrypoint_target(file, extra_files, entrypoint, "FILE", False)

    # TODO: This used to save a value in kwargs["extra_files"] which would get passed to
    # the executor and stored there, but it looks like that value was never read.
    extra_files_list = validate_extra_files(dirname(file), extra_files)
    app_mode = AppModes.JUPYTER_NOTEBOOK if not static else AppModes.STATIC

    base_dir = dirname(file)
    python_interpreter: str | None = None
    environment: Environment | None = None
    r_environment: REnvironment | None = None
    if static:
        # The notebook is rendered locally and the bundle holds only the HTML, so Connect
        # never builds an environment for it. Only an interpreter to run nbconvert is needed.
        _warn_on_options_ignored_by_static_notebook(ctx, extra_files)
        python_interpreter = which_python(python, base_dir)
    else:
        requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
        environment = Environment.create_python_environment(
            base_dir,
            requirements_file=requirements_file,
            python=python,
            override_python_version=override_python_version,
            package_manager=package_installer,
        )
        r_environment = None if exclude_renv else REnvironment.create(base_dir)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=file,
        server=server,
        new=new,
        app_id=app_id,
        title=title,
        visibility=visibility,
        disable_env_management=disable_env_management,
        env_vars=env_vars,
    )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    deploy_metadata = prepare_deploy_metadata(base_dir, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    ce.validate_server().validate_app_mode(app_mode=app_mode)
    if static:
        assert python_interpreter is not None
        ce.make_bundle(
            make_notebook_html_bundle,
            file,
            python_interpreter,
            hide_all_input,
            hide_tagged_input,
        )
    else:
        assert environment is not None
        ce.make_bundle(
            make_notebook_source_bundle,
            file,
            environment,
            extra_files_list,
            hide_all_input,
            hide_tagged_input,
            image=image,
            env_management_py=env_management_py,
            env_management_r=env_management_r,
            r_environment=r_environment,
        )
    ce.deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify)).save_deployed_info().emit_task_log()
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="voila",
    short_help="Deploy Jupyter notebook in Voila mode to Posit Connect.",
    help=("Deploy a Jupyter notebook in Voila mode to Posit Connect."),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@runtime_environment_args
@click.option(
    "--entrypoint",
    "-e",
    help=("The module and executable object which serves as the entry point."),
)
@click.option(
    "--multi-notebook",
    "-m",
    is_flag=True,
    help=("Deploy in multi-notebook mode."),
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(dir_okay=False),
    default="requirements.txt",
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.argument("path", type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_voila(
    ctx: click.Context,
    quiet: bool,
    path: str,
    entrypoint: str | None,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    requirements_file: str | None,
    extra_files: tuple[str, ...],
    exclude: tuple[str, ...],
    image: str | None,
    disable_env_management: bool | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool,
    title: str | None,
    env_vars: dict[str, str],
    verbose: int,
    new: bool,
    app_id: str | None,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    multi_notebook: bool,
    no_verify: bool,
    draft: bool = False,
    connect_server: api.RSConnectServer | None = None,  # TODO: This appears to be unused
    package_installer: PackageInstaller | None = None,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())
    app_mode = AppModes.JUPYTER_VOILA
    base_dir = path if isdir(path) else dirname(path)
    requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
    environment = Environment.create_python_environment(
        base_dir,
        requirements_file=requirements_file,
        python=python,
        override_python_version=override_python_version,
        package_manager=package_installer,
    )
    r_environment = None if exclude_renv else REnvironment.create(base_dir)

    ce = RSConnectExecutor(
        ctx=ctx,
        path=path,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        server=server,
        new=new,
        app_id=app_id,
        title=title,
        disable_env_management=disable_env_management,
        env_vars=env_vars,
    )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    base_dir = path if isdir(path) else dirname(path)
    deploy_metadata = prepare_deploy_metadata(base_dir, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    ce.validate_server().validate_app_mode(app_mode=app_mode)
    ce.make_bundle(
        make_voila_bundle,
        path,
        entrypoint,
        extra_files,
        exclude,
        requirements_file is None,
        environment,
        image=image,
        env_management_py=env_management_py,
        env_management_r=env_management_r,
        r_environment=r_environment,
        multi_notebook=multi_notebook,
    ).deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify)).save_deployed_info().emit_task_log()
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="manifest",
    short_help="Deploy content to Posit Connect, Posit Connect Cloud, or shinyapps.io by manifest.",
    help=(
        "Deploy content to Posit Connect, Posit Connect Cloud, or shinyapps.io using an existing manifest.json "
        'file.  The specified file must either be named "manifest.json" or '
        'refer to a directory that contains a file named "manifest.json".'
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@cloud_shinyapps_args
@connect_cloud_args
@click.argument("file", type=click.Path(exists=True, dir_okay=True, file_okay=True))
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_manifest(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    new: bool,
    app_id: str | None,
    title: str | None,
    verbose: int,
    file: str,
    env_vars: dict[str, str],
    visibility: str | None,
    no_verify: bool,
    draft: bool,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    file_name = validate_manifest_file(file)
    app_mode = read_manifest_app_mode(file_name)
    # Remember whether --title was typed: a defaulted title must not
    # overwrite existing content's title on redeploy.
    title_is_default = not title
    title = title or default_title_from_manifest(file)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        token=token,
        secret=secret,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=file,
        server=server,
        new=new,
        app_id=app_id,
        title=title,
        title_is_default=title_is_default,
        visibility=visibility,
        env_vars=env_vars,
    )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    base_dir = dirname(file_name)
    deploy_metadata = prepare_deploy_metadata(base_dir, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    (
        ce.validate_server()
        .validate_app_mode(app_mode=app_mode)
        .make_bundle(
            make_manifest_bundle,
            file_name,
        )
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


@deploy.command(
    name="bundle",
    short_help="Deploy a previously downloaded bundle to Posit Connect, Posit Connect Cloud, or shinyapps.io.",
    help=(
        "Deploy a content bundle (a .tar.gz file, such as one downloaded from a Connect server) "
        "directly to a server.  The bundle is uploaded as-is; its existing manifest.json determines "
        "the content type and dependencies.  This is useful for copying content from one server to "
        "another."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@cloud_shinyapps_args
@connect_cloud_args
@click.argument("file", type=click.Path(exists=True, dir_okay=False, file_okay=True))
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_bundle(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    new: bool,
    app_id: str | None,
    title: str | None,
    verbose: int,
    file: str,
    env_vars: dict[str, str],
    visibility: str | None,
    no_verify: bool,
    draft: bool,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    app_mode = read_bundle_app_mode(file)
    # Remember whether --title was typed: a defaulted title must not
    # overwrite existing content's title on redeploy.
    title_is_default = not title
    title = title or default_title_from_bundle(file)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        token=token,
        secret=secret,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=file,
        server=server,
        new=new,
        app_id=app_id,
        title=title,
        title_is_default=title_is_default,
        visibility=visibility,
        env_vars=env_vars,
    )

    # Prepare metadata for upload. Passing directory=None skips git auto-detection:
    # the bundle's location on disk is unrelated to the content's source, so only
    # explicit --metadata overrides are sent.
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    ce.metadata = prepare_deploy_metadata(None, metadata, no_metadata, server_version)

    (
        ce.validate_server()
        .validate_app_mode(app_mode=app_mode)
        .make_bundle(
            open_bundle,
            file,
        )
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


@deploy.command(
    name="pyproject",
    short_help="Deploy content to Posit Connect, Posit Connect Cloud, or shinyapps.io by pyproject.",
    help=(
        "Deploy content described by a project's pyproject.toml. The given directory must contain "
        "a pyproject.toml with a [tool.posit.connect] table specifying app_mode and entrypoint. "
        "Designed as the deploy partner for projects scaffolded by '{cli} quickstart'."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@cloud_shinyapps_args
@connect_cloud_args
@click.option(
    "--requirements-file",
    "-r",
    type=click.Path(dir_okay=False),
    default=None,
    help=(
        "Path to the requirements source, relative to the project directory. "
        "Overrides ``[tool.posit.connect].requirements_file`` in pyproject.toml; "
        "defaults to ``pyproject.toml`` (the project's declared dependencies). "
        "Pass ``uv.lock`` for a fully resolved deploy, or any ``requirements.txt``-compatible file."
    ),
)
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@visibility_arg
@click.option(
    "--exclude-renv",
    "exclude_renv",
    is_flag=True,
    default=False,
    help="Skip renv.lock detection. R dependencies will not be added to the manifest, "
    "even when an renv.lock file is present (in the content directory or at RENV_PATHS_LOCKFILE).",
)
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_pyproject(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    new: bool,
    app_id: str | None,
    title: str | None,
    verbose: int,
    directory: str,
    requirements_file: str | None,
    env_vars: dict[str, str],
    visibility: str | None,
    no_verify: bool,
    draft: bool,
    exclude_renv: bool,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    def quickstart_hint() -> str:
        return "To create a new project with this section already populated, run: %s --help" % cli_command("quickstart")

    pyproject_path = Path(directory) / "pyproject.toml"
    try:
        # Only -t/--title overrides the pyproject title. The server nickname used
        # to be a fallback here, which made redeployments rename existing Connect
        # Cloud content after the nickname.
        target = resolve_pyproject_deploy_target(
            pyproject_path, requirements_file=requirements_file, title_override=title
        )
    except UnsupportedAppModeError as err:
        raise RSConnectException(str(err)) from err
    except InvalidPyprojectConfigError as err:
        raise RSConnectException(f"{err}\n\n{quickstart_hint()}") from err
    except FileNotFoundError as err:
        raise RSConnectException(f"pyproject.toml not found at {pyproject_path}.\n\n{quickstart_hint()}") from err
    except tomllib.TOMLDecodeError as err:
        raise RSConnectException(f"pyproject.toml could not be parsed: {err}\n\n{quickstart_hint()}") from err

    app_mode = target.app_mode
    entrypoint = target.entrypoint
    effective_title = target.title
    requirements_file = target.requirements_file
    extra_files: tuple[str, ...] = tuple()
    excludes: tuple[str, ...] = tuple()
    bundle_builder: Callable[..., Any]
    bundle_args: tuple[Any, ...]
    bundle_kwargs: dict[str, Any] = {}
    quarto_inputs: list[str] | None = None
    path = directory

    # renv.lock detection mirrors the dedicated deploy commands; --exclude-renv
    # opts out, otherwise detection is driven by the lockfile's presence.
    r_environment = None if exclude_renv else REnvironment.create(directory)

    if app_mode in (AppModes.STREAMLIT_APP, AppModes.PYTHON_SHINY, AppModes.PYTHON_FASTAPI, AppModes.PYTHON_API):
        if app_mode == AppModes.PYTHON_SHINY:
            entrypoint = resolve_shiny_express_entrypoint(entrypoint, directory)
        environment = Environment.create_python_environment(
            directory,
            requirements_file=requirements_file,
            override_python_version=None,
        )
        bundle_builder = make_api_bundle
        bundle_args = (directory, entrypoint, app_mode, environment, extra_files, excludes)
        bundle_kwargs = {
            "image": None,
            "env_management_py": None,
            "env_management_r": None,
            "r_environment": r_environment,
        }
    elif app_mode == AppModes.JUPYTER_NOTEBOOK:  # This is "jupyter-static"
        path = str(Path(directory) / entrypoint)
        environment = Environment.create_python_environment(
            directory,
            requirements_file=requirements_file,
            override_python_version=None,
        )
        bundle_builder = make_notebook_source_bundle
        # Legacy app mode - no need to override the bundle builder default
        bundle_args = (path, environment, extra_files, False, False)
        bundle_kwargs = {
            "image": None,
            "env_management_py": None,
            "env_management_r": None,
            "r_environment": r_environment,
        }
    elif app_mode == AppModes.JUPYTER_VOILA:
        environment = Environment.create_python_environment(
            directory,
            requirements_file=requirements_file,
            override_python_version=None,
        )
        bundle_builder = make_voila_bundle
        bundle_args = (directory, entrypoint, extra_files, excludes, True, environment)
        bundle_kwargs = {
            "image": None,
            "env_management_py": None,
            "env_management_r": None,
            "r_environment": r_environment,
            "multi_notebook": False,
        }
    elif app_mode in (AppModes.STATIC_QUARTO, AppModes.SHINY_QUARTO):
        path = str(Path(directory) / entrypoint)
        with cli_feedback("Inspecting Quarto project"):
            quarto = which_quarto(None)
            logger.debug("Quarto: %s" % quarto)
            inspect = quarto_inspect(quarto, path)
            engines = validate_quarto_engines(inspect)
            quarto_inputs = quarto_inputs_from_inspect(path, inspect)

        environment = None
        if "jupyter" in engines:
            with cli_feedback("Inspecting Python environment"):
                environment = Environment.create_python_environment(
                    directory,
                    requirements_file=requirements_file,
                    override_python_version=None,
                )
        bundle_builder = create_quarto_deployment_bundle
        bundle_args = (path, extra_files, excludes, app_mode, inspect, environment)
        bundle_kwargs = {
            "image": None,
            "env_management_py": None,
            "env_management_r": None,
            "r_environment": r_environment,
        }
    else:
        raise RSConnectException(f"Unsupported app_mode '{target.configured_app_mode}' in {target.table}")

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        token=token,
        secret=secret,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=path,
        server=server,
        new=new,
        app_id=app_id,
        title=effective_title,
        visibility=visibility,
        env_vars=env_vars,
        quarto_inputs=quarto_inputs,
    )

    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    ce.metadata = prepare_deploy_metadata(directory, metadata, no_metadata, server_version)

    (
        ce.validate_server()
        .validate_app_mode(app_mode=app_mode)
        .make_bundle(bundle_builder, *bundle_args, **bundle_kwargs)
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


@deploy.command(
    name="git",
    short_help="Deploy content from a Git repository to Posit Connect.",
    help=(
        "Deploy content to Posit Connect directly from a remote Git repository. "
        "The repository must contain a manifest.json file (in the root or specified subdirectory). "
        "Connect will regularly poll the repository for updates."
        "\n\n"
        "This command creates a new git-backed content item. To update an existing git-backed "
        "content item, use the --guid option with the content's GUID."
    ),
)
@server_args
@spcs_args
@publish_args
@click.option(
    "--repository",
    "-r",
    required=True,
    help="URL of the Git repository (https:// URLs only).",
)
@click.option(
    "--branch",
    "-b",
    default="main",
    help="Branch to deploy from. [default: main]",
)
@click.option(
    "--subdirectory",
    "-d",
    default="",
    help="Subdirectory containing manifest.json. Use path syntax (e.g., 'path/to/content').",
)
@click.option(
    "--polling/--no-polling",
    default=True,
    help="Enable/disable regular polling of the repository for updates. [default: enabled]",
)
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_git(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    new: bool,
    app_id: str | None,
    title: str | None,
    env_vars: dict[str, str],
    no_verify: bool,
    draft: bool,
    repository: str,
    branch: str,
    subdirectory: str,
    polling: bool,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    if new and app_id:
        raise RSConnectException("The --new and --app-id options are mutually exclusive.")

    # Generate title if not provided
    if not title:
        title = _generate_git_title(repository, subdirectory)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        server=server,
        new=new,
        app_id=app_id,
        title=title,
        env_vars=env_vars,
        repository=repository,
        branch=branch,
        subdirectory=subdirectory.strip("/") if subdirectory else "",
        polling=polling,
    )

    ce.validate_server().deploy_git(activate=not draft).emit_task_log()

    if not no_verify:
        ce.verify_deployment()
    ce.emit_content_url()


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="quarto",
    short_help="Deploy Quarto content to Posit Connect or Posit Connect Cloud.",
    help=(
        "Deploy a Quarto document or project to Posit Connect or Posit Connect Cloud. Should the "
        'content use the Quarto Jupyter engine, an environment file ("requirements.txt") is created '
        "and included in the deployment if one does not already exist."
        "\n\n"
        "FILE_OR_DIRECTORY is the path to a single-file Quarto document or the directory containing a Quarto project."
        " It defaults to the current directory when --entrypoint is given."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@connect_cloud_args
@connect_cloud_account_arg
@runtime_environment_args
@click.option(
    "--entrypoint",
    "-e",
    help=(
        "The Quarto document to deploy, relative to FILE_OR_DIRECTORY. "
        "'deploy quarto DIR --entrypoint doc.qmd' deploys the same content as 'deploy quarto DIR/doc.qmd'."
    ),
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--quarto",
    "-q",
    type=click.Path(exists=True),
    help="Path to Quarto installation.",
)
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(dir_okay=False),
    default="requirements.txt",
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.argument("file_or_directory", required=False, type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_quarto(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    new: bool,
    app_id: str | None,
    title: str | None,
    exclude: tuple[str, ...],
    quarto: str | None,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    requirements_file: str | None,
    verbose: int,
    file_or_directory: str | None,
    extra_files: Sequence[str],
    env_vars: dict[str, str],
    image: str | None,
    disable_env_management: bool,
    env_management_py: bool,
    env_management_r: bool,
    exclude_renv: bool,
    no_verify: bool,
    draft: bool,
    package_installer: PackageInstaller | None,
    entrypoint: str | None = None,
    visibility: str | None = None,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    file_or_directory, extra_files = resolve_entrypoint_target(
        file_or_directory, extra_files, entrypoint, "FILE_OR_DIRECTORY", True
    )

    base_dir = file_or_directory
    if not isdir(file_or_directory):
        base_dir = dirname(file_or_directory)
    extra_files = validate_extra_files(base_dir, extra_files)

    _warn_on_ignored_manifest(base_dir)

    with cli_feedback("Inspecting Quarto project"):
        quarto = which_quarto(quarto)
        logger.debug("Quarto: %s" % quarto)
        inspect = quarto_inspect(quarto, file_or_directory)
        engines = validate_quarto_engines(inspect)

    environment = None
    if "jupyter" in engines:
        requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
        with cli_feedback("Inspecting Python environment"):
            environment = Environment.create_python_environment(
                base_dir,
                requirements_file=requirements_file,
                python=python,
                override_python_version=override_python_version,
                package_manager=package_installer,
            )

    # R/Quarto content can use renv regardless of the Quarto engine, so detect it
    # whenever a lockfile is present unless the user opted out.
    r_environment = None if exclude_renv else REnvironment.create(base_dir)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=file_or_directory,
        server=server,
        exclude=exclude,
        new=new,
        app_id=app_id,
        title=title,
        visibility=visibility,
        disable_env_management=disable_env_management,
        env_vars=env_vars,
        quarto_inputs=quarto_inputs_from_inspect(file_or_directory, inspect),
    )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    deploy_metadata = prepare_deploy_metadata(base_dir, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    (
        ce.validate_server()
        .validate_app_mode(app_mode=AppModes.STATIC_QUARTO)
        .make_bundle(
            create_quarto_deployment_bundle,
            file_or_directory,
            extra_files,
            exclude,
            AppModes.STATIC_QUARTO,
            inspect,
            environment,
            image=image,
            env_management_py=env_management_py,
            env_management_r=env_management_r,
            r_environment=r_environment,
        )
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="tensorflow",
    short_help="Deploy TensorFlow models to Posit Connect [v2024.05.0+].",
    help=(
        "Deploy a TensorFlow model to Posit Connect. Requires Posit Connect 2024.05.0 or later."
        "\n\n"
        "DIRECTORY is the path containing a TensorFlow model."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@click.option(
    "--image",
    "-I",
    help="Target image to be used during content build and execution. "
    "This option is only applicable if the Connect server is configured to use off-host execution.",
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_tensorflow(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    new: bool,
    app_id: str | None,
    title: str | None,
    exclude: tuple[str, ...],
    verbose: int,
    directory: str,
    extra_files: Sequence[str],
    env_vars: dict[str, str],
    image: str | None,
    no_verify: bool,
    draft: bool,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    _warn_on_ignored_manifest(directory)

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        path=directory,
        server=server,
        exclude=exclude,
        new=new,
        app_id=app_id,
        title=title,
        env_vars=env_vars,
    )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    deploy_metadata = prepare_deploy_metadata(directory, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    (
        ce.validate_server()
        .validate_app_mode(app_mode=AppModes.TENSORFLOW)
        .make_bundle(
            make_tensorflow_bundle,
            directory,
            extra_files,
            exclude,
            image=image,
        )
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


# noinspection SpellCheckingInspection,DuplicatedCode
@deploy.command(
    name="html",
    short_help="Deploy html content to Posit Connect, Posit Connect Cloud, or shinyapps.io.",
    help=(
        "Deploy an html file, or directory of html files with entrypoint, to Posit Connect, "
        "Posit Connect Cloud, or shinyapps.io."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@cloud_shinyapps_args
@connect_cloud_args
@click.option(
    "--entrypoint",
    "-e",
    help=("The name of the html file that is the landing page."),
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.argument("path", type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_html(
    ctx: click.Context,
    quiet: bool,
    path: str,
    entrypoint: str | None,
    extra_files: tuple[str, ...],
    exclude: tuple[str, ...],
    title: str | None,
    env_vars: dict[str, str],
    verbose: int,
    new: bool,
    app_id: str | None,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    no_verify: bool,
    draft: bool,
    visibility: str | None = None,
    connect_server: api.RSConnectServer | None = None,
    metadata: tuple[str, ...] = tuple(),
    no_metadata: bool = False,
):
    set_verbosity(verbose, quiet)
    output_params(ctx, locals().items())

    if connect_server:
        ce = RSConnectExecutor.fromConnectServer(
            connect_server,
            ctx=ctx,
            account=account,
            token=token,
            secret=secret,
            path=path,
            server=server,
            exclude=exclude,
            new=new,
            app_id=app_id,
            title=title,
            env_vars=env_vars,
        )
    else:
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            account=account,
            token=token,
            secret=secret,
            client_id=client_id,
            client_secret=client_secret,
            use_connect_cloud=connect_cloud,
            path=path,
            server=server,
            exclude=exclude,
            new=new,
            app_id=app_id,
            title=title,
            visibility=visibility,
            env_vars=env_vars,
        )

    # Prepare metadata for upload
    server_version = None
    if isinstance(ce.client, RSConnectClient):
        server_version = ce.client.server_version()
    base_dir = path if isdir(path) else dirname(path)
    deploy_metadata = prepare_deploy_metadata(base_dir, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    (
        ce.validate_server()
        .validate_app_mode(app_mode=AppModes.STATIC)
        .make_bundle(
            make_html_bundle,
            path,
            entrypoint,
            extra_files,
            exclude,
        )
        .deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        .save_deployed_info()
        .emit_task_log()
    )
    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


def resolve_requirements_file(directory: str, requirements_file: str | None, force_generate: bool) -> str | None:
    """
    Determine which requirements file to use.

    Returns None when pip freeze should be used (force_generate=True), otherwise returns
    the provided path or the default "requirements.txt".
    """
    if force_generate:
        _warn_on_ignored_requirements(directory, requirements_file or "requirements.txt")
        return None
    return requirements_file or "requirements.txt"


def generate_deploy_python(
    app_mode: AppMode,
    min_version: str | None = None,
    alias: str | None = None,
    desc: str | None = None,
):
    # ``alias`` defaults to the mode's primary CLI alias (declared in
    # ``AppModes._cli_aliases``); callers pass it explicitly only for
    # secondary aliases (e.g. ``flask`` -> ``PYTHON_API`` alongside ``api``).
    # The bidirectional ``_cli_aliases`` invariant is tested in
    # ``tests/test_models.py``; the factory trusts it.
    alias = alias or app_mode.cli_alias()
    if desc is None:
        desc = app_mode.desc()

    # Only surface a minimum Connect version indicator for recent (2024+) versions.
    version_note = f" [v{min_version}+]" if min_version else ""

    # Only advertise Connect Cloud for content types it accepts; FastAPI,
    # Gradio, Panel, and plain APIs are rejected at validation time.
    cloud_note = ", Posit Connect Cloud," if AppModes.supported_by_connect_cloud(app_mode) else ""

    # noinspection SpellCheckingInspection
    @deploy.command(
        name=alias,
        short_help=f"Deploy a {desc} to Posit Connect{version_note}{cloud_note} or shinyapps.io.",
        help=(
            f"Deploy a {desc} module to Posit Connect{cloud_note} or shinyapps.io (if supported by the platform). "
            'The "directory" argument must refer to an existing directory that contains the application code.'
        ),
        no_args_is_help=True,
    )
    @server_args
    @spcs_args
    @content_args
    @cloud_shinyapps_args
    @connect_cloud_args
    @runtime_environment_args
    @click.option(
        "--entrypoint",
        "-e",
        help=(f"The module and executable object which serves as the entry point for the {desc} (defaults to app)"),
    )
    @click.option(
        "--exclude",
        "-x",
        multiple=True,
        help=(
            "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
            "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
            "This option may be repeated."
        ),
    )
    @click.option(
        "--python",
        "-p",
        type=click.Path(exists=True),
        help="Path to Python interpreter whose environment should be used.",
    )
    @click.option(
        "--override-python-version",
        type=validation.PYTHON_VERSION,
        help=(
            "Python version Connect should use instead of the version from the detected environment, as "
            "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
        ),
    )
    @click.option(
        "--force-generate",
        "-g",
        is_flag=True,
        help='Force generating "requirements.txt", even if it already exists.',
    )
    @click.option(
        "--requirements-file",
        "-r",
        cls=RSConnectOption,
        type=click.Path(dir_okay=False),
        help=(
            "Path to requirements file listing the project dependencies. "
            "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
            "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
            "Must be inside the project directory."
        ),
    )
    @click.option(
        "--package-installer",
        type=click.Choice(PackageInstaller),
        help=(
            "Select the Python package installer for installs in the manifest. By default, behavior is server-driven."
        ),
    )
    @click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
    @click.argument(
        "extra_files",
        nargs=-1,
        type=click.Path(exists=True, dir_okay=False, file_okay=True),
    )
    @visibility_arg
    @quiet_arg
    @cli_exception_handler
    @click.pass_context
    def deploy_app(
        ctx: click.Context,
        quiet: bool,
        name: str | None,
        server: str | None,
        api_key: str | None,
        snowflake_connection_name: str | None,
        insecure: bool,
        cacert: str | None,
        entrypoint: str | None,
        exclude: tuple[str, ...],
        new: bool,
        app_id: str | None,
        title: str | None,
        python: str | None,
        override_python_version: str | None,
        force_generate: bool,
        requirements_file: str | None,
        verbose: int,
        directory: str,
        extra_files: tuple[str, ...],
        visibility: str | None,
        env_vars: dict[str, str],
        image: str | None,
        disable_env_management: bool | None,
        env_management_py: bool | None,
        env_management_r: bool | None,
        exclude_renv: bool,
        account: str | None,
        token: str | None,
        secret: str | None,
        client_id: str | None,
        client_secret: str | None,
        connect_cloud: bool,
        no_verify: bool,
        draft: bool,
        package_installer: PackageInstaller | None,
        metadata: tuple[str, ...],
        no_metadata: bool,
    ):
        set_verbosity(verbose, quiet)
        entrypoint = validate_entry_point(entrypoint, directory)
        extra_files_list = validate_extra_files(directory, extra_files)
        requirements_file = resolve_requirements_file(directory, requirements_file, force_generate)
        environment = Environment.create_python_environment(
            directory,
            requirements_file=requirements_file,
            python=python,
            override_python_version=override_python_version,
            package_manager=package_installer,
        )
        r_environment = None if exclude_renv else REnvironment.create(directory)

        if app_mode == AppModes.PYTHON_SHINY:
            entrypoint = resolve_shiny_express_entrypoint(entrypoint, directory)

        # Get server version for metadata support check
        server_version = None

        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            account=account,
            token=token,
            secret=secret,
            client_id=client_id,
            client_secret=client_secret,
            use_connect_cloud=connect_cloud,
            path=directory,
            server=server,
            exclude=exclude,
            new=new,
            app_id=app_id,
            title=title,
            visibility=visibility,
            disable_env_management=disable_env_management,
            env_vars=env_vars,
        )

        if isinstance(ce.client, RSConnectClient):
            # Update the starlette version if needed. After all users are on Connect
            # 2024.01.1 or later, this can be removed. Requires access to the
            # Connect server version, which may be hidden.
            connect_version_string = ce.client.server_version()
            server_version = connect_version_string
            if connect_version_string:
                environment = fix_starlette_requirements(
                    environment=environment,
                    app_mode=app_mode,
                    connect_version_string=connect_version_string,
                )
            else:
                click.secho(
                    "    Warning: Connect server version is hidden. Skipping starlette requirements check.",
                    fg="yellow",
                )

        # Prepare metadata for upload
        deploy_metadata = prepare_deploy_metadata(directory, metadata, no_metadata, server_version)
        ce.metadata = deploy_metadata

        ce.validate_server()
        ce.validate_app_mode(app_mode=app_mode)
        ce.make_bundle(
            make_api_bundle,
            directory,
            entrypoint,
            app_mode,
            environment,
            extra_files_list,
            exclude,
            image=image,
            env_management_py=env_management_py,
            env_management_r=env_management_r,
            r_environment=r_environment,
        )
        ce.deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
        ce.save_deployed_info()
        ce.emit_task_log()

        ce.verify_and_activate(draft, no_verify)
        ce.emit_content_url()

    return deploy_app


generate_deploy_python(app_mode=AppModes.PYTHON_API)
generate_deploy_python(app_mode=AppModes.PYTHON_API, alias="flask", desc="Flask API")
generate_deploy_python(app_mode=AppModes.PYTHON_FASTAPI)
generate_deploy_python(app_mode=AppModes.DASH_APP)
generate_deploy_python(app_mode=AppModes.STREAMLIT_APP)
generate_deploy_python(app_mode=AppModes.BOKEH_APP)
generate_deploy_python(app_mode=AppModes.PYTHON_SHINY)
generate_deploy_python(app_mode=AppModes.PYTHON_GRADIO, min_version="2024.12.0")
generate_deploy_python(app_mode=AppModes.PYTHON_PANEL, min_version="2025.10.0")


# noinspection SpellCheckingInspection
@deploy.command(
    name="nodejs",
    short_help="Deploy a Node.js application to Posit Connect.",
    help=(
        "Deploy a Node.js application to Posit Connect. "
        'The "directory" argument must refer to an existing directory that contains '
        "a package.json file and a JavaScript or TypeScript entry point."
    ),
    no_args_is_help=True,
)
@server_args
@spcs_args
@content_args
@cloud_shinyapps_args
@click.option(
    "--image",
    "-I",
    help="Target image to be used during content build and execution. "
    "This option is only applicable if the Connect server is configured to use off-host execution.",
)
@click.option(
    "--disable-env-management-node",
    "env_management_node",
    is_flag=True,
    default=None,
    help="Disable Node.js environment management for this bundle. "
    "Connect will not install npm packages. An administrator must install the "
    "required packages on the Connect server.",
    callback=env_management_callback,
)
@click.option(
    "--entrypoint",
    "-e",
    help="The JavaScript or TypeScript file that serves as the entry point for the application "
    "(e.g., app.js, server.ts). Auto-detected from package.json if not specified.",
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--node",
    type=click.Path(exists=True),
    help="Path to the Node.js executable whose version should be used for deployment.",
)
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@visibility_arg
@quiet_arg
@cli_exception_handler
@click.pass_context
def deploy_nodejs(
    ctx: click.Context,
    quiet: bool,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    entrypoint: str | None,
    exclude: tuple[str, ...],
    new: bool,
    app_id: str | None,
    title: str | None,
    node: str | None,
    verbose: int,
    directory: str,
    extra_files: tuple[str, ...],
    visibility: str | None,
    env_vars: dict[str, str],
    image: str | None,
    env_management_node: bool | None,
    account: str | None,
    token: str | None,
    secret: str | None,
    no_verify: bool,
    draft: bool,
    metadata: tuple[str, ...],
    no_metadata: bool,
):
    set_verbosity(verbose, quiet)
    entrypoint = validate_node_entry_point(entrypoint, directory)
    extra_files_list = validate_extra_files(directory, extra_files)
    node_environment = NodeEnvironment.create(directory, node_executable=node)

    app_mode = AppModes.NODE_JS

    server_version = None

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        api_key=api_key,
        snowflake_connection_name=snowflake_connection_name,
        insecure=insecure,
        cacert=cacert,
        account=account,
        token=token,
        secret=secret,
        path=directory,
        server=server,
        exclude=exclude,
        new=new,
        app_id=app_id,
        title=title,
        visibility=visibility,
        disable_env_management=None,
        env_vars=env_vars,
    )

    if isinstance(ce.client, RSConnectClient):
        connect_version_string = ce.client.server_version()
        server_version = connect_version_string

    deploy_metadata = prepare_deploy_metadata(directory, metadata, no_metadata, server_version)
    ce.metadata = deploy_metadata

    ce.validate_server()
    ce.validate_app_mode(app_mode=app_mode)
    ce.make_bundle(
        make_nodejs_bundle,
        directory,
        entrypoint,
        node_environment,
        extra_files_list,
        exclude,
        image=image,
        env_management_node=env_management_node,
    )
    ce.deploy_bundle(activate=not ce.should_deploy_as_draft(draft, no_verify))
    ce.save_deployed_info()
    ce.emit_task_log()

    ce.verify_and_activate(draft, no_verify)
    ce.emit_content_url()


@deploy.command(
    name="other-content",
    short_help="Describe deploying other content to Posit Connect.",
    help="Show help on how to deploy other content to Posit Connect.",
    no_args_is_help=True,
)
def deploy_help():
    text = (
        "To deploy a Shiny application or R Markdown document, use the rsconnect "
        "R package in the RStudio IDE.  Or, use rsconnect::writeManifest "
        "(again in the IDE) to create a manifest.json file and deploy that using "
        "this tool with the command, "
    )
    click.echo("\n".join(textwrap.wrap(text, 79)))
    click.echo()
    click.echo("    %s [-n <name>|-s <url> -k <key>] <manifest-file>" % cli_command("deploy manifest"))
    click.echo()


@cli.group(
    name="write-manifest",
    no_args_is_help=True,
    short_help="Create a manifest.json file for later deployment.",
    help=(
        "Create a manifest.json file for later deployment. This may be used "
        "with the git support provided by Posit Connect or by using the "
        '"deploy manifest" command in this tool.'
    ),
)
def write_manifest():
    pass


@write_manifest.command(
    name="notebook",
    short_help="Create a manifest.json file for a Jupyter notebook.",
    help=(
        "Create a manifest.json file for a Jupyter notebook for later deployment. "
        'This will create an environment file ("requirements.txt") if one does '
        "not exist. All files are created in the same directory as the notebook file."
        "\n\n"
        "FILE is the path to the notebook. With --entrypoint, FILE may instead be the directory containing "
        "the notebook, and defaults to the current directory."
    ),
)
@click.option(
    "--entrypoint",
    "-e",
    help=(
        "The notebook to write a manifest for, relative to FILE. "
        "'write-manifest notebook DIR --entrypoint nb.ipynb' is the same as 'write-manifest notebook DIR/nb.ipynb'."
    ),
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(dir_okay=False),
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.option("--hide-all-input", is_flag=True, default=None, help="Hide all input cells when rendering output")
@click.option("--hide-tagged-input", is_flag=True, default=None, help="Hide input code cells with the 'hide_input' tag")
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.argument("file", required=False, type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@runtime_environment_args
@click.pass_context
def write_manifest_notebook(
    ctx: click.Context,
    overwrite: bool,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    verbose: int,
    file: str | None,
    extra_files: tuple[str, ...],
    image: str | None,
    disable_env_management: bool | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool,
    hide_all_input: bool | None = None,
    hide_tagged_input: bool | None = None,
    package_installer: PackageInstaller | None = None,
    requirements_file: str | None = None,
    entrypoint: str | None = None,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    file, extra_files = resolve_entrypoint_target(file, extra_files, entrypoint, "FILE", False)
    with cli_feedback("Checking arguments"):
        validate_file_is_notebook(file)

        base_dir = dirname(file)
        manifest_path = join(base_dir, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
    with cli_feedback("Inspecting Python environment"):
        environment = Environment.create_python_environment(
            base_dir,
            requirements_file=requirements_file,
            python=python,
            override_python_version=override_python_version,
            package_manager=package_installer,
        )
    r_environment = None if exclude_renv else REnvironment.create(base_dir)

    generate_env = requirements_file is None
    with cli_feedback("Creating manifest.json"):
        environment_file_exists = write_notebook_manifest_json(
            file,
            environment,
            AppModes.JUPYTER_NOTEBOOK,
            extra_files,
            hide_all_input,
            hide_tagged_input,
            image,
            env_management_py,
            env_management_r,
            r_environment,
        )

    if environment_file_exists and not generate_env and environment.source != "uv_lock":
        click.secho(
            "    Warning: %s already exists and will not be overwritten." % environment.filename,
            fg="yellow",
        )
    else:
        with cli_feedback("Creating %s" % environment.filename):
            write_environment_file(environment, base_dir)


@write_manifest.command(
    name="voila",
    short_help="Create a manifest.json file for a Voila notebook.",
    help=(
        "Create a manifest.json file for a Voila notebook for later deployment. "
        'This will create an environment file ("requirements.txt") if one does '
        "not exist. All files are created in the same directory as the notebook file."
    ),
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(exists=True, dir_okay=False),
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.argument("path", type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@click.option("--entrypoint", "-e", help=("The module and executable object which serves as the entry point."))
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--multi-notebook",
    "-m",
    is_flag=True,
    help=("Set the manifest for multi-notebook mode."),
)
@runtime_environment_args
@click.pass_context
def write_manifest_voila(
    ctx: click.Context,
    path: str,
    entrypoint: str | None,
    overwrite: bool,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    verbose: int,
    extra_files: tuple[str, ...],
    exclude: tuple[str, ...],
    image: str | None,
    disable_env_management: bool | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool,
    multi_notebook: bool,
    package_installer: PackageInstaller | None = None,
    requirements_file: str | None = None,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("Checking arguments"):
        base_dir = path if isdir(path) else dirname(path)
        manifest_path = join(base_dir, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
    with cli_feedback("Inspecting Python environment"):
        environment = Environment.create_python_environment(
            base_dir,
            requirements_file=requirements_file,
            override_python_version=override_python_version,
            python=python,
            package_manager=package_installer,
        )
    r_environment = None if exclude_renv else REnvironment.create(base_dir)

    environment_file_exists = exists(join(base_dir, environment.filename))
    generate_env = requirements_file is None
    if environment_file_exists and not generate_env and environment.source != "uv_lock":
        click.secho(
            "    Warning: %s already exists and will not be overwritten." % environment.filename,
            fg="yellow",
        )
    else:
        with cli_feedback("Creating %s" % environment.filename):
            write_environment_file(environment, base_dir)

    with cli_feedback("Creating manifest.json"):
        write_voila_manifest_json(
            path,
            entrypoint,
            environment,
            extra_files,
            exclude,
            generate_env,
            image,
            env_management_py,
            env_management_r,
            r_environment,
            multi_notebook,
        )


@write_manifest.command(
    name="quarto",
    short_help="Create a manifest.json file for Quarto content.",
    help=(
        "Create a manifest.json file for a Quarto document or project for later "
        "deployment. Should the content use the Quarto Jupyter engine, "
        'an environment file ("requirements.txt") is created if one does '
        "not already exist. All files are created in the same directory "
        "as the project."
        "\n\n"
        "FILE_OR_DIRECTORY is the path to a single-file Quarto document or the directory containing a Quarto project."
        " It defaults to the current directory when --entrypoint is given."
    ),
)
@click.option(
    "--entrypoint",
    "-e",
    help=(
        "The Quarto document to write a manifest for, relative to FILE_OR_DIRECTORY. "
        "'write-manifest quarto DIR --entrypoint doc.qmd' is the same as 'write-manifest quarto DIR/doc.qmd'."
    ),
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--quarto",
    "-q",
    type=click.Path(exists=True),
    help="Path to Quarto installation.",
)
@click.option(
    "--python",
    "-p",
    type=click.Path(exists=True),
    help="Path to Python interpreter whose environment should be used.",
)
@click.option(
    "--override-python-version",
    type=validation.PYTHON_VERSION,
    help=(
        "Python version Connect should use instead of the version from the detected environment, as "
        "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
    ),
)
@click.option(
    "--force-generate",
    "-g",
    is_flag=True,
    help='Force generating "requirements.txt", even if it already exists.',
)
@click.option(
    "--requirements-file",
    "-r",
    cls=RSConnectOption,
    type=click.Path(dir_okay=False),
    help=(
        "Path to requirements file listing the project dependencies. "
        "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
        "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
        "Must be inside the project directory."
    ),
)
@click.option(
    "--package-installer",
    type=click.Choice(PackageInstaller),
    help=("Select the Python package installer for installs in the manifest. By default, behavior is server-driven."),
)
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.argument("file_or_directory", required=False, type=click.Path(exists=True, dir_okay=True, file_okay=True))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@runtime_environment_args
@click.pass_context
def write_manifest_quarto(
    ctx: click.Context,
    overwrite: bool,
    exclude: tuple[str, ...],
    quarto: str | None,
    python: str | None,
    override_python_version: str | None,
    force_generate: bool,
    verbose: int,
    file_or_directory: str | None,
    extra_files: tuple[str, ...],
    image: str | None,
    disable_env_management: bool | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool,
    package_installer: PackageInstaller | None,
    requirements_file: str | None,
    entrypoint: str | None = None,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    file_or_directory, extra_files = resolve_entrypoint_target(
        file_or_directory, extra_files, entrypoint, "FILE_OR_DIRECTORY", True
    )

    base_dir = file_or_directory
    if not isdir(file_or_directory):
        base_dir = dirname(file_or_directory)

    with cli_feedback("Checking arguments"):
        manifest_path = join(base_dir, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    with cli_feedback("Inspecting Quarto project"):
        quarto = which_quarto(quarto)
        logger.debug("Quarto: %s" % quarto)
        inspect = quarto_inspect(quarto, file_or_directory)
        engines = validate_quarto_engines(inspect)
        if requirements_file and "jupyter" not in engines:
            raise RSConnectException(
                "--requirements-file is only supported for Quarto content using the Jupyter engine."
            )

    # R/Quarto content can use renv regardless of the Quarto engine, so detect it
    # whenever a lockfile is present unless the user opted out.
    r_environment = None if exclude_renv else REnvironment.create(base_dir)

    environment = None
    generate_env = False
    if "jupyter" in engines:
        requirements_file = resolve_requirements_file(base_dir, requirements_file, force_generate)
        generate_env = requirements_file is None
        with cli_feedback("Inspecting Python environment"):
            environment = Environment.create_python_environment(
                base_dir,
                requirements_file=requirements_file,
                override_python_version=override_python_version,
                python=python,
                package_manager=package_installer,
            )

        environment_file_exists = exists(join(base_dir, environment.filename))
        if environment_file_exists and not generate_env and environment.source != "uv_lock":
            click.secho(
                "    Warning: %s already exists and will not be overwritten." % environment.filename,
                fg="yellow",
            )
        else:
            with cli_feedback("Creating %s" % environment.filename):
                write_environment_file(environment, base_dir)

    with cli_feedback("Creating manifest.json"):
        write_quarto_manifest_json(
            file_or_directory,
            inspect,
            AppModes.STATIC_QUARTO,
            environment,
            extra_files,
            exclude,
            image,
            env_management_py,
            env_management_r,
            r_environment,
        )


@write_manifest.command(
    name="pyproject",
    short_help="Create a manifest.json file from a project's pyproject.toml.",
    help=(
        "Create a manifest.json file for later deployment, for content described by a project's "
        "pyproject.toml. The given directory must contain a pyproject.toml with a [tool.posit.connect] "
        "table specifying app_mode and entrypoint. This will also write the environment file the "
        'manifest references (e.g. "requirements.txt"), regenerating it on each run unless it is '
        "itself the requirements source. Designed as the write-manifest partner for projects "
        "scaffolded by '{cli} quickstart'."
    ),
    no_args_is_help=True,
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--requirements-file",
    "-r",
    type=click.Path(dir_okay=False),
    default=None,
    help=(
        "Path to the requirements source, relative to the project directory. "
        "Overrides ``[tool.posit.connect].requirements_file`` in pyproject.toml; "
        "defaults to ``pyproject.toml`` (the project's declared dependencies). "
        "Pass ``uv.lock`` for a fully resolved manifest, or any ``requirements.txt``-compatible file."
    ),
)
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.option(
    "--exclude-renv",
    "exclude_renv",
    is_flag=True,
    default=False,
    help="Skip renv.lock detection. R dependencies will not be added to the manifest, "
    "even when an renv.lock file is present (in the content directory or at RENV_PATHS_LOCKFILE).",
)
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@cli_exception_handler
@click.pass_context
def write_manifest_pyproject(
    ctx: click.Context,
    overwrite: bool,
    requirements_file: str | None,
    verbose: int,
    exclude_renv: bool,
    directory: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    def quickstart_hint() -> str:
        return "To create a new project with this section already populated, run: %s --help" % cli_command("quickstart")

    pyproject_path = Path(directory) / "pyproject.toml"
    try:
        target = resolve_pyproject_deploy_target(pyproject_path, requirements_file=requirements_file)
    except UnsupportedAppModeError as err:
        raise RSConnectException(str(err)) from err
    except InvalidPyprojectConfigError as err:
        raise RSConnectException(f"{err}\n\n{quickstart_hint()}") from err
    except FileNotFoundError as err:
        raise RSConnectException(f"pyproject.toml not found at {pyproject_path}.\n\n{quickstart_hint()}") from err
    except tomllib.TOMLDecodeError as err:
        raise RSConnectException(f"pyproject.toml could not be parsed: {err}\n\n{quickstart_hint()}") from err

    app_mode = target.app_mode
    entrypoint = target.entrypoint
    extra_files: tuple[str, ...] = tuple()
    excludes: tuple[str, ...] = tuple()

    # renv.lock detection mirrors the dedicated write-manifest commands;
    # --exclude-renv opts out, otherwise detection is driven by the lockfile.
    r_environment = None if exclude_renv else REnvironment.create(directory)

    api_modes = (AppModes.STREAMLIT_APP, AppModes.PYTHON_SHINY, AppModes.PYTHON_FASTAPI, AppModes.PYTHON_API)
    entrypoint_manifest_modes = (
        AppModes.JUPYTER_NOTEBOOK,
        AppModes.JUPYTER_VOILA,
        AppModes.STATIC_QUARTO,
        AppModes.SHINY_QUARTO,
    )
    if app_mode not in api_modes and app_mode not in entrypoint_manifest_modes:
        raise RSConnectException(f"Unsupported app_mode '{target.configured_app_mode}' in {target.table}")

    with cli_feedback("Checking arguments"):
        # The bundle.py writers put manifest.json in different places: API modes
        # write to the project root, while notebook/voila/quarto write next to
        # the entrypoint. Guard the writer's real destination.
        if app_mode in entrypoint_manifest_modes:
            entry_path = Path(directory) / entrypoint
            manifest_dir = entry_path if entry_path.is_dir() else entry_path.parent
        else:
            manifest_dir = Path(directory)
        if (manifest_dir / "manifest.json").exists() and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    def inspect_python_environment() -> Environment:
        # Deliberately not resolve_requirements_file: its default is requirements.txt,
        # while pyproject projects default to pyproject.toml (deploy parity).
        with cli_feedback("Inspecting Python environment"):
            return Environment.create_python_environment(
                directory,
                requirements_file=target.requirements_file,
                override_python_version=None,
            )

    environment: Environment | None = None
    if app_mode in api_modes:
        if app_mode == AppModes.PYTHON_SHINY:
            entrypoint = resolve_shiny_express_entrypoint(entrypoint, directory)
        environment = inspect_python_environment()
        with cli_feedback("Creating manifest.json"):
            write_api_manifest_json(
                directory,
                entrypoint,
                environment,
                app_mode,
                extra_files,
                excludes,
                image=None,
                env_management_py=None,
                env_management_r=None,
                r_environment=r_environment,
            )
    elif app_mode == AppModes.JUPYTER_NOTEBOOK:  # This is "jupyter-static"
        environment = inspect_python_environment()
        with cli_feedback("Creating manifest.json"):
            write_notebook_manifest_json(
                str(Path(directory) / entrypoint),
                environment,
                app_mode,
                extra_files,
                None,
                None,
                image=None,
                env_management_py=None,
                env_management_r=None,
                r_environment=r_environment,
            )
    elif app_mode == AppModes.JUPYTER_VOILA:
        environment = inspect_python_environment()
        with cli_feedback("Creating manifest.json"):
            write_voila_manifest_json(
                directory,
                entrypoint,
                environment,
                extra_files,
                excludes,
                True,
                image=None,
                env_management_py=None,
                env_management_r=None,
                r_environment=r_environment,
                multi_notebook=False,
            )
    elif app_mode in (AppModes.STATIC_QUARTO, AppModes.SHINY_QUARTO):
        path = str(Path(directory) / entrypoint)
        with cli_feedback("Inspecting Quarto project"):
            quarto = which_quarto(None)
            logger.debug("Quarto: %s" % quarto)
            inspect = quarto_inspect(quarto, path)
            engines = validate_quarto_engines(inspect)

        if "jupyter" in engines:
            environment = inspect_python_environment()
        with cli_feedback("Creating manifest.json"):
            # Same target path as deploy (directory/entrypoint), so the manifest
            # lands in the project directory next to pyproject.toml.
            write_quarto_manifest_json(
                path,
                inspect,
                app_mode,
                environment,
                extra_files,
                excludes,
                image=None,
                env_management_py=None,
                env_management_r=None,
                r_environment=r_environment,
            )

    # The manifest references environment.filename (e.g. a requirements.txt
    # generated from pyproject.toml's dependencies), so that file must exist
    # next to manifest.json or deploying from the manifest fails. Regenerate it
    # on every run so deployments pick up dependency changes, but never touch
    # the requirements source itself: it is user-managed, and the inspector
    # strips rsconnect lines from the contents it returns. Quarto with
    # non-Jupyter engines has no environment.
    if environment is not None:
        requirements_source = (Path(directory) / target.requirements_file).resolve()
        if requirements_source != (manifest_dir / environment.filename).resolve():
            with cli_feedback("Creating %s" % environment.filename):
                write_environment_file(environment, str(manifest_dir))


@write_manifest.command(
    name="tensorflow",
    short_help="Create a manifest.json file for TensorFlow content.",
    help=(
        "Create a manifest.json file for a TensorFlow model for later "
        "deployment. All files are created in the same directory "
        "as the content. Requires Posit Connect 2024.05.0 or later."
        "\n\n"
        "DIRECTORY is the path to a directory containing a TensorFlow model."
    ),
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@click.option(
    "--image",
    "-I",
    help="Target image to be used during content build and execution. "
    "This option is only applicable if the Connect server is configured to use off-host execution.",
)
@click.pass_context
def write_manifest_tensorflow(
    ctx: click.Context,
    overwrite: bool,
    exclude: tuple[str, ...],
    verbose: int,
    directory: str,
    extra_files: tuple[str, ...],
    image: str | None,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    with cli_feedback("Checking arguments"):
        manifest_path = join(directory, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    with cli_feedback("Creating manifest.json"):
        write_tensorflow_manifest_json(
            directory,
            extra_files,
            exclude,
            image,
        )


def generate_write_manifest_python(
    app_mode: AppMode,
    alias: str | None = None,
    desc: str | None = None,
):
    # See :func:`generate_deploy_python` for the alias-resolution contract.
    alias = alias or app_mode.cli_alias()
    if desc is None:
        desc = app_mode.desc()

    # noinspection SpellCheckingInspection
    @write_manifest.command(
        name=alias,
        short_help=f"Create a manifest.json file for a {desc}.",
        help=(
            f"Create a manifest.json file for a {desc} for later deployment. This will create an "
            'environment file ("requirements.txt") if one does not exist. All files '
            "are created in the same directory as the API code."
        ),
    )
    @click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
    @click.option(
        "--entrypoint",
        "-e",
        help=(f"The module and executable object which serves as the entry point for the {desc} (defaults to app)"),
    )
    @click.option(
        "--exclude",
        "-x",
        multiple=True,
        help=(
            "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
            "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
            "This option may be repeated."
        ),
    )
    @click.option(
        "--python",
        "-p",
        type=click.Path(exists=True),
        help="Path to Python interpreter whose environment should be used.",
    )
    @click.option(
        "--override-python-version",
        type=validation.PYTHON_VERSION,
        help=(
            "Python version Connect should use instead of the version from the detected environment, as "
            "major.minor.patch or major.minor. major.minor requires Posit Connect 2025.03.0 or later."
        ),
    )
    @click.option(
        "--force-generate",
        "-g",
        is_flag=True,
        help='Force generating "requirements.txt", even if it already exists.',
    )
    @click.option(
        "--requirements-file",
        "-r",
        cls=RSConnectOption,
        type=click.Path(dir_okay=False),
        help=(
            "Path to requirements file listing the project dependencies. "
            "Any file compatible with requirements.txt format, uv.lock, or pyproject.toml is accepted, "
            "a requirements.txt.lock retrieved with '{cli} content get-lockfile' is also supported. "
            "Must be inside the project directory."
        ),
    )
    @click.option(
        "--package-installer",
        type=click.Choice(PackageInstaller),
        help=(
            "Select the Python package installer for installs in the manifest. By default, behavior is server-driven."
        ),
    )
    @click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
    @click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
    @click.argument(
        "extra_files",
        nargs=-1,
        type=click.Path(exists=True, dir_okay=False, file_okay=True),
    )
    @runtime_environment_args
    @click.pass_context
    def manifest_writer(
        ctx: click.Context,
        overwrite: bool,
        entrypoint: str | None,
        exclude: tuple[str, ...],
        python: str | None,
        override_python_version: str | None,
        force_generate: bool,
        verbose: int,
        directory: str,
        extra_files: tuple[str, ...],
        image: str | None,
        disable_env_management: bool | None,
        env_management_py: bool | None,
        env_management_r: bool | None,
        exclude_renv: bool,
        package_installer: PackageInstaller | None,
        requirements_file: str | None,
    ):
        resolved_requirements_file = resolve_requirements_file(directory, requirements_file, force_generate)
        _write_framework_manifest(
            ctx,
            overwrite,
            entrypoint,
            exclude,
            python,
            override_python_version,
            verbose,
            directory,
            extra_files,
            app_mode,
            image,
            env_management_py,
            env_management_r,
            exclude_renv,
            package_installer=package_installer,
            requirements_file=resolved_requirements_file,
        )

    return manifest_writer


generate_write_manifest_python(AppModes.BOKEH_APP)
generate_write_manifest_python(AppModes.DASH_APP)
generate_write_manifest_python(AppModes.PYTHON_API)
generate_write_manifest_python(AppModes.PYTHON_API, alias="flask", desc="Flask API")
generate_write_manifest_python(AppModes.PYTHON_FASTAPI)
generate_write_manifest_python(AppModes.PYTHON_SHINY)
generate_write_manifest_python(AppModes.STREAMLIT_APP)
generate_write_manifest_python(AppModes.PYTHON_GRADIO)
generate_write_manifest_python(AppModes.PYTHON_PANEL)


# noinspection SpellCheckingInspection
@write_manifest.command(
    name="nodejs",
    short_help="Create a manifest.json file for a Node.js application.",
    help=(
        "Create a manifest.json file for a Node.js application for later deployment. "
        "All files are created in the same directory as the application code."
    ),
)
@click.option("--overwrite", "-o", is_flag=True, help="Overwrite manifest.json, if it exists.")
@click.option(
    "--entrypoint",
    "-e",
    help="The JavaScript or TypeScript file that serves as the entry point for the application "
    "(e.g., app.js, server.ts). Auto-detected from package.json if not specified.",
)
@click.option(
    "--exclude",
    "-x",
    multiple=True,
    help=(
        "Specify a glob pattern for ignoring files when building the bundle. Note that your shell may try "
        "to expand this which will not do what you expect. Generally, it's safest to quote the pattern. "
        "This option may be repeated."
    ),
)
@click.option(
    "--node",
    type=click.Path(exists=True),
    help="Path to the Node.js executable whose version should be used.",
)
@click.option(
    "--image",
    "-I",
    help="Target image to be used during content build and execution. "
    "This option is only applicable if the Connect server is configured to use off-host execution.",
)
@click.option(
    "--disable-env-management-node",
    "env_management_node",
    is_flag=True,
    default=None,
    help="Disable Node.js environment management for this bundle.",
    callback=env_management_callback,
)
@click.option("--verbose", "-v", "verbose", is_flag=True, help="Print detailed messages")
@click.argument("directory", type=click.Path(exists=True, dir_okay=True, file_okay=False))
@click.argument(
    "extra_files",
    nargs=-1,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
)
@click.pass_context
def write_manifest_nodejs(
    ctx: click.Context,
    overwrite: bool,
    entrypoint: str | None,
    exclude: tuple[str, ...],
    node: str | None,
    verbose: int,
    directory: str,
    extra_files: tuple[str, ...],
    image: str | None,
    env_management_node: bool | None,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    with cli_feedback("Checking arguments"):
        entrypoint = validate_node_entry_point(entrypoint, directory)
        manifest_path = join(directory, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    with cli_feedback("Inspecting Node.js environment"):
        node_environment = NodeEnvironment.create(directory, node_executable=node)

    with cli_feedback("Creating manifest.json"):
        write_nodejs_manifest_json(
            directory,
            entrypoint,
            node_environment,
            extra_files,
            exclude,
            image,
            env_management_node,
        )


# noinspection SpellCheckingInspection
def _write_framework_manifest(
    ctx: click.Context,
    overwrite: bool,
    entrypoint: str | None,
    exclude: tuple[str, ...],
    python: str | None,
    override_python_version: str | None,
    verbose: int,
    directory: str,
    extra_files: tuple[str, ...],
    app_mode: AppMode,
    image: str | None,
    env_management_py: bool | None,
    env_management_r: bool | None,
    exclude_renv: bool = False,
    package_installer: PackageInstaller | None = None,
    requirements_file: str | None = None,
):
    """
    A common function for writing manifests for APIs as well as Dash, Streamlit, Bokeh, and Panel apps.

    :param overwrite: overwrite the manifest.json, if it exists.
    :param entrypoint: the entry point for the thing being deployed.
    :param exclude: a sequence of exclude glob patterns to exclude files from
                    the deploy.
    :param python: a path to the Python executable to use.
    :param override_python_version: Python version number Connect should use instead of the locally-installed version
    :param verbose: a flag to produce more (debugging) output.
    :param directory: the directory of the thing to deploy.
    :param extra_files: any extra files that should be included.
    :param app_mode: the app mode to use.
    :param image: an optional docker image for off-host execution.
    :param env_management_py: False prevents Connect from managing the Python environment for this bundle.
        The server administrator is responsible for installing packages in the runtime environment. Default = None.
    :param env_management_r: False prevents Connect from managing the R environment for this bundle.
        The server administrator is responsible for installing packages in the runtime environment. Default = None.
    """
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    with cli_feedback("Checking arguments"):
        entrypoint = validate_entry_point(entrypoint, directory)
        manifest_path = join(directory, "manifest.json")

        if exists(manifest_path) and not overwrite:
            raise RSConnectException("manifest.json already exists. Use --overwrite to overwrite.")

    with cli_feedback("Inspecting Python environment"):
        environment = Environment.create_python_environment(
            directory,
            requirements_file=requirements_file,
            override_python_version=override_python_version,
            python=python,
            package_manager=package_installer,
        )
    r_environment = None if exclude_renv else REnvironment.create(directory)

    if app_mode == AppModes.PYTHON_SHINY:
        with cli_feedback("Inspecting Shiny for Python app"):
            entrypoint = resolve_shiny_express_entrypoint(entrypoint, directory)

    with cli_feedback("Creating manifest.json"):
        environment_file_exists = write_api_manifest_json(
            directory,
            entrypoint,
            environment,
            app_mode,
            extra_files,
            exclude,
            image,
            env_management_py,
            env_management_r,
            r_environment,
        )

    generate_env = requirements_file is None
    if environment_file_exists and not generate_env and environment.source != "uv_lock":
        click.secho(
            "    Warning: %s already exists and will not be overwritten." % environment.filename,
            fg="yellow",
        )
    else:
        with cli_feedback("Creating %s" % environment.filename):
            write_environment_file(environment, directory)


@cli.group(no_args_is_help=True, help="Interact with Posit Connect's content API.")
def content():
    pass


# noinspection SpellCheckingInspection,DuplicatedCode
@content.command(
    name="search",
    short_help="Search for content on Posit Connect.",
)
@server_args
@spcs_args
@click.option(
    "--published",
    is_flag=True,
    help="Search only published content.",
)
@click.option(
    "--unpublished",
    is_flag=True,
    help="Search only unpublished content.",
)
@click.option(
    "--content-type",
    type=click.Choice(list(map(str, AppModes._modes))),
    multiple=True,
    help="Filter content results by content type.",
)
@click.option(
    "--r-version",
    type=VersionSearchFilterParamType("r_version"),
    help="Filter content results by R version.",
)
@click.option(
    "--py-version",
    type=VersionSearchFilterParamType("py_version"),
    help="Filter content results by Python version.",
)
@click.option(
    "--title-contains",
    help="Filter content results by title.",
)
@click.option(
    "--order-by",
    type=click.Choice(["created", "last_deployed"]),
    help="Order content results.",
)
# todo: --format option (json, text)
@cli_exception_handler
@click.pass_context
def content_search(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    published: bool,
    unpublished: bool,
    content_type: tuple[str, ...],
    r_version: VersionSearchFilter | None,
    py_version: VersionSearchFilter | None,
    title_contains: str | None,
    order_by: Literal["created", "last_deployed"] | None,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = search_content(
            ce.remote_server, published, unpublished, content_type, r_version, py_version, title_contains, order_by
        )
        json.dump(result, sys.stdout, indent=2)


# noinspection SpellCheckingInspection,DuplicatedCode
@content.command(
    name="describe",
    short_help="Describe a content item on Posit Connect.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    multiple=True,
    required=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The GUID of a content item to describe. This flag can be passed multiple times.",
)
# todo: --format option (json, text)
@click.pass_context
def content_describe(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = get_content(ce.remote_server, guid)
        json.dump(result, sys.stdout, indent=2)


# noinspection SpellCheckingInspection,DuplicatedCode
@content.command(
    name="download-bundle",
    short_help="Download a content item's source bundle.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=ContentGuidWithBundleParamType(),
    metavar="GUID[,BUNDLE_ID]",
    help="The GUID of a content item to download.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    required=True,
    help="Defines the output location for the download.",
)
@click.option(
    "--overwrite",
    is_flag=True,
    help="Overwrite the output file if it already exists.",
)
@click.pass_context
def content_bundle_download(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: ContentGuidWithBundle,
    output: str,
    overwrite: bool,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        if exists(output) and not overwrite:
            raise RSConnectException("The output file already exists: %s" % output)

        result = download_bundle(ce.remote_server, guid)
        if not isinstance(result.response_body, bytes):
            raise RSConnectException("The response body must be bytes (not string or None).")
        with open(output, "wb") as f:
            f.write(result.response_body)


@content.command(
    name="get-lockfile",
    short_help="Download a content item's lockfile.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The GUID of a content item whose lockfile will be downloaded.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    default="requirements.txt.lock",
    show_default=True,
    help="Defines the output location for the lockfile download.",
)
@click.option(
    "--overwrite",
    "-w",
    is_flag=True,
    help="Overwrite the output file if it already exists.",
)
@click.pass_context
def content_get_lockfile(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    output: str,
    overwrite: bool,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        if exists(output) and not overwrite:
            raise RSConnectException("The output file already exists: %s, maybe you want to --overwrite?" % output)

        logger.info("Downloading %s for content %s" % (output, guid))
        result = download_lockfile(ce.remote_server, guid)
        if not isinstance(result.response_body, bytes):
            raise RSConnectException("The response body must be bytes (not string or None).")
        with open(output, "wb") as f:
            f.write(result.response_body)


@content.command(
    name="venv",
    short_help="Replicate a Python environment from Connect",
    help="Create a ENV_PATH Python virtual environment that mimics "
    "the environment of a deployed content item on Posit Connect. "
    "This will use the 'uv' tool to locally create and manage the virtual environment. "
    "If the required Python version isn't already installed, uv will download it automatically."
    "\n\n"
    "run it from the directory of a deployed content item to auto-detect the GUID, "
    "or provide the --guid option to specify a content item explicitly.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    type=StrippedStringParamType(),
    metavar="TEXT",
    help=(
        "The GUID of a content item whose lockfile will be used to build the environment. "
        "If omitted, the last deployed GUID for the current server is detected "
        "from local deployment metadata."
    ),
)
@click.argument("env_path", metavar="ENV_PATH", type=click.Path())
@click.pass_context
def content_venv(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str | None,
    env_path: str,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    uv_path = shutil.which("uv")
    if not uv_path:
        raise RSConnectException(
            "uv is required for `%s`. Make sure it's available in your PATH and try again."
            % cli_command("content venv")
        )

    def _python_version_from_header(header: str | None) -> str:
        header = header or ""
        *_, version = header.split("python=", 1)
        version = version.split(".")[:2]  # major.minor
        return ".".join(version)

    def _guid_for_current_server(server_url: str) -> str | None:
        for candidate in _get_names_to_check(os.getcwd()):
            deployment = AppStore(candidate).get(server_url)
            if deployment:
                return deployment.get("app_guid") or deployment.get("app_id")
        return None

    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()

        guid = guid or _guid_for_current_server(ce.remote_server.url)
        if not guid:
            raise RSConnectException(
                "No GUID provided and none found for this server in local deployment metadata. "
                "Provide --guid or deploy from this directory first."
            )

        result = download_lockfile(ce.remote_server, guid)
        if not isinstance(result.response_body, bytes):
            raise RSConnectException("The response body must be bytes (not string or None).")

        python_version = _python_version_from_header(result.getheader("Generated-By"))
        with tempfile.NamedTemporaryFile("wb") as lockfile:
            lockfile.write(result.response_body)
            lockfile.flush()

            if not exists(env_path):
                uv_venv_cmd = [uv_path, "venv"]
                if python_version:
                    uv_venv_cmd.extend(["--python", python_version])
                uv_venv_cmd.append(env_path)
                venv_result = subprocess.run(uv_venv_cmd, env=dict(os.environ, UV_PYTHON_DOWNLOADS="auto"))
                if venv_result.returncode != 0:
                    raise RSConnectException("uv venv failed with exit code %d" % venv_result.returncode)

            logger.info("Syncing environment %s" % env_path)
            result = subprocess.run([uv_path, "pip", "install", "--python", env_path, "-r", lockfile.name])
            if result.returncode != 0:
                raise RSConnectException("uv pip install failed with exit code %d" % result.returncode)

            logger.info("Environment ready. Activate with: source %s/bin/activate" % env_path)


@content.command(
    name="migrate-to-connect-cloud",
    short_help="Point a local deployment record at existing Posit Connect Cloud content.",
    help=(
        "Rewrite the local deployment record for FILE_OR_DIRECTORY so the next deploy updates an "
        "existing Posit Connect Cloud content item instead of creating a new one. Use this after "
        "migrating shinyapps.io content in Connect Cloud."
        "\n\n"
        "Nothing is copied and no bundle is uploaded: the content must already exist in Connect "
        "Cloud, and only local files are changed."
        "\n\n"
        "A shinyapps.io record is removed once its content has been migrated, since that record "
        "is then dead. A record for a Posit Connect server is kept, because its content still "
        "exists and is still deployable, so the directory can go on deploying to both."
        "\n\n"
        "FILE_OR_DIRECTORY is the same path you pass to `{cli} deploy`. It defaults to the "
        "current directory."
    ),
    no_args_is_help=True,
)
@click.option("--name", "-n", help="The nickname of the saved Posit Connect Cloud account.")
@click.option(
    "--server",
    "-s",
    envvar="CONNECT_SERVER",
    help="The Posit Connect Cloud server, `connect.posit.cloud`. \
(Also settable via CONNECT_SERVER environment variable.)",
)
@connect_cloud_args
@connect_cloud_account_arg
@click.option(
    "--content-id",
    required=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The id of the Posit Connect Cloud content to point at. It is the last part of the \
content URL: https://connect.posit.cloud/{account}/content/{content-id}.",
)
@click.option(
    "--from-server",
    help="The deployment record to migrate, named by a saved server's nickname or its URL \
(`shinyapps.io` works too). Only needed when the local deployment records cover more than \
one server.",
)
@click.option(
    "--overwrite",
    "-o",
    is_flag=True,
    help="Replace an existing Posit Connect Cloud deployment record for this account.",
)
@click.option("--verbose", "-v", count=True, help="Enable verbose output. Use -vv for very verbose (debug) output.")
@click.argument(
    "file_or_directory",
    type=click.Path(exists=True, dir_okay=True, file_okay=True),
    default=os.curdir,
)
@cli_exception_handler
@click.pass_context
def content_migrate_to_connect_cloud(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    account: str | None,
    client_id: str | None,
    client_secret: str | None,
    connect_cloud: bool,
    content_id: str,
    from_server: str | None,
    overwrite: bool,
    file_or_directory: str,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    ce = RSConnectExecutor(
        ctx=ctx,
        name=name,
        server=server,
        account=account,
        client_id=client_id,
        client_secret=client_secret,
        use_connect_cloud=connect_cloud,
        path=file_or_directory,
        # The record this command rewrites must not also choose the account it is
        # pointed at; the Connect Cloud target has to be named.
        infer_target=False,
    ).validate_server()
    if not isinstance(ce.remote_server, ConnectCloudServer):
        raise RSConnectException(
            "`%s` requires a Posit Connect Cloud account. "
            "Pass --connect-cloud with -A/--account, or -n with a saved Connect Cloud nickname."
            % cli_command("content migrate-to-connect-cloud")
        )

    with cli_feedback("Migrating the deployment record"):
        record = ce.migrate_to_connect_cloud(content_id, from_server=from_server, overwrite=overwrite)

    click.echo('Found "%s" in Posit Connect Cloud.' % record["title"])
    click.echo("The deployment record for %s now points at %s" % (file_or_directory, record["app_url"]))
    click.echo("The next deploy will update that content item rather than create a new one.")


@content.group(no_args_is_help=True, help="Manage git repository configuration for content items.")
def repository():
    pass


@repository.command(
    name="show",
    short_help="Show git repository configuration for a content item.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="GUID",
    help="The GUID of the content item.",
)
@cli_exception_handler
@click.pass_context
def repository_show(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    verbose: int,
):
    """Show the git repository configuration for a content item."""
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.client, RSConnectClient):
            raise requires_connect_server()

        repo_info = ce.client.get_repository(guid)
        if repo_info is None:
            click.echo("Content item is not git-managed.", err=True)
            ctx.exit(1)
        else:
            json.dump(repo_info, sys.stdout, indent=2)
            click.echo()  # newline after JSON


@repository.command(
    name="delete",
    short_help="Remove git repository configuration from a content item.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="GUID",
    help="The GUID of the content item.",
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    help="Skip confirmation prompt.",
)
@cli_exception_handler
@click.pass_context
def repository_delete(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    force: bool,
    verbose: int,
):
    """Remove git repository configuration from a content item.

    This will stop automatic redeployment on git commits. The content item
    will remain deployed but will no longer be git-managed.
    """
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    if not force:
        click.confirm(
            f"Are you sure you want to remove git configuration from content {guid}?",
            abort=True,
        )

    with cli_feedback("Removing git repository configuration..."):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.client, RSConnectClient):
            raise requires_connect_server()

        ce.client.delete_repository(guid)
    click.echo("Git repository configuration removed successfully.")


@repository.command(
    name="redeploy",
    short_help="Trigger a new deployment from the git repository.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="GUID",
    help="The GUID of the content item.",
)
@click.option(
    "--ref",
    "-r",
    default=None,
    help="Git ref to deploy from (branch, tag, or commit SHA). Uses the configured branch if not specified.",
)
@cli_exception_handler
@click.pass_context
def repository_redeploy(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    ref: str | None,
    verbose: int,
):
    """Trigger a new deployment from the git repository.

    This creates a new bundle from the git repository and deploys it.
    Optionally specify a different ref (branch, tag, or commit) to deploy from.
    """
    set_verbosity(verbose)
    output_params(ctx, locals().items())

    with cli_feedback("Creating bundle from git repository..."):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.client, RSConnectClient):
            raise requires_connect_server()

        result = ce.client.create_bundle_from_repository(guid, ref=ref)

    click.echo(f"Bundle created: {result['bundle_id']}")
    click.echo(f"Task ID: {result['task_id']}")

    # Wait for the bundling task to complete, then deploy
    click.echo("Waiting for bundle creation...")
    _, task_status = ce.client.wait_for_task(result["task_id"], log_callback=lambda msg: logger.info(msg))

    if task_status.get("error"):
        raise RSConnectException(f"Bundle creation failed: {task_status.get('error')}")

    click.echo("Deploying bundle...")
    deploy_result = ce.client.content_deploy(guid, bundle_id=result["bundle_id"])

    click.echo(f"Deployment task started: {deploy_result['task_id']}")


@content.group(no_args_is_help=True, help="Build content on Posit Connect.")
def build():
    pass


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(
    name="add", short_help="Mark a content item for build. Use `build run` to invoke the build on the Connect server."
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=ContentGuidWithBundleParamType(),
    multiple=True,
    metavar="GUID[,BUNDLE_ID]",
    help="Add a content item by its guid. This flag can be passed multiple times.",
)
@click.pass_context
def add_content_build(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: tuple[ContentGuidWithBundle, ...],
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        build_add_content(ce.remote_server, guid)
        if len(guid) == 1:
            logger.info('Added "%s".' % guid[0])
        else:
            logger.info("Bulk added %d content items." % len(guid))


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(
    name="rm",
    short_help="Remove a content item from the list of content that are tracked for build. "
    + "Use `build ls` to view the tracked content.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="Remove a content item by guid.",
)
@click.option(
    "--all",
    is_flag=True,
    # TODO: Ask for confirmation?
    help="Remove all content items from the list of content tracked for build.",
)
@click.option(
    "--purge",
    "-p",
    is_flag=True,
    help="Remove build history and log files from the local filesystem.",
)
@click.pass_context
def remove_content_build(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str | None,
    all: bool,
    purge: bool,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, RSConnectServer):
            raise requires_connect_server()
        guids = build_remove_content(ce.remote_server, guid, all, purge)
        if len(guids) == 1:
            logger.info('Removed "%s".' % guids[0])
        else:
            logger.info("Removed %d content items." % len(guids))


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(
    name="ls", short_help="List the content items that are being tracked for build on a given Connect server."
)
@server_args
@spcs_args
@click.option(
    "--status",
    type=click.Choice(BuildStatus._all),
    help="Filter results by status of the build operation.",
)
@click.option(
    "--guid",
    "-g",
    multiple=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="Check the local build state of a specific content item. This flag can be passed multiple times.",
)
# todo: --format option (json, text)
@click.pass_context
def list_content_build(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    status: str | None,
    guid: str,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = build_list_content(ce.remote_server, guid, status)
        json.dump(result, sys.stdout, indent=2)


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(name="history", short_help="Get the build history for a content item.")
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The guid of the content item.",
)
# todo: --format option (json, text)
@click.pass_context
def get_build_history(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        )
        ce.validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = build_history(ce.remote_server, guid)
        json.dump(result, sys.stdout, indent=2)


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(
    name="logs",
    short_help="Print the logs for a content build.",
)
@server_args
@spcs_args
@click.option(
    "--guid",
    "-g",
    required=True,
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The guid of the content item.",
)
@click.option(
    "--task-id",
    "-t",
    type=StrippedStringParamType(),
    metavar="TEXT",
    help="The task ID of the build.",
)
@click.option(
    "--format",
    "-f",
    type=click.Choice(LogOutputFormat._all),
    default=LogOutputFormat.DEFAULT,
    help="The output format of the logs. Defaults to text.",
)
@click.pass_context
def get_build_logs(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    guid: str,
    task_id: str | None,
    format: LogOutputFormat.All,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        for line in emit_build_log(ce.remote_server, guid, format, task_id):
            sys.stdout.write(line)


# noinspection SpellCheckingInspection,DuplicatedCode
@build.command(
    name="run",
    short_help="Start building content on a given Connect server.",
)
@server_args
@spcs_args
@click.option(
    "--parallelism",
    type=click.IntRange(min=1, clamp=True),
    default=1,
    help="Defines the number of builds that can run concurrently. Defaults to 1.",
)
@click.option("--aborted", is_flag=True, hidden=True, help="Build content that is in the ABORTED state.")
@click.option("--error", is_flag=True, hidden=True, help="Build content that is in the ERROR state.")
@click.option("--running", is_flag=True, hidden=True, help="Build content that is in the RUNNING state.")
@click.option(
    "--retry",
    is_flag=True,
    help="Build all content that is in the NEEDS_BUILD, ABORTED, ERROR, or RUNNING state.",
)
@click.option("--all", is_flag=True, help="Build all content, even if it is already marked as COMPLETE.")
@click.option(
    "--poll-wait",
    type=click.IntRange(min=1, clamp=True),
    default=1,
    help="Defines the number of seconds between polls when polling for build output. Defaults to 1.",
)
@click.option(
    "--format",
    "-f",
    type=click.Choice(LogOutputFormat._all),
    default=LogOutputFormat.DEFAULT,
    help="The output format of the logs. Defaults to text.",
)
@click.option(
    "--debug",
    is_flag=True,
    help="Log stacktraces from exceptions during background operations.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Always build content even if a build is already marked as running.",
)
@click.pass_context
def start_content_build(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    parallelism: int,
    aborted: bool,
    error: bool,
    running: bool,
    retry: bool,
    all: bool,
    poll_wait: int,
    format: LogOutputFormat.All,
    debug: bool,
    force: bool,
    verbose: int,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    logger.set_log_output_format(format)
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        build_start(ce.remote_server, parallelism, aborted, error, running, retry, all, poll_wait, debug, force)


@cli.group(no_args_is_help=True, help="Interact with Posit Connect's system API.")
def system():
    pass


@system.group(no_args_is_help=True, help="Interact with Posit Connect's system caches.")
def caches():
    pass


# noinspection SpellCheckingInspection,DuplicatedCode
@caches.command(
    name="list",
    short_help="List runtime caches present on a Posit Connect server.",
)
@server_args
@spcs_args
def system_caches_list(
    name: str,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
):
    set_verbosity(verbose)
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            None,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        result = ce.runtime_caches
        json.dump(result, sys.stdout, indent=2)


# noinspection SpellCheckingInspection,DuplicatedCode
@caches.command(
    name="delete",
    short_help="Delete a runtime cache on a Posit Connect server.",
)
@server_args
@spcs_args
@click.option(
    "--language",
    "-l",
    help="The language of the target cache.",
    required=True,
)
@click.option(
    "--version",
    "-V",
    help="The version of the target cache.",
    required=True,
)
@click.option(
    "--image-name",
    "-I",
    default="Local",
    help='The image name of the target cache\'s execution environment. Defaults to "Local".',
)
@click.option(
    "--dry-run",
    "-d",
    is_flag=True,
    help="If true, verify that deletion would occur, but do not delete.",
)
@click.pass_context
def system_caches_delete(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    language: str,
    version: str,
    image_name: str,
    dry_run: bool,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        ce.delete_runtime_cache(language, version, image_name, dry_run)


def _parse_installations(values: tuple[str, ...]) -> list[EnvironmentInstallation] | None:
    if not values:
        return None
    results: list[EnvironmentInstallation] = []
    for v in values:
        if "=" not in v:
            raise click.BadParameter(f"Expected VERSION=PATH format, got '{v}'")
        version, path = v.split("=", 1)
        results.append(EnvironmentInstallation(version=version, path=path))
    return results


def _parse_mounts(values: tuple[str, ...]) -> list[EnvironmentVolumeMount] | None:
    if not values:
        return None
    results: list[EnvironmentVolumeMount] = []
    for v in values:
        parts = dict(p.split("=", 1) if "=" in p else (p, "") for p in v.split(","))
        volume_type = parts.get("type", "")
        if not volume_type:
            raise click.BadParameter(f"Mount must include 'type=nfs' or 'type=pvc': '{v}'")
        target_path = parts.get("target", "")
        if not target_path:
            raise click.BadParameter(f"Mount must include 'target=/path': '{v}'")
        if volume_type not in ("nfs", "pvc"):
            raise click.BadParameter(f"Unsupported mount type '{volume_type}'. Must be 'nfs' or 'pvc'.")
        source: dict[str, str | None] = {"volume_type": volume_type}
        if volume_type == "nfs":
            source["nfs_host"] = parts.get("nfs_host")
            source["nfs_export_path"] = parts.get("nfs_export_path")
        elif volume_type == "pvc":
            source["pvc_name"] = parts.get("pvc_name")
        target: dict[str, str | bool | None] = {"path": target_path}
        read_only = "readonly" in parts or parts.get("read_only") == "true"
        target["read_only"] = read_only if read_only else None
        results.append({"source": source, "target": target})  # type: ignore[arg-type]
    return results


@cli.group(no_args_is_help=True, help="Manage execution environments on Posit Connect.")
def environment():
    pass


@environment.command(name="list", short_help="List execution environments.")
@server_args
@spcs_args
@output_format_option("Print the environments as text, or as a JSON array of the objects Connect returns.")
@cli_exception_handler
@click.pass_context
def environment_list(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    output_format: str,
):
    if output_format == "json":
        _set_json_verbosity(verbose)
    else:
        set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = list_environments(ce.remote_server)
        if output_format == "json":
            click.echo(json.dumps(result, indent=2))
        elif not result:
            click.echo("No environments found.")
        else:
            for env in result:
                title = env.get("title") or env.get("name") or "(untitled)"
                click.echo("%s  %s" % (env["guid"], title))


@environment.command(name="show", short_help="Show a single execution environment.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@cli_exception_handler
@click.pass_context
def environment_show(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = get_environment(ce.remote_server, guid)
        json.dump(result, sys.stdout, indent=2)


@environment.command(name="add", short_help="Create a new execution environment.")
@server_args
@spcs_args
@click.argument("image")
@click.option("--title", "-T", default=None, help="A human-readable title for the environment.")
@click.option("--description", "-d", default=None, help="A description for the environment.")
@click.option(
    "--matching",
    "-m",
    default=None,
    type=click.Choice(["any", "exact", "none"]),
    help="The image selection strategy.",
)
@click.option("--supervisor", default=None, help="Path to the per-image supervisor script.")
@click.option(
    "--python",
    "python_installations",
    multiple=True,
    help="A Python installation as VERSION=PATH. Example: 3.11.6=/opt/python/3.11.6/bin/python",
)
@click.option(
    "--quarto",
    "quarto_installations",
    multiple=True,
    help="A Quarto installation as VERSION=PATH. Example: 1.4.555=/opt/quarto/1.4.555/bin/quarto",
)
@click.option(
    "--r",
    "r_installations",
    multiple=True,
    help="An R installation as VERSION=PATH. Example: 4.3.2=/opt/R/4.3.2/bin/R",
)
@click.option(
    "--tensorflow",
    "tensorflow_installations",
    multiple=True,
    help="A TensorFlow installation as VERSION=PATH. Example: 2.14.0=/opt/tensorflow/2.14.0",
)
@click.option(
    "--mount",
    "mounts",
    multiple=True,
    help=(
        "A volume mount as comma-separated key=value pairs. Required keys: type (nfs or pvc), target. "
        "NFS example: type=nfs,nfs_host=nas.example.com,nfs_export_path=/shared/data,target=/mnt/data. "
        "PVC example: type=pvc,pvc_name=my-claim,target=/mnt/storage,read_only=true"
    ),
)
@click.option("--allow-user", multiple=True, type=StrippedStringParamType(), help="A user GUID to grant access.")
@click.option("--allow-group", multiple=True, type=StrippedStringParamType(), help="A group GUID to grant access.")
@click.option("--clear-permissions", is_flag=True, default=False, help="Remove all existing permissions.")
@cli_exception_handler
@click.pass_context
def environment_add(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    image: str,
    title: str | None,
    description: str | None,
    matching: str | None,
    supervisor: str | None,
    python_installations: tuple[str, ...],
    quarto_installations: tuple[str, ...],
    r_installations: tuple[str, ...],
    tensorflow_installations: tuple[str, ...],
    mounts: tuple[str, ...],
    allow_user: tuple[str, ...],
    allow_group: tuple[str, ...],
    clear_permissions: bool,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = create_environment(
            ce.remote_server,
            image=image,
            title=title,
            description=description,
            matching=matching,
            supervisor=supervisor,
            python=_parse_installations(python_installations),
            quarto=_parse_installations(quarto_installations),
            r=_parse_installations(r_installations),
            tensorflow=_parse_installations(tensorflow_installations),
            volume_mounts=_parse_mounts(mounts),
            user_guids=list(allow_user) if (allow_user or clear_permissions) else None,
            group_guids=list(allow_group) if (allow_group or clear_permissions) else None,
        )
        json.dump(result, sys.stdout, indent=2)


@environment.command(name="edit", short_help="Update an existing execution environment.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@click.option("--title", "-T", default=None, help="A new title for the environment.")
@click.option("--description", "-d", default=None, help="A new description for the environment.")
@click.option(
    "--matching",
    "-m",
    default=None,
    type=click.Choice(["any", "exact", "none"]),
    help="The image selection strategy.",
)
@click.option("--supervisor", default=None, help="Path to the per-image supervisor script.")
@click.option(
    "--python",
    "python_installations",
    multiple=True,
    help="A Python installation as VERSION=PATH. Example: 3.11.6=/opt/python/3.11.6/bin/python",
)
@click.option(
    "--quarto",
    "quarto_installations",
    multiple=True,
    help="A Quarto installation as VERSION=PATH. Example: 1.4.555=/opt/quarto/1.4.555/bin/quarto",
)
@click.option(
    "--r",
    "r_installations",
    multiple=True,
    help="An R installation as VERSION=PATH. Example: 4.3.2=/opt/R/4.3.2/bin/R",
)
@click.option(
    "--tensorflow",
    "tensorflow_installations",
    multiple=True,
    help="A TensorFlow installation as VERSION=PATH. Example: 2.14.0=/opt/tensorflow/2.14.0",
)
@click.option(
    "--mount",
    "mounts",
    multiple=True,
    help=(
        "A volume mount as comma-separated key=value pairs. Required keys: type (nfs or pvc), target. "
        "NFS example: type=nfs,nfs_host=nas.example.com,nfs_export_path=/shared/data,target=/mnt/data. "
        "PVC example: type=pvc,pvc_name=my-claim,target=/mnt/storage,read_only=true"
    ),
)
@click.option("--allow-user", multiple=True, type=StrippedStringParamType(), help="A user GUID to grant access.")
@click.option("--allow-group", multiple=True, type=StrippedStringParamType(), help="A group GUID to grant access.")
@click.option("--clear-permissions", is_flag=True, default=False, help="Remove all existing permissions.")
@cli_exception_handler
@click.pass_context
def environment_edit(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
    title: str | None,
    description: str | None,
    matching: str | None,
    supervisor: str | None,
    python_installations: tuple[str, ...],
    quarto_installations: tuple[str, ...],
    r_installations: tuple[str, ...],
    tensorflow_installations: tuple[str, ...],
    mounts: tuple[str, ...],
    allow_user: tuple[str, ...],
    allow_group: tuple[str, ...],
    clear_permissions: bool,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = update_environment(
            ce.remote_server,
            guid=guid,
            title=title,
            description=description,
            matching=matching,
            supervisor=supervisor,
            python=_parse_installations(python_installations),
            quarto=_parse_installations(quarto_installations),
            r=_parse_installations(r_installations),
            tensorflow=_parse_installations(tensorflow_installations),
            volume_mounts=_parse_mounts(mounts),
            user_guids=list(allow_user) if (allow_user or clear_permissions) else None,
            group_guids=list(allow_group) if (allow_group or clear_permissions) else None,
        )
        json.dump(result, sys.stdout, indent=2)


@environment.command(name="remove", short_help="Delete an execution environment.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@cli_exception_handler
@click.pass_context
def environment_remove(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        delete_environment(ce.remote_server, guid)
        click.echo("Deleted environment %s." % guid)


@cli.group(no_args_is_help=True, help="Manage OAuth integrations on Posit Connect.")
def integration():
    pass


@integration.command(name="list", short_help="List OAuth integrations.")
@server_args
@spcs_args
@output_format_option("Print the integrations as text, or as a JSON array of the objects Connect returns.")
@cli_exception_handler
@click.pass_context
def integration_list(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    output_format: str,
):
    if output_format == "json":
        _set_json_verbosity(verbose)
    else:
        set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = list_oauth_integrations(ce.remote_server)
        if output_format == "json":
            click.echo(json.dumps(result, indent=2))
        elif not result:
            click.echo("No integrations found.")
        else:
            for item in result:
                label = item.get("name") or item.get("template") or "(unnamed)"
                click.echo("%s  %s" % (item["guid"], label))


@integration.command(name="show", short_help="Show a single OAuth integration.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@cli_exception_handler
@click.pass_context
def integration_show(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = get_oauth_integration(ce.remote_server, guid)
        json.dump(result, sys.stdout, indent=2)


@integration.command(name="add", short_help="Create a new OAuth integration.")
@server_args
@spcs_args
@click.option("--template", "-t", required=True, help="The template key (e.g. 'custom').")
@click.option("--integration-name", "-N", default=None, help="A display name for the integration.")
@click.option("--description", "-d", default=None, help="A description for the integration.")
@click.option(
    "--config",
    "-C",
    multiple=True,
    type=KeyValueParamType(),
    metavar="KEY=VALUE",
    help="A config field as key=value. Repeat for multiple fields.",
)
@click.option("--allow-user", multiple=True, type=StrippedStringParamType(), help="A user GUID to grant access.")
@click.option("--allow-group", multiple=True, type=StrippedStringParamType(), help="A group GUID to grant access.")
@cli_exception_handler
@click.pass_context
def integration_add(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    template: str,
    integration_name: str | None,
    description: str | None,
    config: tuple[tuple[str, str], ...],
    allow_user: tuple[str, ...],
    allow_group: tuple[str, ...],
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        config_dict: dict[str, object] = dict(config)
        result = create_oauth_integration(
            ce.remote_server,
            template=template,
            config=config_dict,
            name=integration_name,
            description=description,
            user_guids=list(allow_user) if allow_user else None,
            group_guids=list(allow_group) if allow_group else None,
        )
        json.dump(result, sys.stdout, indent=2)


@integration.command(name="edit", short_help="Update an existing OAuth integration.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@click.option("--integration-name", "-N", default=None, help="A new display name for the integration.")
@click.option("--description", "-d", default=None, help="A new description for the integration.")
@click.option(
    "--config",
    "-C",
    multiple=True,
    type=KeyValueParamType(),
    metavar="KEY=VALUE",
    help="A config field as key=value. Merges with existing config. Repeat for multiple fields.",
)
@click.option("--allow-user", multiple=True, type=StrippedStringParamType(), help="A user GUID to grant access.")
@click.option("--allow-group", multiple=True, type=StrippedStringParamType(), help="A group GUID to grant access.")
@cli_exception_handler
@click.pass_context
def integration_edit(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
    integration_name: str | None,
    description: str | None,
    config: tuple[tuple[str, str], ...],
    allow_user: tuple[str, ...],
    allow_group: tuple[str, ...],
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        config_dict: dict[str, object] | None = dict(config) if config else None
        result = update_oauth_integration(
            ce.remote_server,
            guid=guid,
            config=config_dict,
            name=integration_name,
            description=description,
            user_guids=list(allow_user) if allow_user else None,
            group_guids=list(allow_group) if allow_group else None,
        )
        json.dump(result, sys.stdout, indent=2)


@integration.command(name="remove", short_help="Delete an OAuth integration.")
@server_args
@spcs_args
@click.argument("guid", type=StrippedStringParamType())
@cli_exception_handler
@click.pass_context
def integration_remove(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    guid: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        delete_oauth_integration(ce.remote_server, guid)
        click.echo("Deleted integration %s." % guid)


@integration.group(name="templates", no_args_is_help=True, help="List and inspect OAuth integration templates.")
def integration_templates():
    pass


@integration_templates.command(name="list", short_help="List available OAuth templates.")
@server_args
@spcs_args
@output_format_option("Print the templates as text, or as a JSON array of the objects Connect returns.")
@cli_exception_handler
@click.pass_context
def integration_templates_list(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    output_format: str,
):
    if output_format == "json":
        _set_json_verbosity(verbose)
    else:
        set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = list_oauth_templates(ce.remote_server)
        if output_format == "json":
            click.echo(json.dumps(result, indent=2))
        elif not result:
            click.echo("No templates found.")
        else:
            for t in result:
                click.echo("%s  %s" % (t["id"], t.get("name") or ""))


@integration_templates.command(name="show", short_help="Show details of an OAuth template.")
@server_args
@spcs_args
@click.argument("template_id", type=StrippedStringParamType())
@cli_exception_handler
@click.pass_context
def integration_templates_show(
    ctx: click.Context,
    name: str | None,
    server: str | None,
    api_key: str | None,
    snowflake_connection_name: str | None,
    insecure: bool,
    cacert: str | None,
    verbose: int,
    template_id: str,
):
    set_verbosity(verbose)
    output_params(ctx, locals().items())
    with cli_feedback("", stderr=True):
        ce = RSConnectExecutor(
            ctx=ctx,
            name=name,
            server=server,
            api_key=api_key,
            snowflake_connection_name=snowflake_connection_name,
            insecure=insecure,
            cacert=cacert,
            logger=None,
        ).validate_server()
        if not isinstance(ce.remote_server, (RSConnectServer, SPCSConnectServer)):
            raise requires_connect_server()
        result = get_oauth_template(ce.remote_server, template_id)
        json.dump(result, sys.stdout, indent=2)


if __name__ == "__main__":
    cli()
    click.echo()
    click.echo()
