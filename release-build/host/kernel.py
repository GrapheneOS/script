"""The guest kernel, built from pinned kernel.org sources with Firecracker's config."""

import os
import shutil
import subprocess
import tempfile

from . import downloads, sandbox
from .common import cache_key, log, run

# Change this when the build below changes, so that cached kernels are rebuilt.
RECIPE = 1

BUILD_ENV = {
    "LANG": "C",
    "KBUILD_BUILD_TIMESTAMP": "1970-01-01 00:00:00 UTC",
    "KBUILD_BUILD_USER": "release-build",
    "KBUILD_BUILD_HOST": "release-build",
    "KBUILD_BUILD_VERSION": "1",
}


def vmlinux(cache, toolchain):
    """Return the path of the guest kernel, building it if it is not cached."""
    spec = toolchain["kernel"]
    key = cache_key({"recipe": RECIPE, "source": spec["sha256"], "config": spec["config"]["sha256"]})
    directory = os.path.join(cache, "kernel")
    path = os.path.join(directory, key, "vmlinux")
    if os.path.exists(path):
        return path

    source = downloads.fetch(cache, spec["url"], spec["sha256"])
    config = downloads.fetch(cache, spec["config"]["url"], spec["config"]["sha256"])
    os.makedirs(directory, exist_ok=True)
    log_path = os.path.join(directory, f"{key}.log")
    log(f"building the guest kernel, which takes a few minutes; log in {log_path}")
    work = tempfile.mkdtemp(dir=directory, prefix=f"{key}.")
    try:
        tree = os.path.join(work, "tree")
        os.mkdir(tree)
        run(["tar", "-xf", source, "-C", tree, "--no-same-owner"])
        [top] = os.listdir(tree)
        shutil.copyfile(config, os.path.join(tree, top, ".config"))
        jobs = str(os.cpu_count() or 1)
        command = sandbox.bwrap([("--bind", os.path.join(tree, top), "/build")], BUILD_ENV, chdir="/build")
        command += ["sh", "-c", f"make olddefconfig && make -j{jobs} vmlinux"]
        with open(log_path, "w") as build_log:
            run(command, stdout=build_log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        result = os.path.join(work, "result")
        os.mkdir(result)
        shutil.copyfile(os.path.join(tree, top, "vmlinux"), os.path.join(result, "vmlinux"))
        os.rename(result, os.path.join(directory, key))
    finally:
        shutil.rmtree(work)
    return path
