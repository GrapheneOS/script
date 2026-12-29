"""One release step in a VM: prepare its disks, boot it, and check its status."""

import dataclasses
import os
import shutil
import subprocess

from . import cache as cachedir
from . import images, kernel, network, vm
from .common import Error, git_env, log, log_guest, run

# The disks are sparse, but code in a VM can fill them. A release of Backup
# writes much less.
SCRATCH_SIZE = 16 << 30
OUTPUT_SIZE = {"fetch": 4 << 30, "build": 1 << 30}
STATUS_SIZE = 4096
# The most that a build takes, while the build VM runs, with 1 GiB for the
# source and the logs.
SPACE_NEEDED = SCRATCH_SIZE + sum(OUTPUT_SIZE.values()) + (1 << 30)
TIMEOUT = 3 * 3600


@dataclasses.dataclass
class Machine:
    """What every build VM boots: pinned binaries and cached images."""

    firecracker: str
    kernel: str
    rootfs: str
    toolchain: str
    vcpus: int
    mem_mib: int


def check_config(name, config):
    """Fail if the entry of project name in projects.toml has a mistake that would only show after the VMs."""
    scripts = [key for key in ("setup", "build", "devices") if key in config]
    if "tasks" in config and scripts:
        raise Error(f"projects.toml: {name} has tasks, which are for Gradle, and {scripts[0]}, which is not")
    for key in ("collect",) if scripts else ("tasks", "collect"):
        values = config.get(key)
        if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
            raise Error(f"projects.toml: {key} of {name} must be a list of one or more strings")
    for pattern in config["collect"]:
        if not _is_inside(pattern):
            raise Error(f"projects.toml: {name} collects {pattern}, which is not a plain path inside the project")
    for key in ("setup", "build", *scripts) if scripts else ():
        value = config.get(key)
        if not isinstance(value, str) or not _is_inside(value):
            raise Error(f"projects.toml: {key} of {name} must be a plain path inside the project")


def _is_inside(path):
    return os.path.normpath(path) == path and not path.startswith(("/", "..")) and path != "."


def prepare(cache, toolchain, vcpus, mem_mib):
    """Make what the VMs boot, if the cache lacks it.

    Returns the Machine and the paths in the cache that it uses, for
    cache.in_use.
    """
    if not 1 <= vcpus <= vm.MAX_VCPUS:
        raise Error(f"the number of vCPUs must be from 1 to {vm.MAX_VCPUS}")
    if mem_mib < 1:
        raise Error("the memory must be at least 1 MiB")
    check_space(cache)
    machine = Machine(
        firecracker=vm.firecracker_binary(cache, toolchain["firecracker"]),
        kernel=kernel.vmlinux(cache, toolchain),
        rootfs=images.rootfs(cache, toolchain),
        toolchain=images.toolchain_image(cache, toolchain),
        vcpus=vcpus,
        mem_mib=mem_mib,
    )
    keep = [os.path.join(cache, "downloads", sha256) for sha256 in cachedir.pinned_hashes(toolchain)]
    keep += [
        machine.firecracker,
        os.path.dirname(machine.kernel),
        os.path.dirname(machine.kernel) + ".log",
        machine.rootfs,
        machine.toolchain,
    ]
    return machine, keep


def check_space(cache):
    """Fail if the VMs could fill the file system of the cache."""
    free = shutil.disk_usage(cache).free
    if free < SPACE_NEEDED:
        raise Error(
            f"{cache} has {free / (1 << 30):.1f} GiB free, and a build can take {SPACE_NEEDED >> 30} GiB;"
            " free some space or pass --cache with a new directory on another disk"
        )


def resolve_commit(project, rev):
    """The hash of the commit that rev names in the git checkout project."""
    commit = _rev_parse(project, f"{rev}^{{commit}}")
    if commit is None:
        raise Error(f"{rev} is not a commit in {project}")
    # git takes the tag, and says so only in a warning.
    tag, branch = (_rev_parse(project, f"refs/{kind}/{rev}^{{commit}}") for kind in ("tags", "heads"))
    if tag and branch and tag != branch:
        raise Error(f"{rev} is a tag and a branch at different commits in {project}; pass tags/{rev} or heads/{rev}")
    return commit


def _rev_parse(project, rev):
    """The hash of the object that rev names, or None."""
    result = run(
        ["git", "-C", project, "rev-parse", "--verify", "--quiet", "--end-of-options", rev],
        env=git_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def check_source(project, commit, config):
    """Fail if commit lacks a file that the build VM needs to check the dependencies, or one that config names."""
    if "tasks" in config:
        paths = ["gradle/verification-metadata.xml", "gradle/wrapper/gradle-wrapper.properties"]
    else:
        paths = ["package-lock.json", "requirements.txt"]
        paths += [config[key] for key in ("setup", "build", "devices") if key in config]
    found = run(
        ["git", "-C", project, "ls-tree", "--name-only", commit, "--", *paths],
        env=git_env(), stdout=subprocess.PIPE, text=True,
    ).stdout.splitlines()
    for path in paths:
        if path not in found:
            raise Error(f"{commit} has no {path}")


def run_step(machine, step, *, run_dir, project, commit, config, input_disk=None, vsock_dir=None,
             releases=None):
    """Run the fetch or build step and return the path of its output disk.

    The fetch step needs vsock_dir, where the proxy listens; the build step
    needs input_disk, the fetch step's output, and gets releases, what
    releases.fetch returned, if the project uses the release numbers.
    """
    if (step == "fetch") != (vsock_dir is not None) or (step == "build") != (input_disk is not None):
        raise ValueError(f"the {step} step got the wrong inputs")
    job = {"step": step, **{key: config[key] for key in ("tasks", "setup", "build") if key in config}}
    if step == "fetch":
        job["proxy_port"] = network.VSOCK_PORT
    else:
        job["collect"] = config["collect"]
        if releases is not None:
            job["releases"] = True
    disk = lambda name: os.path.join(run_dir, f"{step}-{name}")
    log(f"making the disks of the {step} VM")
    images.job_image(disk("job.ext4"), project, commit, job, releases)
    images.scratch_disk(disk("scratch.img"), SCRATCH_SIZE)
    images.blank_disk(disk("output.img"), OUTPUT_SIZE[step])
    images.blank_disk(disk("status.img"), STATUS_SIZE)
    drives = [
        vm.Drive("job", disk("job.ext4"), read_only=True),
        vm.Drive("toolchain", machine.toolchain, read_only=True),
        vm.Drive("scratch", disk("scratch.img"), read_only=False),
        vm.Drive("output", disk("output.img"), read_only=False),
        vm.Drive("status", disk("status.img"), read_only=False),
    ]
    if input_disk is not None:
        drives.append(vm.Drive("input", input_disk, read_only=True))
    try:
        vm.run(
            name=step,
            run_dir=run_dir,
            firecracker=machine.firecracker,
            kernel=machine.kernel,
            rootfs=machine.rootfs,
            drives=drives,
            vcpus=machine.vcpus,
            mem_mib=machine.mem_mib,
            timeout=TIMEOUT,
            vsock_dir=vsock_dir,
        )
    finally:
        os.unlink(disk("scratch.img"))
        os.unlink(disk("job.ext4"))
    status = vm.read_status(disk("status.img"))
    if status != "ok":
        log_guest(step, f"status: {status or 'the VM wrote none'}")
        raise Error(f"the {step} step failed; see {os.path.join(run_dir, f'{step}.log')}")
    return disk("output.img")
