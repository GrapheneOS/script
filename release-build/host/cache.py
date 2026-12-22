"""The cache of downloads, the kernel, VM images and run directories, and its cleanup.

Two lock files keep builds that run at the same time from removing each
other's files:

- `lock` is held while a build makes what it needs, so that builds do that one
  at a time;
- `users` is held, shared, until the build ends. A build that gets it alone
  knows that no other build is running. It then removes whatever the current
  pins do not use and the leftovers of builds that were killed.

A directory that has other files but not these two is not a cache.
"""

import contextlib
import fcntl
import os
import shutil

from .common import Error, log, run
from .images import AS_MAPPED_ROOT

# Only the entries of these directories are removed. Run directories only lose
# their disks, and anything else in the cache is left alone.
MANAGED = ["downloads", "firecracker", "kernel", "images"]


@contextlib.contextmanager
def locked(cache):
    os.makedirs(cache, exist_ok=True)
    with open(os.path.join(cache, "lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"waiting for another build to finish with {cache}")
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def in_use(cache, prepare):
    """Prepare and clean the cache, and keep what the build uses until the context ends.

    prepare makes what the build needs. It returns the value that the context
    gives and the paths that the build uses.
    """
    try:
        os.makedirs(cache, exist_ok=True)
        files = os.listdir(cache)
        if files and not {"lock", "users"} <= set(files):
            # prune would remove files that this tool did not make.
            raise Error(f"{cache} is not empty and not a cache of earlier builds; pass --cache with a new directory")
        users = open(os.path.join(cache, "users"), "w")
    except OSError as e:
        raise Error(f"cannot use the cache: {e}") from e
    with users:
        with locked(cache):
            try:
                fcntl.flock(users, fcntl.LOCK_EX | fcntl.LOCK_NB)
                alone = True
            except BlockingIOError:
                alone = False  # Another build is running, and may use anything here.
            if alone:
                remove_leftover_disks(cache)  # first, because prepare checks the free space
            value, keep = prepare()
            if alone:
                prune(cache, keep)
            # Nobody else can get the exclusive lock before this: that takes `lock`.
            fcntl.flock(users, fcntl.LOCK_SH)
        yield value


def pinned_hashes(toolchain):
    """The sha256 of every download that toolchain.toml pins."""
    if isinstance(toolchain, dict):
        for key, value in toolchain.items():
            if key == "sha256":
                yield value
            else:
                yield from pinned_hashes(value)
    elif isinstance(toolchain, list):
        for value in toolchain:
            yield from pinned_hashes(value)


def prune(cache, keep):
    """Remove every entry of the managed directories that is not in keep."""
    keep = {os.path.realpath(path) for path in keep}
    for name in MANAGED:
        directory = os.path.join(cache, name)
        if not os.path.isdir(directory):
            continue
        for entry in sorted(os.listdir(directory)):
            path = os.path.join(directory, entry)
            if os.path.realpath(path) in keep:
                continue
            log(f"removing unused cache entry {path}")
            if os.path.isdir(path) and not os.path.islink(path):
                # pacstrap leaves files owned by subordinate ids; inside a
                # mapped user namespace this user can remove those too.
                run(AS_MAPPED_ROOT + ["rm", "-rf", "--", path])
            else:
                os.unlink(path)


def remove_disks(run_dir):
    """Remove everything of a run but its logs and VM configurations; return whether there was anything."""
    found = False
    for entry in os.listdir(run_dir):
        path = os.path.join(run_dir, entry)
        if entry.endswith((".log", ".json")):
            continue
        found = True
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    return found


def remove_leftover_disks(cache):
    """Remove the disks of builds that were killed. No build may be running."""
    runs = os.path.join(cache, "runs")
    for entry in sorted(os.listdir(runs)) if os.path.isdir(runs) else []:
        path = os.path.join(runs, entry)
        if os.path.isdir(path) and not os.path.islink(path) and remove_disks(path):
            log(f"removed the disks that a killed build left in {path}")
