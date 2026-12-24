"""`nightshift login`: get a long-lived token for the user's Claude subscription and keep it in ~/.nightshift/env.

Claude Code makes such a token itself (`claude setup-token`, a browser login). We run it in a
terminal of its own, let the user talk to it, and pick the token out of what it prints.
"""
import os
import re
import select
import shutil
import sys

from . import core
from .core import NightshiftError

TOKEN = re.compile(r"sk-ant-oat\d+-[A-Za-z0-9_-]{20,}")
ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def run_setup_token():
    """Run `claude setup-token` interactively. Returns the token."""
    if not shutil.which("claude"):
        raise NightshiftError("Claude Code is not installed on this computer. Install it (https://claude.com/claude-code), or run\n"
                              "`claude setup-token` where it is, and pass the token:  nightshift login --token-stdin")
    import fcntl
    import pty
    import struct
    import termios
    import tty
    pid, fd = pty.fork()
    if pid == 0:  # wide, so that the token is printed on one line
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 500, 0, 0))
        try:
            os.execvp("claude", ["claude", "setup-token"])
        finally:
            os._exit(127)
    keyboard = [sys.stdin.fileno()] if sys.stdin.isatty() else []
    saved = termios.tcgetattr(keyboard[0]) if keyboard else None
    seen = b""
    try:
        if keyboard:
            tty.setraw(keyboard[0])
        while True:
            ready, _, _ = select.select([fd] + keyboard, [], [])
            if fd in ready:
                try:
                    data = os.read(fd, 65536)
                except OSError:  # Linux reports the end of the terminal this way
                    data = b""
                if not data:
                    break
                seen += data
                os.write(sys.stdout.fileno(), data)
            if keyboard and keyboard[0] in ready:
                os.write(fd, os.read(keyboard[0], 4096))
    finally:
        if saved:
            termios.tcsetattr(keyboard[0], termios.TCSADRAIN, saved)
        os.close(fd)
        os.waitpid(pid, 0)
    found = TOKEN.findall(ANSI.sub(b"", seen).decode("utf-8", "replace"))
    if not found:
        raise NightshiftError("`claude setup-token` ended without a token. If it showed one, pass it with:  nightshift login --token-stdin")
    return found[-1]


def login(token=None):
    """Save the subscription token; `token` skips the browser login. Returns the file it is in."""
    token = (token if token is not None else run_setup_token()).strip()
    if not TOKEN.fullmatch(token):
        raise NightshiftError("That is not a token of a Claude subscription (it starts with sk-ant-oat). "
                              "Get one with `claude setup-token`.")
    return core.save_env_value(core.CLAUDE_TOKEN, token)
