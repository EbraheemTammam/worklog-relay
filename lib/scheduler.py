"""One-time wake-ups that run `task-report deliver` when a report is due.

The `scheduler` setting chooses the backend:

- ``wsl``: Windows Task Scheduler starts WSL hidden (``conhost --headless``).
- ``windows``: Windows Task Scheduler runs native Windows Python with ``pythonw.exe`` (no window).
- ``systemd``: a per-user systemd timer on Linux; it survives reboots and catches up on missed runs.
- ``none``: nothing is scheduled; run ``task-report deliver`` yourself or from cron.
- ``auto`` (default): ``windows`` on native Windows, ``wsl`` inside WSL, ``systemd`` when a user
  systemd instance is running, otherwise ``none``.

Every backend registers one task or timer per attempt. Exit codes are not used for retries:
``conhost --headless`` always reports 0, so `deliver` schedules its own retry wake-ups.
"""

import getpass
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

PREFIX = "worklog-relay report "
UNIT_PREFIX = "task-report-"
WSL_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
SAFE = re.compile(r"[^'\"\r\n`$*?\[\]]+")
BACKENDS = ("auto", "wsl", "windows", "systemd", "none")


class NotScheduled(Exception):
    """The `none` backend: the report waits for a manual `task-report deliver`."""


def _safe(value):
    if not SAFE.fullmatch(value):
        raise ValueError(f"Unsupported character in scheduler value: {value!r}")
    return value


def _quote(value):
    """PowerShell single-quoted literal."""
    if "\r" in value or "\n" in value:
        raise ValueError("Line breaks are not allowed in scheduler values")
    return "'" + value.replace("'", "''") + "'"


def is_wsl():
    try:
        return "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        return False


def systemd_available():
    if not shutil.which("systemctl"):
        return False
    try:
        state = subprocess.run(
            ["systemctl", "--user", "is-system-running"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return state in ("running", "degraded", "starting")


def backend(config):
    choice = config.get("scheduler", "auto")
    if choice not in BACKENDS:
        raise ValueError(f"scheduler must be one of {', '.join(BACKENDS)}")
    if choice != "auto":
        return choice
    if os.name == "nt":
        return "windows"
    if is_wsl():
        return "wsl"
    if systemd_available():
        return "systemd"
    return "none"


def _time(due):
    """Windows never starts a one-time trigger registered in the past; move it a minute ahead."""
    return int(max(due, time.time() + 60))


def _name(report_id, attempt):
    return _safe(report_id) + (f" retry {attempt}" if attempt else "")


# Windows Task Scheduler (from WSL or native Windows) -------------------------------------


def _powershell(script, native):
    exe = (shutil.which("powershell") or "powershell") if native else WSL_POWERSHELL
    try:
        result = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"Windows scheduler unavailable: {e}") from e
    if result.returncode:
        raise RuntimeError(
            "Windows scheduler failed: " + (result.stderr or result.stdout).strip()
        )
    return result.stdout


def _register_windows(name, execute, arguments, due, native):
    _powershell(
        f"""
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute {execute} -Argument {_quote(arguments)}
$at = [DateTimeOffset]::FromUnixTimeSeconds({_time(due)}).LocalDateTime
$trigger = New-ScheduledTaskTrigger -Once -At $at
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
Register-ScheduledTask -TaskName {_quote(PREFIX + name)} -Action $action -Trigger $trigger -Settings $settings -User $user -Force | Out-Null
""",
        native,
    )


def wsl_distribution(config):
    """Windows' registration name for this distribution (it keeps the original version after an upgrade)."""
    name = os.environ.get("WSL_DISTRO_NAME") or config.get("wsl_distribution")
    if not name:
        raise RuntimeError("Set wsl_distribution in defaults.toml (see wsl.exe -l in Windows).")
    return _safe(name)


def _schedule_wsl(name, due, config, root):
    arguments = '--headless "{0}\\System32\\wsl.exe" --distribution "{1}" --user "{2}" --exec "{3}" deliver'.format(
        os.environ.get("SYSTEMROOT", "C:\\Windows"),
        wsl_distribution(config),
        _safe(getpass.getuser()),
        _safe(str(Path(root) / "task-report")),
    )
    _register_windows(name, '"$env:SystemRoot\\System32\\conhost.exe"', arguments, due, native=False)


def _pythonw():
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    return windowless if windowless.exists() else exe


def _schedule_windows(name, due, root):
    script = Path(root) / "lib" / "tasks.py"
    _register_windows(
        name, _quote(_safe(str(_pythonw()))), f'"{_safe(str(script))}" deliver', due, native=True
    )


def _unschedule_windows(report_ids, native):
    patterns = ",".join(_quote(PREFIX + _safe(i) + "*") for i in report_ids)
    _powershell(
        f"""
foreach ($p in @({patterns})) {{
  Get-ScheduledTask -TaskName $p -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
}}
""",
        native,
    )


# systemd user timers ----------------------------------------------------------------------


def _units_dir():
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user"


def _systemctl(*args):
    result = subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=60
    )
    if result.returncode:
        raise RuntimeError("systemd failed: " + (result.stderr or result.stdout).strip())


def _unit(name):
    return UNIT_PREFIX + re.sub(r"[^A-Za-z0-9_-]", "-", name)


def _schedule_systemd(name, due, root):
    unit = _unit(name)
    folder = _units_dir()
    folder.mkdir(parents=True, exist_ok=True)
    when = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(_time(due)))
    (folder / f"{unit}.service").write_text(
        "[Unit]\nDescription=Deliver due Jira task reports\n\n"
        "[Service]\nType=oneshot\n"
        f"ExecStart={sys.executable} {Path(root) / 'lib' / 'tasks.py'} deliver\n"
    )
    (folder / f"{unit}.timer").write_text(
        "[Unit]\nDescription=Deliver a queued Jira task report\n\n"
        f"[Timer]\nOnCalendar={when}\nPersistent=true\nAccuracySec=1s\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", f"{unit}.timer")


def _unschedule_systemd(report_ids):
    folder = _units_dir()
    units = []
    for report_id in report_ids:
        units += sorted(folder.glob(_unit(_safe(report_id)) + "*.timer"))
    for timer in units:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", timer.name],
            capture_output=True,
            timeout=60,
        )
        timer.unlink(missing_ok=True)
        timer.with_suffix(".service").unlink(missing_ok=True)
    if units:
        _systemctl("daemon-reload")


# Entry points -----------------------------------------------------------------------------


def schedule(report_id, due, config, root, attempt=0):
    """Run `task-report deliver` once at `due` (Unix time). Raises NotScheduled for `none`."""
    name = _name(report_id, attempt)
    kind = backend(config)
    if kind == "wsl":
        _schedule_wsl(name, due, config, root)
    elif kind == "windows":
        _schedule_windows(name, due, root)
    elif kind == "systemd":
        _schedule_systemd(name, due, root)
    else:
        raise NotScheduled("No scheduler is configured (scheduler: none).")


def unschedule(report_ids, config):
    """Delete every wake-up (first attempt and retries) of the given reports."""
    if not report_ids:
        return
    kind = backend(config)
    if kind == "wsl":
        _unschedule_windows(report_ids, native=False)
    elif kind == "windows":
        _unschedule_windows(report_ids, native=True)
    elif kind == "systemd":
        _unschedule_systemd(report_ids)
