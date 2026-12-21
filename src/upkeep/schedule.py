"""The `up --auto` job: a LaunchAgent on macOS, a systemd user timer on Linux.

The job ticks at the `schedule.at` times and at login, and starts upkeep
itself, with no shell in between. `up --auto` decides what is due. launchd
runs a tick missed during sleep on waking, and systemd's `Persistent=` one
missed while the machine was off, so a machine that slept through 08:00 still
catches up.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

from upkeep import paths

LABEL = "io.github.wmxscott.upkeep"
UNIT = "upkeep"
PASS_ENV = ("SHELL", "UPKEEP_CONFIG", "XDG_CONFIG_HOME", "XDG_STATE_HOME")
CELLAR_RE = re.compile(r"^(?P<prefix>/.+)/Cellar/(?P<name>[^/]+)/[^/]+/(?P<rest>.+)$")

Exec = Callable[[Sequence[str]], subprocess.CompletedProcess]


def default_exec(argv: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


@dataclass
class Plan:
    files: dict[Path, str] = field(default_factory=dict)
    remove: list[Path] = field(default_factory=list)
    before: list[list[str]] = field(default_factory=list)  # failures are fine
    after: list[list[str]] = field(default_factory=list)  # failures are reported

    def describe(self) -> str:
        out = []
        for argv in self.before:
            out.append(f"$ {shlex.join(argv)}  # ok if this fails")
        for path in self.remove:
            out.append(f"remove {path}")
        for path, text in self.files.items():
            out.append(f"write {path}:")
            out.extend(f"    {line}" for line in text.rstrip("\n").splitlines())
        for argv in self.after:
            out.append(f"$ {shlex.join(argv)}")
        return "\n".join(out)


def up_program(argv0: str | None = None) -> list[str]:
    """How the job should start upkeep, as an absolute path.

    Prefers the `upkeep` name when it sits next to `up`, since Homebrew and
    others ship an unrelated `up`, and Homebrew's `opt` path, which outlives
    upgrades.
    """
    argv0 = argv0 if argv0 is not None else sys.argv[0]
    base = os.path.basename(argv0)
    if base.endswith(".py") or base == "-c":
        return [sys.executable, "-m", "upkeep"]
    path = argv0 if "/" in argv0 else shutil.which(argv0)
    if not path:
        path = shutil.which("upkeep")
    if not path:
        return [sys.executable, "-m", "upkeep"]
    path = os.path.abspath(path)
    sibling = os.path.join(os.path.dirname(path), "upkeep")
    if os.path.basename(path) != "upkeep" and os.access(sibling, os.X_OK):
        path = sibling
    return [homebrew_opt(path)]


def homebrew_opt(path: str) -> str:
    """`<prefix>/opt/<name>/…` for a path that leads into a Homebrew keg, else `path`."""
    hop = path
    for _ in range(16):
        m = CELLAR_RE.match(hop)
        if m:
            opt = f"{m['prefix']}/opt/{m['name']}/{m['rest']}"
            return opt if os.access(opt, os.X_OK) else path
        if not os.path.islink(hop):
            break
        hop = os.path.normpath(os.path.join(os.path.dirname(hop), os.readlink(hop)))
    return path


def job_argv(program: Sequence[str]) -> list[str]:
    return [*program, "--auto"]


def job_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: env[k] for k in PASS_ENV if env.get(k)}


class Backend:
    name = ""

    def __init__(self, env: Mapping[str, str], state: paths.State, run: Exec | None = None):
        self.env = env
        self.state = state
        self.exec = run or default_exec

    def install_plan(self, argv: list[str], times: Sequence[time]) -> Plan:
        raise NotImplementedError

    def remove_plan(self) -> Plan:
        raise NotImplementedError

    def installed(self) -> bool:
        raise NotImplementedError

    def program(self) -> str | None:
        """The executable the installed job starts."""
        raise NotImplementedError

    def problems(self, argv: list[str], times: Sequence[time]) -> list[str]:
        """What is wrong with the installed job, compared with what `install` writes now."""
        if not self.installed():
            return []
        out = []
        program = self.program()
        if program and not os.access(program, os.X_OK):
            out.append(
                f"the scheduled job starts {program}, which is gone, so every run fails: "
                "run `up schedule install`"
            )
        else:
            plan = self.install_plan(argv, times)
            for path, text in plan.files.items():
                try:
                    current = path.read_text()
                except OSError:
                    current = None
                if current != text:
                    out.append(
                        "the installed job differs from what `up schedule install` writes now "
                        "(an older upkeep, or a changed schedule.at): run `up schedule install`"
                    )
                    break
        return out

    def status(self) -> list[tuple[str, str]]:
        raise NotImplementedError

    def apply(self, plan: Plan) -> list[str]:
        """Carry out a plan; returns error messages."""
        for argv in plan.before:
            self.exec(argv)
        for path in plan.remove:
            path.unlink(missing_ok=True)
        for path, text in plan.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        errors = []
        for argv in plan.after:
            proc = self.exec(argv)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                errors.append(f"{shlex.join(argv)} failed" + (f": {detail[-1]}" if detail else ""))
        return errors


class Launchd(Backend):
    name = "launchd"

    @property
    def plist(self) -> Path:
        return paths.home(self.env) / "Library/LaunchAgents" / f"{LABEL}.plist"

    @property
    def domain(self) -> str:
        return f"gui/{os.getuid()}"

    def render(self, argv: list[str], times: Sequence[time]) -> str:
        log = str(self.state.schedule_log)
        data: dict = {
            "Label": LABEL,
            "ProgramArguments": argv,
            "StartCalendarInterval": [{"Hour": t.hour, "Minute": t.minute} for t in times],
            "RunAtLoad": True,
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }
        extra = job_env(self.env)
        if extra:
            data["EnvironmentVariables"] = extra
        return plistlib.dumps(data, sort_keys=False).decode()

    def install_plan(self, argv: list[str], times: Sequence[time]) -> Plan:
        return Plan(
            files={self.plist: self.render(argv, times)},
            before=[["launchctl", "bootout", f"{self.domain}/{LABEL}"]],
            after=[["launchctl", "bootstrap", self.domain, str(self.plist)]],
        )

    def remove_plan(self) -> Plan:
        return Plan(
            remove=[self.plist],
            before=[["launchctl", "bootout", f"{self.domain}/{LABEL}"]],
        )

    def installed(self) -> bool:
        return self.plist.exists()

    def program(self) -> str | None:
        try:
            args = plistlib.loads(self.plist.read_bytes()).get("ProgramArguments")
        except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
            return None
        return args[0] if isinstance(args, list) and args and isinstance(args[0], str) else None

    def status(self) -> list[tuple[str, str]]:
        if not self.installed():
            return [("job", "not installed")]
        rows = [("file", str(self.plist))]
        proc = self.exec(["launchctl", "print", f"{self.domain}/{LABEL}"])
        if proc.returncode != 0:
            rows.append(("loaded", "no"))
            return rows
        rows.append(("loaded", "yes"))
        # Only the service's own fields; nested blocks such as coalitions have a `state` too.
        depth = 0
        for line in proc.stdout.splitlines():
            text = line.strip()
            if text == "}":
                depth -= 1
                continue
            key, _, value = text.partition(" = ")
            if depth == 1 and key in ("state", "runs", "last exit code"):
                rows.append((key, value))
            if text.endswith("{"):
                depth += 1
        return rows


def _systemd_quote(arg: str, dollar: bool = True) -> str:
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if dollar:
        arg = arg.replace("$", "$$")
    return f'"{arg}"'


class Systemd(Backend):
    name = "systemd"

    @property
    def unit_dir(self) -> Path:
        return paths.config_home(self.env) / "systemd/user"

    @property
    def service(self) -> Path:
        return self.unit_dir / f"{UNIT}.service"

    @property
    def timer(self) -> Path:
        return self.unit_dir / f"{UNIT}.timer"

    def render_service(self, argv: list[str]) -> str:
        lines = [
            "[Unit]",
            "Description=upkeep: run the updates that are due",
            "",
            "[Service]",
            "Type=oneshot",
            "ExecStart=" + " ".join(_systemd_quote(a) for a in argv),
        ]
        for k, v in job_env(self.env).items():
            lines.append("Environment=" + _systemd_quote(f"{k}={v}", dollar=False))
        return "\n".join(lines) + "\n"

    def render_timer(self, times: Sequence[time]) -> str:
        lines = [
            "[Unit]",
            "Description=Run upkeep at " + ", ".join(f"{t:%H:%M}" for t in times),
            "",
            "[Timer]",
            *(f"OnCalendar=*-*-* {t:%H:%M}:00" for t in times),
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
        ]
        return "\n".join(lines) + "\n"

    def install_plan(self, argv: list[str], times: Sequence[time]) -> Plan:
        return Plan(
            files={
                self.service: self.render_service(argv),
                self.timer: self.render_timer(times),
            },
            after=[
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"],
            ],
        )

    def remove_plan(self) -> Plan:
        return Plan(
            remove=[self.timer, self.service],
            before=[["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"]],
            after=[["systemctl", "--user", "daemon-reload"]],
        )

    def installed(self) -> bool:
        return self.timer.exists() and self.service.exists()

    def program(self) -> str | None:
        try:
            text = self.service.read_text()
        except OSError:
            return None
        for line in text.splitlines():
            if line.startswith("ExecStart="):
                try:
                    words = shlex.split(line[len("ExecStart=") :])
                except ValueError:
                    return None
                return words[0].replace("$", "$").replace("%%", "%") if words else None
        return None

    def status(self) -> list[tuple[str, str]]:
        if not self.installed():
            return [("job", "not installed")]
        rows = [("files", f"{self.service}, {self.timer.name}")]
        proc = self.exec(
            [
                "systemctl",
                "--user",
                "show",
                f"{UNIT}.timer",
                "--property=UnitFileState,ActiveState,LastTriggerUSec,NextElapseUSecRealtime",
            ]
        )
        if proc.returncode != 0:
            rows.append(("timer", "unknown (systemctl failed)"))
            return rows
        props = dict(line.partition("=")[::2] for line in proc.stdout.splitlines() if "=" in line)
        rows.append(("enabled", props.get("UnitFileState") or "no"))
        rows.append(("active", props.get("ActiveState") or "unknown"))
        if props.get("LastTriggerUSec"):
            rows.append(("last tick", props["LastTriggerUSec"]))
        if props.get("NextElapseUSecRealtime"):
            rows.append(("next tick", props["NextElapseUSecRealtime"]))
        return rows


def backend(
    env: Mapping[str, str],
    state: paths.State,
    platform: str | None = None,
    run: Exec | None = None,
) -> Backend:
    platform = platform or sys.platform
    if platform == "darwin":
        return Launchd(env, state, run)
    if platform.startswith("linux"):
        return Systemd(env, state, run)
    raise RuntimeError(f"scheduling is not supported on {platform}")
