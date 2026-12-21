"""Rollback-safe atomic Windows self-updater script builder and launcher."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_PS_SINGLE_QUOTE_CHARS = ("'", "\u2018", "\u2019", "\u201a", "\u201b")

_PYINSTALLER_ENV_VARS_TO_CLEAR = (
    "_PYI_APPLICATION_HOME_DIR",
    "_PYI_ARCHIVE_FILE",
    "_PYI_PARENT_PROCESS_LEVEL",
    "_PYI_SPLASH_IPC",
    "_MEIPASS2",
)


def _escape_ps_single_quoted(value: str) -> str:
    """Validate and escape all PowerShell 5.1 single-quote characters in a literal."""
    if not value or any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"Nieprawidłowa ścieżka dla skryptu aktualizacji: {value!r}")
    escaped = value
    for quote_char in _PS_SINGLE_QUOTE_CHARS:
        escaped = escaped.replace(quote_char, quote_char * 2)
    return escaped


def _build_sanitized_env() -> dict[str, str]:
    """Return a copy of os.environ cleared of PyInstaller --onefile internal variables."""
    env = os.environ.copy()
    drop_upper = {name.upper() for name in _PYINSTALLER_ENV_VARS_TO_CLEAR}
    for key in list(env.keys()):
        if key.upper() in drop_upper:
            del env[key]
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def build_windows_swap_script(
    current_exe: Path,
    staged_exe: Path,
    current_pid: int,
    relaunch: bool = True,
    log_path: Path | None = None,
) -> str:
    """Build a PowerShell 5.1 script that waits for PID exit and atomically swaps the executable."""
    if isinstance(current_pid, bool) or not isinstance(current_pid, int) or current_pid <= 0:
        raise ValueError(f"Nieprawidłowy identyfikator procesu (PID): {current_pid!r}")

    current_path_str = str(Path(current_exe))
    staged_path_str = str(Path(staged_exe))
    current_escaped = _escape_ps_single_quoted(current_path_str)
    staged_escaped = _escape_ps_single_quoted(staged_path_str)
    backup_escaped = _escape_ps_single_quoted(f"{current_path_str}.bak")
    log_escaped = _escape_ps_single_quoted(str(Path(log_path))) if log_path is not None else ""

    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$TargetPid = {current_pid}",
        f"$CurrentExe = '{current_escaped}'",
        f"$StagedExe = '{staged_escaped}'",
        f"$BackupExe = '{backup_escaped}'",
        f"$LogFile = '{log_escaped}'",
        "",
        "function Write-UpdateLog([string]$Message) {",
        "    if (-not $LogFile) { return }",
        "    try {",
        "        $Stamp = [DateTime]::UtcNow.ToString('o')",
        "        Add-Content -LiteralPath $LogFile -Value \"$Stamp $Message\" -Encoding UTF8 -ErrorAction SilentlyContinue",
        "    } catch {}",
        "}",
    ]

    if relaunch:
        lines.extend(["", "function Start-AppRelaunch {"])
        for var_name in _PYINSTALLER_ENV_VARS_TO_CLEAR:
            lines.append(f"    Remove-Item Env:{var_name} -ErrorAction SilentlyContinue")
        lines.append("    $env:PYINSTALLER_RESET_ENVIRONMENT = '1'")
        lines.append("    if (Test-Path -LiteralPath $CurrentExe) {")
        lines.append("        Start-Process -FilePath $CurrentExe")
        lines.append("    }")
        lines.append("}")

    lines.extend(
        [
            "",
            "$Exited = $false",
            "$Deadline = [DateTime]::UtcNow.AddSeconds(30)",
            "while ([DateTime]::UtcNow -lt $Deadline) {",
            "    if (-not (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)) {",
            "        $Exited = $true",
            "        break",
            "    }",
            "    Start-Sleep -Milliseconds 250",
            "}",
            "if (-not $Exited -and (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)) {",
            "    Write-UpdateLog \"Timed out waiting for PID $TargetPid to exit.\"",
            "    exit 1",
            "}",
            "",
            "$MovedToBackup = $false",
            "$LastError = ''",
            "for ($Attempt = 1; $Attempt -le 10; $Attempt++) {",
            "    try {",
            "        Move-Item -LiteralPath $CurrentExe -Destination $BackupExe -Force -ErrorAction Stop",
            "        $MovedToBackup = $true",
            "        break",
            "    } catch {",
            "        $LastError = $_.Exception.Message",
            "        if ($Attempt -lt 10) {",
            "            Start-Sleep -Milliseconds 300",
            "        }",
            "    }",
            "}",
            "if (-not $MovedToBackup) {",
            "    Write-UpdateLog \"Failed to move current executable to backup: $LastError\"",
            *(["    Start-AppRelaunch"] if relaunch else []),
            "    exit 1",
            "}",
            "",
            "$MovedNewExe = $false",
            "$LastError = ''",
            "for ($Attempt = 1; $Attempt -le 5; $Attempt++) {",
            "    try {",
            "        Move-Item -LiteralPath $StagedExe -Destination $CurrentExe -Force -ErrorAction Stop",
            "        $MovedNewExe = $true",
            "        break",
            "    } catch {",
            "        $LastError = $_.Exception.Message",
            "        if ($Attempt -lt 5) {",
            "            Start-Sleep -Milliseconds 300",
            "        }",
            "    }",
            "}",
            "if (-not $MovedNewExe) {",
            "    Write-UpdateLog \"Failed to install staged executable: $LastError\"",
            "    if (Test-Path -LiteralPath $BackupExe) {",
            "        for ($RestoreAttempt = 1; $RestoreAttempt -le 5; $RestoreAttempt++) {",
            "            try {",
            "                Move-Item -LiteralPath $BackupExe -Destination $CurrentExe -Force -ErrorAction Stop",
            "                Write-UpdateLog 'Rolled back previous executable from backup.'",
            "                break",
            "            } catch {",
            "                if ($RestoreAttempt -lt 5) {",
            "                    Start-Sleep -Milliseconds 200",
            "                }",
            "            }",
            "        }",
            "    }",
            *(["    Start-AppRelaunch"] if relaunch else []),
            "    exit 1",
            "}",
            "",
            "for ($CleanupAttempt = 1; $CleanupAttempt -le 5; $CleanupAttempt++) {",
            "    if (-not (Test-Path -LiteralPath $BackupExe)) {",
            "        break",
            "    }",
            "    try {",
            "        Remove-Item -LiteralPath $BackupExe -Force -ErrorAction Stop",
            "        break",
            "    } catch {",
            "        if ($CleanupAttempt -lt 5) {",
            "            Start-Sleep -Milliseconds 200",
            "        }",
            "    }",
            "}",
        ]
    )

    if relaunch:
        lines.append("")
        lines.append("Start-AppRelaunch")

    lines.append("exit 0")
    return "\r\n".join(lines) + "\r\n"


def stage_windows_self_update(
    current_exe: Path,
    staged_exe: Path,
    updates_dir: Path,
    *,
    current_pid: int | None = None,
    relaunch: bool = True,
    spawn_fn: Callable[[list[str]], Any] | None = None,
) -> Path:
    """Write apply_update.ps1 into updates_dir and launch it as a detached process."""
    pid = os.getpid() if current_pid is None else current_pid
    target_updates_dir = Path(updates_dir)
    target_updates_dir.mkdir(parents=True, exist_ok=True)

    script_content = build_windows_swap_script(
        Path(current_exe),
        Path(staged_exe),
        pid,
        relaunch=relaunch,
        log_path=target_updates_dir / "apply_update.log",
    )

    script_path = target_updates_dir / "apply_update.ps1"
    script_path.write_text(script_content, encoding="utf-8-sig")

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
    ]

    if spawn_fn is not None:
        spawn_fn(cmd)
    else:
        sanitized_env = _build_sanitized_env()
        if sys.platform == "win32":
            subprocess.Popen(
                cmd,
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=sanitized_env,
            )
        else:
            subprocess.Popen(
                cmd,
                start_new_session=True,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=sanitized_env,
            )

    return script_path
