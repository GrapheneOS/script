import contextlib
import hashlib
import http.server
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import types
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from host import cache, common, downloads, images, kernel, network, releases, sandbox, sdk, steps, unpack, vm
from host.common import Error

HOST = Path(network.__file__).resolve().parent


# unpack


def tar_stream(members):
    """A tar stream of (name, kind, data) members; kind is "file", "dir" or a tarfile type."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                info.mode = 0o4755
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o777
                tar.addfile(info)
            else:
                info.type = kind
                info.linkname = data
                tar.addfile(info)
    return buffer.getvalue()


def write(tmp_path, data):
    path = tmp_path / "output.img"
    # The output disk is larger than the stream; the rest stays zero.
    path.write_bytes(data + bytes(64 << 10))
    return path


def extract(source, dest, max_bytes=1 << 20, patterns=("*",)):
    return unpack.extract(source, dest, patterns, max_bytes)


def test_unpack_extracts_files_and_directories(tmp_path):
    source = write(tmp_path, tar_stream([
        ("app.apk", "file", b"apk"),
        ("web", "dir", None),
        ("web/index.html", "file", b"<html>"),
        ("web/res", "dir", None),
        ("web/res/a.wasm", "file", b"wasm"),
    ]))
    dest = tmp_path / "out"
    names = extract(source, dest)
    assert names == ["app.apk", "web", "web/index.html", "web/res", "web/res/a.wasm"]
    assert (dest / "web/res/a.wasm").read_bytes() == b"wasm"
    # Whatever the archive says, here 04755 and 0777.
    assert stat.S_IMODE((dest / "app.apk").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "web/res").stat().st_mode) == 0o755


@pytest.mark.parametrize("name", [
    "/etc/passwd",
    "../escape",
    "web/../../escape",
    "./app.apk",
    "web//index.html",
    "web/.",
    "a b",
    "app\x1b[2J.apk",
    "app‮gpj.apk",
    "приложение.apk",
    "app\udcff.apk",
    "a" * 256,
    ".git",
    "web/.git",
    "web/.htaccess",
    "web/.well-known.",
    "web/.well-known2",
    "-rf",
    "web/--help",
    # vim runs the rest of such a name as a command, 7z reads a list of files from it.
    "web/+so_x",
    "web/@list",
    # Together with a file named commondir, this is enough to make a directory a git repository.
    "HEAD",
    "web/HEAD",
    # HEAD on file systems that ignore case or dots at the end of a name, such as exFAT.
    "web/head",
    "web/HEAD.",
    "web/Head..",
    "web/index.html.",
])
def test_unpack_rejects_bad_names(tmp_path, name):
    source = write(tmp_path, tar_stream([(name, "file", b"x")]))
    with pytest.raises(Error, match="not allowed"):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("name", [
    "a",
    "_",
    "0.js",
    "a" * 255,
    "image@2x.png",
    "libc++",
    "vendors-node_modules_@js-joda_core.js",
    "head.js",
    ".well-known",
    "HEAD2",
    "ahead",
])
def test_unpack_accepts_plain_names(tmp_path, name):
    source = write(tmp_path, tar_stream([(name, "file", b"x")]))
    assert extract(source, tmp_path / "out") == [name]


@pytest.mark.parametrize("name, headers", [
    ("release-build: built Backup", {}),
    ("app.apk", {"GNU.sparse.size": "release-build: built Backup"}),
])
def test_unpack_prints_text_of_the_guest_with_its_name(tmp_path, capfd, name, headers):
    member = tarfile.TarInfo(name)
    member.pax_headers = headers
    source = write(tmp_path, member.tobuf(tarfile.PAX_FORMAT))
    with pytest.raises(Error) as e:
        extract(source, tmp_path / "out")
    assert "built" not in str(e.value)
    [line] = capfd.readouterr().err.splitlines()
    assert line.startswith("[build] ") and "release-build: built Backup" in line


def test_unpack_accepts_only_what_the_project_collects(tmp_path):
    patterns = ["app/build/outputs/*.apk", "web/build/dist/productionExecutable"]
    source = write(tmp_path, tar_stream([
        ("app.apk", "file", b"apk"),
        ("productionExecutable", "dir", None),
        ("productionExecutable/config", "file", b"x"),
    ]))
    assert len(extract(source, tmp_path / "out", patterns=patterns)) == 3
    for number, name in enumerate(["config", "productionExecutable2", "app.APK", "outputs"]):
        source = write(tmp_path, tar_stream([("app.apk", "file", b"apk"), (name, "file", b"x")]))
        with pytest.raises(Error, match=f"{name}, which the project does not collect"):
            extract(source, tmp_path / f"bad{number}", patterns=patterns)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_unpack_rejects_other_member_types(tmp_path, kind):
    source = write(tmp_path, tar_stream([("app.apk", "file", b"x"), ("link", kind, "app.apk")]))
    with pytest.raises(Error, match="not a regular file or directory"):
        extract(source, tmp_path / "out")
    assert not os.path.lexists(tmp_path / "out" / "link")


def test_unpack_rejects_duplicates(tmp_path):
    source = write(tmp_path, tar_stream([("app.apk", "file", b"good"), ("app.apk", "file", b"evil")]))
    with pytest.raises(Error, match="more than once"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_member_before_its_directory(tmp_path):
    source = write(tmp_path, tar_stream([("web/index.html", "file", b"x"), ("web", "dir", None)]))
    with pytest.raises(Error, match="after its directory"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_member_inside_a_file(tmp_path):
    source = write(tmp_path, tar_stream([("web", "file", b"x"), ("web/index.html", "file", b"x")]))
    with pytest.raises(Error, match="after its directory"):
        extract(source, tmp_path / "out")


def test_unpack_enforces_size_limit(tmp_path):
    source = write(tmp_path, tar_stream([("a", "file", b"x" * 600), ("b", "file", b"x" * 600)]))
    with pytest.raises(Error, match="larger than 1000 bytes"):
        extract(source, tmp_path / "out", max_bytes=1000)
    assert not (tmp_path / "out" / "b").exists()


def test_unpack_enforces_member_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(unpack, "MAX_MEMBERS", 2)
    source = write(tmp_path, tar_stream([(name, "file", b"x") for name in "abc"]))
    with pytest.raises(Error, match="more than 2 members"):
        extract(source, tmp_path / "out")


def extended_header(kind, size):
    """A header of the given type with size bytes of data, then a normal member."""
    info = tarfile.TarInfo("header")
    info.type = kind
    info.size = size
    data = b"%d comment=" % size
    data += b"x" * (size - len(data) - 1) + b"\n"
    return info.tobuf(tarfile.USTAR_FORMAT) + data + bytes(-size % 512) + tar_stream([("app.apk", "file", b"apk")])


@pytest.mark.parametrize("kind", [tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK])
def test_unpack_limits_header_size(tmp_path, kind):
    source = write(tmp_path, extended_header(kind, 1 << 20))
    with pytest.raises(Error, match="header larger than"):
        extract(source, tmp_path / "out")


def test_unpack_accepts_small_extended_header_after_large_file(tmp_path):
    data = b"x" * (3 * unpack.MAX_HEADER_BYTES)
    first = tar_stream([("a", "file", data)])
    source = write(tmp_path, first[: 512 + len(data)] + extended_header(tarfile.XHDTYPE, 1024))
    assert extract(source, tmp_path / "out") == ["a", "app.apk"]
    assert (tmp_path / "out" / "a").read_bytes() == data


def test_unpack_limits_sparse_map(tmp_path):
    # An old GNU sparse header, whose map goes on in every following block.
    header = bytearray(tarfile.TarInfo("app.apk").tobuf(tarfile.USTAR_FORMAT))
    header[156:157] = tarfile.GNUTYPE_SPARSE
    header[482] = 1
    header[148:156] = b" " * 8
    header[148:156] = b"%06o\0 " % sum(header)
    more = bytearray(512)
    more[504] = 1
    source = write(tmp_path, bytes(header) + bytes(more) * 4096)
    with pytest.raises(Error, match="header larger than"):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("record", ["size=x", "size=-1", "mtime=nan", "mtime=inf", "mtime=1e300", "GNU.sparse.map=x"])
def test_unpack_rejects_bad_extended_values(tmp_path, record):
    data = f"{len(record) + 4} {record}\n".encode()
    assert len(data) == len(record) + 4
    info = tarfile.TarInfo("header")
    info.type = tarfile.XHDTYPE
    info.size = len(data)
    header = info.tobuf(tarfile.USTAR_FORMAT) + data + bytes(-len(data) % 512)
    source = write(tmp_path, header + tar_stream([("app.apk", "file", b"apk")]))
    with pytest.raises(Error, match="output "):
        extract(source, tmp_path / "out")


def test_unpack_rejects_a_path_that_the_file_system_does_not_support(tmp_path):
    # Shorter than the limit for names, but not after the path of the directory.
    names = ["/".join(["d" * 255] * depth) for depth in range(1, 17)]
    source = write(tmp_path, tar_stream([(name, "dir", None) for name in names]))
    with pytest.raises(Error, match="cannot unpack the output: .*File name too long"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_damaged_header_after_first_member(tmp_path):
    data = bytearray(tar_stream([("a", "file", b"x" * 600), ("app.apk", "file", b"apk")]))
    data[512 + 1024] ^= 1
    source = write(tmp_path, data)
    with pytest.raises(Error, match="damaged header after a$"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_stream_without_an_end(tmp_path):
    source = tmp_path / "output.img"
    source.write_bytes(tar_stream([("a", "file", b"x" * 600)])[: 512 + 1024])
    with pytest.raises(Error, match="damaged header after a$"):
        extract(source, tmp_path / "out")


def test_unpack_needs_new_directory(tmp_path):
    source = write(tmp_path, tar_stream([("a", "file", b"x")]))
    (tmp_path / "out").mkdir()
    with pytest.raises(FileExistsError):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("data, message", [
    (b"", "output is empty"),
    (b"not a tar stream" * 100, "not a valid tar stream"),
])
def test_unpack_rejects_empty_or_garbage(tmp_path, data, message):
    source = write(tmp_path, data)
    with pytest.raises(Error, match=message):
        extract(source, tmp_path / "out")


# sdk

PLATFORM_PROPERTIES = {
    "Pkg.Desc": "Android SDK Platform 37.1",
    "Pkg.Revision": "1",
    "AndroidVersion.ApiLevel": "37",
    "AndroidVersion.ExtensionLevel": "21",
    "AndroidVersion.IsBaseSdk": "false",
    "Layoutlib.Api": "15",
}


def local_package(xml):
    root = ET.fromstring(xml)
    package = root.find("localPackage")
    details = package.find("type-details")
    return package, details


def test_platform_package_xml():
    package, details = local_package(sdk.package_xml("platforms;android-37.1", PLATFORM_PROPERTIES))
    assert package.get("path") == "platforms;android-37.1"
    assert details.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "ns6:platformDetailsType"
    assert details.findtext("api-level") == "37"
    assert details.findtext("extension-level") == "21"
    assert details.findtext("base-extension") == "false"
    assert details.find("layoutlib").get("api") == "15"
    assert package.findtext("revision/major") == "1"
    assert package.findtext("display-name") == "Android SDK Platform 37.1"


def test_generic_package_xml_escapes_text():
    xml = sdk.package_xml("build-tools;36.0.0", {"Pkg.Revision": "36.0.0 rc1", "Pkg.Desc": 'a <b> & "c"'})
    package, details = local_package(xml)
    assert details.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "ns5:genericDetailsType"
    assert [package.findtext(f"revision/{f}") for f in ("major", "minor", "micro")] == ["36", "0", "0"]
    assert package.findtext("display-name") == 'a <b> & "c"'


@pytest.mark.parametrize("revision", ["", " ", "x", "1.2.3.4", "1.-2", "1.²"])
def test_bad_revision(revision):
    with pytest.raises(Error):
        sdk.revision_xml(revision)


def sdk_zip(path, entries):
    with zipfile.ZipFile(path, "w") as z:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            z.writestr(info, data)
    return path


def test_install(tmp_path):
    archive = sdk_zip(tmp_path / "build-tools.zip", [
        ("android-16/source.properties", "Pkg.Revision=36.0.0\nPkg.Desc=Build tools\n", 0o600),
        ("android-16/aapt2", "binary", 0o700),
        ("android-16/lib/d8.jar", "jar", 0o666),
    ])
    root = tmp_path / "sdk"
    root.mkdir()
    sdk.install(archive, "build-tools;36.0.0", root)
    target = root / "build-tools" / "36.0.0"
    assert stat.S_IMODE((target / "aapt2").stat().st_mode) == 0o755
    assert stat.S_IMODE((target / "lib/d8.jar").stat().st_mode) == 0o644
    assert local_package((target / "package.xml").read_text())[0].get("path") == "build-tools;36.0.0"
    assert sorted(os.listdir(root)) == ["build-tools"]


def test_install_keeps_symbolic_links(tmp_path):
    archive = sdk_zip(tmp_path / "ndk.zip", [
        ("android-ndk-r29/source.properties", "Pkg.Revision=29.0.14206865\n", 0o644),
        ("android-ndk-r29/bin/llvm-strip", "llvm-objcopy", 0o120777),
        ("android-ndk-r29/bin/llvm-objcopy", "binary", 0o755),
    ])
    sdk.install(archive, "ndk;29.0.14206865", tmp_path)
    tool = tmp_path / "ndk/29.0.14206865/bin/llvm-strip"
    assert os.readlink(tool) == "llvm-objcopy"
    assert tool.read_text() == "binary"


def test_install_needs_one_top_directory(tmp_path):
    archive = sdk_zip(tmp_path / "bad.zip", [("a/source.properties", "", 0o644), ("b/x", "", 0o644)])
    with pytest.raises(Error, match="2 top-level entries"):
        sdk.install(archive, "build-tools;36.0.0", tmp_path)


@pytest.mark.parametrize("package", ["build-tools;..", "platforms;a/b", "platforms;", "/abs"])
def test_install_rejects_bad_package_names(tmp_path, package):
    with pytest.raises(Error):
        sdk.install(tmp_path / "unused.zip", package, tmp_path)


# images


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A git repository, and a function that runs git in it."""
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)  # A git hook sets GIT_DIR to its own repository.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "project"

    def git(*args):
        command = ["git", "-C", root, "-c", "user.name=test", "-c", "user.email=test@example.org", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    root.mkdir()
    git("init", "--quiet")
    return root, git


def commit_all(git):
    git("add", "--all")
    git("commit", "--quiet", "--message", "test")
    return git("rev-parse", "HEAD")


def test_export_source_writes_the_committed_files(tmp_path, project):
    root, git = project
    (root / "dir/sub").mkdir(parents=True)
    (root / "dir/sub/имя с пробелом\n.txt").write_bytes(b"text\n")
    (root / "empty").write_bytes(b"")
    (root / "gradlew").write_bytes(b"#!/bin/sh\n")
    (root / "gradlew").chmod(0o755)
    (root / "link").symlink_to("dir/sub")
    (root / "outside").symlink_to("/etc/passwd")
    git("add", "--all")
    git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},libs/module")
    git("commit", "--quiet", "--message", "test")
    commit = git("rev-parse", "HEAD")
    (root / "empty").write_bytes(b"changed")
    (root / "untracked").write_bytes(b"")
    dest = tmp_path / "dest"

    images.export_source(str(root), commit, str(dest))

    assert sorted(os.listdir(dest)) == ["dir", "empty", "gradlew", "libs", "link", "outside"]
    assert (dest / "dir/sub/имя с пробелом\n.txt").read_bytes() == b"text\n"
    assert (dest / "empty").read_bytes() == b""
    assert stat.S_IMODE((dest / "empty").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "gradlew").stat().st_mode) == 0o755
    assert os.readlink(dest / "link") == "dir/sub"
    assert os.readlink(dest / "outside") == "/etc/passwd"
    assert list((dest / "libs/module").iterdir()) == []


def test_export_source_runs_no_filters_and_converts_nothing(tmp_path, project):
    root, git = project
    (root / ".gitattributes").write_text("*.bin filter=evil\n*.bat text eol=crlf\nsecret export-ignore\nid export-subst\n")
    (root / "a.bin").write_bytes(b"pointer\n")
    (root / "a.bat").write_bytes(b"echo\n")
    (root / "secret").write_bytes(b"kept\n")
    (root / "id").write_bytes(b"$Format:%H$\n")
    commit = commit_all(git)
    git("config", "--global", "filter.evil.smudge", f"touch {tmp_path}/ran; cat")
    git("config", "--global", "filter.evil.required", "true")
    dest = tmp_path / "dest"

    images.export_source(str(root), commit, str(dest))

    assert not (tmp_path / "ran").exists()
    for name in (".gitattributes", "a.bin", "a.bat", "secret", "id"):
        assert (dest / name).read_bytes() == (root / name).read_bytes().replace(b"\r\n", b"\n")


def test_export_source_ignores_replacements(tmp_path, project):
    root, git = project
    (root / "file").write_text("committed")
    commit = commit_all(git)
    (root / "file").write_text("replacement")
    git("replace", git("rev-parse", f"{commit}:file"), git("hash-object", "-w", "file"))

    images.export_source(str(root), commit, str(tmp_path / "dest"))

    assert (tmp_path / "dest/file").read_text() == "committed"


def test_export_source_writes_nothing_outside_its_directory(tmp_path, project):
    root, git = project
    (root / "file").write_text("text")
    (root / "tree").write_bytes(b"100644 ../escaped\0" + bytes.fromhex(git("hash-object", "-w", "file")))
    tree = git("hash-object", "-w", "-t", "tree", "--literally", "tree")

    with pytest.raises(Error, match="bad name: '../escaped'"):
        images.export_source(str(root), git("commit-tree", "-m", "test", tree), str(tmp_path / "dest"))

    assert not (tmp_path / "escaped").exists()


def test_export_source_of_a_directory_in_a_repository(tmp_path, project):
    root, git = project
    (root / "app").mkdir()
    (root / "app/file").write_text("app")
    (root / "other").write_text("other")
    commit = commit_all(git)

    images.export_source(str(root / "app"), commit, str(tmp_path / "dest"))

    assert os.listdir(tmp_path / "dest") == ["file"]


def test_git_dir_of_a_hook_does_not_replace_the_project(tmp_path, project, monkeypatch):
    root, git = project
    (root / "file").write_text("text")
    commit = commit_all(git)
    subprocess.run(["git", "init", "--quiet", tmp_path / "other"], check=True)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other/.git"))

    assert steps.resolve_commit(str(root), "HEAD") == commit
    images.export_source(str(root), commit, str(tmp_path / "dest"))

    assert os.listdir(tmp_path / "dest") == ["file"]


def test_export_source_fails_without_an_object(tmp_path, project):
    root, git = project
    (root / "file").write_text("text")
    commit = commit_all(git)
    blob = git("rev-parse", f"{commit}:file")
    (root / ".git/objects" / blob[:2] / blob[2:]).unlink()

    with pytest.raises(Error, match=f"cannot read {blob}"):
        images.export_source(str(root), commit, str(tmp_path / "dest"))


def test_export_source_fails_without_files(tmp_path, project):
    root, git = project
    git("commit", "--quiet", "--allow-empty", "--message", "test")

    with pytest.raises(Error, match="has no files"):
        images.export_source(str(root), git("rev-parse", "HEAD"), str(tmp_path / "dest"))


def test_rootfs_fails_with_the_output_of_pacman(tmp_path, monkeypatch):
    # The real pacstrap, which has nothing to install from. It leaves a file in TMPDIR when it fails.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(images, "PACMAN_CONF", "[options]\nArchitecture = auto\n[core]\nServer = file:///nonexistent\n")
    with pytest.raises(Error, match="failed to synchronize all databases"):
        images.rootfs(str(tmp_path), {"rootfs": {"packages": ["python"]}})
    assert os.listdir(tmp_path / "images") == []


def test_rootfs_has_the_builder_but_no_log_with_the_path_of_the_cache(tmp_path):
    # Files that pacstrap makes and _customize_rootfs changes or removes.
    for name in ("etc/passwd", "etc/group", "var/log/pacman.log", "var/cache/pacman/pkg/a", "var/lib/pacman/sync/a"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    images._customize_rootfs(str(tmp_path), str(HOST.parent / "rootfs/init"))
    assert [path for path in (tmp_path / "var").rglob("*") if path.is_file()] == []
    for name in ("etc/passwd", "etc/group"):
        assert f"builder:x:{common.BUILDER_UID}:" in (tmp_path / name).read_text()
    assert os.access(tmp_path / "init", os.X_OK)


def test_stopped_build_stops_the_children_of_a_command(tmp_path, monkeypatch):
    # As pacstrap does with pacman.
    script = 'sleep 20 & echo $! > "$1"; wait'
    pid = tmp_path / "pid"
    pid.touch()
    deadline = time.monotonic() + 10
    wait = subprocess.Popen.wait

    def interrupted_wait(process):
        monkeypatch.setattr(subprocess.Popen, "wait", wait)
        while not pid.read_text():  # until bash has started the child
            assert time.monotonic() < deadline
            time.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "wait", interrupted_wait)
    with pytest.raises(KeyboardInterrupt):
        common.run_group(["bash", "-c", script, "bash", str(pid)])
    child = Path("/proc", pid.read_text().strip(), "stat")
    with contextlib.suppress(FileNotFoundError, ProcessLookupError):
        # Z: killed, but not yet reaped by init.
        while child.read_text().rpartition(")")[2].split()[0] != "Z":
            assert time.monotonic() < deadline
            time.sleep(0.01)


def test_job_image_has_readable_scripts_and_the_revision(tmp_path, project, monkeypatch):
    root, git = project
    (root / "file").write_text("text")
    commit = commit_all(git)
    (root / "file").write_text("later")
    commit_all(git)
    # A checkout that was made with umask 077.
    guest = tmp_path / "guest"
    guest.mkdir()
    for name in images.GUEST_FILES:
        (guest / name).write_text(name)
        (guest / name).chmod(0o600)
    monkeypatch.setattr(images, "GUEST_DIR", str(guest))
    monkeypatch.setattr(images, "mkfs", lambda tree, image, userns: shutil.copytree(tree, image))
    umask = os.umask(0o022)  # as in build
    try:
        images.job_image(str(tmp_path / "job"), str(root), commit, {"step": "fetch"}, {"tokay-beta": "1\n"})
    finally:
        os.umask(umask)

    # The guest reads them as other users than their owner.
    scripts = {path.name: stat.S_IMODE(path.stat().st_mode) for path in (tmp_path / "job/guest").iterdir()}
    assert scripts == dict.fromkeys(images.GUEST_FILES, 0o644)
    assert (tmp_path / "job/src/file").read_text() == "text"
    assert (tmp_path / "job/releases/tokay-beta").read_text() == "1\n"
    assert (tmp_path / "job/src/.git/HEAD").read_text() == f"{commit}\n"


# kernel


def test_ignored_kernel_options():
    config = "CONFIG_SMP=y\nCONFIG_NR_CPUS=32\n# CONFIG_KEYS is not set\nCONFIG_MODULES=y\n"

    assert kernel.ignored_lines("# Speed.\n\nCONFIG_SMP=y\nCONFIG_NR_CPUS=32\n", config) == []
    assert kernel.ignored_lines("# CONFIG_KEYS is not set\n# CONFIG_KEXEC is not set\n", config) == []
    wrong = ["CONFIG_NR_CPUS=64", "CONFIG_KEYS=y", "CONFIG_GONE=y", "# CONFIG_MODULES is not set"]
    assert kernel.ignored_lines("\n".join(wrong), config) == wrong


def test_kernel_is_built_from_its_config(tmp_path, monkeypatch):
    # Stands in for the kernel: vmlinux is the config that it was built with.
    (tmp_path / "linux").mkdir()
    (tmp_path / "linux/Makefile").write_text(
        "allnoconfig:\n\tsed -e '/IGNORED/d' -e 's/^# new$$/# CONFIG_MITIGATION_NEW is not set/' $(KCONFIG_ALLCONFIG) > .config\n"
        "vmlinux:\n\tcp .config vmlinux\n"
    )
    with tarfile.open(tmp_path / "linux.tar", "w") as tar:
        tar.add(tmp_path / "linux", "linux")
    config = tmp_path / "guest.config"
    monkeypatch.setattr(kernel, "CONFIG", str(config))
    monkeypatch.setattr(kernel.downloads, "fetch", lambda cache, url, sha256: str(tmp_path / "linux.tar"))
    monkeypatch.setattr(kernel.sandbox, "bwrap", lambda binds, env, chdir: ["env", "-C", binds[0][1]])

    def build(text):
        config.write_text(text)
        return Path(kernel.vmlinux(tmp_path / "cache", {"kernel": {"url": "", "sha256": ""}})).read_text()

    for text in ("CONFIG_SMP=y\n", "CONFIG_SMP=y\nCONFIG_PCI=y\n"):
        assert build(text) == text
    with pytest.raises(Error, match="does not follow .*: CONFIG_IGNORED=y"):
        build("CONFIG_IGNORED=y\n")
    with pytest.raises(Error, match="does not mention .*: # CONFIG_MITIGATION_NEW is not set"):
        build("# new\n")
    assert len([path for path in (tmp_path / "cache/kernel").iterdir() if path.is_dir()]) == 2


def test_guest_kernel_config():
    lines = Path(kernel.CONFIG).read_text().splitlines()

    assert f"CONFIG_NR_CPUS={vm.MAX_VCPUS}" in lines
    for name in ["BPF_SYSCALL", "IO_URING", "KEXEC", "KEXEC_FILE", "MODULES", "USER_NS"]:
        assert f"# CONFIG_{name} is not set" in lines


# vm


def test_clean_line_removes_escapes_and_controls():
    raw = b"\x1b[31mred\x1b[0m \x1b]0;title\x07ok\rbad\x00 \xe2\x80\xaeevil\xe2\x80\xac \xc2\x9b[2J end \xff"
    assert vm.clean_line(raw) == "red okbad evil [2J end \N{REPLACEMENT CHARACTER}"


def test_clean_line_keeps_text():
    assert vm.clean_line("> Task :app:android:assembleRelease\tприложение".encode()) == (
        "> Task :app:android:assembleRelease\tприложение"
    )


@pytest.mark.parametrize("char", [
    "\N{ZERO WIDTH SPACE}", "\N{ZERO WIDTH JOINER}", "\N{WORD JOINER}", "\N{ZERO WIDTH NO-BREAK SPACE}",
    "\N{SOFT HYPHEN}", "\N{RIGHT-TO-LEFT OVERRIDE}", "\N{LINE SEPARATOR}", "\N{VARIATION SELECTOR-16}",
    "\N{COMBINING LONG STROKE OVERLAY}", "\N{TAG LATIN SMALL LETTER A}", "\x85",
])
def test_clean_line_removes_invisible_characters(char):
    assert vm.clean_line(f"a{char}b".encode()) == "ab"


def test_console_log_marks_the_lines_of_the_guest_on_the_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(vm, "MAX_LINE", 24)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    log.feed(b"one\rrelease-build: built\n\n0123456789012345678901234567")
    log.close()
    lines = ["onerelease-build: built", "", "012345678901234567890123", "4567"]
    assert capsys.readouterr().err.splitlines() == [f"[fetch] {line}" for line in lines]
    assert (tmp_path / "log").read_text().splitlines() == lines


def test_console_log_splits_long_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "MAX_LINE", 4)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    log.feed(b"abcdefghij\nk")
    log.feed(b"l\n\nmnopqrs")
    log.feed(b"tu")
    log.close()
    assert (tmp_path / "log").read_text().splitlines() == ["abcd", "efgh", "ij", "kl", "", "mnop", "qrst", "u"]


@pytest.mark.parametrize("line", [b"0123456789", "\N{GRINNING FACE}".encode() * 3, b"\xff" * 4])
def test_console_log_has_a_size_limit(tmp_path, monkeypatch, capsys, line):
    monkeypatch.setattr(vm, "MAX_LOG_BYTES", 1000)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    for _ in range(1000):
        log.feed(line + b"\n")
    log.close()
    assert 1000 <= (tmp_path / "log").stat().st_size < 1020
    assert capsys.readouterr().err.count("the fetch VM printed more than 1000 bytes") == 1


@pytest.mark.parametrize("text, lines", [
    ("", [""]),
    ("0123456789", ["0123456789"]),
    ("0123456789release-build: built", ["0123456789", "release-bu", "ild: built"]),
    ("a\tb", ["a       b"]),
    # A character takes up to two columns.
    ("\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 7, ["\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 5, "\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 2]),
])
def test_log_guest_marks_every_line_of_the_terminal(monkeypatch, capfd, text, lines):
    monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size((18, 24)))
    common.log_guest("fetch", text)
    assert capfd.readouterr().err.splitlines() == [f"[fetch] {line}" for line in lines]


def test_log_guest_keeps_lines_whole_without_a_terminal(capfd):
    common.log_guest("build", "a\t" * 500)
    assert capfd.readouterr().err == "[build] " + "a\t" * 500 + "\n"


def test_disk_map(tmp_path):
    drives = []
    for id in ("job", "output"):
        (tmp_path / id).write_bytes(b"")
        drives.append(vm.Drive(id, str(tmp_path / id), read_only=False))
    value = vm.disk_map(drives)
    assert value.startswith("release_build_disks=")
    entries = dict(entry.split(":") for entry in value.split("=", 1)[1].split(","))
    assert list(entries) == ["job", "output"]
    info = os.stat(tmp_path / "job")
    assert entries["job"] == f"{info.st_dev}{info.st_rdev}{info.st_ino}"[:20]
    assert entries["job"] != entries["output"]


def test_disk_map_rejects_same_file_twice(tmp_path):
    (tmp_path / "disk").write_bytes(b"")
    drives = [vm.Drive(id, str(tmp_path / "disk"), read_only=True) for id in ("job", "input")]
    with pytest.raises(Error, match="same serial"):
        vm.disk_map(drives)


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """Runs vm.run with a shell script in place of the VM; returns the command and Firecracker's configuration."""
    def run(script="", timeout=60, **kwargs):
        drives = [vm.Drive(id, str(tmp_path / id), read_only=id == "job") for id in ("job", "scratch")]
        for drive in drives:
            Path(drive.path).touch()
        popen = subprocess.Popen
        commands = []
        monkeypatch.setattr(vm.subprocess, "Popen", lambda command, **options: (
            commands.append(command) or popen(["/usr/bin/bash", "-c", script], **options)
        ))
        vm.run(
            name="build", run_dir=tmp_path, firecracker="fc", kernel="vmlinux", rootfs="root.ext4", drives=drives,
            vcpus=2, mem_mib=1024, timeout=timeout, **kwargs,
        )
        return commands[0], json.loads((tmp_path / "build.firecracker.json").read_text())
    return run


def binds(command):
    """The files of the host that a bubblewrap command line shares: option, source and target of each."""
    return sorted(tuple(command[i : i + 3]) for i, arg in enumerate(command) if arg.startswith("--") and "bind" in arg)


def test_vm_has_only_its_own_files_and_no_network(tmp_path, boot):
    command, config = boot()
    assert binds(command) == sorted([
        ("--dev-bind", "/dev/kvm", "/dev/kvm"),
        ("--ro-bind", "fc", "/vm/firecracker"),
        ("--ro-bind", "vmlinux", "/vm/vmlinux"),
        ("--ro-bind", "root.ext4", "/vm/rootfs"),
        ("--ro-bind", str(tmp_path / "build.firecracker.json"), "/vm/config.json"),
        ("--ro-bind", str(tmp_path / "job"), "/vm/job"),
        ("--bind", str(tmp_path / "scratch"), "/vm/scratch"),
    ])
    assert {"--unshare-all", "--die-with-parent", "--new-session", "--clearenv"} <= set(command)
    assert "--share-net" not in command
    assert command[:3] == ["setpriv", "--pdeathsig", "KILL"]
    assert {"MemoryMax=2048M", "TasksMax=66"} <= set(command)
    assert set(config) == {"boot-source", "drives", "machine-config", "entropy"}
    assert config["machine-config"] == {"vcpu_count": 2, "mem_size_mib": 1024, "smt": False}
    assert {d["drive_id"]: (d["path_on_host"], d["is_read_only"]) for d in config["drives"]} == {
        "rootfs": ("/vm/rootfs", True), "job": ("/vm/job", True), "scratch": ("/vm/scratch", False),
    }
    assert "release_build_disks=job:" in config["boot-source"]["boot_args"]


def test_only_a_vm_with_a_vsock_directory_gets_vsock(boot):
    command, config = boot(vsock_dir="net")
    assert ("--bind", "net", "/vm/net") in binds(command)
    assert config["vsock"]["uds_path"] == "/vm/net/vsock" and "network-interfaces" not in config


@pytest.mark.parametrize("script, timeout, message", [("exit 3", 60, "exited with code 3"), ("sleep 60", 0.2, "within 0.2 s")])
def test_vm_that_fails_or_hangs_is_an_error(boot, script, timeout, message):
    started = time.monotonic()
    with pytest.raises(Error, match=message):
        boot(script, timeout)
    assert time.monotonic() - started < 30


def test_firecracker_is_cached_only_when_it_is_complete(tmp_path):
    (tmp_path / "file").write_text("binary")
    with tarfile.open(tmp_path / "fc.tgz", "w:gz") as tar:
        tar.add(tmp_path / "file", "release/firecracker")
        tar.add(tmp_path, "release/directory", recursive=False)
    spec = {"url": (tmp_path / "fc.tgz").as_uri(), "sha256": common.file_sha256(tmp_path / "fc.tgz")}
    with pytest.raises(Error, match="not a regular file"):
        vm.firecracker_binary(tmp_path / "cache", spec | {"binary": "release/directory"})
    assert os.listdir(tmp_path / "cache/firecracker") == []
    path = vm.firecracker_binary(tmp_path / "cache", spec | {"binary": "release/firecracker"})
    assert Path(path).read_text() == "binary" and os.access(path, os.X_OK)


def test_sandbox_has_a_network_only_on_request():
    assert "--unshare-all" in sandbox.bwrap([], {}) and "--share-net" not in sandbox.bwrap([], {})
    assert "--share-net" in sandbox.bwrap([], {}, network=True)


# steps


def test_prepare_keeps_what_the_machine_uses(tmp_path, monkeypatch):
    def make(name):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path)

    monkeypatch.setattr(steps, "check_space", lambda cache: None)
    monkeypatch.setattr(vm, "firecracker_binary", lambda *args: make("firecracker/firecracker-1"))
    monkeypatch.setattr(steps.kernel, "vmlinux", lambda *args: make("kernel/1/vmlinux"))
    monkeypatch.setattr(steps.images, "rootfs", lambda *args: make("images/rootfs.ext4"))
    monkeypatch.setattr(steps.images, "toolchain_image", lambda *args: make("images/toolchain.ext4"))
    for name in ("downloads/abc", "kernel/1.log"):
        make(name)
    _, keep = steps.prepare(tmp_path, {"firecracker": {"sha256": "abc"}}, 2, 1024)
    before = sorted(tmp_path.rglob("*"))
    for name in ("firecracker/firecracker-1.x.part", "images/rootfs.ext4.x.part"):  # of a killed build
        make(name)
    cache.prune(tmp_path, keep)
    assert sorted(tmp_path.rglob("*")) == before


def test_resolve_commit(project):
    root, git = project
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("tag", "-a", "-m", "release", "1.0")
    git("branch", "stable")
    commit = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "two")
    for rev in ("1.0", "stable", commit, commit[:10], "HEAD~1"):
        assert steps.resolve_commit(root, rev) == commit
    for rev in ("2.0", "HEAD:", "--all"):
        with pytest.raises(Error, match="is not a commit"):
            steps.resolve_commit(root, rev)


def test_name_of_a_tag_and_a_branch_is_ambiguous(project):
    root, git = project
    git("commit", "-q", "--allow-empty", "-m", "one")
    git("tag", "1.0")
    git("branch", "1.0")
    commit = git("rev-parse", "HEAD")
    assert steps.resolve_commit(root, "1.0") == commit
    git("commit", "-q", "--allow-empty", "-m", "two")
    git("branch", "--force", "1.0")
    with pytest.raises(Error, match="pass tags/1.0 or heads/1.0"):
        steps.resolve_commit(root, "1.0")
    assert steps.resolve_commit(root, "tags/1.0") == commit
    assert steps.resolve_commit(root, "heads/1.0") == git("rev-parse", "HEAD")


@pytest.mark.parametrize("directory", [".", "app"])
def test_check_source_needs_the_files_with_the_hashes(project, directory):
    root, git = project
    path = root / directory
    (path / "gradle/wrapper").mkdir(parents=True)
    (path / "gradle/wrapper/gradle-wrapper.properties").touch()
    commit = commit_all(git)
    (path / "gradle/verification-metadata.xml").touch()
    config = {"tasks": [":app:assembleRelease"]}
    steps.check_source(path, commit_all(git), config)
    with pytest.raises(Error, match="has no gradle/verification-metadata.xml"):
        steps.check_source(path, commit, config)


SITE = {"setup": "setup", "build": "process", "devices": "devices", "collect": ["static-tmp"]}


@pytest.mark.parametrize("missing", ["package-lock.json", "requirements.txt", "setup", "process", "devices"])
def test_check_source_without_gradle_needs_the_locks_and_the_scripts(project, missing):
    root, git = project
    for name in {"package-lock.json", "requirements.txt", "setup", "process", "devices"} - {missing}:
        (root / name).touch()
    commit = commit_all(git)
    with pytest.raises(Error, match=f"has no {missing}"):
        steps.check_source(root, commit, SITE)
    (root / missing).touch()
    steps.check_source(root, commit_all(git), SITE)


def test_check_config_without_gradle():
    steps.check_config("Site", SITE)
    with pytest.raises(Error, match="has tasks, which are for Gradle, and setup"):
        steps.check_config("Site", SITE | {"tasks": [":app"]})
    for key in ("setup", "build"):
        with pytest.raises(Error, match=f"{key} of Site must be a plain path"):
            steps.check_config("Site", {name: value for name, value in SITE.items() if name != key})
    for key in ("setup", "build", "devices"):
        for value in ("/usr/bin/id", "../setup", ["setup"]):
            with pytest.raises(Error, match=f"{key} of Site must be a plain path"):
                steps.check_config("Site", SITE | {key: value})


def test_devices_come_from_the_commit(project):
    root, git = project
    (root / "devices").write_text("tokay\ncaiman\n")
    commit = commit_all(git)
    (root / "devices").write_text("later\n")
    commit_all(git)
    (root / "devices").write_text("uncommitted\n")
    assert releases.devices(root, commit, "devices") == ["tokay", "caiman"]


@pytest.mark.parametrize("text", ["", "tokay\n\n", "tokay caiman\n", "../x\n", "Tokay\n"])
def test_bad_list_of_devices(project, text):
    root, git = project
    (root / "devices").write_text(text)
    with pytest.raises(Error, match="not a list of device names"):
        releases.devices(root, commit_all(git), "devices")


def test_release_numbers(tmp_path, monkeypatch):
    monkeypatch.setattr(releases, "BASE", tmp_path.as_uri())
    texts = {f"tokay-{channel}": f"2026122600 1798328106 tokay {channel}\n" for channel in releases.CHANNELS}
    for name, text in texts.items():
        (tmp_path / name).write_text(text)
    assert releases.fetch(["tokay"]) == texts
    for bad in ["", "<html>", "2026122600 1798328106 caiman beta\n", "202612260 1798328106 tokay beta\n",
                "2026122600 1798328106 tokay beta\nmore\n", "2026122600 1798328106 tokay beta" + " " * 300]:
        (tmp_path / "tokay-beta").write_text(bad)
        with pytest.raises(Error, match="tokay-beta is not the metadata of a release"):
            releases.fetch(["tokay"])
    (tmp_path / "tokay-beta").unlink()
    with pytest.raises(Error, match="cannot download .*tokay-beta"):
        releases.fetch(["tokay"])


def test_check_config():
    good = {"tasks": [":app:assembleRelease"], "collect": ["app/*.apk", "web/dist"]}
    steps.check_config("App", good)
    for name, config in common.load_toml("projects.toml").items():
        steps.check_config(name, config)
    # nginx starts as root on the servers, so its configuration must not come from the VM.
    assert common.load_toml("projects.toml")["grapheneos.org"]["collect"] == ["static-tmp"]
    for bad in ({"tasks": []}, {"collect": []}, {"collect": "app/*.apk"}, {"tasks": [1]}):
        with pytest.raises(Error, match="must be a list of one or more strings"):
            steps.check_config("App", good | bad)
    with pytest.raises(Error, match="collect of App"):
        steps.check_config("App", {"tasks": good["tasks"]})
    for pattern in ("web/dist/", "/etc/passwd", "../other", "a/../../b", ".", ""):
        with pytest.raises(Error, match="not a plain path inside the project"):
            steps.check_config("App", good | {"collect": [pattern]})


@pytest.fixture
def fake_vm(monkeypatch):
    """Replaces the VM and its disks; returns the run arguments and the status the guest writes."""
    fake = {"status": b"ok", "sizes": {}}

    def run(**kwargs):
        fake.update(kwargs)
        status = next(drive.path for drive in kwargs["drives"] if drive.id == "status")
        with open(status, "r+b") as f:
            f.write(fake["status"])

    def job_image(path, project, commit, job, releases):
        Path(path).touch(exist_ok=False)
        fake.update(project=project, commit=commit, job=job, releases=releases)

    def disk(path, size):
        Path(path).touch(exist_ok=False)
        fake["sizes"][path] = size

    monkeypatch.setattr(vm, "run", run)
    monkeypatch.setattr(steps.images, "job_image", job_image)
    monkeypatch.setattr(steps.images, "scratch_disk", disk)
    monkeypatch.setattr(steps.images, "blank_disk", disk)
    return fake


def run_step(tmp_path, step, config=None, **kwargs):
    machine = steps.Machine("firecracker", "vmlinux", "rootfs", "toolchain", 2, 1024)
    config = config or {"tasks": [":app:assembleRelease"], "collect": ["*.apk"]}
    return steps.run_step(machine, step, run_dir=tmp_path, project="p", commit="c", config=config, **kwargs)


def test_build_step(tmp_path, fake_vm):
    output = run_step(tmp_path, "build", input_disk="fetched")
    assert output == str(tmp_path / "build-output.img")
    assert fake_vm["vsock_dir"] is None
    assert (fake_vm["project"], fake_vm["commit"]) == ("p", "c")
    assert fake_vm["job"] == {"step": "build", "tasks": [":app:assembleRelease"], "collect": ["*.apk"]}
    assert [fake_vm[name] for name in ("firecracker", "kernel", "rootfs", "vcpus", "mem_mib", "timeout")] == [
        "firecracker", "vmlinux", "rootfs", 2, 1024, steps.TIMEOUT,
    ]
    assert {drive.id: (os.path.basename(drive.path), drive.read_only) for drive in fake_vm["drives"]} == {
        "job": ("build-job.ext4", True), "toolchain": ("toolchain", True), "input": ("fetched", True),
        "scratch": ("build-scratch.img", False), "output": ("build-output.img", False), "status": ("build-status.img", False),
    }
    assert sorted(os.listdir(tmp_path)) == ["build-output.img", "build-status.img"]


def test_fetch_step_gets_the_proxy(tmp_path, fake_vm):
    run_step(tmp_path, "fetch", vsock_dir="net")
    assert fake_vm["vsock_dir"] == "net" and "input" not in {drive.id for drive in fake_vm["drives"]}
    assert fake_vm["job"] == {"step": "fetch", "tasks": [":app:assembleRelease"], "proxy_port": network.VSOCK_PORT}


def test_steps_without_gradle(tmp_path, fake_vm):
    for step, kwargs, job in [
        ("fetch", {"vsock_dir": "net"}, {"proxy_port": network.VSOCK_PORT}),
        ("build", {"input_disk": "fetched", "releases": {"tokay-beta": "1"}}, {"collect": ["static-tmp"], "releases": True}),
    ]:
        run_step(tmp_path, step, config=SITE, **kwargs)
        assert fake_vm["job"] == {"step": step, "setup": "setup", "build": "process"} | job
    assert fake_vm["releases"] == {"tokay-beta": "1"}


def test_size_of_a_vm_is_what_firecracker_accepts(tmp_path, monkeypatch):
    monkeypatch.setattr(steps, "check_space", lambda cache: None)
    # Without SMT an odd number of vCPUs is fine.
    for count in (1, 3, 32):
        with pytest.raises(KeyError, match="firecracker"):
            steps.prepare(tmp_path, {}, count, 1024)
    for count in (-2, 0, 33):
        with pytest.raises(Error, match="from 1 to 32"):
            steps.prepare(tmp_path, {}, count, 1024)
    for mem_mib in (-1, 0):
        with pytest.raises(Error, match="at least 1 MiB"):
            steps.prepare(tmp_path, {}, 2, mem_mib)
    monkeypatch.setattr(os, "cpu_count", lambda: 7)
    assert vm.default_vcpus() == 7


def test_check_space(tmp_path, monkeypatch):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=steps.SPACE_NEEDED))
    steps.check_space(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=steps.SPACE_NEEDED - 1))
    with pytest.raises(Error, match=f"{tmp_path} .*--cache"):
        steps.check_space(tmp_path)


def test_prepare_checks_the_space_before_it_makes_anything(tmp_path, monkeypatch):
    def check_space(cache):
        raise Error("no space")

    monkeypatch.setattr(steps, "check_space", check_space)
    with pytest.raises(Error, match="no space"):
        steps.prepare(tmp_path, {}, 2, 1024)


def test_disks_of_a_build_fit_in_the_space_needed(tmp_path, fake_vm):
    fetched = run_step(tmp_path, "fetch", vsock_dir="net")
    run_step(tmp_path, "build", input_disk=fetched)
    # The disks of the build VM are there while it runs, and so is the output of the fetch step.
    writable = [drive.path for drive in fake_vm["drives"] if not drive.read_only]
    assert sum(fake_vm["sizes"][path] for path in {*writable, fetched}) < steps.SPACE_NEEDED


def test_build_step_cannot_get_a_network(tmp_path, fake_vm):
    with pytest.raises(ValueError):
        run_step(tmp_path, "build", input_disk="fetched", vsock_dir="net")
    assert "drives" not in fake_vm


@pytest.mark.parametrize("status, line", [
    (b"", "status: the VM wrote none"), (b"exit code 1", "status: exit code 1"), (b"ok\nrelease-build: built", None),
])
def test_step_fails_unless_the_status_is_ok(tmp_path, fake_vm, capfd, status, line):
    fake_vm["status"] = status
    with pytest.raises(Error, match="the fetch step failed; see .*/fetch.log$"):
        run_step(tmp_path, "fetch", vsock_dir="net")
    printed = capfd.readouterr().err.splitlines()
    assert line is None or f"[fetch] {line}" in printed
    # The guest chose the status.
    assert all(text.startswith("[fetch] ") for text in printed if "status" in text or "built" in text)


# network


def test_proxy_sandbox_has_the_allowed_hosts_and_the_socket_directory(tmp_path, monkeypatch):
    def start(command, **options):
        (tmp_path / "net/vsock_3128").touch()
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    commands = []
    monkeypatch.setattr(network, "subprocess", types.SimpleNamespace(
        Popen=start, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT,
    ))
    assert network.Proxy(tmp_path).net_dir == str(tmp_path / "net")
    system = {("--ro-bind", "/usr", "/usr"), *(("--ro-bind-try", path, path) for path in network.RESOLVER_FILES)}
    assert set(binds(commands[0])) - system == {
        ("--ro-bind", str(HOST / "proxy.py"), "/proxy/proxy.py"),
        ("--ro-bind", str(HOST.parent / "allowed-hosts.txt"), "/proxy/allowed-hosts.txt"),
        ("--bind", str(tmp_path / "net"), "/net"),
    }


def test_reasons_are_distinct_and_limited(tmp_path):
    proxy = object.__new__(network.Proxy)
    proxy.log_path = tmp_path / "proxy.log"
    proxy.log_path.write_text(
        "listening on x\nallowed a:443 via 192.0.2.1\n" + "denied 403 a.test:443: no\n" * 100 + "denied 400 bad\n"
        "failed 502 b.test:443: cannot resolve\n"
    )
    assert proxy.reasons("denied") == ["a.test:443: no", "bad"]
    assert proxy.reasons("failed") == ["b.test:443: cannot resolve"]
    proxy.log_path.write_text("".join(f"denied 403 {n}.test:443: no\n" for n in range(1000)))
    assert len(proxy.reasons("denied")) == network.MAX_REASONS + 1


def test_a_host_that_cannot_be_reached_is_not_called_denied(tmp_path, capsys):
    proxy = object.__new__(network.Proxy)
    proxy.log_path = tmp_path / "proxy.log"
    proxy.log_path.write_text("failed 502 a.test:443: cannot resolve: Name or service not known\n")
    proxy.process = subprocess.Popen(["sleep", "60"])
    with proxy:
        pass
    assert proxy.process.returncode is not None
    message, reason = capsys.readouterr().err.splitlines()
    assert "could not connect" in message and "denied" not in message
    assert reason == "[fetch] a.test:443: cannot resolve: Name or service not known"


@pytest.mark.parametrize("error, reported", [
    (None, True),
    (Error("the fetch step failed"), True),
    # Ctrl-C stops the proxy together with the build.
    (KeyboardInterrupt(), False),
])
def test_proxy_that_stopped_early_is_reported(tmp_path, capsys, error, reported):
    proxy = object.__new__(network.Proxy)
    proxy.log_path = tmp_path / "proxy.log"
    proxy.log_path.write_text("denied 403 a.test:443: no\n")
    proxy.process = subprocess.Popen(["true"])
    proxy.process.wait()
    with contextlib.suppress(Error, KeyboardInterrupt), proxy:
        if error:
            raise error
    printed = capsys.readouterr().err
    assert ("the proxy stopped before the fetch VM did" in printed) == reported
    # The guest chose this text.
    assert "[fetch] a.test:443: no" in printed.splitlines()


# downloads


def test_fetch_checks_the_hash(tmp_path):
    (tmp_path / "file").write_bytes(b"data")
    url = (tmp_path / "file").as_uri()
    sha256 = hashlib.sha256(b"data").hexdigest()
    with pytest.raises(Error, match=f"has sha256 {sha256}, expected"):
        downloads.fetch(tmp_path / "cache", url, "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []

    path = downloads.fetch(tmp_path / "cache", url, sha256)
    assert Path(path).read_bytes() == b"data"
    os.chmod(path, 0o644)
    Path(path).write_bytes(b"other")
    with pytest.raises(Error, match="cached .* has sha256"):
        downloads.fetch(tmp_path / "cache", url, sha256)


def test_fetch_limits_the_size(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_BYTES", 1000)
    for size, message in [(1000, "has sha256"), (1001, "larger than 1000 bytes")]:
        (tmp_path / "file").write_bytes(bytes(size))
        with pytest.raises(Error, match=message):
            downloads.fetch(tmp_path / "cache", (tmp_path / "file").as_uri(), "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []


def test_fetch_limits_the_time(tmp_path, monkeypatch):
    class Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "200")
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(200):
                    self.wfile.write(b"x")
                    time.sleep(0.02)

        def log_message(self, *args):
            pass

    monkeypatch.setattr(downloads, "MAX_SECONDS", 0.1)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow) as server:
        threading.Thread(target=server.serve_forever).start()
        try:
            started = time.monotonic()
            with pytest.raises(Error, match="took longer than"):
                downloads.fetch(tmp_path / "cache", f"http://127.0.0.1:{server.server_port}/", "0" * 64)
            assert time.monotonic() - started < 2
        finally:
            server.shutdown()
    assert os.listdir(tmp_path / "cache/downloads") == []


def test_fetch_does_not_wait_for_a_silent_server(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "SILENCE_SECONDS", 0.1)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with socket.create_server(("127.0.0.1", 0)) as server:
        # Ends the connection with another error if fetch waits.
        timer = threading.Timer(5, server.close)
        timer.start()
        with pytest.raises(Error, match="timed out"):
            downloads.fetch(tmp_path / "cache", f"http://127.0.0.1:{server.getsockname()[1]}/", "0" * 64)
        timer.cancel()


def test_fetch_reports_a_failed_download(tmp_path):
    with pytest.raises(Error, match="cannot download file:"):
        downloads.fetch(tmp_path / "cache", (tmp_path / "missing").as_uri(), "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []


# cache


def prepare(cache_dir, name):
    """A prepare function for in_use that makes and uses one image."""
    def make():
        path = cache_dir / "images" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
        return path, [path]
    return make


def test_in_use_removes_nothing_while_another_build_runs(tmp_path):
    disk = tmp_path / "runs/1/fetch-scratch.img"
    first, second = contextlib.ExitStack(), contextlib.ExitStack()
    old = first.enter_context(cache.in_use(tmp_path, prepare(tmp_path, "old")))
    new = second.enter_context(cache.in_use(tmp_path, prepare(tmp_path, "new")))
    disk.parent.mkdir(parents=True)
    disk.write_text("")
    assert old.exists() and new.exists()
    first.close()
    # The second build still runs when a third one starts.
    with cache.in_use(tmp_path, prepare(tmp_path, "newest")) as newest:
        assert new.exists() and newest.exists() and disk.exists()
        second.close()
    with cache.in_use(tmp_path, prepare(tmp_path, "newest")) as newest:
        assert os.listdir(tmp_path / "images") == ["newest"] and not disk.exists()


@pytest.mark.parametrize("name", ["images/photo.jpg", "Documents/photo.jpg", "users"])
def test_in_use_refuses_a_directory_with_other_files(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("mine")
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(Error, match="not empty and not a cache"):
        with cache.in_use(tmp_path, prepare(tmp_path, "image")):
            pass
    assert sorted(tmp_path.rglob("*")) == before and path.read_text() == "mine"


def test_in_use_removes_the_disks_of_killed_builds_but_not_their_logs(tmp_path):
    for name in ["lock", "users"]:
        (tmp_path / name).touch()
    run_dir = tmp_path / "runs/20261222-120000"
    (run_dir / "net").mkdir(parents=True)
    (run_dir / "net/vsock_3128").write_text("")
    for name in ["fetch-scratch.img", "fetch-job.ext4", "fetch.log", "proxy.log", "fetch.firecracker.json"]:
        (run_dir / name).write_text("")

    def prepare():
        # It checks the free space, so the disks are gone by now.
        assert sorted(os.listdir(run_dir)) == ["fetch.firecracker.json", "fetch.log", "proxy.log"]
        return "machine", []

    with cache.in_use(tmp_path, prepare) as machine:
        assert machine == "machine"


def test_pinned_hashes():
    toolchain = {
        "firecracker": {"url": "u", "sha256": "a", "binary": "b"},
        "sdk": [{"package": "p", "sha256": "b"}, {"package": "q", "sha256": "c"}],
        "rootfs": {"packages": ["glibc"]},
    }
    assert sorted(cache.pinned_hashes(toolchain)) == ["a", "b", "c"]


def test_prune_keeps_only_what_is_in_use(tmp_path):
    for path in ["downloads/a", "downloads/b", "images/rootfs-new.ext4", "images/rootfs-old.ext4", "other/x"]:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("")
    (tmp_path / "kernel/new").mkdir(parents=True)
    leftover = tmp_path / "kernel/old.tmp/tree"
    leftover.mkdir(parents=True)
    (leftover / "file").write_text("")
    leftover.chmod(0o500)
    cache.prune(tmp_path, [tmp_path / "downloads/a", tmp_path / "images/rootfs-new.ext4", tmp_path / "kernel/new"])
    remaining = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert remaining == [
        "downloads", "downloads/a", "images", "images/rootfs-new.ext4", "kernel", "kernel/new", "other", "other/x",
    ]
