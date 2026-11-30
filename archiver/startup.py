"""Windows autostart management for the background service and tray helper.

Two scheduled tasks are used, because a notification-area icon can only exist
inside an interactive desktop session:

* ``XLikesMediaArchiverService`` — S4U principal with a boot trigger. Runs the
  HTTP service without any logon and without a stored password.
* ``XLikesMediaArchiverTray`` — interactive principal with a logon trigger.
  Shows the notification-area icon for whoever is signed in.

Toggling the option only enables or disables these tasks. It never unregisters
a task that may be hosting the process handling the request; removal belongs to
``uninstall_task.ps1``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

SERVICE_TASK_NAME = "XLikesMediaArchiverService"
TRAY_TASK_NAME = "XLikesMediaArchiverTray"
FIREWALL_RULE_NAME = "XLikesMediaArchiver-WebUI-8765"
PORT = 8765

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STATE_CACHE_TTL_SECONDS = 5.0
_state_cache: dict[str, Any] = {"at": 0.0, "value": None}
_state_lock = threading.Lock()

_REGISTER = r"""
$serviceAction = New-ScheduledTaskAction -Execute $env:XLA_EXE -Argument $env:XLA_ARGS -WorkingDirectory $env:XLA_WD
$trayAction = New-ScheduledTaskAction -Execute $env:XLA_EXE -Argument '--tray' -WorkingDirectory $env:XLA_WD
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Days 0) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
"""

_ENABLE_SCRIPT = _REGISTER + r"""
$existing = Get-ScheduledTask -TaskName $env:XLA_TASK -ErrorAction SilentlyContinue
$isBoot = $false
if ($existing) {
    $isBoot = [bool]($existing.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskBootTrigger' })
}

if ($existing -and $existing.Principal.LogonType -eq 'S4U' -and $isBoot) {
    $registered = 'existing-boot'
    if ($existing.State -eq 'Disabled') { Enable-ScheduledTask -TaskName $env:XLA_TASK | Out-Null }
} else {
    $registered = 'boot'
    try {
        $principal = New-ScheduledTaskPrincipal -UserId $env:XLA_USER -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName $env:XLA_TASK -Action $serviceAction `
            -Trigger (New-ScheduledTaskTrigger -AtStartup) `
            -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
    } catch {
        try {
            $principal = New-ScheduledTaskPrincipal -UserId $env:XLA_USER -LogonType S4U -RunLevel Limited
            Register-ScheduledTask -TaskName $env:XLA_TASK -Action $serviceAction `
                -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:XLA_USER) `
                -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
            $registered = 'logon-background'
        } catch {
            $principal = New-ScheduledTaskPrincipal -UserId $env:XLA_USER -LogonType Interactive -RunLevel Limited
            Register-ScheduledTask -TaskName $env:XLA_TASK -Action $serviceAction `
                -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:XLA_USER) `
                -Principal $principal -Settings $settings -Force -ErrorAction Stop | Out-Null
            $registered = 'logon-interactive'
        }
    }
}

# The tray icon needs a desktop session, so it runs separately at logon.
try {
    $tray = Get-ScheduledTask -TaskName $env:XLA_TRAY_TASK -ErrorAction SilentlyContinue
    if (-not $tray) {
        $trayPrincipal = New-ScheduledTaskPrincipal -UserId $env:XLA_USER -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $env:XLA_TRAY_TASK -Action $trayAction `
            -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:XLA_USER) `
            -Principal $trayPrincipal -Settings $settings -Force -ErrorAction Stop | Out-Null
    } elseif ($tray.State -eq 'Disabled') {
        Enable-ScheduledTask -TaskName $env:XLA_TRAY_TASK | Out-Null
    }
} catch {
    $registered = $registered + '|tray-failed'
}

try {
    if (-not (Get-NetFirewallRule -DisplayName $env:XLA_RULE -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName $env:XLA_RULE -Direction Inbound -Action Allow `
            -Protocol TCP -LocalPort $env:XLA_PORT -Profile Private,Domain `
            -Description '允许局域网访问 X 点赞媒体归档器 Web 控制台' | Out-Null
    }
} catch {
}

$service = Get-ScheduledTask -TaskName $env:XLA_TASK -ErrorAction SilentlyContinue
if ($service -and $service.State -ne 'Running') { Start-ScheduledTask -TaskName $env:XLA_TASK }
Write-Output $registered
"""

_DISABLE_SCRIPT = r"""
Disable-ScheduledTask -TaskName $env:XLA_TASK -ErrorAction SilentlyContinue | Out-Null
Disable-ScheduledTask -TaskName $env:XLA_TRAY_TASK -ErrorAction SilentlyContinue | Out-Null
Write-Output 'disabled'
"""

_STATUS_SCRIPT = r"""
function Describe($name) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) { return 'absent||||' }
    $logon = ''
    try { $logon = $task.Principal.LogonType } catch { }
    return ('present|{0}|{1}|{2}' -f $logon, [string]$task.State, $task.TaskName)
}
Write-Output (Describe $env:XLA_TASK)
Write-Output (Describe $env:XLA_TRAY_TASK)
"""


def service_command() -> tuple[str, str, str]:
    """Return (executable, arguments, working directory) for the background service."""
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable)
        return str(executable), "--service", str(executable.parent)
    script = (Path(__file__).resolve().parents[1] / "main.py").resolve()
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = pythonw if pythonw.is_file() else Path(sys.executable)
    return str(launcher), f'"{script}" --service', str(script.parent)


def _run_powershell(script: str, extra_env: dict[str, str] | None = None) -> tuple[int, str]:
    if os.name != "nt":
        return 1, "仅支持 Windows"
    env: dict[str, str] = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    if extra_env:
        env.update(extra_env)
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"无法调用 PowerShell：{exc}"
    output = (completed.stdout or "").strip() or (completed.stderr or "").strip()
    return completed.returncode, output


def _base_env() -> dict[str, str]:
    executable, arguments, work_dir = service_command()
    return {
        "XLA_TASK": SERVICE_TASK_NAME,
        "XLA_TRAY_TASK": TRAY_TASK_NAME,
        "XLA_EXE": executable,
        "XLA_ARGS": arguments,
        "XLA_WD": work_dir,
        "XLA_USER": os.environ.get("USERNAME", ""),
        "XLA_RULE": FIREWALL_RULE_NAME,
        "XLA_PORT": str(PORT),
    }


def _parse_task_line(line: str) -> dict[str, Any]:
    parts = line.split("|")
    if not parts or parts[0] != "present":
        return {"registered": False, "enabled": False, "logon_type": "", "running": False}
    logon_type = parts[1] if len(parts) > 1 else ""
    task_state = parts[2] if len(parts) > 2 else ""
    return {
        "registered": True,
        "enabled": bool(task_state) and task_state != "Disabled",
        "logon_type": logon_type,
        "running": task_state == "Running",
    }


def read_autostart_state(*, cached: bool = True) -> dict[str, Any]:
    """Return task registration state for both the service and the tray helper."""
    now = time.monotonic()
    with _state_lock:
        cached_value = _state_cache.get("value")
        if cached and cached_value is not None and now - float(_state_cache["at"]) < _STATE_CACHE_TTL_SECONDS:
            return dict(cached_value)

    code, output = _run_powershell(_STATUS_SCRIPT, _base_env())
    if code != 0:
        state: dict[str, Any] = {
            "registered": False,
            "enabled": False,
            "logon_type": "",
            "running": False,
            "tray_registered": False,
            "tray_enabled": False,
            "error": output,
        }
    else:
        lines = [line for line in output.splitlines() if line.strip()]
        service = _parse_task_line(lines[0]) if lines else _parse_task_line("")
        tray = _parse_task_line(lines[1]) if len(lines) > 1 else _parse_task_line("")
        state = {
            "registered": service["registered"],
            "enabled": service["enabled"],
            "logon_type": service["logon_type"],
            "running": service["running"],
            "tray_registered": tray["registered"],
            "tray_enabled": tray["enabled"],
        }

    with _state_lock:
        _state_cache["at"] = now
        _state_cache["value"] = dict(state)
    return state


def invalidate_autostart_cache() -> None:
    with _state_lock:
        _state_cache["value"] = None
        _state_cache["at"] = 0.0


_STOP_SERVICE_SCRIPT = r"""
Stop-ScheduledTask -TaskName $env:XLA_TASK -ErrorAction SilentlyContinue
Write-Output 'stopped'
"""


def stop_service_task() -> bool:
    """Stop the background service task; used by the tray's exit command."""
    if os.name != "nt":
        return False
    code, _ = _run_powershell(_STOP_SERVICE_SCRIPT, _base_env())
    invalidate_autostart_cache()
    return code == 0


def is_autostart_enabled() -> bool:
    return bool(read_autostart_state().get("enabled"))


def set_autostart(enabled: bool) -> tuple[bool, str]:
    """Enable or disable the boot task and the tray helper."""
    invalidate_autostart_cache()
    if os.name != "nt":
        return False, "开机自动启动仅支持 Windows"
    code, output = _run_powershell(
        _ENABLE_SCRIPT if enabled else _DISABLE_SCRIPT, _base_env()
    )
    invalidate_autostart_cache()
    if code != 0:
        action = "开启" if enabled else "关闭"
        return False, f"{action}开机启动失败：{output}"
    if not enabled:
        return True, "已关闭开机启动（当前运行中的服务不受影响）"

    mode = output.strip().splitlines()[-1] if output.strip() else ""
    tray_failed = "tray-failed" in mode
    mode = mode.split("|", 1)[0]
    if mode in {"boot", "existing-boot"}:
        message = "已开启开机启动：开机即运行，无需登录；登录后显示托盘图标"
    elif mode == "logon-background":
        message = "已开启开机启动：用户登录后于后台运行（当前账户缺少 S4U 权限）"
    else:
        message = "已开启开机启动：需用户登录后运行（建议以管理员身份运行 install_task.ps1）"
    if tray_failed:
        message += "；托盘任务注册失败，仅服务会自启"
    return True, message
