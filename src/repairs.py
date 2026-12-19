"""Deep network repairs shared by the GUI worker and the CLI.

Ported from the legacy ``network_main.py`` so both entry points run one
implementation: system-proxy cleanup, DNS repair, Wi-Fi adapter reset,
sleep guard, and PID/crash bookkeeping.

Everything here is Windows-only and best-effort: failures are logged and
returned as ``False`` instead of raising, because a repair step must never
take the monitoring loop down.
"""
from __future__ import annotations
from contextlib import contextmanager

import atexit
import ctypes
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

try:  # pragma: no cover - non-Windows
    import winreg  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"

# WinINet broadcast so running browsers notice proxy changes immediately.
_INTERNET_OPTION_SETTINGS_CHANGED = 39
_INTERNET_OPTION_REFRESH = 37

# Windows sleep-prevention API.
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_AWAYMODE_REQUIRED = 0x00000040

# Cooldowns stop repair loops from hammering the same subsystem.
ADAPTER_RESET_COOLDOWN = 300
PROXY_CLEANUP_COOLDOWN = 60

_last_adapter_reset_time = 0.0
_last_proxy_cleanup_time = 0.0


def _run(command: list[str], logger, timeout: int | None = 30, env: dict[str, str] | None = None):
    """Call ``main.run_command`` lazily to avoid a circular import."""
    import main as guard

    return guard.run_command(command, logger, timeout, env)


# ---------------------------------------------------------------- sleep guard


def prevent_sleep(logger) -> bool:
    """Keep the machine awake; the display may still turn off."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_AWAYMODE_REQUIRED
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("无法设置休眠阻止: %s", exc)
        return False


def restore_sleep() -> None:
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
    except Exception:  # noqa: BLE001
        pass


def enable_sleep_guard(logger) -> bool:
    """Prevent sleep for this thread and restore the policy at exit."""
    if not prevent_sleep(logger):
        return False
    atexit.register(restore_sleep)
    return True


def detect_sleep(logger, expected: float, actual: float) -> bool:
    """Report a suspend/resume gap when a wait took far longer than asked."""
    ratio = actual / expected if expected > 0 else 0
    if ratio > 2.5 and actual > 30:
        logger.warning(
            "⚠ 检测到可能的系统休眠/睡眠：预期等待 %.1f 秒，实际经过 %.0f 秒（%.1f 倍）",
            expected,
            actual,
            ratio,
        )
        return True
    return False


# ------------------------------------------------------------- system proxies


def _notify_proxy_settings_changed(logger) -> None:
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, _INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
        wininet.InternetSetOptionW(0, _INTERNET_OPTION_REFRESH, 0, 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("广播代理设置变更失败: %s", exc)


def get_system_proxy_settings() -> dict[str, Any]:
    if winreg is None:
        return {}
    settings: dict[str, Any] = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INTERNET_SETTINGS_KEY) as key:
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL"):
                try:
                    settings[name], _ = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    settings[name] = None
    except OSError:
        pass
    return settings


def is_local_proxy(proxy_server: Any) -> bool:
    """True when the proxy points at this machine (FlClash/Clash/Mihomo)."""
    if not proxy_server or not isinstance(proxy_server, str):
        return False
    server = proxy_server.split(";")[0].strip().lower()
    if "=" in server:
        server = server.split("=", 1)[1].strip()
    host = server.rsplit(":", 1)[0] if ":" in server else server
    return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def disable_system_proxy(logger) -> bool:
    if winreg is None:
        logger.error("当前平台不支持读写系统代理设置。")
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, INTERNET_SETTINGS_KEY, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
            winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, "")
        _notify_proxy_settings_changed(logger)
        return True
    except OSError as exc:
        logger.error("关闭系统代理失败: %s", exc)
        return False


PROXY_ENV_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY")
_TUN_ADAPTER_RE = re.compile(
    r"(?i)(\btun\b|wintun|wireguard|openvpn|tap|clash|mihomo|\bvpn\b)"
)


def clear_proxy_environment(logger) -> list[str]:
    """Remove proxy variables from this process (urllib reads them first)."""
    removed: list[str] = []
    for name in list(os.environ):
        if name.upper() in PROXY_ENV_NAMES:
            os.environ.pop(name, None)
            removed.append(name)
    if removed:
        logger.info("已移除进程环境中的代理变量: %s", ", ".join(removed))
    return removed


def clear_proxy_settings(logger) -> bool:
    """Turn the system proxy off so traffic goes direct again.

    Targets the classic failure where a local proxy tool died but Windows
    still points every request at a dead port. Only the Windows switch is
    touched, never the proxy tool's own configuration.
    """
    global _last_proxy_cleanup_time

    env_removed = clear_proxy_environment(logger)
    if winreg is None:
        return bool(env_removed)
    settings = get_system_proxy_settings()
    if not settings.get("ProxyEnable") and not settings.get("AutoConfigURL"):
        if env_removed:
            return True
        logger.info("当前未启用系统代理，无需清理。")
        return False

    now = time.time()
    if now - _last_proxy_cleanup_time < PROXY_CLEANUP_COOLDOWN:
        logger.warning("⏳ 距上次代理清理不足 %d 秒，本次跳过。", PROXY_CLEANUP_COOLDOWN)
        return False
    _last_proxy_cleanup_time = now

    proxy_server = settings.get("ProxyServer")
    logger.warning(
        "检测到系统代理已启用：ProxyEnable=%s，ProxyServer=%s，AutoConfigURL=%s",
        settings.get("ProxyEnable"),
        proxy_server or "(无)",
        settings.get("AutoConfigURL") or "(无)",
    )
    if proxy_server and not is_local_proxy(proxy_server):
        logger.warning("注意：代理服务器并非指向本机，仍按配置清理。")
    logger.debug("原始代理设置备份: %s", json.dumps(settings, ensure_ascii=False))

    if disable_system_proxy(logger):
        logger.info("✓ 已清理系统代理设置（ProxyEnable=0，PAC 已清空），流量改为直连。")
        return True
    return False


def network_diagnostics(logger) -> dict[str, Any]:
    """Log a broad snapshot that makes proxy/TUN/multi-route faults visible.

    Unlike the routing code, this deliberately includes virtual and TUN
    adapters: a stale Clash/Mihomo TUN adapter can break TLS while DNS and
    ICMP still work, and the normal physical-adapter query filters it out.
    """
    result: dict[str, Any] = {
        "adapters": [], "tun_adapters": [], "default_routes": [], "listeners": [],
    }
    env_proxy = {
        name: value for name, value in os.environ.items()
        if name.upper() in PROXY_ENV_NAMES
    }
    logger.info(
        "诊断快照：环境代理变量=%s",
        ", ".join(f"{name}={value}" for name, value in env_proxy.items()) if env_proxy else "无",
    )

    adapter_script = (
        "Get-NetAdapter | ForEach-Object { "
        "$ip = Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$gw = Get-NetRoute -InterfaceIndex $_.ifIndex -DestinationPrefix '0.0.0.0/0' "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "[pscustomobject]@{ Name = $_.Name; Description = $_.InterfaceDescription; "
        "Status = $_.Status; MediaType = $_.MediaType; IP = $ip.IPAddress; Gateway = $gw.NextHop } "
        "} | ConvertTo-Json -Compress -Depth 3"
    )
    completed = _run(["powershell", "-NoProfile", "-Command", adapter_script], logger, 20)
    raw = (completed.stdout or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            adapters = parsed if isinstance(parsed, list) else [parsed]
            result["adapters"] = adapters
            for item in adapters:
                description = str(item.get("Description") or "")
                name = str(item.get("Name") or "")
                logger.info(
                    "诊断：网卡 %s | %s | %s | %s | IP=%s | 网关=%s",
                    name, description, item.get("Status"), item.get("MediaType"),
                    item.get("IP"), item.get("Gateway"),
                )
                if _TUN_ADAPTER_RE.search(f"{name} {description}"):
                    result["tun_adapters"].append(name)
            if result["tun_adapters"]:
                logger.warning(
                    "诊断：检测到 VPN/TUN 虚拟网卡: %s；若断网请退出 Clash/Mihomo "
                    "并关闭 TUN/系统代理后再试。",
                    ", ".join(result["tun_adapters"]),
                )
        except (TypeError, ValueError) as exc:
            logger.warning("诊断：解析网卡列表失败: %s", exc)
    else:
        logger.warning("诊断：未能获取网卡列表 (返回码: %s)", completed.returncode)

    route_script = (
        "Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
        "ForEach-Object { $a = Get-NetAdapter -InterfaceIndex $_.ifIndex "
        "-ErrorAction SilentlyContinue; [pscustomobject]@{ Interface = $a.Name; "
        "Description = $a.InterfaceDescription; NextHop = $_.NextHop; "
        "RouteMetric = $_.RouteMetric; InterfaceMetric = $_.InterfaceMetric } } | "
        "ConvertTo-Json -Compress"
    )
    completed = _run(["powershell", "-NoProfile", "-Command", route_script], logger, 20)
    raw = (completed.stdout or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            routes = parsed if isinstance(parsed, list) else [parsed]
            result["default_routes"] = routes
            for item in routes:
                logger.info(
                    "诊断：默认路由 接口=%s 网关=%s 路由跃点=%s 接口跃点=%s",
                    item.get("Interface"), item.get("NextHop"),
                    item.get("RouteMetric"), item.get("InterfaceMetric"),
                )
        except (TypeError, ValueError) as exc:
            logger.warning("诊断：解析默认路由失败: %s", exc)

    try:
        completed = _run(["netsh", "winhttp", "show", "proxy"], logger, 10)
        output = (completed.stdout or completed.stderr or "").strip()
        logger.info("诊断：WinHTTP 代理: %s", output.replace("\r\n", " | ") or "(无输出)")
    except Exception as exc:  # noqa: BLE001 - diagnostics must never abort recovery
        logger.debug("诊断：读取 WinHTTP 代理失败: %s", exc)

    listener_script = (
        "$ports = 7890,7891,1080,10808,10809,2080,8888; "
        "Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue | "
        "Where-Object { $ports -contains $_.LocalPort } | ForEach-Object { "
        "$p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; "
        "[pscustomobject]@{ Address = $_.LocalAddress; Port = $_.LocalPort; "
        "PID = $_.OwningProcess; Process = $p.ProcessName } } | ConvertTo-Json -Compress"
    )
    completed = _run(["powershell", "-NoProfile", "-Command", listener_script], logger, 15)
    raw = (completed.stdout or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            listeners = parsed if isinstance(parsed, list) else [parsed]
            result["listeners"] = listeners
            for item in listeners:
                logger.info(
                    "诊断：本地代理端口 %s:%s 监听进程=%s (PID %s)",
                    item.get("Address"), item.get("Port"), item.get("Process"), item.get("PID"),
                )
        except (TypeError, ValueError):
            pass
    return result


def get_proxy_tun_adapters(logger) -> list[dict[str, Any]]:
    """Adapters created by local proxy tools (Clash Cfw/Mihomo/Meta)."""
    script = (
        "Get-NetAdapter | Where-Object { $_.Name -match "
        "'(?i)cfw-tap|clash|mihomo|meta|wintun' } | ForEach-Object { "
        "$route = Get-NetRoute -InterfaceIndex $_.ifIndex "
        "-DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
        "Select-Object -First 1; [pscustomobject]@{ Name = $_.Name; "
        "Description = $_.InterfaceDescription; Status = $_.Status; "
        "InterfaceIndex = $_.ifIndex; HasDefaultRoute = [bool]$route } } | "
        "ConvertTo-Json -Compress"
    )
    completed = _run(["powershell", "-NoProfile", "-Command", script], logger, 15)
    raw = (completed.stdout or "").strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.debug("解析代理 TUN 网卡失败: %s", exc)
        return []
    return parsed if isinstance(parsed, list) else [parsed]


def disable_proxy_tun_adapters(logger) -> list[str]:
    """Disable active proxy TUN/TAP adapters so traffic falls back to direct.

    Called only when a local proxy was just cleaned and HTTP still fails.
    Normal VPN products (WireGuard/OpenVPN) are not matched unless they use
    the proxy-specific adapter names above.
    """
    disabled: list[str] = []
    for item in get_proxy_tun_adapters(logger):
        status = str(item.get("Status") or "")
        if status.lower() in ("disconnected", "disabled") and not item.get("HasDefaultRoute"):
            continue
        try:
            index = int(item.get("InterfaceIndex"))
        except (TypeError, ValueError):
            continue
        name = str(item.get("Name") or "?")
        description = str(item.get("Description") or "")
        logger.warning(
            "检测到代理 TUN/TAP 网卡 %s (%s, %s)，自动禁用以恢复直连。",
            name, description, status,
        )
        completed = _run(
            ["powershell", "-NoProfile", "-Command",
             f"Disable-NetAdapter -InterfaceIndex {index} -Confirm:$false"],
            logger, 15,
        )
        if completed.returncode == 0:
            logger.info("✓ 已自动禁用代理 TUN/TAP 网卡: %s", name)
            disabled.append(name)
        else:
            logger.warning("禁用代理 TUN/TAP 网卡 %s 失败 (返回码: %s)",
                name, completed.returncode)
    return disabled


# --------------------------------------------------------------------- DNS


def check_dns_resolution(logger, hosts: Iterable[str]) -> list[str]:
    failed: list[str] = []
    for host in hosts:
        if not host:
            continue
        try:
            socket.gethostbyname(host)
            logger.debug("DNS 解析成功: %s", host)
        except Exception as exc:  # noqa: BLE001
            logger.debug("DNS 解析失败: %s, %s", host, exc)
            failed.append(host)
    return failed


def get_up_interface_names(logger) -> list[str]:
    """Physical adapters that are currently Up, virtual ones excluded."""
    try:
        completed = _run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and "
                "$_.InterfaceDescription -notmatch 'VMware|Hyper-V|Virtual|Loopback' }"
                ").Name",
            ],
            logger,
            15,
        )
        return [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    except Exception as exc:  # noqa: BLE001
        logger.debug("获取网卡列表失败: %s", exc)
        return []


def flush_dns_cache(logger) -> bool:
    try:
        completed = _run(["ipconfig", "/flushdns"], logger, 15)
        if completed.returncode == 0:
            logger.info("✓ 已清空 DNS 解析缓存")
            return True
        logger.warning("清空 DNS 缓存返回码非 0: %s", completed.returncode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清空 DNS 缓存失败: %s", exc)
    return False


def reset_interface_dns(logger, interface_names: Iterable[str]) -> bool:
    done = False
    for name in interface_names:
        if not name:
            continue
        try:
            completed = _run(
                ["netsh", "interface", "ipv4", "set", "dnsservers", f"name={name}", "source=dhcp"],
                logger,
                15,
            )
            if completed.returncode == 0:
                logger.info("✓ 已将网卡 '%s' 的 DNS 重置为自动获取", name)
                done = True
            else:
                logger.debug("重置网卡 '%s' DNS 返回码: %s", name, completed.returncode)
        except Exception as exc:  # noqa: BLE001
            logger.debug("重置网卡 '%s' DNS 失败: %s", name, exc)
    return done


def repair_dns(logger, interface_names: Iterable[str]) -> bool:
    """Flush the resolver cache and hand DNS back to DHCP."""
    logger.warning("⚠ 检测到 DNS 解析故障，尝试自动修复…")
    repaired = flush_dns_cache(logger)
    time.sleep(1)
    if reset_interface_dns(logger, interface_names):
        repaired = True
    if repaired:
        time.sleep(2)
    return repaired


# ------------------------------------------------- wired / wireless link state

VIRTUAL_ADAPTER_PATTERN = "VMware|Hyper-V|Virtual|Loopback|TAP|TUN|WSL|Bluetooth"


def get_physical_adapters(logger) -> list[dict[str, str]]:
    """Physical adapters with status, IPv4 address and default gateway.

    Virtual adapters are excluded: they are always ``Up`` and would make an
    outage look healthy. ``MediaType`` tells wired (802.3) from wireless
    (Native 802.11) so recovery can prefer the cable.
    """
    script = (
        "Get-NetAdapter | Where-Object { $_.Status -ne 'Not Present' -and "
        f"$_.InterfaceDescription -notmatch '{VIRTUAL_ADAPTER_PATTERN}' }} | "
        "ForEach-Object { "
        "$ip = Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "$gw = Get-NetRoute -InterfaceIndex $_.ifIndex -DestinationPrefix '0.0.0.0/0' "
        "-ErrorAction SilentlyContinue | Select-Object -First 1; "
        "[pscustomobject]@{ "
        "Name = $_.Name; Status = $_.Status; MediaType = $_.MediaType; "
        "MediaConnectState = $_.MediaConnectState; "
        "IP = $ip.IPAddress; Gateway = $gw.NextHop } "
        "} | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        completed = _run(["powershell", "-NoProfile", "-Command", script], logger, 20)
        raw = (completed.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        return [item for item in items if isinstance(item, dict)]
    except Exception as exc:  # noqa: BLE001
        logger.debug("获取物理网卡信息失败: %s", exc)
        return []


def is_apipa(address: str | None) -> bool:
    """``169.254.x.x`` means DHCP never answered and Windows self-assigned."""
    return bool(address) and str(address).startswith("169.254.")


def is_wired(adapter: dict) -> bool:
    """True for Ethernet adapters (802.3), False for Wi-Fi (Native 802.11)."""
    media = str(adapter.get("MediaType") or "")
    name = str(adapter.get("Name") or "").casefold()
    if "802.11" in media:
        return False
    if media:
        return "802.3" in media
    # MediaType missing: fall back to the usual WLAN naming.
    return not any(word in name for word in ("wlan", "wi-fi", "wifi", "无线"))


def is_link_healthy(adapter: dict) -> bool:
    """Up + a real IPv4 lease (not APIPA) + a default gateway."""
    if str(adapter.get("Status") or "").casefold() != "up":
        return False
    address = adapter.get("IP")
    return bool(address) and not is_apipa(address) and bool(adapter.get("Gateway"))


# Link states that mean "there is no cable/carrier at all", so DHCP cannot
# possibly succeed. Marked separately from "up but no lease" because renewing a
# lease on an unplugged cable only burns the recovery budget.
_MEDIA_DOWN_STATUSES = {
    "disconnected", "disabled", "not present",
    "已断开连接", "已禁用", "媒体已断开连接", "未连接", "已拔出", "硬件未连接",
}


def is_wired_media_down(adapter: dict) -> bool:
    """True when a wired adapter has no carrier, so lease repair is pointless."""
    status = str(adapter.get("Status") or "").strip().casefold()
    if status in _MEDIA_DOWN_STATUSES:
        return True
    return str(adapter.get("MediaConnectState") or "").strip().casefold() == "disconnected"


def has_admin_privileges() -> bool:
    """Whether this process can disable/enable adapters."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001 - non-Windows or restricted token
        return False


def disable_adapter_power_saving(logger, adapter_name: str | None = None) -> bool:
    """Uncheck "Allow the computer to turn off this device to save power".

    Uses ``Disable-NetAdapterPowerManagement`` (the same switch as the Device
    Manager checkbox), so it needs administrator rights and persists across
    reboots. The adapter name is passed via the environment, never spliced
    into the script text.
    """
    import main as guard

    if not has_admin_privileges():
        logger.warning(
            "关闭网卡节能需要管理员权限；请以管理员身份运行，"
            "或运行 install_admin_task.bat 安装管理员自启任务。"
        )
        return False
    if adapter_name and guard.has_unsafe_name_chars(adapter_name):
        logger.warning("跳过名称含控制字符的网卡节能设置")
        return False
    # 不按 InterfaceDescription 过滤：真实网卡命名五花八门
    # （Realtek PCIe FE / Intel I211 Gigabit Network Connection /
    #  NVIDIA nForce Networking Controller 等都不含 Wi-Fi/Ethernet/GbE 字样），
    # 靠名称匹配总会漏。Get-NetAdapter -Physical 本身已排除虚拟网卡。
    script = (
        '$ErrorActionPreference = "Stop"; '
        "try { "
        "  if ($env:NG_ADAPTER_NAME) { "
        "    $targets = @(Get-NetAdapter -Name $env:NG_ADAPTER_NAME -Physical -ErrorAction Stop) "
        "  } else { "
        "    $targets = @(Get-NetAdapter -Physical -ErrorAction Stop) "
        "  } "
        "  if (-not $targets -or $targets.Count -eq 0) { Write-Output 'NO_ADAPTER'; exit 0 } "
        "  foreach ($item in $targets) { "
        "    try { "
        "      Disable-NetAdapterPowerManagement -Name $item.Name -Confirm:$false -ErrorAction Stop; "
        '      Write-Output ("OK:" + $item.Name) '
        "    } catch { "
        '      Write-Output ("ERROR:" + $item.Name + ":" + $_.Exception.Message) '
        "    } "
        "  } "
        "} catch { "
        '  Write-Output ("ERROR:" + $_.Exception.Message) '
        "}"
    )
    environment = dict(os.environ)
    environment["NG_ADAPTER_NAME"] = adapter_name or ""
    logger.info("关闭网卡节能（取消“允许计算机关闭此设备以节约电源”）…")
    completed = _run(["powershell", "-NoProfile", "-Command", script], logger, 40, env=environment)
    lines = [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]
    ok_names = [line[3:] for line in lines if line.startswith("OK:")]
    errors = [line[6:] for line in lines if line.startswith("ERROR:")]
    if "NO_ADAPTER" in lines:
        logger.debug("未找到可设置节能选项的网卡")
        return False
    if ok_names:
        logger.info("✓ 已关闭网卡节能: %s", "、".join(ok_names))
    for error in errors:
        logger.warning("关闭网卡节能失败: %s", error)
    return bool(ok_names) and not errors


def renew_dhcp(logger, interface_name: str, reason: list[str] | None = None) -> bool:
    """Release/renew the lease so an APIPA address can be replaced.

    This is the repair for "cable is plugged in but there is no IPv4
    address": DNS resets cannot fix a missing lease.

    ``reason`` receives ``ok`` / ``static`` / ``nomedia`` / ``failed`` so the
    caller can tell "retrying is pointless" from "the lease attempt failed".
    """
    def _mark(tag: str) -> None:
        if reason is not None:
            reason.append(tag)

    if not interface_name:
        return False
    logger.warning("⚠ 对网卡 '%s' 执行 DHCP 续约…", interface_name)
    _run(["ipconfig", "/release", interface_name], logger, 20)
    time.sleep(1)
    completed = _run(["ipconfig", "/renew", interface_name], logger, 40)
    output = f"{completed.stdout or ''}\n{completed.stderr or ''}".casefold()
    # A statically addressed adapter answers "DHCP is not enabled". Resetting it
    # afterwards cannot help either, so report it instead of retrying blindly.
    if any(
        marker in output
        for marker in (
            "没有为 dhcp 启用",
            "未启用 dhcp",
            "not enabled for dhcp",
            "dhcp is not enabled",
            "does not have dhcp enabled",
        )
    ):
        _mark("static")
        logger.warning(
            "网卡 '%s' 使用静态 IP（未启用 DHCP），续约无法恢复；请检查网线、静态地址与网关配置。",
            interface_name,
        )
        return False
    if any(
        marker in output
        for marker in ("已断开媒体连接", "media disconnected", "网络电缆被拔出", "media state")
    ):
        _mark("nomedia")
        logger.warning(
            "网卡 '%s' 没有链路（网线未插或网卡被禁用），续约无法执行，跳过该网卡的后续重置。",
            interface_name,
        )
        return False
    if completed.returncode == 0:
        _mark("ok")
        logger.info("✓ 网卡 '%s' DHCP 续约命令已完成", interface_name)
        return True
    _mark("failed")
    logger.warning("网卡 '%s' DHCP 续约返回码: %s", interface_name, completed.returncode)
    return False


def _reset_named_adapter(logger, adapter_name: str) -> bool:
    """Disable/enable one named adapter, verifying the state afterwards.

    The adapter name is passed through an environment variable and read inside
    PowerShell, never spliced into the script text: adapter names are local
    strings that may contain quotes or other PowerShell syntax.
    """
    import main as guard

    if not adapter_name or guard.has_unsafe_name_chars(adapter_name):
        logger.warning("跳过名称含控制字符的网卡重置")
        return False
    script = (
        '$ErrorActionPreference = "Stop"; '
        "try { "
        '  $adapter = Get-NetAdapter -Name $env:NG_ADAPTER_NAME -ErrorAction Stop; '
        '  if ($adapter.Status -eq "Disabled") { '
        "    Enable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "  } else { "
        "    Disable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "    Start-Sleep -Seconds 3; "
        "    Enable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "  } "
        "  Start-Sleep -Seconds 3; "
        "  $now = Get-NetAdapter -Name $adapter.Name; "
        '  if ($now.Status -eq "Up") { Write-Output "OK:$($adapter.Name)" } '
        '  else { Write-Output "ENABLE_FAILED:STATUS=$($now.Status)" } '
        "} catch { "
        '  if ($_.Exception.Message -match "拒绝访问|Access is denied|Access Denied|PermissionDenied|Error 5") { '
        "    Write-Output 'ACCESS_DENIED' "
        "  } else { "
        '    Write-Output ("ERROR:" + $_.Exception.Message) '
        "  } "
        "}"
    )
    environment = dict(os.environ)
    environment["NG_ADAPTER_NAME"] = adapter_name
    try:
        completed = _run(["powershell", "-NoProfile", "-Command", script], logger, 25,
                         env=environment)
        lines = (completed.stdout or "").strip().splitlines()
        last = lines[-1] if lines else ""
        if last.startswith("OK:"):
            logger.info("✓ 网卡 '%s' 已重置（状态确认为 Up）", last[3:])
            time.sleep(3)
            return True
        if last == "ACCESS_DENIED":
            logger.error("⛔ 网卡重置被拒绝：需要管理员权限。")
        elif last.startswith("ENABLE_FAILED"):
            logger.warning("网卡启用未达预期: %s", last)
        elif last.startswith("ERROR:"):
            logger.warning("网卡重置脚本错误: %s", last)
        else:
            logger.warning("网卡重置结果未知: %r", last)
    except Exception as exc:  # noqa: BLE001
        logger.warning("网卡 '%s' 重置失败: %s", adapter_name, exc)
    return False


def has_healthy_wired_link(logger) -> bool:
    """True when a wired adapter already holds a usable lease.

    Read-only probe: used to decide whether the wireless path may be skipped.
    Reconnecting Wi-Fi while the cable is working can steal the default route
    and briefly interrupt a perfectly good connection.
    """
    adapters = get_physical_adapters(logger)
    return any(is_wired(item) and is_link_healthy(item) for item in adapters)


def repair_wired_links(logger, allow_reset: bool = False,
                       adapters: list[dict] | None = None) -> bool:
    """Repair wired adapters: renew the lease first, reset the adapter last.

    Returns ``True`` when a repair action was attempted and the adapter now
    holds a usable lease, so the caller can re-test connectivity.
    """
    if adapters is None:
        adapters = get_physical_adapters(logger)
    wired = [item for item in adapters if is_wired(item)]
    if not wired:
        logger.debug("未检测到有线网卡，跳过有线修复。")
        return False

    unhealthy = [item for item in wired if not is_link_healthy(item)]
    if not unhealthy:
        logger.info("有线连接正常（已获得有效 IP 与网关）。")
        return False

    # Split "no carrier" from "carrier but no lease": a macap-free cable cannot
    # answer DHCP, and resetting it needs admin rights for nothing.
    media_down = [item for item in unhealthy if is_wired_media_down(item)]
    repairable = [item for item in unhealthy if not is_wired_media_down(item)]
    for adapter in media_down:
        logger.info(
            "有线网卡 '%s' 媒体未连接（状态=%s），跳过续约与重置。",
            adapter.get("Name") or "?",
            adapter.get("Status") or "?",
        )
    if not repairable:
        return False

    for adapter in repairable:
        name = str(adapter.get("Name") or "")
        if not name:
            continue
        logger.warning(
            "有线网卡 '%s' 异常：状态=%s，IP=%s，网关=%s%s",
            name,
            adapter.get("Status") or "?",
            adapter.get("IP") or "无",
            adapter.get("Gateway") or "无",
            "（DHCP 未响应，已回退 APIPA）" if is_apipa(adapter.get("IP")) else "",
        )
        cause: list[str] = []
        renewed = renew_dhcp(logger, name, cause)
        if renewed:
            refreshed = get_physical_adapters(logger)
            mine = next((x for x in refreshed if x.get("Name") == name), None)
            if mine and is_link_healthy(mine):
                logger.info("✓ 有线网卡 '%s' 已恢复有效租约。", name)
                return True
        elif cause and cause[-1] in ("static", "nomedia"):
            # 静态 IP / 没有链路：重置也治不好，不再浪费一次必然失败的提权。
            continue
        if allow_reset:
            if not has_admin_privileges():
                logger.warning(
                    "需要管理员权限才能重置有线网卡 '%s'，已跳过；可运行 install_admin_task.bat 后重启守护。",
                    name,
                )
                continue
            logger.warning("DHCP 续约未能恢复 '%s'，尝试重置该网卡…", name)
            if _reset_named_adapter(logger, name):
                renew_dhcp(logger, name)
                refreshed = get_physical_adapters(logger)
                mine = next((x for x in refreshed if x.get("Name") == name), None)
                if mine and is_link_healthy(mine):
                    logger.info("✓ 有线网卡 '%s' 重置后已恢复。", name)
                    return True
    return False


# ------------------------------------------------------------- wireless radio

# "Software radio off" (飞行模式 / Wi-Fi 开关被关 / 驱动进入低功耗状态) is invisible
# to a plain reconnect: ``netsh wlan connect`` answers 0x80342002 ("the wireless
# LAN interface is powered off") and every candidate fails while the hardware
# switch still reads On. The WinRT radio API works from an ordinary non-admin
# process, so the outage is repairable without elevation.
_RADIO_PS_PRELUDE = r"""$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  if (-not $netTask.Wait(8000)) { throw 'WINRT_TIMEOUT' }
  $netTask.Result
}
[Windows.Devices.Radios.Radio, Windows.System.Devices, ContentType = WindowsRuntime] | Out-Null
$radioList = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
$wifiRadios = @($radioList | Where-Object { $_.Kind -eq 'WiFi' })
if ($wifiRadios.Count -eq 0) { Write-Output 'NO_WIFI_RADIO'; exit 0 }
"""

_RADIO_STATE_BODY = (
    "foreach ($radio in $wifiRadios) { Write-Output ('STATE|' + $radio.State) }"
)

_RADIO_ENABLE_BODY = """foreach ($radio in $wifiRadios) {
  if ($radio.State -ne 'On') {
    $access = Await ($radio.SetStateAsync([Windows.Devices.Radios.RadioState]::On)) ([Windows.Devices.Radios.RadioAccessStatus])
    Write-Output ('SET|' + $access)
  }
}
Start-Sleep -Milliseconds 800
$afterRadios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
foreach ($radio in @($afterRadios | Where-Object { $_.Kind -eq 'WiFi' })) { Write-Output ('AFTER|' + $radio.State) }
"""

# A failed probe is cached: a desktop without a Wi-Fi radio must not spawn a
# PowerShell call on every recovery cycle. A readable state is never cached
# because the radio can be toggled outside this program.
_RADIO_PROBE_TTL = 300.0
_radio_cache: dict[str, Any] = {"state": None, "at": 0.0}


def _radio_values(text: str, prefix: str) -> list[str]:
    values: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line.upper().startswith(prefix.upper()):
            values.append(line.split("|", 1)[-1].strip())
    return values


def wifi_radio_state(logger) -> str | None:
    """Return ``on`` / ``off`` / ``disabled`` / ``absent``, or None when unknown.

    ``disabled`` means Windows or the driver marked the radio unusable (physical
    switch, airplane mode policy); ``off`` is the ordinary software switch.
    """
    cached = _radio_cache.get("state")
    if cached in (None, "absent") and time.time() - float(_radio_cache.get("at") or 0) < _RADIO_PROBE_TTL:
        return cached

    completed = _run(
        ["powershell", "-NoProfile", "-Command", _RADIO_PS_PRELUDE + _RADIO_STATE_BODY],
        logger,
        20,
    )
    text = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    states = [value.casefold() for value in _radio_values(text, "STATE|")]

    result: str | None
    if "NO_WIFI_RADIO" in text:
        result = "absent"
        logger.debug("系统中没有 Wi-Fi 无线电设备。")
    elif not states:
        result = None
        logger.debug("无法读取 Wi-Fi 无线电状态: %s", text.strip()[:200] or "(无输出)")
    elif "disabled" in states:
        result = "disabled"
    elif "off" in states:
        result = "off"
    elif "on" in states:
        result = "on"
    else:
        result = states[0]

    if result in (None, "absent"):
        _radio_cache.update(state=result, at=time.time())
    return result


def enable_wifi_radio(logger) -> bool:
    """Turn the Wi-Fi radio back on. True only when it is confirmed On."""
    logger.warning("⚠ 尝试重新打开 Wi-Fi 无线电…")
    completed = _run(
        ["powershell", "-NoProfile", "-Command", _RADIO_PS_PRELUDE + _RADIO_ENABLE_BODY],
        logger,
        25,
    )
    text = f"{completed.stdout or ''}\n{completed.stderr or ''}"
    if "NO_WIFI_RADIO" in text:
        logger.warning("未找到 Wi-Fi 无线电设备，无法自动打开无线。")
        return False

    denied = [
        value
        for value in _radio_values(text, "SET|")
        if value.casefold().startswith("denied")
    ]
    set_attempts = _radio_values(text, "SET|")
    after = [value.casefold() for value in _radio_values(text, "AFTER|")]
    if after and all(state == "on" for state in after):
        _radio_cache.update(state="on", at=time.time())
        if denied:
            logger.warning("无线电开关曾被系统拒绝（%s），但当前已为开启状态。", ", ".join(denied))
        elif set_attempts:
            logger.info("✓ 已重新打开 Wi-Fi 无线电。")
        else:
            logger.info("✓ Wi-Fi 无线电已处于开启状态。")
        return True
    if denied:
        logger.error(
            "⛔ 系统拒绝打开 Wi-Fi 无线电（%s）：请检查飞行模式、物理开关或组策略。",
            ", ".join(denied),
        )
    elif after:
        logger.warning("Wi-Fi 无线电仍处于关闭状态（%s），可能需要手动打开。", ", ".join(after))
    else:
        logger.warning("无法确认 Wi-Fi 无线电状态，继续尝试重连。")
    return False


# ------------------------------------------------------------ adapter reset


def reset_wifi_adapter(logger) -> bool:
    """Disable/enable the Wi-Fi adapter, the only recovery without a reboot.

    Guarded by a cooldown and a ``wlansvc`` check: toggling during a WLAN
    service crash can leave the adapter stuck Disabled (CM_PROB_DISABLED).
    """
    global _last_adapter_reset_time

    now = time.time()
    if now - _last_adapter_reset_time < ADAPTER_RESET_COOLDOWN:
        logger.warning(
            "⏳ 距上次网卡重置不足 %d 秒，跳过本次硬件重置。", ADAPTER_RESET_COOLDOWN
        )
        return False
    _last_adapter_reset_time = now

    try:
        service = _run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Service wlansvc | Select-Object -ExpandProperty Status"],
            logger,
            10,
        )
        service_running = "Running" in (service.stdout or "")
    except Exception:  # noqa: BLE001
        service_running = True
    if not service_running:
        logger.error("⛔ WLAN AutoConfig 服务(wlansvc)不可用，跳过网卡重置。请先重启该服务。")
        return False

    logger.warning("⚠ 尝试重置 Wi-Fi 网卡以恢复硬件状态…")
    try:
        _run(["netsh", "wlan", "disconnect"], logger, 5)
    except Exception:  # noqa: BLE001
        pass
    time.sleep(2)

    script = (
        '$ErrorActionPreference = "Stop"; '
        "try { "
        '  $adapter = Get-NetAdapter -Name "*Wi-Fi*","*WLAN*" '
        '    | Where-Object { $_.Status -in @("Up","Disabled","Disconnected") } '
        "    | Select-Object -First 1; "
        "  if (-not $adapter) { Write-Output 'NO_ADAPTER'; exit 0 } "
        '  if ($adapter.Status -eq "Disabled") { '
        "    Enable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "    Start-Sleep -Seconds 3; "
        "    $enabled = Get-NetAdapter -Name $adapter.Name; "
        '    if ($enabled.Status -eq "Up") { Write-Output "OK:$($adapter.Name)" } '
        '    else { Write-Output "ENABLE_FAILED:STATUS=$($enabled.Status)"; exit 0 } '
        "  } else { "
        "    Disable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "    Start-Sleep -Seconds 3; "
        "    $disabled = Get-NetAdapter -Name $adapter.Name; "
        '    if ($disabled.Status -ne "Disabled") { '
        '      Write-Output "DISABLE_FAILED:STATUS=$($disabled.Status)"; exit 0 '
        "    } "
        "    Enable-NetAdapter -Name $adapter.Name -Confirm:$false; "
        "    Start-Sleep -Seconds 3; "
        "    $enabled = Get-NetAdapter -Name $adapter.Name; "
        '    if ($enabled.Status -eq "Up") { Write-Output "OK:$($adapter.Name)" } '
        '    else { Write-Output "ENABLE_FAILED:STATUS=$($enabled.Status)"; exit 0 } '
        "  } "
        "} catch { "
        '  if ($_.Exception.Message -match "拒绝访问|Access is denied|Access Denied|PermissionDenied|Error 5") { '
        "    Write-Output 'ACCESS_DENIED' "
        "  } else { "
        '    Write-Output ("ERROR:" + $_.Exception.Message) '
        "  } "
        "  exit 1 "
        "}"
    )

    try:
        completed = _run(["powershell", "-NoProfile", "-Command", script], logger, 25)
        lines = (completed.stdout or "").strip().splitlines()
        last = lines[-1] if lines else ""
        if last.startswith("OK:"):
            logger.info("✓ Wi-Fi 网卡 '%s' 已重置（状态确认为 Up）", last[3:])
            time.sleep(5)
            return True
        if last == "NO_ADAPTER":
            logger.warning("未找到可重置的 Wi-Fi 网卡")
        elif last == "ACCESS_DENIED":
            logger.error(
                "⛔ 网卡重置被拒绝：当前无管理员权限。请以管理员身份运行，否则无法禁用/启用网卡。"
            )
        elif last.startswith(("DISABLE_FAILED", "ENABLE_FAILED")):
            logger.warning("网卡重置未达预期状态: %s", last)
        elif last.startswith("ERROR:"):
            logger.warning("网卡重置脚本错误: %s", last)
        else:
            logger.warning("网卡重置结果未知: %r (返回码: %s)", last, completed.returncode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Wi-Fi 网卡重置失败: %s", exc)
    return False


# ------------------------------------------------------ single instance lock

# Handles must outlive the call, otherwise the mutex is released immediately.
_single_instance_handles: list = []
# Names already owned by this process: a second call must stay True (the same
# Windows mutex is not re-entrant across CreateMutexW calls).
_single_instance_names: set[str] = set()

_ERROR_ALREADY_EXISTS = 183


def acquire_single_instance(name: str) -> bool:
    """Take a per-session named lock; ``False`` if another process holds it.

    A named mutex is stronger than a PID file: the kernel releases it when the
    owning process dies, so a crash never leaves a stale lock that blocks the
    next start. Scope is the logon session (``Local\\``), which is what we want
    here — one guard per user session. Calling it twice with the same name in
    one process is idempotent and returns ``True``.
    """
    if name in _single_instance_names:
        return True
    if sys.platform != "win32":  # pragma: no cover - this app is Windows-only
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    handle = kernel32.CreateMutexW(None, True, f"Local\\NetworkGuard.{name}")
    if not handle:
        return False
    if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return False
    _single_instance_handles.append(handle)
    _single_instance_names.add(name)
    return True


def release_single_instance() -> None:
    """Release every lock this process holds. Safe to call twice."""
    global _single_instance_handles
    _single_instance_names.clear()
    if sys.platform != "win32":  # pragma: no cover
        return
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    while _single_instance_handles:
        handle = _single_instance_handles.pop()
        try:
            kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------- PID and crash state


def write_pid_file(pid_file: Path) -> None:
    import os

    try:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError as exc:
        print(f"警告: 无法写入 PID 文件 {pid_file}: {exc}", file=sys.stderr)


def remove_pid_file(pid_file: Path) -> None:
    try:
        if pid_file.exists():
            pid_file.unlink()
    except OSError:
        pass


def remove_owned_pid_file(pid_file: Path, pid: int) -> None:
    try:
        if pid_file.read_text(encoding="utf-8").strip() == str(pid):
            pid_file.unlink()
    except OSError:
        pass


@contextmanager
def monitor_session(logger, pid_file: Path, log_file: Path, keep_awake: bool,
                    log_offset: int | None = None):
    """Bookkeeping for GUI/background workers, including orderly cleanup."""
    import os
    import signal

    check_previous_crash(pid_file, logger, log_file, log_offset)
    write_pid_file(pid_file)
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    reason = "正常退出"
    held = False
    try:
        def handle_signal(signum, frame):
            raise SystemExit(f"收到信号 {signum}")
        for sig in previous:
            signal.signal(sig, handle_signal)
        if keep_awake:
            held = prevent_sleep(logger)
        logger.info("守护会话启动，PID: %s", os.getpid())
        yield
    except BaseException as exc:
        reason = type(exc).__name__
        raise
    finally:
        if held:
            restore_sleep()
        remove_owned_pid_file(pid_file, os.getpid())
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        logger.info("守护会话退出：%s", reason)


def log_size_before_startup(log_file: Path) -> int:
    """Snapshot the log size *before* the current session writes anything.

    Must be called before the log handler is opened. The value lets crash
    replay stop at the end of the previous session, so startup diagnostics
    written by this run are never mistaken for the crash tail.
    """
    try:
        return log_file.stat().st_size if log_file.exists() else 0
    except OSError:
        return 0


def _read_log_tail(path: Path, end: int | None, limit: int) -> list[str]:
    try:
        with path.open("rb") as handle:
            data = handle.read() if end is None else handle.read(max(end, 0))
    except OSError:
        return []
    text = data.decode("utf-8", errors="ignore").strip()
    if not text:
        return []
    return text.splitlines()[-limit:]


def previous_session_tail(log_file: Path, log_offset: int | None, limit: int = 15) -> list[str]:
    """Return the last lines of the *previous* session only.

    When ``log_offset`` is known, only bytes written before this run started
    are considered. If the log rolled over right at startup, the previous
    content now lives in the ``.1`` backup, so fall back to that file.
    """
    if log_offset is None:
        return _read_log_tail(log_file, None, limit)
    lines = _read_log_tail(log_file, log_offset, limit)
    if lines:
        return lines
    return _read_log_tail(log_file.with_name(log_file.name + ".1"), None, limit)


def check_previous_crash(pid_file: Path, logger, log_file: Path | None = None,
                         log_offset: int | None = None) -> bool:
    """Detect a stale PID file and replay the tail of the previous log."""
    if not pid_file.exists():
        return False
    try:
        old_pid = int(pid_file.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        remove_pid_file(pid_file)
        return False

    try:
        SYNCHRONIZE = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, old_pid)
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            logger.warning("发现 PID %s 的旧进程仍在运行，将覆盖 PID 文件继续启动。", old_pid)
            return False
    except Exception:  # noqa: BLE001
        pass

    logger.warning("⚠ 检测到上次运行异常退出！旧 PID: %s（进程已不存在，PID 文件残留）", old_pid)
    if log_file is not None and log_file.exists():
        try:
            tail = previous_session_tail(log_file, log_offset)
            if tail:
                logger.warning("--- 上次会话最后 %d 行（以下行属于上一次运行，不是本次启动）---", len(tail))
                for line in tail:
                    logger.warning("  [上次] %s", line)
                logger.warning("--- 上次会话日志结束 ---")
            else:
                logger.warning("--- 上次会话没有留下可用的日志尾部 ---")
        except Exception:  # noqa: BLE001
            pass
    remove_pid_file(pid_file)
    return True


def register_exit_handler(logger, pid_file: Path, reason: Callable[[], str | None]) -> None:
    """Record why the process ended and always clear the PID file."""

    def _on_exit() -> None:
        try:
            logger.info("程序退出。原因: %s", reason() or "未知原因")
        except Exception:  # noqa: BLE001
            pass
        remove_pid_file(pid_file)

    atexit.register(_on_exit)


def install_signal_handlers(logger, pid_file: Path, set_reason: Callable[[str], None]) -> None:
    """SIGINT/SIGTERM become a logged, orderly exit on Windows consoles."""
    import signal

    def _handler(signum, _frame) -> None:
        set_reason(f"收到信号 {signum}")
        logger.warning("收到信号 %s，正在退出…", signum)
        remove_pid_file(pid_file)
        raise SystemExit(0)

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):  # not main thread / unsupported
                pass


# ------------------------------------------------------------- log bundling

# Where users should send a bundle when they ask for help.
SUPPORT_EMAIL = "1164275580@qq.com"


def collect_log_files(log_file: Path, max_files: int = 20) -> list[Path]:
    """Current log plus rotated backups (``x.log``, ``x.log.1`` ...), newest first.

    Only files whose suffix after the log name is numeric are treated as
    backups, so an unrelated ``x.log.bak`` is ignored.
    """
    directory = log_file.parent
    if not directory.is_dir():
        return []
    stem = log_file.name
    found: list[Path] = []
    for item in directory.iterdir():
        if not item.is_file():
            continue
        if item.name == stem or (
            item.name.startswith(stem + ".") and item.name[len(stem) + 1:].isdigit()
        ):
            found.append(item)
    found.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return found[:max_files]


def proposed_archive_path(log_file: Path, destination: Path | None = None) -> Path:
    """Path the next export would use (timestamp, plus a sequence if taken).

    Lets the UI show the exact archive name before the user clicks export, so
    the instruction can name the file instead of saying "the generated zip".
    """
    from datetime import datetime

    target_dir = destination or log_file.parent
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = target_dir / f"NetworkGuard-logs-{stamp}.zip"
    sequence = 2
    while archive.exists():
        archive = target_dir / f"NetworkGuard-logs-{stamp}-{sequence}.zip"
        sequence += 1
    return archive


def export_logs(log_file: Path, version: str = "", destination: Path | None = None,
                max_files: int = 20, archive_path: Path | None = None) -> Path | None:
    """Bundle recent logs plus a diagnostics sheet into one ZIP.

    Log lines are already redacted when written (SSID / BSSID / MAC / GUID
    become placeholders), so the archive is safe to hand to support. The
    configuration file is deliberately excluded: it holds personal Wi-Fi
    profile names and internal addresses.

    Returns the archive path, or ``None`` when no log file exists yet.
    """
    import platform
    import zipfile
    from datetime import datetime

    files = collect_log_files(log_file, max_files)
    update_files = collect_log_files(log_file.with_name("update.log"), max_files)
    if update_files:
        files = sorted(set(files) | set(update_files),
                       key=lambda path: path.stat().st_mtime, reverse=True)[:max_files]
    if not files:
        return None

    target_dir = destination or log_file.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    # 用调用方预定的路径（UI 已把文件名展示给用户），但绝不静默覆盖已有文件。
    archive = archive_path
    if archive is None or archive.exists():
        archive = proposed_archive_path(log_file, destination)
    archive.parent.mkdir(parents=True, exist_ok=True)

    total_kb = sum(item.stat().st_size for item in files) / 1024
    note = [
        "# Network Guard 日志包",
        "",
        f"生成时间: {datetime.now():%Y-%m-%d %H:%M:%S}",
        f"版本: {version or '未知'}",
        f"操作系统: {platform.system()} {platform.release()}",
        f"Python: {sys.version.split()[0]}",
        f"日志文件数: {len(files)}（合计 {total_kb:.0f} KB，新的在前）",
        "",
        "包含的日志:",
        *(
            f"  - {item.name}  ({item.stat().st_size / 1024:.0f} KB)"
            for item in files
        ),
        "",
        "日志已自动脱敏：SSID、BSSID、网卡物理地址与 GUID 已替换为占位符。",
        "配置文件未打包（可能含个人 Wi-Fi 名称）。",
        "",
        "常见线索:",
        "  - 出现“错误 1220” → WLAN AutoConfig 服务(wlansvc)异常或网卡正在重置",
        "  - 出现“未检测到有线网卡”或 IP 为 169.254.x.x → DHCP 未下发地址",
        "  - 出现“已改用 PowerShell 识别到” → netsh 查询挂起，已自动回退",
        "  - 出现“已有另一个守护实例” → 重复启动被单实例锁拦下",
        "",
        f"反馈问题时请描述现象，并把本压缩包发送至 {SUPPORT_EMAIL}。",
    ]

    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("README.txt", "\n".join(note) + "\n")
        for item in files:
            bundle.write(item, arcname=item.name)
    return archive
