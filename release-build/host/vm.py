"""Firecracker microVMs, run as the current user.

Firecracker runs inside bubblewrap, which leaves it nothing of the host but
/dev/kvm and the files of the VM, in a transient systemd scope that limits its
memory and tasks. Neither needs root.
"""

import dataclasses
import json
import os
import re
import selectors
import subprocess
import tarfile
import time
import unicodedata

from . import downloads, sandbox
from .common import Error, log, log_guest, make_file

DEFAULT_MEM_MIB = 24 * 1024
MAX_VCPUS = 32  # Firecracker's limit
# What Firecracker itself may take, beyond the guest's memory and a thread for each vCPU.
EXTRA_MEM_MIB = 1024
EXTRA_TASKS = 64

# Firecracker adds root=/dev/vda and the virtio devices itself.
BOOT_ARGS = (
    "console=ttyS0 reboot=k panic=-1 quiet"
    " i8042.noaux i8042.nomux i8042.dumbkbd"
    " rootfstype=ext4 init=/init"
)

SERIAL_BYTES = 20  # VIRTIO_BLK_ID_BYTES, the longest serial of a virtio-blk drive

MAX_LINE = 8192
MAX_LOG_BYTES = 256 << 20


def default_vcpus():
    return min(16, os.cpu_count() or 1)


@dataclasses.dataclass
class Drive:
    id: str
    path: str
    read_only: bool


def disk_serial(path):
    """The virtio-blk serial that Firecracker gives the drive backed by path.

    Firecracker builds it from the file's metadata, the way kvmtool does, so
    the guest cannot change it, unlike a file system label on a disk it writes.
    """
    info = os.stat(path)
    return f"{info.st_dev}{info.st_rdev}{info.st_ino}"[:SERIAL_BYTES]


def disk_map(drives):
    """Kernel argument naming each drive's serial, which init gets as an environment variable."""
    serials = {drive.id: disk_serial(drive.path) for drive in drives}
    if len(set(serials.values())) != len(serials):
        raise Error(f"two drives have the same serial: {serials}")
    return "release_build_disks=" + ",".join(f"{id}:{serial}" for id, serial in serials.items())


def firecracker_binary(cache, spec):
    """Return the path of the pinned Firecracker binary, unpacking it if needed."""
    path = os.path.join(cache, "firecracker", f"firecracker-{spec['sha256'][:20]}")
    if os.path.exists(path):
        return path
    archive = downloads.fetch(cache, spec["url"], spec["sha256"])

    def unpack(partial):
        with open(partial, "wb") as out, tarfile.open(archive) as tar:
            member = tar.getmember(spec["binary"])
            if not member.isreg():
                raise Error(f"{spec['binary']} in {archive} is not a regular file")
            out.write(tar.extractfile(member).read())
        os.chmod(partial, 0o755)

    make_file(path, unpack)
    return path


_ESCAPES = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-_])")


def _visible(char):
    """Whether char is a tab, or takes space on a terminal: no control, format or combining character."""
    return char == "\t" or char.isprintable() and unicodedata.category(char) not in ("Mn", "Me")


def clean_line(raw):
    """Guest console output with terminal escapes and invisible characters removed."""
    text = _ESCAPES.sub(b"", raw).decode("utf-8", "replace")
    if text.isascii() and text.isprintable():
        return text
    return "".join(filter(_visible, text))


class ConsoleLog:
    """Writes the cleaned console lines of the VM called name to a log file and to stderr."""

    def __init__(self, path, name):
        self.file = open(path, "w", encoding="utf-8")
        self.name = name
        self.pending = b""
        self.written = 0

    def feed(self, data):
        *lines, self.pending = (self.pending + data).split(b"\n")
        for raw in lines:
            self.line(raw)
        while len(self.pending) > MAX_LINE:
            self.line(self.pending[:MAX_LINE])
            self.pending = self.pending[MAX_LINE:]

    def line(self, raw):
        """Write one line, split into lines of at most MAX_LINE bytes."""
        for start in range(0, max(len(raw), 1), MAX_LINE):
            if self.written > MAX_LOG_BYTES:
                return
            text = clean_line(raw[start : start + MAX_LINE])
            self.written += len(text.encode()) + 1
            self.file.write(text + "\n")
            log_guest(self.name, text)
            if self.written > MAX_LOG_BYTES:
                log(f"the {self.name} VM printed more than {MAX_LOG_BYTES} bytes; the rest is not shown or logged")

    def close(self):
        if self.pending:
            self.line(self.pending)
        self.file.close()


def run(*, name, run_dir, firecracker, kernel, rootfs, drives, vcpus, mem_mib, timeout, vsock_dir=None):
    """Boot a VM and wait until it stops. The guest's console goes to run_dir/<name>.log and to stderr.

    With vsock_dir, the guest gets a vsock device: its connections to port P of
    the host become connections to the unix socket vsock_dir/vsock_<P>.
    """
    config = {
        "boot-source": {"kernel_image_path": "/vm/vmlinux", "boot_args": f"{BOOT_ARGS} {disk_map(drives)}"},
        "drives": [{"drive_id": "rootfs", "path_on_host": "/vm/rootfs", "is_root_device": True, "is_read_only": True}]
        + [
            {"drive_id": d.id, "path_on_host": f"/vm/{d.id}", "is_root_device": False, "is_read_only": d.read_only}
            for d in drives
        ],
        "machine-config": {"vcpu_count": vcpus, "mem_size_mib": mem_mib, "smt": False},
        "entropy": {},
    }
    if vsock_dir is not None:
        config["vsock"] = {"guest_cid": 3, "uds_path": "/vm/net/vsock"}
    config_path = os.path.join(run_dir, f"{name}.firecracker.json")
    with open(config_path, "w") as f:
        json.dump(config, f, indent=2)

    binds = [
        ("--dev-bind", "/dev/kvm", "/dev/kvm"),
        ("--ro-bind", firecracker, "/vm/firecracker"),
        ("--ro-bind", kernel, "/vm/vmlinux"),
        ("--ro-bind", rootfs, "/vm/rootfs"),
        ("--ro-bind", config_path, "/vm/config.json"),
    ]
    binds += [("--ro-bind" if drive.read_only else "--bind", drive.path, f"/vm/{drive.id}") for drive in drives]
    if vsock_dir is not None:
        binds.append(("--bind", vsock_dir, "/vm/net"))
    command = [
        # Until bwrap runs, its --die-with-parent does not stop anything.
        "setpriv", "--pdeathsig", "KILL",
        "systemd-run", "--user", "--scope", "--quiet", "--collect",
        "-p", f"MemoryMax={mem_mib + EXTRA_MEM_MIB}M",
        "-p", f"TasksMax={vcpus + EXTRA_TASKS}",
        "--",
        *sandbox.isolated(binds, env={}, chdir="/vm"),
        "/vm/firecracker", "--no-api", "--config-file", "/vm/config.json", "--level", "Error",
    ]

    log_path = os.path.join(run_dir, f"{name}.log")
    log(f"starting the {name} VM ({vcpus} vCPUs, {mem_mib} MiB); console log in {log_path}")
    console = ConsoleLog(log_path, name)
    started = time.monotonic()
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = started + timeout - time.monotonic()
                if remaining <= 0:
                    raise Error(f"the {name} VM did not finish within {timeout} seconds")
                if not selector.select(remaining):
                    continue
                data = os.read(process.stdout.fileno(), 65536)
                if not data:
                    break
                console.feed(data)
        code = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        console.close()
    minutes = (time.monotonic() - started) / 60
    if code != 0:
        raise Error(f"firecracker for the {name} VM exited with code {code}; see {log_path}")
    log(f"the {name} VM stopped after {minutes:.1f} minutes")


def read_status(path):
    """The status that the guest init wrote, or None if it wrote none."""
    with open(path, "rb") as f:
        data = f.read().rstrip(b"\0")
    return clean_line(data).strip() if data else None
