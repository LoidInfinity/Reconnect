"""Campus/captive portal detection and helpers for the auth button.

Opening a plain HTTP page usually makes the gateway redirect to its login
page. A few well-known connectivity-check URLs are tried in order; the first
redirect (or portal-looking page) wins, with neverssl.com as the fallback.
"""
from __future__ import annotations

from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

CANDIDATES = (
    ("neverssl.com", "http://neverssl.com/"),
    ("Microsoft 连接测试", "http://www.msftconnecttest.com/redirect"),
    ("Google 204", "http://connectivitycheck.gstatic.com/generate_204"),
    ("Apple 热点检测", "http://captive.apple.com/hotspot-detect.html"),
    ("Firefox 检测", "http://detectportal.firefox.com/success.txt"),
)

_KNOWN_CHECK_HOSTS = (
    "neverssl.com",
    "msftconnecttest.com",
    "gstatic.com",
    "captive.apple.com",
    "detectportal.firefox.com",
    # Normal vendor redirects that are not campus portals.
    "microsoft.com",
    "go.microsoft.com",
    "aka.ms",
    "google.com",
    "apple.com",
    "mozilla.org",
    "mozilla.com",
    "firefox.com",
)

_PORTAL_MARKERS = (
    b"login", b"password", b"portal", b"signin", b"auth",
    b"srun", b"drcom", b"eportal", b"radius",
    "登录".encode("utf-8"), "认证".encode("utf-8"), "校园".encode("utf-8"),
    "用户名".encode("utf-8"), "密码".encode("utf-8"),
    "上网".encode("utf-8"), "网关".encode("utf-8"),
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _probe(opener, url: str, timeout: float) -> dict:
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 NetworkGuard-captive"})
    try:
        with opener.open(request, timeout=timeout) as response:
            return {
                "status": getattr(response, "status", 200),
                "location": response.headers.get("Location"),
                "body": response.read(4096),
            }
    except HTTPError as exc:
        if 300 <= exc.code < 400:
            return {"status": exc.code, "location": exc.headers.get("Location"), "body": b""}
        return {"status": exc.code, "location": None, "body": b"", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - offline/DNS failures are normal here
        return {"status": 0, "location": None, "body": b"", "error": str(exc)}


def _is_check_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    lowered = url.lower()
    if any(marker in lowered for marker in ("login", "portal", "auth", "srun", "eportal")):
        return False
    return any(host == known or host.endswith("." + known) for known in _KNOWN_CHECK_HOSTS)


def _looks_like_portal(url: str, body: bytes) -> bool:
    if not body.strip():
        return False
    lowered = body.lower()
    if any(marker in lowered for marker in _PORTAL_MARKERS):
        return True
    if "generate_204" in url:
        return True
    normal = {
        "neverssl": b"neverssl",
        "msftconnecttest": b"microsoft connect test",
        "captive.apple.com": b"success",
        "detectportal.firefox.com": b"success",
    }
    for host, marker in normal.items():
        if host in url and marker not in lowered:
            return True
    return False


def detect_portal(timeout: float = 3.0, probe=None, logger=None):
    """Return ``(url, detected)`` for the best page to open.

    ``probe`` is injectable for tests and must return the dict shape used by
    :func:`_probe`.
    """
    opener = build_opener(_NoRedirect)
    call = probe or (lambda url, seconds: _probe(opener, url, seconds))
    for label, url in CANDIDATES:
        result = call(url, timeout)
        location = result.get("location")
        if logger is not None:
            logger.debug(
                "认证页探测 %s: status=%s location=%s error=%s",
                label, result.get("status"), location, result.get("error") or "",
            )
        if location:
            target = urljoin(url, location)
            if not _is_check_url(target):
                return target, True
        if result.get("status") == 200 and _looks_like_portal(url, result.get("body", b"")):
            return url, True
    if logger is not None:
        logger.info("未发现校园网认证页（%d 个 HTTP 探测地址均无认证跳转）", len(CANDIDATES))
    return CANDIDATES[0][1], False
