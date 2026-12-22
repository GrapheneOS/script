"""Helpers shared by the host side of release builds."""

import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import tomllib

RELEASE_BUILD_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
GUEST_DIR = os.path.join(RELEASE_BUILD_DIR, "guest")

# The unprivileged user that runs the build inside a VM.
BUILDER_UID = 1000


class Error(Exception):
    """A failure that is reported as one message, without a traceback."""


def log(message):
    print(f"release-build: {message}", file=sys.stderr, flush=True)


def log_guest(name, text):
    """Print text that code in a VM chose, with the VM's name before every line that the terminal shows.

    A line that is wider than the terminal would continue without the name, and
    could pass for a line of the build.
    """
    prefix = f"[{name}] "
    width = len(text)
    try:
        columns = os.get_terminal_size(sys.stderr.fileno()).columns
    except OSError:
        columns = 0  # not a terminal
    if columns:
        text = text.expandtabs()
        width = columns - len(prefix)
        if not text.isascii():
            width //= 2  # No character takes more than two columns.
    width = max(width, 1)
    for start in range(0, max(len(text), 1), width):
        print(prefix + text[start : start + width], file=sys.stderr, flush=True)


def run(command, **kwargs):
    kwargs.setdefault("check", True)
    return subprocess.run(command, **kwargs)


def run_group(command, **kwargs):
    """Run command and return its exit code. If the build stops, everything that command started stops too."""
    with subprocess.Popen(command, start_new_session=True, **kwargs) as process:
        try:
            return process.wait()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):  # It may have ended just now.
                os.killpg(process.pid, signal.SIGKILL)
            raise


def git_env():
    """The environment without GIT_DIR and the like, which a git hook sets and git prefers to -C."""
    local = run(["git", "rev-parse", "--local-env-vars"], stdout=subprocess.PIPE, text=True).stdout.split()
    return {name: value for name, value in os.environ.items() if name not in local}


def make_file(path, make):
    """Run make with the path of a temporary file next to path, then rename that file to path."""
    directory, name = os.path.split(path)
    os.makedirs(directory, exist_ok=True)
    fd, partial = tempfile.mkstemp(dir=directory, prefix=f"{name}.", suffix=".part")
    os.close(fd)
    try:
        make(partial)
        os.rename(partial, path)
    finally:
        if os.path.exists(partial):
            os.unlink(partial)


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def cache_key(inputs):
    """A short name for a JSON-serializable description of what went into a cached file."""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:20]


def load_toml(name):
    with open(os.path.join(RELEASE_BUILD_DIR, name), "rb") as f:
        return tomllib.load(f)


def default_cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "release-build")


def tree_size(root):
    """Bytes and entries that a copy of root needs, counting whole 4 KiB blocks."""
    size = entries = 0
    for dirpath, dirnames, filenames in os.walk(root):
        entries += len(dirnames) + len(filenames)
        for name in filenames:
            info = os.lstat(os.path.join(dirpath, name))
            size += -(-info.st_size // 4096) * 4096
    return size, entries
