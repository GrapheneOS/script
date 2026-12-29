"""The guest's release step, run with a fake Gradle that records its arguments and makes files."""

import functools
import hashlib
import http.server
import importlib.machinery
import importlib.util
import socket
import subprocess
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

STEP = Path(__file__).resolve().parents[1] / "guest/release-step"
MODULE = ".gradle/caches/modules-2/files-2.1/g/a/1/0/a.jar"
TARBALL = ".cache/yarn/v6/npm-a/.yarn-tarball.tgz"


class Guest:
    """A home and a project whose Gradle distribution runs the shell script gradle."""

    def __init__(self, path):
        self.home, self.src, self.out = path / "home", path / "src", path / "out.tar"
        self.distribution = path / "gradle-1-bin.zip"
        self.home.mkdir()
        (self.src / "gradle/wrapper").mkdir(parents=True)
        self.gradle("")

    def gradle(self, script):
        info = zipfile.ZipInfo("gradle-1/bin/gradle")
        info.external_attr = 0o100755 << 16
        with zipfile.ZipFile(self.distribution, "w") as dist:
            dist.writestr(info, '#!/bin/bash -e\nprintf "%s\\n" "$@" > "$HOME/arguments"\n' + script)

    def run(self, step, *args, what=("--task", ":release")):
        command = ["/usr/bin/python3", "-IB", STEP, step, "--src", self.src, "--out", self.out, *what, *args]
        env = {"PATH": "/usr/bin", "HOME": str(self.home), "JAVA_HOME": "/jdk", "ANDROID_HOME": "/sdk"}
        return subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)

    def arguments(self):
        return (self.home / "arguments").read_text().splitlines()

    def names(self):
        with tarfile.open(self.out) as tar:
            return sorted(tar.getnames())


@pytest.fixture
def guest(tmp_path):
    return Guest(tmp_path)


@pytest.fixture
def fetch(guest, tmp_path):
    """Runs the fetch step with the given distributionSha256Sum, or with the right one."""
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=tmp_path))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def run(sha256=None):
        sha256 = sha256 or hashlib.sha256(guest.distribution.read_bytes()).hexdigest()
        url = f"http\\://127.0.0.1\\:{server.server_port}/{guest.distribution.name}"
        (guest.src / "gradle/wrapper/gradle-wrapper.properties").write_text(
            f"distributionUrl={url}\ndistributionSha256Sum={sha256}\n"
        )
        return guest.run("fetch", "--proxy", "127.0.0.1:1")

    yield run
    server.shutdown()
    server.server_close()


@pytest.fixture
def build(guest):
    """Runs the build step, which collects what the globs match."""
    deps = guest.home.parent / "deps/gradle"
    deps.mkdir(parents=True)

    def run(*globs):
        guest.distribution.replace(deps / guest.distribution.name)
        return guest.run("build", "--deps", deps.parent, *(arg for glob in globs for arg in ("--collect", glob)))

    return run


def has_common_options(arguments):
    return (
        arguments[arguments.index("--dependency-verification") + 1] == "strict"
        and "--no-configuration-cache" in arguments
    )


def test_fetch_packs_the_distribution_and_the_downloads(guest, fetch):
    guest.gradle(f'for file in {MODULE} {TARBALL} .cache/yarn/other; do install -D /dev/null "$HOME/$file"; done')

    result = fetch()

    assert result.returncode == 0, result.stderr
    assert guest.names() == sorted([f"gradle-download/{guest.distribution.name}", MODULE, TARBALL])
    assert has_common_options(guest.arguments()) and "--offline" not in guest.arguments()
    assert guest.arguments()[-1] == ":release"
    properties = (guest.home / ".gradle/gradle.properties").read_text()
    assert "auto-download=false" in properties and "sdkDownload=false" in properties
    assert "systemProp.https.proxyHost=127.0.0.1" in properties


def test_fetch_does_not_run_a_distribution_with_another_hash(guest, fetch):
    result = fetch("0" * 64)

    assert result.returncode == 1 and "distributionSha256Sum" in result.stderr
    assert not (guest.home / "arguments").exists()


def test_fetch_does_not_wait_for_a_silent_server(guest, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("release_step", str(STEP))
    step = importlib.util.module_from_spec(importlib.util.spec_from_loader("release_step", loader))
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    loader.exec_module(step)
    monkeypatch.setattr(step, "SILENCE_SECONDS", 0.1)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("HOME", str(guest.home))
    with socket.create_server(("127.0.0.1", 0)) as server:
        (guest.src / "gradle/wrapper/gradle-wrapper.properties").write_text(
            f"distributionUrl=http\\://127.0.0.1\\:{server.getsockname()[1]}/gradle.zip\n"
        )
        # Ends the connection with another error if the step waits.
        timer = threading.Timer(5, server.close)
        timer.start()
        with pytest.raises(TimeoutError):
            step.download_distribution(str(guest.src))
        timer.cancel()


def test_build_runs_offline_and_packs_the_outputs(guest, build):
    guest.gradle('mkdir -p apk web/js; touch apk/a.apk apk/a.txt web/js/a.js; echo "$RELEASE_DEPS" > web/deps')

    result = build("apk/*.apk", "web")

    assert result.returncode == 0, result.stderr
    assert guest.names() == ["a.apk", "web", "web/deps", "web/js", "web/js/a.js"]
    assert has_common_options(guest.arguments()) and "--offline" in guest.arguments()
    script = guest.arguments()[guest.arguments().index("--init-script") + 1]
    assert Path(script) == STEP.parent / "offline.init.gradle.kts" and Path(script).exists()
    assert (guest.src / "web/deps").read_text().strip() == str(guest.home.parent / "deps")


def test_build_packs_hard_links_as_files(guest, build):
    guest.gradle("mkdir web; echo text > web/a; ln web/a web/b; ln web/a c.apk")

    result = build("*.apk", "web")

    assert result.returncode == 0, result.stderr
    with tarfile.open(guest.out) as tar:
        assert {member.name: tar.extractfile(member).read() for member in tar if member.isreg()} == {
            "c.apk": b"text\n", "web/a": b"text\n", "web/b": b"text\n",
        }


@pytest.mark.parametrize("script, globs, message", [
    ("exit 3", ["*.apk"], "failed with exit code 3"),
    ("", ["*.apk"], "nothing matches"),
    ("mkdir a b; touch a/x.apk b/x.apk", ["a/*", "b/*"], "the same name"),
    ("mkdir web; ln -s /etc/hostname web/link", ["web"], "not a regular file or directory"),
])
def test_build_fails_instead_of_leaving_something_out(guest, build, script, globs, message):
    guest.gradle(script)

    result = build(*globs)

    assert result.returncode == 1 and message in result.stderr


def script(guest, name, text):
    path = guest.src / name
    path.write_text("#!/bin/bash -e\n" + text)
    path.chmod(0o755)


def test_fetch_without_gradle_packs_the_downloads_of_npm_and_pip(guest):
    body, tarball = ".cache/pip/http-v2/a/b.body", ".npm/_cacache/content-v2/sha512/a"
    script(guest, "setup", f'''
        for file in {body} {tarball} .cache/pip/http-v2/a/b .npm/_cacache/index-v5/a; do install -D /dev/null "$HOME/$file"; done
        [[ $https_proxy = http://127.0.0.1:1 && $PATH = /jdk/bin:* && $PWD = */src ]]
    ''')

    result = guest.run("fetch", "--proxy", "127.0.0.1:1", what=("--setup-script", "setup"))

    assert result.returncode == 0, result.stderr
    assert guest.names() == [body, tarball]


def test_build_without_gradle_installs_from_the_accepted_files(guest, tmp_path):
    deps = tmp_path / "deps"
    (deps / "npm-registry/@s/a/-").mkdir(parents=True)
    (deps / "npm-registry/@s/a/-/a-1.tgz").write_text("tarball")
    script(guest, "setup", '''
        [[ $PIP_NO_INDEX = 1 ]]
        curl -sf "${npm_config_registry}@s/a/-/a-1.tgz" > installed
        echo "$PIP_FIND_LINKS" >> installed
    ''')
    script(guest, "process", 'mkdir web; mv installed web; echo "$RELEASES_BASE" > web/base')

    result = guest.run(
        "build", "--deps", deps, "--collect", "web", "--releases", "/job/releases", "--build-script", "process",
        what=("--setup-script", "setup"),
    )

    assert result.returncode == 0, result.stderr
    assert guest.names() == ["web", "web/base", "web/installed"]
    assert (guest.src / "web/installed").read_text() == f"tarball{deps}/wheels\n"
    assert (guest.src / "web/base").read_text() == "file:///job/releases\n"


def test_build_without_gradle_stops_when_a_script_fails(guest, tmp_path):
    script(guest, "setup", "exit 3")
    script(guest, "process", "mkdir web")
    result = guest.run("build", "--deps", tmp_path, "--collect", "web", "--build-script", "process",
                       what=("--setup-script", "setup"))
    assert result.returncode == 1 and "failed with exit code 3" in result.stderr
    assert not (guest.src / "web").exists()
