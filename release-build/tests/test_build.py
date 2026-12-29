import contextlib
import hashlib
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "build"


def load_build():
    loader = importlib.machinery.SourceFileLoader("release_build", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("release_build", loader))
    loader.exec_module(module)
    return module


@pytest.fixture
def build(tmp_path, monkeypatch):
    """The build script with a fake machine and VMs, whose calls it keeps, and a project named Backup to build."""
    module = load_build()
    module.calls = []
    (tmp_path / "Backup").mkdir()

    def prepare(*args):
        module.calls.append(("prepare", *args))
        return "machine", []

    @contextlib.contextmanager
    def proxy(run_dir):
        yield type("Proxy", (), {"net_dir": os.path.join(run_dir, "net")})
        module.calls.append(("proxy stopped",))

    def run_step(machine, step, *, run_dir, **kwargs):
        module.calls.append((step, machine, kwargs))
        for name in (f"{step}-output.img", f"{step}.log"):
            Path(run_dir, name).write_text("")
        return os.path.join(run_dir, f"{step}-output.img")

    def extract(disk, dest, patterns, max_bytes):
        module.calls.append(("extract", disk, patterns, max_bytes))
        Path(dest, "web").mkdir(parents=True)
        Path(dest, "app.apk").write_text("apk")
        Path(dest, "web/index.html").write_text("web")
        return ["app.apk", "web", "web/index.html"]

    monkeypatch.setattr(module.steps, "resolve_commit", lambda project, rev: {"v1": "c" * 40}[rev])
    monkeypatch.setattr(module.steps, "check_source", lambda project, commit, config: None)
    monkeypatch.setattr(module.steps, "prepare", prepare)
    monkeypatch.setattr(module.steps, "check_space", lambda cache: None)
    monkeypatch.setattr(module.steps, "run_step", run_step)
    monkeypatch.setattr(module.network, "Proxy", proxy)
    monkeypatch.setattr(module.unpack, "extract", extract)
    monkeypatch.setattr(sys, "argv", [
        "build", str(tmp_path / "Backup"), "v1", "--out", str(tmp_path / "out"), "--cache", str(tmp_path / "cache"),
    ])
    handlers = {number: signal.getsignal(number) for number in module.STOP_SIGNALS}
    umask = os.umask(0o077)
    yield module
    os.umask(umask)
    for number, handler in handlers.items():
        signal.signal(number, handler)


def files_of_the_run(tmp_path):
    (run_dir,) = (tmp_path / "cache/runs").iterdir()
    return sorted(os.listdir(run_dir))


def test_build_keeps_only_the_logs(build, tmp_path):
    build.main()
    assert (tmp_path / "out/app.apk").read_text() == "apk"
    assert files_of_the_run(tmp_path) == ["build.log", "fetch.log"]
    assert sorted(os.listdir(tmp_path)) == ["Backup", "cache", "out"]


def test_only_the_fetch_vm_gets_the_proxy_and_only_the_build_vm_makes_the_outputs(build, tmp_path):
    build.main()
    (run_dir,) = (tmp_path / "cache/runs").iterdir()
    config = build.load_toml("projects.toml")["Backup"]
    source = {"project": str(tmp_path / "Backup"), "commit": "c" * 40, "config": config}
    assert build.calls == [
        ("prepare", str(tmp_path / "cache"), build.load_toml("toolchain.toml"),
         build.vm.default_vcpus(), build.vm.DEFAULT_MEM_MIB),
        ("fetch", "machine", source | {"vsock_dir": f"{run_dir}/net"}),
        ("proxy stopped",),
        ("build", "machine", source | {"input_disk": f"{run_dir}/fetch-output.img", "releases": None}),
        ("extract", f"{run_dir}/build-output.img", config["collect"], build.steps.OUTPUT_SIZE["build"]),
    ]


def test_build_prints_the_hash_of_every_file(build, tmp_path, capsys):
    build.main()
    assert capsys.readouterr().out.splitlines() == [
        f"{hashlib.sha256(data).hexdigest()}  {tmp_path}/out/{name}"
        for name, data in [("app.apk", b"apk"), ("web/index.html", b"web")]
    ]


def test_release_numbers_go_to_the_build_vm_and_stay_with_the_outputs(build, tmp_path, monkeypatch, capsys):
    (tmp_path / "Backup").rename(tmp_path / "grapheneos.org")
    monkeypatch.setattr(sys, "argv", ["build", str(tmp_path / "grapheneos.org"), *sys.argv[2:]])
    monkeypatch.setattr(build.releases, "devices", lambda project, commit, path: [commit, path])
    monkeypatch.setattr(build.releases, "fetch", lambda names: {"names": f"{names}\n", "b": "2\n"})
    build.main()
    metadata = {"names": f"{['c' * 40, 'devices']}\n", "b": "2\n"}
    steps = {call[0]: call[-1] for call in build.calls if call[0] in ("fetch", "build")}
    assert "releases" not in steps["fetch"] and steps["build"]["releases"] == metadata
    assert (tmp_path / "out/os-releases.txt").read_text() == "".join(metadata.values())
    assert capsys.readouterr().out.splitlines()[-1].endswith(f"  {tmp_path}/out/os-releases.txt")


def test_failed_build_keeps_only_the_logs(build, tmp_path, monkeypatch):
    def extract(disk, dest, patterns, max_bytes):
        raise build.Error("bad output")

    monkeypatch.setattr(build.unpack, "extract", extract)
    with pytest.raises(SystemExit, match="release-build: bad output"):
        build.main()
    assert files_of_the_run(tmp_path) == ["build.log", "fetch.log"]
    assert sorted(os.listdir(tmp_path)) == ["Backup", "cache"]


@pytest.mark.parametrize("mode", [0o500, 0o600])
def test_unwritable_out_is_found_before_the_build(build, tmp_path, monkeypatch, mode):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(mode)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--out", str(parent / "out")])
    with pytest.raises(SystemExit, match=f"release-build: cannot write to {parent}$"):
        build.main()
    assert not (tmp_path / "cache").exists()


def test_unwritable_cache_is_an_error(build, tmp_path):
    (tmp_path / "cache").mkdir(mode=0o500)
    with pytest.raises(SystemExit, match="release-build: cannot use the cache: .*Permission denied"):
        build.main()


def test_too_little_space_is_found_before_the_vms(build, tmp_path, monkeypatch):
    def check_space(cache):
        assert cache == str(tmp_path / "cache")
        raise build.Error("no space")

    monkeypatch.setattr(build.steps, "check_space", check_space)
    with pytest.raises(SystemExit, match="release-build: no space"):
        build.main()
    assert not (tmp_path / "cache/runs").exists()


def test_missing_program_is_an_error(build, monkeypatch):
    def prepare(*args):
        subprocess.run(["no-such-program"])

    monkeypatch.setattr(build.steps, "prepare", prepare)
    with pytest.raises(SystemExit, match="release-build: .*no-such-program"):
        build.main()


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_removes_the_disks(build, tmp_path, monkeypatch, number):
    run_step = build.steps.run_step

    def interrupted(machine, step, **kwargs):
        run_step(machine, step, **kwargs)
        signal.raise_signal(number)

    remove_disks = build.cachedir.remove_disks

    def interrupted_again(run_dir):
        signal.raise_signal(signal.SIGINT)
        remove_disks(run_dir)

    monkeypatch.setattr(build.steps, "run_step", interrupted)
    monkeypatch.setattr(build.cachedir, "remove_disks", interrupted_again)
    signal.signal(number, signal.SIG_DFL)
    with pytest.raises(SystemExit) as e:
        build.main()
    assert e.value.code == 128 + number
    assert files_of_the_run(tmp_path) == ["fetch.log"]


def test_nohup_still_works(build, tmp_path, monkeypatch):
    run_step = build.steps.run_step

    def hang_up(machine, step, **kwargs):
        signal.raise_signal(signal.SIGHUP)
        return run_step(machine, step, **kwargs)

    monkeypatch.setattr(build.steps, "run_step", hang_up)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    build.main()
    assert (tmp_path / "out/app.apk").exists()


@pytest.mark.parametrize("function", ["check_config", "check_source"])
def test_mistakes_are_found_before_anything_is_made(build, tmp_path, monkeypatch, function):
    def check(*args):
        raise build.Error("mistake")

    monkeypatch.setattr(build.steps, function, check)
    with pytest.raises(SystemExit, match="release-build: mistake"):
        build.main()
    assert not (tmp_path / "cache").exists()


def test_file_modes_do_not_depend_on_the_umask(build, tmp_path):
    # The fixture sets umask 077, and the guest could not read files made with it.
    build.main()
    assert (tmp_path / "out/app.apk").stat().st_mode & 0o777 == 0o644
    assert os.umask(0o022) == 0o022


def test_help():
    result = subprocess.run([SCRIPT, "--help"], capture_output=True, text=True, check=True)
    assert "PROJECT REV" in result.stdout
