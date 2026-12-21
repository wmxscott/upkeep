from __future__ import annotations

import os
import plistlib
import stat
from datetime import time
from pathlib import Path

import pytest

from upkeep import schedule

JOB = ["/opt/bin/upkeep", "--auto"]
AT = [time(8, 0)]


def test_job_argv_starts_upkeep_without_a_shell():
    assert schedule.job_argv(["/a b/upkeep"]) == ["/a b/upkeep", "--auto"]


def test_launchd_plist(env, state):
    b = schedule.Launchd(env, state)
    plan = b.install_plan(JOB, [time(8, 0), time(20, 30)])
    assert list(plan.files) == [b.plist]
    assert str(b.plist).startswith(env["HOME"])
    assert b.plist.name == "io.github.wmxscott.upkeep.plist"
    data = plistlib.loads(plan.files[b.plist].encode())
    assert data["Label"] == "io.github.wmxscott.upkeep"
    assert data["ProgramArguments"] == JOB
    assert data["StartCalendarInterval"] == [
        {"Hour": 8, "Minute": 0},
        {"Hour": 20, "Minute": 30},
    ]
    assert "StartInterval" not in data
    assert data["RunAtLoad"] is True
    assert data["StandardOutPath"] == str(state.schedule_log)
    assert data["EnvironmentVariables"]["XDG_STATE_HOME"] == env["XDG_STATE_HOME"]
    assert data["EnvironmentVariables"]["SHELL"] == env["SHELL"]
    assert plan.before == [["launchctl", "bootout", f"gui/{os.getuid()}/io.github.wmxscott.upkeep"]]
    assert plan.after == [["launchctl", "bootstrap", f"gui/{os.getuid()}", str(b.plist)]]


def test_launchd_install_and_remove(env, state, fake_exec):
    run = fake_exec({"bootout": (3, "")})
    b = schedule.Launchd(env, state, run)
    errors = b.apply(b.install_plan(JOB, AT))
    assert errors == []
    assert b.installed()
    assert [c[1] for c in run.calls] == ["bootout", "bootstrap"]
    b.apply(b.remove_plan())
    assert not b.installed()
    assert run.calls[-1][1] == "bootout"


def test_launchd_bootstrap_failure_is_reported(env, state, fake_exec):
    b = schedule.Launchd(env, state, fake_exec({"bootstrap": (5, "Input/output error")}))
    errors = b.apply(b.install_plan(JOB, AT))
    assert len(errors) == 1 and "Input/output error" in errors[0]


def test_launchd_status(env, state, fake_exec):
    out = "svc = {\n\tstate = not running\n\truns = 4\n\tlast exit code = 1\n\tother = x\n}\n"
    run = fake_exec({"print": (0, out)})
    b = schedule.Launchd(env, state, run)
    assert b.status() == [("job", "not installed")]
    assert run.calls == []
    b.plist.parent.mkdir(parents=True)
    b.plist.write_text("x")
    rows = dict(b.status())
    assert rows["loaded"] == "yes"
    assert rows["runs"] == "4" and rows["last exit code"] == "1"
    assert "other" not in rows


def test_launchd_status_skips_nested_blocks(env, state, fake_exec):
    out = (Path(__file__).parent / "fixtures/launchctl_print.txt").read_text()
    b = schedule.Launchd(env, state, fake_exec({"print": (0, out)}))
    b.plist.parent.mkdir(parents=True)
    b.plist.write_text("x")
    assert b.status() == [
        ("file", str(b.plist)),
        ("loaded", "yes"),
        ("state", "running"),
        ("runs", "2"),
        ("last exit code", "0"),
    ]


def test_systemd_units(env, state):
    b = schedule.Systemd(env, state)
    plan = b.install_plan(["/home/u/.local/bin/upkeep", "--auto"], [time(7, 5), time(19, 0)])
    assert b.service.parent == schedule.paths.config_home(env) / "systemd/user"
    service, timer = plan.files[b.service], plan.files[b.timer]
    assert 'ExecStart="/home/u/.local/bin/upkeep" "--auto"' in service
    assert "Type=oneshot" in service
    assert f'Environment="XDG_CONFIG_HOME={env["XDG_CONFIG_HOME"]}"' in service
    assert "OnCalendar=*-*-* 07:05:00\nOnCalendar=*-*-* 19:00:00\n" in timer
    assert "hourly" not in timer.lower()
    assert "Persistent=true" in timer
    assert "WantedBy=timers.target" in timer
    assert plan.after == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "upkeep.timer"],
    ]


def test_systemd_quoting():
    assert schedule._systemd_quote('a "b" $HOME 50%') == '"a \\"b\\" $$HOME 50%%"'


def test_systemd_install_remove_status(env, state, fake_exec):
    show = (
        "UnitFileState=enabled\nActiveState=active\n"
        "LastTriggerUSec=Thu 2026-03-12 09:00:01 UTC\n"
        "NextElapseUSecRealtime=Thu 2026-03-12 10:00:00 UTC\n"
    )
    run = fake_exec({"--user": (0, show)})
    b = schedule.Systemd(env, state, run)
    assert b.apply(b.install_plan(JOB, AT)) == []
    assert b.installed()
    assert [k for k, _ in b.status()] == ["files", "enabled", "active", "last tick", "next tick"]
    rows = dict(b.status())
    assert rows["enabled"] == "enabled" and rows["next tick"].endswith("10:00:00 UTC")
    b.apply(b.remove_plan())
    assert not b.service.exists() and not b.timer.exists()
    assert ["systemctl", "--user", "disable", "--now", "upkeep.timer"] in run.calls


def test_backend_by_platform(env, state):
    assert isinstance(schedule.backend(env, state, "darwin"), schedule.Launchd)
    assert isinstance(schedule.backend(env, state, "linux"), schedule.Systemd)
    with pytest.raises(RuntimeError):
        schedule.backend(env, state, "win32")


def _exe(path):
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_up_program_prefers_upkeep_sibling(tmp_path):
    up = _exe(tmp_path / "up")
    _exe(tmp_path / "upkeep")
    assert schedule.up_program(str(up)) == [str(tmp_path / "upkeep")]


def test_up_program_absolute_without_resolving_symlinks(tmp_path, monkeypatch):
    real = tmp_path / "cellar"
    real.mkdir()
    target = _exe(real / "upkeep")
    link = tmp_path / "bin" / "upkeep"
    link.parent.mkdir()
    link.symlink_to(target)
    monkeypatch.chdir(tmp_path)
    assert schedule.up_program("bin/upkeep") == [str(link)]


def test_up_program_module(tmp_path):
    argv = schedule.up_program(str(tmp_path / "__main__.py"))
    assert argv[1:] == ["-m", "upkeep"]


def test_up_program_uses_the_homebrew_opt_path(tmp_path):
    prefix = tmp_path / "homebrew"
    keg = prefix / "Cellar/upkeep/1.0.1"
    (keg / "libexec/bin").mkdir(parents=True)
    _exe(keg / "libexec/bin/upkeep")
    (keg / "bin").mkdir()
    (keg / "bin/upkeep").symlink_to("../libexec/bin/upkeep")
    (prefix / "bin").mkdir()
    (prefix / "bin/upkeep").symlink_to("../Cellar/upkeep/1.0.1/bin/upkeep")
    (prefix / "opt").mkdir()
    (prefix / "opt/upkeep").symlink_to("../Cellar/upkeep/1.0.1")
    opt = prefix / "opt/upkeep/bin/upkeep"
    assert schedule.up_program(str(prefix / "bin/upkeep")) == [str(opt)]


def test_up_program_keeps_a_keg_path_without_opt(tmp_path):
    keg = tmp_path / "Cellar/upkeep/1.0.1/bin"
    keg.mkdir(parents=True)
    exe = _exe(keg / "upkeep")
    assert schedule.up_program(str(exe)) == [str(exe)]


@pytest.mark.parametrize("cls", [schedule.Launchd, schedule.Systemd])
def test_problems_with_the_installed_job(env, state, fake_exec, tmp_path, cls):
    exe = _exe(tmp_path / "upkeep")
    job = [str(exe), "--auto"]
    b = cls(env, state, fake_exec())
    assert b.problems(job, AT) == []
    b.apply(b.install_plan(job, AT))
    assert b.program() == str(exe)
    assert b.problems(job, AT) == []
    assert "differs" in b.problems(job, [time(9, 0)])[0]
    exe.unlink()
    problems = b.problems(job, AT)
    assert len(problems) == 1 and "is gone" in problems[0]


def test_problems_with_a_job_from_upkeep_1_0(env, state, tmp_path):
    exe = _exe(tmp_path / "upkeep")
    b = schedule.Launchd(env, state)
    b.plist.parent.mkdir(parents=True)
    old = {"Label": schedule.LABEL, "ProgramArguments": ["/bin/zsh", "-lic", f"{exe} --auto"]}
    b.plist.write_bytes(plistlib.dumps(old))
    assert "differs" in b.problems([str(exe), "--auto"], AT)[0]
