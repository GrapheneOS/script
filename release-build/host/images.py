"""Disk images for the build VMs.

Images are ext4 file systems made with `mkfs.ext4 -d` from a directory, which
needs neither root nor a mount. Running mkfs.ext4 in a user namespace where
the current user is root makes the files root-owned inside the image.
"""

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time

from . import downloads, sdk
from .common import (
    BUILDER_UID, GUEST_DIR, RELEASE_BUILD_DIR, Error, cache_key, file_sha256, git_env, log, make_file, run, run_group,
    tree_size,
)

# Change these when the matching recipe below changes, so that cached images are rebuilt.
ROOTFS_RECIPE = 2
TOOLCHAIN_RECIPE = 2

# The root file system follows Arch Linux, so it is rebuilt after this long.
ROOTFS_MAX_AGE = 30 * 24 * 3600

# How many characters of its output are in the error when pacstrap fails.
MAX_PACSTRAP_OUTPUT = 4000

# How much larger an image is than the files in it, for ext4's own data.
IMAGE_SIZE_FACTOR = 1.2
EXTRA_IMAGE_BYTES = 64 << 20

# How many more inodes than files an image has. By default mkfs.ext4 derives the
# number from the size of the image, which is too few for many small files.
INODES_FACTOR = 2
EXTRA_INODES = 4096

GUEST_FILES = ["init", "release-step", "vsock-bridge", "depfilter.py", "offline.init.gradle.kts", "npm-pins.txt"]

# Only the official repositories, with the host's mirrors and keyring.
PACMAN_CONF = """\
[options]
Architecture = auto
SigLevel = Required DatabaseOptional

[core]
Include = /etc/pacman.d/mirrorlist

[extra]
Include = /etc/pacman.d/mirrorlist
"""

# Root in a user namespace, with the user's subordinate ids mapped as well:
# the same mapping that `pacstrap -N` uses.
AS_MAPPED_ROOT = ["unshare", "--map-auto", "--map-root-user", "--setuid", "0", "--setgid", "0", "--"]
AS_ROOT = ["unshare", "--map-root-user", "--"]


def mkfs(tree, image, userns):
    """Make a read-only ext4 image holding the contents of tree."""
    size, entries = tree_size(tree)
    size = int(size * IMAGE_SIZE_FACTOR) + EXTRA_IMAGE_BYTES
    run(userns + [
        "mkfs.ext4", "-q", "-F",
        "-m", "0",
        "-O", "^has_journal",
        "-N", str(INODES_FACTOR * entries + EXTRA_INODES),
        "-d", tree,
        image, f"{size >> 20}M",
    ])


def rootfs(cache, toolchain):
    """Return the path of the guest root file system, building it if needed."""
    packages = toolchain["rootfs"]["packages"]
    init = os.path.join(RELEASE_BUILD_DIR, "rootfs", "init")
    key = cache_key({"recipe": ROOTFS_RECIPE, "packages": packages, "init": file_sha256(init)})
    path = os.path.join(cache, "images", f"rootfs-{key}.ext4")
    if os.path.exists(path) and time.time() - os.stat(path).st_mtime < ROOTFS_MAX_AGE:
        return path

    log("installing the guest root file system with pacstrap")
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    work = tempfile.mkdtemp(dir=directory, prefix=f"rootfs-{key}.")
    try:
        root = os.path.join(work, "root")
        os.mkdir(root)
        pacman_conf = os.path.join(work, "pacman.conf")
        with open(pacman_conf, "w") as f:
            f.write(PACMAN_CONF)
        env = dict(os.environ, LC_ALL="C")
        with open(os.path.join(work, "pacstrap.log"), "w") as pacstrap_log:
            # With -N, pacstrap exits with 0 even if pacman failed, unless bash stops at the first error:
            # https://gitlab.archlinux.org/archlinux/arch-install-scripts/-/blob/v32/pacstrap.in#L182-192
            code = run_group(
                ["bash", "-e", "/usr/bin/pacstrap", "-N", "-G", "-M", "-C", pacman_conf, root, *packages],
                env=env, stdout=pacstrap_log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            )
        if code != 0:
            with open(os.path.join(work, "pacstrap.log")) as f:
                raise Error(f"pacstrap failed with exit code {code}:\n{f.read()[-MAX_PACSTRAP_OUTPUT:]}")
        _customize_rootfs(root, init)
        make_file(path, lambda partial: mkfs(root, partial, AS_MAPPED_ROOT))
    finally:
        # Files owned by the mapped subordinate ids can only be removed in the namespace.
        # If that fails, the error above is the one to report.
        run(AS_MAPPED_ROOT + ["rm", "-rf", work], check=False)
    return path


def _customize_rootfs(root, init):
    def write(name, text, mode=0o644):
        target = os.path.join(root, name)
        with open(target, "w") as f:
            f.write(text)
        os.chmod(target, mode)

    def append(name, text):
        with open(os.path.join(root, name), "a") as f:
            f.write(text)

    for name in ("var/cache/pacman/pkg", "var/lib/pacman/sync"):
        shutil.rmtree(os.path.join(root, name))
        os.mkdir(os.path.join(root, name))
    os.unlink(os.path.join(root, "var/log/pacman.log"))  # has the path of the cache, and so the user's name
    shutil.copyfile(init, os.path.join(root, "init"))
    os.chmod(os.path.join(root, "init"), 0o755)
    append("etc/passwd", f"builder:x:{BUILDER_UID}:{BUILDER_UID}::/work/home:/usr/bin/bash\n")
    append("etc/group", f"builder:x:{BUILDER_UID}:\n")
    write("etc/hosts", "127.0.0.1 localhost\n::1 localhost\n127.0.1.1 build\n")
    write("etc/nsswitch.conf", "passwd: files\ngroup: files\nshadow: files\nhosts: files\n")
    for name in ("job", "opt/toolchain", "work"):
        os.makedirs(os.path.join(root, name), 0o755)


def toolchain_image(cache, toolchain):
    """Return the path of the JDK and Android SDK image, building it if needed."""
    jdk = toolchain["jdk"]
    packages = toolchain["sdk"]
    key = cache_key({
        "recipe": TOOLCHAIN_RECIPE,
        "jdk": jdk["sha256"],
        "sdk": [[p["package"], p["sha256"]] for p in packages],
        "package_xml": sdk.PACKAGE_XML_VERSION,
    })
    path = os.path.join(cache, "images", f"toolchain-{key}.ext4")
    if os.path.exists(path):
        return path

    archives = [downloads.fetch(cache, jdk["url"], jdk["sha256"])]
    archives += [downloads.fetch(cache, p["url"], p["sha256"]) for p in packages]
    log("making the JDK and Android SDK image")
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    work = tempfile.mkdtemp(dir=directory, prefix=f"toolchain-{key}.")
    try:
        tree = os.path.join(work, "tree")
        unpacked = os.path.join(work, "jdk")
        os.makedirs(tree)
        os.mkdir(unpacked)
        with tarfile.open(archives[0]) as tar:
            tar.extractall(unpacked, filter="data")
        tops = os.listdir(unpacked)
        if len(tops) != 1:
            raise Error(f"the JDK archive has {len(tops)} top-level entries, expected one")
        os.rename(os.path.join(unpacked, tops[0]), os.path.join(tree, "jdk"))
        sdk_root = os.path.join(tree, "android-sdk")
        os.mkdir(sdk_root)
        for package, archive in zip(packages, archives[1:]):
            sdk.install(archive, package["package"], sdk_root)
        make_file(path, lambda partial: mkfs(tree, partial, AS_ROOT))
    finally:
        shutil.rmtree(work)
    return path


def export_source(project, commit, dest):
    """Write the files of commit in the git checkout project to the new directory dest.

    The files are written as they were committed. git archive would convert them
    first, as attributes in the source and the user's git configuration say,
    and so run commands on the host, such as git-lfs. A submodule becomes an
    empty directory, as in a checkout without its submodules.
    """
    git = ["git", "--no-replace-objects", "-C", project]
    env = git_env()
    listing = run([*git, "ls-tree", "-r", "-z", commit], env=env, stdout=subprocess.PIPE).stdout
    if not listing:
        raise Error(f"{commit} has no files in {project}")
    os.mkdir(dest)
    links = []
    with subprocess.Popen(
        [*git, "cat-file", "--batch"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as objects:
        for entry in listing.removesuffix(b"\0").split(b"\0"):
            info, name = entry.split(b"\t", 1)
            mode, _, oid = info.decode().split(" ")
            if any(part in (b"", b".", b"..") for part in name.split(b"/")):
                raise Error(f"{commit} has a file with a bad name: {ascii(os.fsdecode(name))}")
            path = os.path.join(os.fsencode(dest), name)
            if mode == "160000":
                os.makedirs(path)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            data = _read_blob(objects, oid)
            if mode == "120000":
                links.append((data, path))
                continue
            with open(path, "xb") as f:
                f.write(data)
            os.chmod(path, 0o755 if mode == "100755" else 0o644)
    # Last, so that no file is written through a link.
    for target, path in links:
        os.symlink(target, path)


def _read_blob(objects, oid):
    """Read one file from a running git cat-file --batch."""
    objects.stdin.write(oid.encode() + b"\n")
    objects.stdin.flush()
    header = objects.stdout.readline().decode().split()
    if header[:2] != [oid, "blob"]:
        raise Error(f"git cannot read {oid}: {' '.join(header[1:]) or 'it stopped'}")
    size = int(header[2])
    data = objects.stdout.read(size + 1)
    if len(data) != size + 1:
        raise Error(f"git stopped while it read {oid}")
    return data[:-1]


def job_image(image, project, commit, job, releases=None):
    """Make the job disk: job.json, the guest scripts, the project source and the files of releases, by name."""
    work = tempfile.mkdtemp(dir=os.path.dirname(image), prefix="job.")
    try:
        tree = os.path.join(work, "tree")
        os.makedirs(os.path.join(tree, "guest"))
        for name in GUEST_FILES:
            # Not with the modes of the checkout, which may let only its owner read.
            shutil.copyfile(os.path.join(GUEST_DIR, name), os.path.join(tree, "guest", name))
        with open(os.path.join(tree, "job.json"), "w") as f:
            json.dump(job, f, indent=2)
        if releases is not None:
            os.mkdir(os.path.join(tree, "releases"))
            for name, text in releases.items():
                with open(os.path.join(tree, "releases", name), "w") as f:
                    f.write(text)
        source = os.path.join(tree, "src")
        export_source(project, commit, source)
        # AGP writes the revision that it finds here into the APK, as it does in a git checkout.
        os.mkdir(os.path.join(source, ".git"))
        with open(os.path.join(source, ".git", "HEAD"), "w") as f:
            f.write(f"{commit}\n")
        mkfs(tree, image, AS_ROOT)
    finally:
        shutil.rmtree(work)


def scratch_disk(path, size):
    """A sparse, empty ext4 file system for the guest's /work."""
    with open(path, "xb") as f:
        f.truncate(size)
    run(["mkfs.ext4", "-q", "-F", "-m", "0", "-O", "^has_journal", "-E", "root_owner=0:0", path])


def blank_disk(path, size):
    """A sparse raw disk that the guest writes a tar stream or its status to."""
    with open(path, "xb") as f:
        f.truncate(size)
