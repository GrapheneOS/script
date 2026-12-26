"""The guest kernel, built from pinned kernel.org sources with a minimal config."""

import os
import shutil
import subprocess
import tempfile

from . import downloads, sandbox
from .common import RELEASE_BUILD_DIR, Error, cache_key, log, run

# Change this when the build below changes, so that cached kernels are rebuilt.
RECIPE = 2

CONFIG = os.path.join(RELEASE_BUILD_DIR, "kernel", "guest.config")

KCONFIG_ENV = ["KCONFIG_ALLCONFIG=guest.config", "KCONFIG_WARN_UNKNOWN_SYMBOLS=1", "KCONFIG_WERROR=1"]

BUILD_ENV = {
    "LANG": "C",
    "KBUILD_BUILD_TIMESTAMP": "1970-01-01 00:00:00 UTC",
    "KBUILD_BUILD_USER": "release-build",
    "KBUILD_BUILD_HOST": "release-build",
    "KBUILD_BUILD_VERSION": "1",
}


def ignored_lines(wanted, config):
    """The lines of wanted that did not take effect in config."""
    lines = set(config.splitlines())
    on = {line.split("=")[0] for line in lines if line.startswith("CONFIG_")}
    ignored = []
    for line in wanted.splitlines():
        if line.startswith("CONFIG_") and line not in lines:
            ignored.append(line)
        elif line.startswith("# CONFIG_") and line.endswith(" is not set") and line.split()[1] in on:
            ignored.append(line)
    return ignored


def unnamed_mitigations(wanted, config):
    """The CPU mitigations that are off in config although wanted does not say so.

    allnoconfig turns off every option that wanted leaves out, and stable
    kernels add mitigations: 6.12.37 added CONFIG_MITIGATION_TSA.
    """
    off = [line for line in config.splitlines() if line.startswith("# CONFIG_MITIGATION_")]
    return [line for line in off if line not in wanted.splitlines()]


def vmlinux(cache, toolchain):
    """Return the path of the guest kernel, building it if it is not cached."""
    spec = toolchain["kernel"]
    with open(CONFIG) as f:
        wanted = f.read()
    key = cache_key({"recipe": RECIPE, "source": spec["sha256"], "config": wanted})
    directory = os.path.join(cache, "kernel")
    path = os.path.join(directory, key, "vmlinux")
    if os.path.exists(path):
        return path

    source = downloads.fetch(cache, spec["url"], spec["sha256"])
    os.makedirs(directory, exist_ok=True)
    log_path = os.path.join(directory, f"{key}.log")
    log(f"building the guest kernel, which takes a few minutes; log in {log_path}")
    work = tempfile.mkdtemp(dir=directory, prefix=f"{key}.")
    try:
        tree = os.path.join(work, "tree")
        os.mkdir(tree)
        run(["tar", "-xf", source, "-C", tree, "--no-same-owner"])
        [top] = os.listdir(tree)
        with open(os.path.join(tree, top, "guest.config"), "w") as f:
            f.write(wanted)
        jobs = str(os.cpu_count() or 1)
        command = sandbox.bwrap([("--bind", os.path.join(tree, top), "/build")], BUILD_ENV, chdir="/build")
        with open(log_path, "w") as build_log:
            output = {"stdout": build_log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
            run([*command, "env", *KCONFIG_ENV, "make", "allnoconfig"], **output)
            with open(os.path.join(tree, top, ".config")) as f:
                config = f.read()
            if ignored := ignored_lines(wanted, config):
                raise Error(f"the guest kernel does not follow {CONFIG}: {', '.join(ignored)}")
            if unnamed := unnamed_mitigations(wanted, config):
                raise Error(f"{CONFIG} does not mention these mitigations of the kernel: {', '.join(unnamed)}")
            run([*command, "make", f"-j{jobs}", "vmlinux"], **output)
        result = os.path.join(work, "result")
        os.mkdir(result)
        shutil.copyfile(os.path.join(tree, top, "vmlinux"), os.path.join(result, "vmlinux"))
        shutil.copyfile(os.path.join(tree, top, ".config"), os.path.join(result, "config"))
        os.rename(result, os.path.join(directory, key))
    finally:
        shutil.rmtree(work)
    return path
