"""Which user runs what in the build VMs. The scripts themselves only run in a VM."""

import importlib.machinery
import importlib.util
import io
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from host.common import BUILDER_UID

DISKS = {name: f"/dev/{name}" for name in ("job", "toolchain", "scratch", "output", "status")}
FETCH = {"step": "fetch", "tasks": [":app:assembleRelease"], "proxy_port": 1234}
BUILD = {"step": "build", "tasks": [":app:assembleRelease"], "collect": ["app/*.apk"]}


def load(path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("guest_init", str(ROOT / path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("guest_init", loader))
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    loader.exec_module(module)
    return module


@pytest.fixture
def init(monkeypatch):
    module = load("guest/init", monkeypatch)
    # Outside a VM, init would kill every process of this user, or as root mount and reboot.
    monkeypatch.setattr(module.os, "kill", None)
    monkeypatch.setattr(module, "libc", None)

    module.events = []
    module.exit_codes = {}

    def run_as(user, argv, env, cwd):
        script = next((Path(arg).name for arg in argv if arg.startswith("/job/guest/")), Path(argv[0]).name)
        module.events.append((script, user, argv, env))
        return module.exit_codes.get(script, 0)

    module.real_setup, module.real_start_proxy_bridge = module.setup, module.start_proxy_bridge
    module.real_run_as = module.run_as  # the only place where the code of a build loses the rights of root
    monkeypatch.setattr(module, "setup", lambda disks: module.events.append(("setup",)))
    monkeypatch.setattr(module, "start_proxy_bridge", lambda port: module.events.append(("bridge", port)))
    monkeypatch.setattr(module, "run_as", run_as)
    return module


def names(init):
    return [event[0] for event in init.events]


def test_build_filters_the_input_before_the_builder_runs(init):
    assert init.run_job(BUILD, DISKS | {"input": "/dev/input"}) == 0

    assert names(init) == ["setup", "depfilter.py", "cp", "release-step"]
    _, filter_run, *builder_runs = init.events
    assert filter_run[1] == init.FILTER
    assert filter_run[2][filter_run[2].index("--input") + 1] == "/dev/input"
    # The pins come from the source on the read-only job disk, not from the builder's copy.
    assert filter_run[2][filter_run[2].index("--source") + 1] == "/job/src"
    assert filter_run[2][filter_run[2].index("--pins") + 1] == "gradle"
    deps = filter_run[2][filter_run[2].index("--output") + 1]
    for _, user, argv, env in builder_runs:
        assert user == init.BUILDER
        assert "/dev/input" not in argv and "/dev/input" not in env.values()
    command = builder_runs[-1][2]
    assert command[command.index("--deps") + 1] == deps


def test_project_without_gradle(init):
    scripts = {"setup": "setup", "build": "process"}
    assert init.run_job({"step": "fetch", "proxy_port": 1234} | scripts, DISKS) == 0
    assert init.events[-1][2][-2:] == ["--setup-script", "setup"]

    job = {"step": "build", "collect": ["web"], "releases": True} | scripts
    assert init.run_job(job, DISKS | {"input": "/dev/input"}) == 0
    commands = {event[0]: event[2] for event in init.events if len(event) == 4}
    assert commands["depfilter.py"][-6:-4] == ["--pins", "packages"]
    assert commands["release-step"][-6:] == [
        "--releases", "/job/releases", "--setup-script", "setup", "--build-script", "process",
    ]


def test_build_stops_when_the_filter_fails(init):
    init.exit_codes["depfilter.py"] = 1

    assert init.run_job(BUILD, DISKS | {"input": "/dev/input"}) == 1

    assert names(init) == ["setup", "depfilter.py"]


def test_step_does_not_run_without_its_source(init):
    init.exit_codes["cp"] = 1

    assert init.run_job(FETCH, DISKS) == 1

    assert names(init) == ["setup", "bridge", "cp"]


def test_fetch_runs_as_the_builder_with_the_proxy(init):
    assert init.run_job(FETCH, DISKS) == 0

    assert names(init) == ["setup", "bridge", "cp", "release-step"]
    assert {event[1] for event in init.events[2:]} == {init.BUILDER}
    command = init.events[-1][2]
    assert command[command.index("--proxy") + 1] == "127.0.0.1:1234" and "--deps" not in command
    assert init.events[1] == ("bridge", 1234)


def test_users_are_distinct(init):
    assert init.BUILDER == "builder"  # as images.py calls BUILDER_UID
    assert len({0, BUILDER_UID, init.FILTER, init.NOBODY}) == 4


def test_setup_gives_the_input_to_the_filter_only(init, monkeypatch):
    owners, modes, mounts, calls = {}, {}, {}, []
    monkeypatch.setattr(init, "os", types.SimpleNamespace(
        mkdir=lambda path: None,
        chmod=lambda path, mode: modes.update({path: mode}),
    ))
    monkeypatch.setattr(init.shutil, "chown", lambda path, user, group: owners.update({path: (user, group)}))
    monkeypatch.setattr(init, "mount", lambda source, target, fstype, flags, data=None: mounts.update({target: flags}))
    monkeypatch.setattr(init, "loopback_up", lambda: None)
    monkeypatch.setattr(init.socket, "sethostname", lambda name: None)
    monkeypatch.setattr(init, "harden", lambda: calls.append("harden"))
    monkeypatch.setattr(init, "libc", types.SimpleNamespace(prctl=lambda *args: calls.append(args) or 0))

    init.real_setup(DISKS | {"input": "/dev/input"})

    assert owners["/dev/input"] == (init.FILTER, init.FILTER) and modes["/dev/input"] == 0o400
    assert owners[init.FILTER_DIR] == (init.FILTER, init.FILTER) and modes[init.FILTER_DIR] == 0o755
    assert owners["/dev/output"] == (init.BUILDER, init.BUILDER) and modes["/dev/output"] == 0o600
    assert "/dev/status" not in owners and mounts["/opt/toolchain"] & init.MS_RDONLY
    assert mounts["/work"] == init.MS_NOSUID | init.MS_NODEV
    assert calls == ["harden", (init.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)]


def test_command_runs_as_its_user_and_gives_its_own_exit_code(init, monkeypatch):
    started = []

    def popen(argv, **options):
        started.append((argv, options))
        return types.SimpleNamespace(pid=2)

    ended = iter([(3, 0), (2, 1 << 8)])  # an orphan, then the command with exit code 1
    monkeypatch.setattr(init.subprocess, "Popen", popen)
    monkeypatch.setattr(init.os, "wait", lambda: next(ended))
    assert init.real_run_as(init.FILTER, ["command"], init.PLAIN_ENV, "/") == 1
    [(argv, options)] = started
    assert argv == ["command"] and options["env"] == init.PLAIN_ENV
    assert options["user"] == options["group"] == init.FILTER and options["extra_groups"] == []


def test_bridge_runs_as_nobody(init, monkeypatch):
    started = []
    monkeypatch.setattr(init.subprocess, "Popen", lambda argv, **options: started.append((argv, options)))
    init.real_start_proxy_bridge(0)  # any free port
    [(argv, options)] = started
    assert options["user"] == options["group"] == init.NOBODY and options["extra_groups"] == []
    assert argv[argv.index("--host-port") + 1] == "0"


def test_every_process_is_killed_and_reaped_before_the_vm_stops(init, monkeypatch):
    events = []
    ended = iter([(2, 9), (3, 9)])

    def wait():
        events.append(next(ended, None))
        if events[-1] is None:
            raise ChildProcessError

    monkeypatch.setattr(init.os, "kill", lambda pid, sig: events.append((pid, sig)))
    monkeypatch.setattr(init.os, "wait", wait)
    init.stop_everything()
    assert events == [(-1, init.signal.SIGKILL), (2, 9), (3, 9), None]


@pytest.mark.parametrize("result, status", [
    (lambda *args: 0, "ok\n"), (lambda *args: 3, "failed: exit code 3\n"), (None, "failed: init error\n"),
])
def test_status_says_ok_only_for_success(init, monkeypatch, result, status):
    written = []
    monkeypatch.setattr(init, "open", lambda path: io.StringIO("{}"), raising=False)
    monkeypatch.setattr(sys, "argv", ["init", json.dumps(DISKS)])
    monkeypatch.setattr(init, "run_job", result)
    monkeypatch.setattr(init, "stop_everything", lambda: written.append("stopped"))
    monkeypatch.setattr(init, "write_status", lambda path, message: written.append((path, message)))
    monkeypatch.setattr(init.os, "sync", lambda: written.append("synced"))
    monkeypatch.setattr(init, "libc", types.SimpleNamespace(reboot=lambda how: written.append(how)))

    init.main()

    assert written == ["stopped", ("/dev/status", status), "synced", init.RB_AUTOBOOT]


def test_harden_sets_every_sysctl_and_fails_on_a_missing_one(init, tmp_path):
    for name in init.SYSCTLS:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")

    init.harden(tmp_path)

    assert {name: (tmp_path / name).read_text() for name in init.SYSCTLS} == init.SYSCTLS

    (tmp_path / "kernel/kptr_restrict").unlink()
    with pytest.raises(FileNotFoundError):
        init.harden(tmp_path)


def test_disks_are_found_by_their_serials(tmp_path, monkeypatch):
    module = load("rootfs/init", monkeypatch)
    for name, serial in [("vda", ""), ("vdb", "22"), ("vdc", "11"), ("loop0", None)]:
        (tmp_path / name).mkdir()
        if serial is not None:
            (tmp_path / name / "serial").write_text(serial + "\n")
    monkeypatch.setenv("release_build_disks", "job:11,output:22")
    assert module.find_disks(tmp_path) == {"job": "/dev/vdc", "output": "/dev/vdb"}

    (tmp_path / "vda/serial").write_text("11\n")
    with pytest.raises(RuntimeError, match="expected one disk with serial 11 for job"):
        module.find_disks(tmp_path)
