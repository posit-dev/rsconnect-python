"""
The command name that help text and messages use to refer to this CLI.

These commands can be mounted inside another Click CLI (``posit connect``
re-exposes ``rsconnect.main.cli``), so a message that tells the user to run
``rsconnect server add`` must instead say ``posit connect server add`` there.

The name comes from ``ctx.meta``, which every context in an invocation shares.
When mounted, the root ``cli`` group records the command path it was invoked
under before parsing its arguments, so mounting ``cli`` needs nothing further.
When a CLI mounts individual commands or groups rather than ``cli`` itself,
the name is the command path of the group they are mounted in. A CLI can also
name it explicitly in its own group callback::

    @click.group()
    @click.pass_context
    def connect(ctx: click.Context):
        ctx.meta[PROG_META_KEY] = ctx.command_path  # "posit connect"

Help strings, which are fixed when the module loads, write ``{prog}`` where
the name goes; ``ProgCommand``, ``ProgGroup``, and ``ProgOption`` fill it in
when their help is read.
"""

from __future__ import annotations

import click

PROG_META_KEY = "rsconnect.prog"
DEFAULT_PROG = "rsconnect"
PLACEHOLDER = "{prog}"


def prog_name() -> str:
    """The command path of this CLI's root, e.g. ``rsconnect`` or ``posit connect``."""
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return DEFAULT_PROG
    prog = ctx.meta.get(PROG_META_KEY)
    if isinstance(prog, str) and prog:
        return prog
    # The root group was not mounted, or it would have set the name. If one of
    # these commands is running inside another CLI's group, which mounted them
    # one by one, that group's path is the name. Outside these commands, the
    # context belongs to some other program (e.g. mkdocs documenting them),
    # and the name is `rsconnect`.
    if not _is_subcommand(ctx):
        return DEFAULT_PROG
    while ctx.parent is not None and _is_subcommand(ctx):
        ctx = ctx.parent
    if _is_subcommand(ctx) or isinstance(ctx.command, ProgRootGroup):
        return DEFAULT_PROG
    return ctx.command_path


def prog_command(subcommand: str) -> str:
    """A command line for the user to run, e.g. ``prog_command("server add")``."""
    return "%s %s" % (prog_name(), subcommand)


def invoked_command() -> str:
    """The command being run, as the user would type it, e.g. ``posit connect content build ls``.

    Unlike ``ctx.command_path``, this names the root as ``prog_name()`` does,
    rather than after ``argv[0]``.
    """
    names: list[str] = []
    ctx = click.get_current_context(silent=True)
    while ctx is not None and _is_subcommand(ctx):
        names.append(ctx.info_name or ctx.command.name or "")
        ctx = ctx.parent
    return " ".join([prog_name(), *reversed(names)])


def _is_subcommand(ctx: click.Context) -> bool:
    """Whether the context is for one of this CLI's commands or groups below the root."""
    return isinstance(ctx.command, (ProgCommand, ProgGroup)) and not isinstance(ctx.command, ProgRootGroup)


def fill_prog(text: str) -> str:
    """Replace the ``{prog}`` placeholder in a help string."""
    return text.replace(PLACEHOLDER, prog_name())


class _ProgText:
    """A help string attribute that fills in ``{prog}`` whenever it is read.

    Reading it, rather than rendering help, is the place to fill in: Click
    wraps the text after reading it, and the documentation build reads it
    without rendering help at all.
    """

    def __set_name__(self, owner: type, name: str) -> None:
        self.key = "_prog_text_" + name

    def __get__(self, obj: object | None, objtype: type | None = None) -> str | None:
        if obj is None:
            return None
        value = vars(obj).get(self.key)
        return fill_prog(value) if isinstance(value, str) else value

    def __set__(self, obj: object, value: str | None) -> None:
        vars(obj)[self.key] = value


class ProgCommand(click.Command):
    """A command whose help strings may use the ``{prog}`` placeholder."""

    help = _ProgText()  # pyright: ignore[reportAssignmentType]
    short_help = _ProgText()  # pyright: ignore[reportAssignmentType]
    epilog = _ProgText()  # pyright: ignore[reportAssignmentType]


class ProgGroup(click.Group):
    """A group whose help strings may use the ``{prog}`` placeholder.

    Commands and groups created from it with ``@group.command()`` and
    ``@group.group()`` get the same treatment.
    """

    command_class = ProgCommand
    group_class = type

    help = _ProgText()  # pyright: ignore[reportAssignmentType]
    short_help = _ProgText()  # pyright: ignore[reportAssignmentType]
    epilog = _ProgText()  # pyright: ignore[reportAssignmentType]


class ProgOption(click.Option):
    """An option whose help may use the ``{prog}`` placeholder: pass ``cls=ProgOption``."""

    help = _ProgText()  # pyright: ignore[reportAssignmentType]


class ProgRootGroup(ProgGroup):
    """The root group of this CLI, which records the name it was invoked under when mounted."""

    # Its subgroups are not roots.
    group_class = ProgGroup

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # Before parsing, because --help is handled while parsing. Only when
        # mounted: run on its own, this CLI is `rsconnect` whatever argv[0]
        # says. A CLI that mounts this one may already have set the name.
        if ctx.parent is not None:
            ctx.meta.setdefault(PROG_META_KEY, ctx.command_path)
        return super().parse_args(ctx, args)
