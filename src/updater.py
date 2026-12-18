"""In-app update: download a verified release asset and apply it after exit.

Installed copies update through the Inno Setup installer (same per-user
directory, data kept in %LOCALAPPDATA%\\NetworkGuard). Portable copies update
the ZIP in place. Both paths verify the published .sha256 before running a
small PowerShell helper, because the running exe cannot replace itself.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen

from app_info import DATA_DIR, VERSION

MAX_BYTES = 300 * 1024 * 1024
CHUNK = 64 * 1024
WORKDIR_PREFIX = "NetworkGuard-update-"
UPDATE_LOG = DATA_DIR / "logs" / "update.log"
UPDATE_LOG_MAX = 2 * 1024 * 1024
CHANNEL_RESTORE_MARKER = DATA_DIR / "update_channel_restore.txt"


def log_update(message: str, level: str = "INFO") -> None:
    """Append an update-lifecycle line that survives the app exiting."""
    try:
        UPDATE_LOG.parent.mkdir(parents=True, exist_ok=True)
        if UPDATE_LOG.exists() and UPDATE_LOG.stat().st_size > UPDATE_LOG_MAX:
            lines = UPDATE_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
            UPDATE_LOG.write_text("\n".join(lines[-5000:]) + "\n", encoding="utf-8")
        with UPDATE_LOG.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} | {level} | {message}\n")
    except OSError:
        return


def infer_channel_from_update_log(version: str, log_path: Path | None = None) -> str | None:
    """Read the channel that discovered the currently installed version."""
    path = log_path or UPDATE_LOG
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    pattern = re.compile(
        r"发现更新\s+v?([^\s(]+)\s+\(channel=(stable|beta|alpha)[,)]"
    )
    for line in reversed(lines):
        match = pattern.search(line)
        if match and match.group(1) == version:
            return match.group(2)
    return None


def restore_channel_after_update(
    current_channel: str,
    version: str = VERSION,
    log_path: Path | None = None,
    marker_path: Path | None = None,
) -> str:
    """Restore the update channel once per installed version.

    Old versions may have discovered the update on the alpha channel while
    the config still stored "stable" (the user never pressed Save). The
    update log records the channel used; carry it across the update once,
    then stop consulting the log so later user choices are never overridden.
    """
    marker = marker_path or CHANNEL_RESTORE_MARKER
    try:
        if marker.exists() and marker.read_text(encoding="utf-8").strip() == version:
            return current_channel
    except OSError:
        pass
    inferred = infer_channel_from_update_log(version, log_path)
    result = inferred or current_channel
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(version, encoding="utf-8")
    except OSError:
        pass
    return result


class UpdateError(RuntimeError):
    """A user-facing update failure."""


class UpdateCancelled(Exception):
    """Raised when the user cancels a download."""


def install_mode() -> str:
    """'installer', 'portable' or 'source'."""
    if not getattr(sys, "frozen", False):
        return "source"
    app_dir = Path(sys.executable).resolve().parent
    return "installer" if (app_dir / "unins000.exe").is_file() else "portable"


def _is_main_asset(name: str, mode: str) -> bool:
    lowered = name.lower()
    if mode == "installer":
        return lowered.endswith(".exe") and "setup" in lowered
    if mode == "portable":
        return lowered.endswith("-windows-x64.zip")
    return False


def select_assets(assets: list, mode: str) -> dict:
    if mode not in ("installer", "portable"):
        raise UpdateError("源码运行不支持自动更新，请下载安装包或发布页版本。")
    main = next((item for item in assets if _is_main_asset(str(item.get("name", "")), mode)), None)
    if main is None:
        raise UpdateError("该版本没有提供适合当前安装方式的更新包。")
    name = str(main.get("name", ""))
    checksum = next((item for item in assets if str(item.get("name")) == name + ".sha256"), None)
    if checksum is None:
        raise UpdateError("更新包缺少 SHA-256 校验文件，已取消更新。")
    return {"main": main, "checksum": checksum, "name": name}


def parse_sha256(text: str) -> str:
    token = text.strip().split()[0] if text.strip() else ""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", token):
        raise UpdateError("SHA-256 校验文件格式不正确。")
    return token.lower()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(asset: dict, destination: Path, progress=None, cancelled=None) -> Path:
    url = asset.get("browser_download_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise UpdateError("更新包地址无效。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = Request(url, headers={"User-Agent": "NetworkGuard-updater"})
    with urlopen(request, timeout=60) as response, destination.open("wb") as handle:
        total = int(response.headers.get("Content-Length") or asset.get("size") or 0)
        done = 0
        while True:
            if cancelled is not None and cancelled():
                raise UpdateCancelled()
            chunk = response.read(CHUNK)
            if not chunk:
                break
            done += len(chunk)
            if done > MAX_BYTES:
                raise UpdateError("更新包超过大小限制，已取消下载。")
            handle.write(chunk)
            if progress is not None:
                progress(done, total)
    return destination


def fetch_update(result: dict, mode: str, workdir: Path, progress=None, cancelled=None) -> Path:
    """Download the right asset plus its checksum into ``workdir``."""
    assets = result.get("assets") or []
    chosen = select_assets(assets, mode)
    log_update(f"下载开始: {chosen['name']} (mode={mode})")
    checksum_path = download(chosen["checksum"], workdir / (chosen["name"] + ".sha256"))
    expected = parse_sha256(checksum_path.read_text(encoding="utf-8", errors="replace"))
    package = download(chosen["main"], workdir / chosen["name"], progress=progress, cancelled=cancelled)
    actual = sha256_file(package)
    if actual != expected:
        log_update("SHA-256 校验失败", "ERROR")
        raise UpdateError("更新包 SHA-256 校验失败，文件可能不完整。")
    log_update(f"下载完成并通过校验: {chosen['name']} ({package.stat().st_size} bytes)")
    return package


def new_workdir() -> Path:
    return Path(tempfile.mkdtemp(prefix=WORKDIR_PREFIX))


def cleanup_workdirs(max_age_seconds: int = 6 * 3600) -> None:
    import time

    root = Path(tempfile.gettempdir())
    now = time.time()
    for path in root.glob(WORKDIR_PREFIX + "*"):
        try:
            if path.is_dir() and now - path.stat().st_mtime > max_age_seconds:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _ps(value) -> str:
    """Quote a path as a PowerShell single-quoted literal."""
    return "'" + str(value).replace("'", "''") + "'"


def build_apply_script(package: Path, mode: str, app_dir: Path, exe: Path,
                       pids: list[int], workdir: Path) -> Path:
    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$logPath = {_ps(UPDATE_LOG)}",
        "New-Item -ItemType Directory -Force -Path (Split-Path -LiteralPath $logPath) -ErrorAction SilentlyContinue | Out-Null",
        "function Log([string]$m) {",
        "  try { ((Get-Date -Format o) + ' | HELPER | ' + $m) | Add-Content -LiteralPath $logPath -Encoding utf8 } catch {}",
        "}",
        "Log 'helper start'",
        f"Log ('package=' + {_ps(package)})",
        f"Log ('app=' + {_ps(exe)})",
        f"Log ('pids={','.join(str(int(pid)) for pid in pids)}')",
        "$targets = @(" + ",".join(str(int(pid)) for pid in pids) + ")",
        "$deadline = (Get-Date).AddSeconds(60)",
        "while ($true) {",
        "  $alive = $false",
        "  foreach ($id in $targets) {",
        "    if (Get-Process -Id $id -ErrorAction SilentlyContinue) { $alive = $true }",
        "  }",
        "  if (-not $alive) { break }",
        "  if ((Get-Date) -gt $deadline) { Log 'pid wait timeout'; break }",
        "  Start-Sleep -Milliseconds 400",
        "}",
        "Start-Sleep -Milliseconds 700",
        "Log 'target pids gone'",
        f"$name = [System.IO.Path]::GetFileNameWithoutExtension({_ps(exe)})",
        "$deadline = (Get-Date).AddSeconds(60)",
        "while (Get-Process -Name $name -ErrorAction SilentlyContinue) {",
        "  if ((Get-Date) -gt $deadline) { Log 'image wait timeout'; break }",
        "  Start-Sleep -Milliseconds 400",
        "}",
        "Log 'image wait done'",
        "$ok = $false",
        "try {",
    ]
    if mode == "installer":
        lines += [
            f"  $setup = {_ps(package)}",
            "  Log ('installer start: ' + $setup)",
            "  $proc = Start-Process -FilePath $setup -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/LANG=zh' -Wait -PassThru",
            "  Log ('installer exit: ' + $proc.ExitCode)",
            "  $ok = ($proc.ExitCode -eq 0 -or $proc.ExitCode -eq 3010)",
        ]
    elif mode == "portable":
        extract = workdir / "extract"
        lines += [
            f"  $zip = {_ps(package)}",
            f"  $extract = {_ps(extract)}",
            "  Log 'extract start'",
            "  Expand-Archive -LiteralPath $zip -DestinationPath $extract -Force",
            f"  $source = Join-Path $extract 'NetworkGuard'",
            "  if (-not (Test-Path -LiteralPath $source)) { throw '更新包结构不正确' }",
            "  Log 'copy start'",
            f"  Copy-Item -Path (Join-Path $source '*') -Destination {_ps(app_dir)} -Recurse -Force",
            "  Log 'copy done'",
            "  $ok = $true",
        ]
    else:
        raise UpdateError("当前运行方式不支持自动更新。")
    lines += [
        "} catch {",
        "  Log ('apply failed: ' + $_)",
        "}",
        "try {",
        f"  Start-Process -FilePath {_ps(exe)}",
        "  Log 'app started'",
        "} catch {",
        "  Log ('app start failed: ' + $_)",
        "}",
        "Start-Sleep -Milliseconds 1500",
        f"if ($ok) {{ Remove-Item -LiteralPath {_ps(workdir)} -Recurse -Force -ErrorAction SilentlyContinue; Log 'cleanup done' }}",
        "else { Log ('workdir kept: ' + " + _ps(workdir) + ") }",
    ]
    script = workdir / "apply-update.ps1"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return script


def launch_apply(package: Path, mode: str, app_dir: Path, exe: Path,
                 pids: list[int], workdir: Path) -> Path:
    script = build_apply_script(package, mode, app_dir, exe, pids, workdir)
    log_update(f"启动更新助手: {script}")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = None
    last_error = None
    for extra in (0x01000000, 0):  # CREATE_BREAKAWAY_FROM_JOB, then without
        try:
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                cwd=str(workdir), creationflags=flags | extra, close_fds=True,
            )
            break
        except OSError as exc:
            last_error = exc
    if proc is None:
        log_update(f"更新助手启动失败: {last_error}", "ERROR")
        raise UpdateError(f"无法启动更新助手：{last_error}")
    time.sleep(0.25)
    code = proc.poll()
    if code is not None:
        log_update(f"更新助手立即退出，code={code}", "ERROR")
        raise UpdateError(f"更新助手启动后立即退出（{code}），详见 update.log")
    log_update(f"更新助手已启动，pid={proc.pid}")
    return script
