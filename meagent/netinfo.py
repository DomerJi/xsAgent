"""
netinfo.py —— 这台电脑在局域网上的地址，以及手机扫码用的服务地址。
只收集本机网卡上的 IPv4，二维码和访问检查都用这份名单，避免随便一个 Host 就能打开服务。
"""
from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import sys


def port() -> str:
    return (os.getenv("PORT") or "8000").strip() or "8000"


def _usable(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (addr.version == 4 and not addr.is_loopback and not addr.is_unspecified
            and not addr.is_multicast and not addr.is_link_local and not addr.is_reserved)


def lan_ips() -> list[str]:
    """局域网 IPv4，默认上网用的那块网卡排在最前。"""
    ordered: list[str] = []

    def add(ip: str) -> None:
        ip = (ip or "").split("%", 1)[0]
        if _usable(ip) and ip not in ordered:
            ordered.append(ip)

    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("1.1.1.1", 80))
        add(sock.getsockname()[0])
        sock.close()
    except OSError:
        pass

    if sys.platform == "win32":
        try:
            out = subprocess.check_output(["ipconfig"], text=True, stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            if "IPv4" in line and ":" in line:
                add(line.rsplit(":", 1)[-1].strip())
    else:
        try:
            out = subprocess.check_output(["ifconfig"], text=True, stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "inet":
                add(parts[1])
    return ordered


def local_names() -> set[str]:
    """本机主机名，手机偶尔会用这个名字访问。"""
    names: set[str] = set()
    try:
        host = socket.gethostname().strip().lower().rstrip(".")
    except OSError:
        host = ""
    if host:
        names.add(host)
        short = host.split(".")[0]
        names.add(short)
        if not host.endswith(".local"):
            names.add(short + ".local")
    return names


def service_urls() -> list[str]:
    p = port()
    return [f"http://{ip}:{p}/" for ip in lan_ips()]


def host_allowed(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h in {"127.0.0.1", "localhost", "[::1]", "::1"}:
        return True
    if h in lan_ips() or h in local_names():
        return True
    return False


def origin_allowed(origin: str) -> bool:
    from urllib.parse import urlsplit
    parts = urlsplit(origin or "")
    if parts.scheme != "http" or parts.username or parts.password or parts.query or parts.fragment:
        return False
    if parts.path not in ("", "/"):
        return False
    got = str(parts.port or 80)
    if got != port():
        return False
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    return host_allowed(host)
