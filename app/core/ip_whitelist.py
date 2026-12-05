import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import ipaddress
import json
import threading
import time
from typing import Any

from fastapi import Request, WebSocket
from sqlalchemy.orm import Session

from app.core.minio_client import load_system_settings_map, save_system_settings
from app.core.timezone import vn_now

IP_WHITELIST_KEYS = (
    "ip_whitelist_enabled",
    "ip_whitelist_allow_localhost",
    "ip_whitelist_entries",
)

# Private / internal proxy hops that may forward CF-Connecting-IP / X-Forwarded-For
_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)

_LOCALHOST_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    # Docker bridge gateway IP range when accessing published ports from localhost on Linux
    ipaddress.ip_network("172.16.0.0/12"),
)


@dataclass
class IpWhitelistState:
    enabled: bool
    allow_localhost: bool
    entries: list[dict[str, str]]
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network]
    loaded_at: float


_cache_lock = threading.Lock()
_cached_state: IpWhitelistState | None = None
_CACHE_TTL_SECONDS = 60.0


def get_cached_ip_whitelist_state() -> IpWhitelistState | None:
    now_mono = time.monotonic()
    with _cache_lock:
        if (
            _cached_state is not None
            and (now_mono - _cached_state.loaded_at) < _CACHE_TTL_SECONDS
        ):
            return _cached_state
    return None

_blocked_lock = threading.Lock()
_recent_blocked: OrderedDict[str, dict[str, Any]] = OrderedDict()
_MAX_BLOCKED_IPS = 50
_NOISY_BLOCKED_PATHS = ("/favicon.ico", "/robots.txt", "/apple-touch-icon.png")

_ws_lock = threading.Lock()
_ws_clients: set[WebSocket] = set()
_ws_loop: asyncio.AbstractEventLoop | None = None


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw:
        return None
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return None
    # Handle IPv4:port or [IPv6]:port if a proxy passes port
    if cleaned.startswith("[") and "]" in cleaned:
        cleaned = cleaned[1 : cleaned.index("]")]
    elif cleaned.count(":") == 1 and "." in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(cleaned)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


def _is_trusted_proxy_ip(raw: str | None) -> bool:
    if not raw:
        return True
    if raw == "testclient":
        return True
    addr = _parse_ip(raw)
    if addr is None:
        return False
    return any(addr in net for net in _TRUSTED_PROXY_NETS)


def _is_tunnel_or_loopback_proxy(addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
    if addr is None:
        return True
    return any(addr in net for net in _LOCALHOST_NETS)


def extract_client_ip(request: Request) -> tuple[str, bool]:
    """Return (client_ip, via_cloudflare) safely honoring proxy headers."""
    peer_host = request.client.host if request.client else ""
    cf_ip_raw = request.headers.get("CF-Connecting-IP") or request.headers.get("cf-connecting-ip")
    xff_raw = request.headers.get("X-Forwarded-For") or request.headers.get("x-forwarded-for")
    xri_raw = request.headers.get("X-Real-IP") or request.headers.get("x-real-ip")

    if _is_trusted_proxy_ip(peer_host):
        xri_addr = _parse_ip(xri_raw)
        # Only trust CF-Connecting-IP when Nginx's immediate peer ($remote_addr -> X-Real-IP)
        # is also an internal tunnel/loopback proxy (not a direct LAN/WAN client spoofing headers)
        if cf_ip_raw and _is_tunnel_or_loopback_proxy(xri_addr):
            cf_addr = _parse_ip(cf_ip_raw)
            if cf_addr is not None:
                return str(cf_addr), True

        if xri_addr is not None and not _is_trusted_proxy_ip(str(xri_addr)):
            return str(xri_addr), False

        if xff_raw:
            for part in xff_raw.split(","):
                addr = _parse_ip(part)
                if addr is not None:
                    return str(addr), False

        if xri_addr is not None:
            return str(xri_addr), False

    peer_addr = _parse_ip(peer_host)
    if peer_addr is not None:
        return str(peer_addr), False
    return peer_host or "", False


def normalize_whitelist_entries(raw_entries: list[dict]) -> tuple[list[dict[str, str]], list[ipaddress.IPv4Network | ipaddress.IPv6Network]]:
    normalized: list[dict[str, str]] = []
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    seen: set[str] = set()

    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        raw_ip = str(item.get("ip", "")).strip()
        note = str(item.get("note", "")).strip()[:200]
        if not raw_ip:
            continue
        try:
            net = ipaddress.ip_network(raw_ip, strict=False)
        except ValueError:
            raise ValueError(f"Địa chỉ IP hoặc dải mạng CIDR không hợp lệ: '{raw_ip}'")

        canonical = (
            str(net.network_address)
            if (isinstance(net, ipaddress.IPv4Network) and net.prefixlen == 32)
            or (isinstance(net, ipaddress.IPv6Network) and net.prefixlen == 128)
            else str(net)
        )
        if canonical in seen:
            continue
        seen.add(canonical)
        normalized.append({"ip": canonical, "note": note})
        networks.append(net)

    return normalized, networks


def load_ip_whitelist_state(db: Session, *, force_refresh: bool = False) -> IpWhitelistState:
    global _cached_state
    now_mono = time.monotonic()
    with _cache_lock:
        if (
            not force_refresh
            and _cached_state is not None
            and (now_mono - _cached_state.loaded_at) < _CACHE_TTL_SECONDS
        ):
            return _cached_state

    cfg = load_system_settings_map(db, IP_WHITELIST_KEYS)
    enabled = cfg.get("ip_whitelist_enabled", "0") == "1"
    allow_localhost = cfg.get("ip_whitelist_allow_localhost", "1") != "0"

    raw_list: list[dict] = []
    raw_json = cfg.get("ip_whitelist_entries", "")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                raw_list = parsed
        except ValueError:
            raw_list = []

    try:
        entries, networks = normalize_whitelist_entries(raw_list)
    except ValueError:
        entries, networks = [], []

    state = IpWhitelistState(
        enabled=enabled,
        allow_localhost=allow_localhost,
        entries=entries,
        networks=networks,
        loaded_at=time.monotonic(),
    )
    with _cache_lock:
        _cached_state = state
    return state


def invalidate_ip_whitelist_cache() -> None:
    global _cached_state
    with _cache_lock:
        _cached_state = None


def save_ip_whitelist_config(
    db: Session,
    *,
    enabled: bool,
    allow_localhost: bool,
    raw_entries: list[dict],
) -> IpWhitelistState:
    entries, _ = normalize_whitelist_entries(raw_entries)
    save_system_settings(
        db,
        {
            "ip_whitelist_enabled": "1" if enabled else "0",
            "ip_whitelist_allow_localhost": "1" if allow_localhost else "0",
            "ip_whitelist_entries": json.dumps(entries, ensure_ascii=False),
        },
    )
    db.flush()
    invalidate_ip_whitelist_cache()
    state = load_ip_whitelist_state(db, force_refresh=True)
    # Automatically remove newly allowed IPs from the recent blocked list
    with _blocked_lock:
        for ip_key in list(_recent_blocked.keys()):
            addr = _parse_ip(ip_key)
            if addr is not None and any(addr in net for net in state.networks):
                _recent_blocked.pop(ip_key, None)
    broadcast_blocked_ips()
    return state


def is_ip_allowed(
    client_ip: str,
    state: IpWhitelistState,
    *,
    via_cloudflare: bool = False,
) -> bool:
    if not state.enabled:
        return True

    addr = _parse_ip(client_ip)
    if addr is None:
        # Never block testclient unless tests explicitly pass forwarded IP headers
        return client_ip == "testclient"

    if state.allow_localhost and not via_cloudflare:
        if any(addr in net for net in _LOCALHOST_NETS):
            return True

    return any(addr in net for net in state.networks)


def get_ipv6_subnet_64(raw_ip: str) -> str:
    addr = _parse_ip(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address):
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return ""


def _is_noisy_subrequest(path: str) -> bool:
    clean = (path or "").split("?", 1)[0]
    if clean in _NOISY_BLOCKED_PATHS:
        return True
    if clean.startswith("/assets/"):
        return True
    return False


def record_blocked_ip(client_ip: str, path: str, method: str, user_agent: str) -> None:
    if _is_noisy_subrequest(path):
        return
    ip_key = (client_ip or "unknown").strip() or "unknown"
    now_iso = vn_now().isoformat()
    with _blocked_lock:
        existing = _recent_blocked.get(ip_key)
        if existing:
            existing["count"] = int(existing.get("count", 1)) + 1
            existing["at"] = now_iso
            existing["path"] = path[:200]
            existing["method"] = method[:16]
            existing["user_agent"] = (user_agent or "")[:160]
            _recent_blocked.move_to_end(ip_key, last=False)
        else:
            _recent_blocked[ip_key] = {
                "ip": ip_key,
                "subnet_64": get_ipv6_subnet_64(ip_key),
                "path": path[:200],
                "method": method[:16],
                "user_agent": (user_agent or "")[:160],
                "at": now_iso,
                "count": 1,
            }
            _recent_blocked.move_to_end(ip_key, last=False)
            while len(_recent_blocked) > _MAX_BLOCKED_IPS:
                _recent_blocked.popitem(last=True)
    broadcast_blocked_ips()


def get_recent_blocked_ips() -> list[dict[str, Any]]:
    with _blocked_lock:
        return [dict(item) for item in _recent_blocked.values()]


def clear_recent_blocked_ips() -> None:
    with _blocked_lock:
        _recent_blocked.clear()
    broadcast_blocked_ips()


def register_blocked_ws(ws: WebSocket, loop: asyncio.AbstractEventLoop) -> None:
    global _ws_loop
    with _ws_lock:
        _ws_clients.add(ws)
        _ws_loop = loop


def unregister_blocked_ws(ws: WebSocket) -> None:
    with _ws_lock:
        _ws_clients.discard(ws)


async def _send_to_all_ws(payload: dict[str, Any]) -> None:
    with _ws_lock:
        clients = list(_ws_clients)
    if not clients:
        return
    stale: list[WebSocket] = []
    for ws in clients:
        try:
            await ws.send_json(payload)
        except Exception:
            stale.append(ws)
    if stale:
        with _ws_lock:
            for ws in stale:
                _ws_clients.discard(ws)


def broadcast_blocked_ips() -> None:
    with _ws_lock:
        if not _ws_clients or _ws_loop is None or _ws_loop.is_closed():
            return
        loop = _ws_loop
    payload = {"type": "blocked_ips", "recent_blocked": get_recent_blocked_ips()}
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    try:
        if running_loop is loop:
            loop.create_task(_send_to_all_ws(payload))
        else:
            asyncio.run_coroutine_threadsafe(_send_to_all_ws(payload), loop)
    except Exception:
        pass
