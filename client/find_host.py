#!/usr/bin/env python3
"""Fast parallel SSH host auto-discovery for connect.bat (LAN, hotspot, mDNS, direct cable)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import re
import socket
import subprocess
import sys

DIRECT_CABLE_IP = os.environ.get("SSH_SCREEN_DIRECT_IP", "169.254.88.1").strip()


def _tcp_open(host: str, port: int = 22, timeout: float = 0.9) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolve_ipv4(name: str) -> str | None:
    try:
        infos = socket.getaddrinfo(name, 22, socket.AF_INET, socket.SOCK_STREAM)
        if infos:
            return infos[0][4][0]
    except OSError:
        pass
    return None


def _hotspot_arp_candidates() -> list[str]:
    ips = []
    try:
        kwargs = {
            "stderr": subprocess.DEVNULL,
            "timeout": 2.0,
            "text": True,
            "errors": "ignore",
        }
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        out = subprocess.check_output(["arp", "-a"], **kwargs)
        for line in out.splitlines():
            m = re.match(r"^\s*(192\.168\.137\.(\d+))\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\b", line)
            if m:
                ip, last, mac = m.group(1), int(m.group(2)), m.group(3).lower()
                if last not in (0, 1, 255) and mac != "ff-ff-ff-ff-ff-ff" and ip not in ips:
                    ips.append(ip)
    except Exception:
        pass
    return ips


def _probe_ordered(candidates: list[str], timeout: float = 0.9) -> str | None:
    if not candidates:
        return None
    reachable = set()
    with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as pool:
        futs = {pool.submit(_tcp_open, h, 22, timeout): h for h in candidates}
        for fut in as_completed(futs):
            h = futs[fut]
            try:
                if fut.result():
                    reachable.add(h)
            except Exception:
                pass
    for h in candidates:
        if h in reachable:
            return h
    return None


def find_host(primary: str, ssh_user: str = "", vpn_host: str = "") -> str:
    # Stage 1 (fast <0.7s): probe configured HOST_LAN, direct cable (169.254.88.1),
    # and active Windows Mobile Hotspot clients (192.168.137.x) in parallel without
    # waiting on slow Windows mDNS timeouts.
    fast_list: list[str] = []

    def add_unique(lst: list[str], ip: str | None):
        if ip and ip not in lst:
            lst.append(ip)

    add_unique(fast_list, primary)
    add_unique(fast_list, DIRECT_CABLE_IP)
    for ip in _hotspot_arp_candidates():
        add_unique(fast_list, ip)

    hit = _probe_ordered(fast_list, timeout=0.7)
    if hit:
        return hit

    # Stage 2 (only if fast stage missed): mDNS <user>.local + optional VPN host
    slow_list: list[str] = []
    if ssh_user:
        mdns_ip = _resolve_ipv4(f"{ssh_user}.local")
        if mdns_ip and mdns_ip not in fast_list:
            add_unique(slow_list, mdns_ip)
    if vpn_host and vpn_host not in fast_list:
        add_unique(slow_list, vpn_host)

    hit = _probe_ordered(slow_list, timeout=1.2)
    return hit or primary


def main():
    primary = sys.argv[1].strip() if len(sys.argv) >= 2 else ""
    ssh_user = sys.argv[2].strip() if len(sys.argv) >= 3 else ""
    vpn_host = sys.argv[3].strip() if len(sys.argv) >= 4 else ""
    found = find_host(primary, ssh_user, vpn_host)
    if found:
        print(found)


if __name__ == "__main__":
    main()
