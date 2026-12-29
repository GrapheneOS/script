"""Extraction of the tar stream that a build VM writes as its output.

The stream is treated as hostile: only regular files and directories with
relative names made of ASCII letters, digits and ._+@- are accepted, every
name at most once and after its directory, within limits on count, total size
and the size of each header. The top level may only have what the project
collects. Anything else stops the extraction with an error.

Programs run code that they find in the current directory: git, for one, runs
commands named in a repository's config, even for `git status` in a shell
prompt. So no name may start with a dot, which covers .git, or be HEAD, without
which git takes no directory for a repository. Only .well-known is allowed,
which web sites need. The output may be copied to a file system that ignores
case and dots at the end of a name, such as exFAT, so HEAD is refused in any
case and no name may end with a dot.
"""

import fnmatch
import os
import re
import tarfile

from .common import Error, log_guest

MAX_MEMBERS = 100_000
# What tarfile may read to get from one member to the next, with its read-ahead.
MAX_HEADER_BYTES = 64 << 10
MAX_NAME = 4096
MAX_NAME_PART = 255
# `*` in a command puts the names among its arguments, where a first character
# can have a meaning: - starts an option, + a command of vim, and @ a file with
# more arguments, for 7z among others.
NAME_PART = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9._+@-]*[A-Za-z0-9_+@-])?")
# RFC 8615 fixes this name for web sites. No program runs what is in it.
WELL_KNOWN = ".well-known"


def check_name(name, patterns):
    """Accept only relative names of plain ASCII parts, which are safe to print and to create.

    The first part must match the last part of one of the patterns, which are
    the globs that the project collects.
    """
    parts = name.split("/")
    if len(name) > MAX_NAME or not all(map(_is_plain, parts)):
        log_guest("build", f"name of an output: {ascii(name)}")
        raise Error("output has a member with a name that is not allowed")
    if not any(fnmatch.fnmatchcase(parts[0], os.path.basename(pattern)) for pattern in patterns):
        raise Error(f"output has {parts[0]}, which the project does not collect")


def _is_plain(part):
    if part == WELL_KNOWN:
        return True
    return len(part) <= MAX_NAME_PART and NAME_PART.fullmatch(part) and part.lower() != "head"


def plain_modes(member, dest):
    """An extraction filter: tarfile's strict one, and modes that do not depend on the archive."""
    mode = 0o755 if member.isdir() else 0o644
    return tarfile.data_filter(member, dest).replace(mode=mode, deep=False)


class BoundedFile:
    """A file that gives at most `left` more bytes.

    tarfile reads extended headers and sparse maps into memory whatever their
    size, so the bytes it may read are limited before each member.
    """

    def __init__(self, file, left):
        self.file = file
        self.left = left

    def read(self, size):
        self.left -= size
        if self.left < 0:
            raise Error(f"output has a member header larger than {MAX_HEADER_BYTES} bytes")
        return self.file.read(size)


def extract(source, dest, patterns, max_bytes):
    """Extract the tar stream at the start of source into the new directory dest.

    patterns are the globs of the outputs that the project collects. Returns the
    names of the members, in archive order. An empty archive is an error, since
    every step has output.
    """
    os.mkdir(dest, 0o755)
    try:
        with open(source, "rb") as f:
            bounded = BoundedFile(f, MAX_HEADER_BYTES)
            # stream=True keeps tarfile from collecting the headers of all members.
            with tarfile.open(fileobj=bounded, mode="r|", stream=True) as tar:
                names = _extract_members(tar, bounded, dest, patterns, max_bytes)
                # tarfile takes a damaged header for the end, which is a block of zeros.
                f.seek(tar.offset)
                if f.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
                    raise Error(f"output has a damaged header after {names[-1]}")
                return names
    except (tarfile.TarError, ValueError, OverflowError) as e:
        # tarfile lets the last two through for bad values in extended headers.
        log_guest("build", ascii(str(e)))
        raise Error("output is not a valid tar stream") from e
    except OSError as e:
        # The stream can hold an offset or a path that is too large for the file system.
        raise Error(f"cannot unpack the output: {e}") from e


def _extract_members(tar, bounded, dest, patterns, max_bytes):
    names = {}  # a dict keeps the order
    directories = set()
    total = 0
    while (member := tar.next()) is not None:
        check_name(member.name, patterns)
        if member.name in names:
            raise Error(f"output has {member.name} more than once")
        if len(names) >= MAX_MEMBERS:
            raise Error(f"output has more than {MAX_MEMBERS} members")
        parent = os.path.dirname(member.name)
        if parent and parent not in directories:
            raise Error(f"output member {member.name} does not come after its directory")
        if member.isdir():
            directories.add(member.name)
        elif member.isreg() and not member.issparse():
            total += member.size
            if total > max_bytes:
                raise Error(f"output is larger than {max_bytes} bytes")
        else:
            raise Error(f"output member {member.name} is not a regular file or directory")
        bounded.left = member.size + MAX_HEADER_BYTES
        tar.extract(member, dest, filter=plain_modes)
        names[member.name] = None
        bounded.left = MAX_HEADER_BYTES
    if not names:
        raise Error("output is empty")
    return list(names)
