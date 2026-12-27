#!/usr/bin/env python3

import os
import shlex
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from signal import SIG_DFL
from signal import SIGPIPE
from signal import signal
from typing import NamedTuple

import click
import hs
import psutil
from asserttool import ic
from click_auto_help import AHGroup
from clicktool import click_add_options
from clicktool import click_global_options
from clicktool import tvic
from eprint import eprint

# a pane whose command fails stays open, so its last output can be read
REMAIN_ON_EXIT = "failed"
# keeps a new session alive until its pane is respawned with the command
PLACEHOLDER = ("sleep", "infinity")

_tmux = hs.Command("tmux")


def in_tmux() -> bool:
    return "TMUX" in os.environ


def _exact(session_name: str) -> str:
    # a bare session target also matches a session whose name starts with it
    return f"={session_name}"


def _escape(arguments: tuple[str, ...] | list[str]) -> list[str]:
    # tmux reads a lone ; argument as the end of a command
    return ["\\;" if _ == ";" else _ for _ in arguments]


def session_exists(server_name: str, session_name: str) -> bool:
    try:
        _tmux("-L", server_name, "has-session", "-t", _exact(session_name))
    except hs.ErrorReturnCode_1:
        return False
    return True


def _prepare_window(server_name: str, window: str, log: None | Path) -> None:
    # done while the window holds the placeholder, so a command that exits
    # at once is still kept open and logged
    _tmux(
        "-L",
        server_name,
        "set-option",
        "-w",
        "-t",
        window,
        "remain-on-exit",
        REMAIN_ON_EXIT,
    )
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        _tmux(
            "-L",
            server_name,
            "pipe-pane",
            "-o",
            "-t",
            window,
            f"cat >> {shlex.quote(log.as_posix())}",
        )


def _fill_window(server_name: str, window: str, command: tuple[str, ...]) -> None:
    if not command:
        raise ValueError("command cannot be empty")
    _tmux("-L", server_name, "respawn-pane", "-k", "-t", window, *command)


def _new_window_id(server_name: str, *args: str) -> str:
    return str(
        _tmux("-L", server_name, *args, "-P", "-F", "#{window_id}", *PLACEHOLDER)
    ).strip()


def start_session(
    server_name: str,
    session_name: str,
    *command: str,
    log: None | Path = None,
) -> bool:
    """Runs command in a new detached session on server_name, its pane kept
    open if command fails, its output appended to log when given. False when
    the session already exists."""
    if session_exists(server_name, session_name):
        return False
    window = _new_window_id(server_name, "new-session", "-d", "-s", session_name)
    _prepare_window(server_name, window, log)
    _fill_window(server_name, window, command)
    return True


class MultiPaneSession:
    """A tmux session where each added command gets a window of its own,
    kept open when the command fails:
    with MultiPaneSession("myserver", "mysession") as session:
        session.add_pane("/usr/bin/greendb", "-c", "config.json", title="db1")
    """

    def __init__(
        self,
        server_name: str,
        session_name: str,
        layout: str = "tiled",
        force_new: bool = False,
    ):
        self.server_name = server_name
        self.session_name = session_name
        self.layout = layout

        if force_new and session_exists(server_name, session_name):
            _tmux("-L", server_name, "kill-session", "-t", _exact(session_name))

        # only a window this object made holds a placeholder; the first pane
        # of a session that already ran is a live command
        self.placeholder = not session_exists(server_name, session_name)
        if self.placeholder:
            self.current_window = _new_window_id(
                server_name, "new-session", "-d", "-s", session_name
            )
            _prepare_window(server_name, self.current_window, None)
        else:
            self.current_window = str(
                _tmux(
                    "-L",
                    server_name,
                    "display-message",
                    "-t",
                    f"{_exact(session_name)}:",
                    "-p",
                    "#{window_id}",
                )
            ).strip()

    def add_pane(
        self,
        *command: str,
        title: None | str = None,
        window: None | str = None,
    ) -> str:
        """Runs command in the placeholder window, or else in a new window
        named window, or title. Returns the window id."""
        if not self.placeholder:
            self.new_window(window or title)
        _fill_window(self.server_name, self.current_window, command)
        self.placeholder = False
        if title is not None:
            _tmux(
                "-L",
                self.server_name,
                "rename-window",
                "-t",
                self.current_window,
                title,
            )
        return self.current_window

    def new_window(self, name: None | str) -> str:
        """Makes a placeholder window, which the next add_pane fills."""
        args = ["new-window", "-d", "-t", f"{_exact(self.session_name)}:"]
        if name is not None:
            args += ["-n", name]
        self.current_window = _new_window_id(self.server_name, *args)
        _prepare_window(self.server_name, self.current_window, None)
        self.placeholder = True
        return self.current_window

    def apply_layout(self, layout: None | str = None) -> None:
        _tmux(
            "-L",
            self.server_name,
            "select-layout",
            "-t",
            self.current_window,
            self.layout if layout is None else layout,
        )

    def __enter__(self):
        return self

    def __exit__(
        self,
        exc_type,
        exc_val,
        exc_tb,
    ):
        self.apply_layout()
        return False


def _not_running(e: hs.ErrorReturnCode_1) -> bool:
    return b"no server running" in e.stderr or b"error connecting to" in e.stderr


def _session_states(server_name: str) -> tuple[set[str], set[str]]:
    """The sessions of server_name with a pane whose command still runs,
    and those with a pane kept open after its command exited."""
    try:
        panes = str(
            _tmux(
                "-L",
                server_name,
                "list-panes",
                "-a",
                "-F",
                "#{pane_dead} #{session_name}",
            )
        ).splitlines()
    except hs.ErrorReturnCode_1 as e:
        if _not_running(e):
            return set(), set()
        raise
    live: set[str] = set()
    dead: set[str] = set()
    for pane in panes:
        state, name = pane.split(" ", 1)
        (dead if state == "1" else live).add(name)
    return live, dead


def live_sessions(server_name: str) -> list[str]:
    """The sessions of server_name with a command still running."""
    live, _ = _session_states(server_name)
    return sorted(live)


def dead_sessions(server_name: str) -> list[str]:
    """The sessions of server_name whose every pane's command has exited,
    kept open by remain-on-exit."""
    live, dead = _session_states(server_name)
    return sorted(dead - live)


def launch_tmux(
    *,
    server_name: str,
    arguments: list[str] | tuple[str, ...],
) -> None:
    """tmux new-session -d with arguments on server_name, whose panes stay
    open when their command fails."""
    _tmux(
        "-L",
        server_name,
        "start-server",
        ";",
        "set-option",
        "-g",
        "remain-on-exit",
        REMAIN_ON_EXIT,
        ";",
        "new-session",
        "-d",
        *_escape(arguments),
    )


def get_server_pids() -> list[int]:
    return [
        proc.info["pid"]
        for proc in psutil.process_iter(["pid", "name"])
        if proc.info["name"] == "tmux: server"
    ]


def get_server_sockets() -> set[str]:
    server_pids = get_server_pids()
    socket_dir = f"/tmp/tmux-{os.getuid()}/"
    return {
        conn.laddr
        for conn in psutil.net_connections(kind="unix")
        if conn.pid in server_pids and conn.laddr.startswith(socket_dir)
    }


def get_tmux_server_names() -> Iterator[str]:
    server_sockets = get_server_sockets()
    ic(server_sockets)
    for socket in server_sockets:
        yield Path(socket).name


class Session(NamedTuple):
    server: str
    name: str
    created: int
    attached: bool
    # a pane's command still runs; false once every one has exited
    running: bool


def sessions(server_name: str) -> list[Session]:
    """The sessions of server_name, oldest first; none when it is not
    running."""
    try:
        lines = str(
            _tmux(
                "-L",
                server_name,
                "list-sessions",
                "-F",
                "#{session_created}\t#{session_attached}\t#{session_name}",
            )
        ).splitlines()
    except hs.ErrorReturnCode_1 as e:
        if _not_running(e):
            return []
        raise
    live, _ = _session_states(server_name)
    found = []
    for line in lines:
        created, attached, name = line.split("\t", 2)
        found.append(
            Session(server_name, name, int(created), attached != "0", name in live)
        )
    return sorted(found, key=lambda session: (session.created, session.name))


def _running_servers(server_names: tuple[str, ...]) -> list[str]:
    """server_names, each of which must be running, or every running
    server."""
    running = sorted(get_tmux_server_names())
    for name in server_names:
        if name not in running:
            raise click.ClickException(f"no running tmux server {name}")
    return list(server_names) or running


def _chosen(names: tuple[str, ...]) -> list[Session]:
    """The sessions attach goes through for NAMES, as its help says."""
    servers = sorted(get_tmux_server_names())
    every = [session for server in servers for session in sessions(server)]
    if not names:
        return [session for session in every if not session.attached]
    chosen: dict[Session, None] = {}
    for name in names:
        if name in servers:
            found = [_ for _ in every if _.server == name and not _.attached]
        else:
            found = [_ for _ in every if _.name == name] or [
                _ for _ in every if name in _.name and not _.attached
            ]
            if not found:
                raise click.ClickException(
                    f"no running tmux server or session matches {name}"
                )
        chosen.update(dict.fromkeys(found))
    return list(chosen)


def _attach_all(
    chosen: list[Session],
    *,
    reverse: bool,
    simulate: bool,
    all_at_once: bool,
) -> None:
    if not chosen:
        raise click.ClickException("nothing to attach: each session found is attached")
    for session in reversed(chosen) if reverse else chosen:
        attach_args = ("-L", session.server, "attach", "-t", _exact(session.name))
        if simulate or ic.enabled:
            eprint(shlex.join(("tmux", *attach_args)))
        if simulate:
            continue
        # a job can end while an earlier session is attached
        if not session_exists(session.server, session.name):
            eprint(f"gone: {session.server} {session.name}")
            continue
        if all_at_once:
            # a user closing the attach xterm is not an error
            hs.Command("/usr/bin/xterm")(
                "-e",
                "tmux",
                *attach_args,
                _bg=True,
                _bg_exc=False,
            )
        else:
            _tmux(*attach_args, _fg=True)


def _line(session: Session) -> str:
    created = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(session.created))
    fields = [
        session.server,
        session.name,
        "running" if session.running else "exited",
        created,
    ]
    if session.attached:
        fields.append("attached")
    return " ".join(fields)


@click.group(no_args_is_help=True, cls=AHGroup)
@click_add_options(click_global_options)
@click.pass_context
def cli(
    ctx: click.Context,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    # Die quietly when a pipe closes, like any shell tool. Only here: doing
    # this at import time changed the disposition in every process that
    # imported MultiPaneSession, and a long-lived server writing to sockets
    # must keep SIGPIPE ignored or the first client hangup kills it.
    signal(SIGPIPE, SIG_DFL)
    tvic(
        ctx=ctx,
        verbose=verbose,
        verbose_inf=verbose_inf,
        ic=ic,
    )


@cli.command(context_settings={"ignore_unknown_options": True})
@click.argument("server_name", type=str)
@click.argument("arguments", type=click.UNPROCESSED, nargs=-1)
@click_add_options(click_global_options)
@click.pass_context
def run(
    ctx: click.Context,
    server_name: str,
    arguments: tuple[str, ...],
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Starts a detached session on SERVER_NAME: tmux new-session -d
    ARGUMENTS."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    launch_tmux(
        server_name=server_name,
        arguments=arguments,
    )


@cli.command("in-tmux")
@click_add_options(click_global_options)
@click.pass_context
def _in_tmux(
    ctx: click.Context,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Exits 1 outside tmux."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    if not in_tmux():
        eprint("not in tmux")
        sys.exit(1)
    print(os.environ["TMUX"])


@cli.command("ls")
@click.argument("server_names", type=str, nargs=-1)
@click.option("--detached", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def ls(
    ctx: click.Context,
    server_names: tuple[str, ...],
    detached: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Lists the sessions of SERVER_NAMES, or of every running server, oldest
    first, one a line: server, session, running or exited, when it started,
    and attached when a client shows it."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    for server in _running_servers(server_names):
        for session in sessions(server):
            if detached and session.attached:
                continue
            print(session._asdict() if dict_output else _line(session), flush=True)


cli.add_command(ls, "list")


@cli.command()
@click.argument("names", type=str, nargs=-1)
@click.option("--reverse", is_flag=True)
@click.option("--simulate", is_flag=True)
@click.option("--all", "all_at_once", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def attach(
    ctx: click.Context,
    names: tuple[str, ...],
    reverse: bool,
    simulate: bool,
    all_at_once: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Attaches sessions one after another, the next when you detach, or
    with --all each in its own xterm. A NAME that is a running server
    stands for its detached sessions; one that is a session's name, as ls
    prints it, for that session; any other for the detached sessions whose
    name contains it. With no NAMES, every detached session."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    _attach_all(
        _chosen(names),
        reverse=reverse,
        simulate=simulate,
        all_at_once=all_at_once,
    )


@cli.command("attach-prefix")
@click.argument("prefix", type=str)
@click.option("--reverse", is_flag=True)
@click.option("--simulate", is_flag=True)
@click.option("--all", "all_at_once", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def attach_prefix(
    ctx: click.Context,
    prefix: str,
    reverse: bool,
    simulate: bool,
    all_at_once: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """attach, for the detached sessions of the running servers whose name
    starts with PREFIX."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    servers = [_ for _ in sorted(get_tmux_server_names()) if _.startswith(prefix)]
    if not servers:
        raise click.ClickException(f"no running tmux server starts with {prefix}")
    _attach_all(
        [_ for server in servers for _ in sessions(server) if not _.attached],
        reverse=reverse,
        simulate=simulate,
        all_at_once=all_at_once,
    )


@cli.command("kill-dead")
@click.argument("server_names", type=str, nargs=-1)
@click.option("--simulate", is_flag=True)
@click_add_options(click_global_options)
@click.pass_context
def kill_dead(
    ctx: click.Context,
    server_names: tuple[str, ...],
    simulate: bool,
    verbose_inf: bool,
    dict_output: bool,
    verbose: bool = False,
) -> None:
    """Kills the sessions of SERVER_NAMES, or of every running server,
    whose commands have all exited, and prints each one."""
    tvic(ctx=ctx, verbose=verbose, verbose_inf=verbose_inf, ic=ic)
    for server in _running_servers(server_names):
        for name in dead_sessions(server):
            print(server, name, flush=True)
            if not simulate:
                _tmux("-L", server, "kill-session", "-t", _exact(name))
