"""Help text and messages name commands the way the user invoked this CLI,
which differs when another CLI mounts it (e.g. ``posit connect``)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import click
import pytest
from click.testing import CliRunner

from rsconnect.api import RSConnectExecutor
from rsconnect.main import cli
from rsconnect.metadata import ServerStore
from rsconnect.cli_name import CLI_NAME_META_KEY, cli_name


def _posit_with_cli_mounted() -> click.Group:
    """`posit connect …` mounting the whole rsconnect CLI."""

    @click.group()
    def posit() -> None:
        pass

    posit.add_command(cli, "connect")
    return posit


def _posit_with_commands_mounted() -> click.Group:
    """`posit connect …` mounting rsconnect's commands one by one."""

    @click.group()
    def posit() -> None:
        pass

    @posit.group()
    def connect() -> None:
        pass

    for name, command in cli.commands.items():
        connect.add_command(command, name)
    return posit


@pytest.fixture(params=[_posit_with_cli_mounted, _posit_with_commands_mounted], ids=["cli", "commands"])
def posit(request: pytest.FixtureRequest) -> click.Group:
    return request.param()


@pytest.fixture
def offline() -> Iterator[None]:
    """Accept the saved shinyapps.io credentials without asking shinyapps.io."""
    with mock.patch.object(RSConnectExecutor, "validate_server", lambda self: self):  # pyright: ignore
        yield


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ServerStore]:
    store = ServerStore(base_dir=str(tmp_path))
    store.set("shiny", "https://api.shinyapps.io", account_name="acct", token="token", secret="c2VjcmV0")
    with (
        mock.patch("rsconnect.main.server_store", store),
        mock.patch("rsconnect.api.ServerStore", return_value=store),
    ):
        yield store


def _help_pages(group: click.Group, path: list[str]) -> Iterator[list[str]]:
    """The args for `--help` on the group and every command below it, hidden aliases included."""
    yield path
    for name, command in group.commands.items():
        if isinstance(command, click.Group):
            yield from _help_pages(command, path + [name])
        else:
            yield path + [name]


def _invoke(group: click.Group, args: list[str]) -> str:
    result = CliRunner().invoke(group, args, env={"CONNECT_SERVER": None, "CONNECT_API_KEY": None})
    return result.output


class TestHelp:
    def test_no_help_page_shows_the_placeholder_or_rsconnect_commands(self, posit: click.Group):
        for path in _help_pages(cli, []):
            output = _invoke(posit, ["connect", *path, "--help"])
            assert "{cli}" not in output, path
            # "rsconnect" alone may still name the R package or the rsconnect-python project.
            assert "rsconnect " not in output.replace("rsconnect R package", ""), (path, output)

    def test_help_names_the_mounting_cli(self, posit: click.Group):
        output = _invoke(posit, ["connect", "logout", "--help"])
        assert "use 'posit connect server remove' to delete the entry" in " ".join(output.split())

    def test_option_help_names_the_mounting_cli(self, posit: click.Group):
        output = _invoke(posit, ["connect", "deploy", "api", "--help"])
        assert "'posit connect content get-lockfile'" in " ".join(output.split())

    def test_standalone_help_names_rsconnect(self):
        output = " ".join(_invoke(cli, ["logout", "--help"]).split())
        assert "use 'rsconnect server remove' to delete the entry" in output
        assert "{cli}" not in output


class TestMessages:
    def test_echoed_guidance_names_the_mounting_cli(self, posit: click.Group, store: ServerStore):
        store.remove_by_name("shiny")
        output = _invoke(posit, ["connect", "server", "list"])
        assert "To add a server, see `posit connect server add --help`." in output

    def test_errors_name_the_mounting_cli(self, posit: click.Group, store: ServerStore):
        output = _invoke(posit, ["connect", "add", "-n", "x"])
        assert "`posit connect server add` requires -s/--server" in output

    @pytest.mark.usefixtures("offline")
    def test_nested_command_error_names_the_command_as_invoked(self, posit: click.Group, store: ServerStore):
        output = _invoke(posit, ["connect", "content", "build", "ls", "-n", "shiny"])
        assert "`posit connect content build ls` requires a Posit Connect server." in output

    def test_quickstart_names_the_mounting_cli(
        self, posit: click.Group, store: ServerStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.chdir(tmp_path)
        output = _invoke(posit, ["connect", "quickstart", "streamlit", "hello_app"])
        assert "To deploy:       posit connect deploy pyproject ." in output
        readme = (tmp_path / "hello_app" / "README.md").read_text()
        assert "scaffolded by `posit connect quickstart`" in readme
        assert "\nposit connect deploy pyproject .\n" in readme

        output = _invoke(posit, ["connect", "quickstart", "quarto-shiny", "other_app"])
        assert "`posit connect quickstart` does not yet support 'quarto-shiny'" in output

    @pytest.mark.usefixtures("offline")
    def test_standalone_errors_name_rsconnect(self, store: ServerStore):
        assert "`rsconnect server add` requires" in _invoke(cli, ["add", "-n", "x"])
        output = _invoke(cli, ["content", "build", "ls", "-n", "shiny"])
        assert "`rsconnect content build ls` requires a Posit Connect server." in output


class TestCliName:
    def test_outside_a_command_it_is_rsconnect(self):
        assert cli_name() == "rsconnect"

    def test_the_mounting_cli_can_name_it(self):
        @click.group()
        @click.pass_context
        def posit(ctx: click.Context) -> None:
            ctx.meta[CLI_NAME_META_KEY] = "posit-cli connect"

        @posit.command()
        def which() -> None:
            click.echo(cli_name())

        posit.add_command(cli, "connect")

        assert _invoke(posit, ["which"]).strip() == "posit-cli connect"
        assert "`posit-cli connect server add` requires" in _invoke(posit, ["connect", "add", "-n", "x"])

    def test_another_clis_context_is_not_a_mount(self):
        # mkdocs-click documents these commands while `mkdocs build` runs.
        with click.Context(click.Command("build"), info_name="mkdocs build"):
            assert cli_name() == "rsconnect"

    def test_help_attributes_are_filled_in(self):
        # mkdocs-click reads these attributes rather than rendering help.
        def commands(command: click.Command) -> Iterator[click.Command]:
            yield command
            if isinstance(command, click.Group):
                for subcommand in command.commands.values():
                    yield from commands(subcommand)

        for command in commands(cli):
            for obj in (command, *command.params):
                for attr in ("help", "short_help", "epilog"):
                    value = getattr(obj, attr, None)
                    assert "{cli}" not in (value or ""), (command.name, getattr(obj, "name", None), attr)
