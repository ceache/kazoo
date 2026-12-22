from __future__ import annotations

import urllib.parse
from collections.abc import Sequence
from typing import cast


def collect_hosts(
    hosts: str | Sequence[str],
) -> tuple[list[tuple[str, int]], str | None]:
    """
    Collect a set of hosts and an optional chroot from
    a string or a sequence of strings.
    """
    if isinstance(hosts, str):
        host_ports_1, raw_chroot = hosts.partition("/")[::2]
        host_ports: Sequence[str] = host_ports_1.split(",")
        stripped_chroot = raw_chroot.strip()
        chroot = "/" + stripped_chroot if stripped_chroot else None
    elif isinstance(cast("object", hosts), (bytes, bytearray, memoryview)):
        raise TypeError("hosts must be a str or sequence of str")
    else:
        if not hosts:
            raise ValueError("hosts must not be empty")
        stripped_last = hosts[-1].strip()
        if stripped_last.startswith("/"):
            host_ports = hosts[:-1]
            chroot = None if stripped_last == "/" else stripped_last
        else:
            host_ports, chroot = hosts, None
        if not host_ports:
            raise ValueError("hosts must not be empty")

    result = []
    for host_port in host_ports:
        cleaned = host_port.strip()
        if (
            not cleaned
            or any(c.isspace() for c in cleaned)
            or "/" in cleaned
            or "?" in cleaned
            or "#" in cleaned
            or cleaned.endswith(":")
        ):
            raise ValueError("bad hostname")
        if cleaned.startswith("["):
            _, sep, suffix = cleaned[1:].partition("]")
            if not sep:
                raise ValueError("bad hostname")
            if suffix:
                if not suffix.startswith(":"):
                    raise ValueError("bad hostname")
                port_str = suffix[1:]
                if not (port_str.isascii() and port_str.isdigit()):
                    raise ValueError("bad hostname")
        elif ":" in cleaned:
            _, _, port_str = cleaned.partition(":")
            if not (port_str.isascii() and port_str.isdigit()):
                raise ValueError("bad hostname")
        # put all complexity of dealing with
        # IPv4 & IPv6 address:port on the urlsplit
        res = urllib.parse.urlsplit("xxx://" + cleaned)
        if (
            res.username is not None
            or res.password is not None
            or res.query
            or res.fragment
            or res.path
        ):
            raise ValueError("bad hostname")
        host = res.hostname
        if not host or not host.strip():
            raise ValueError("bad hostname")
        port = res.port if res.port is not None else 2181
        if port <= 0:
            raise ValueError("port must be greater than 0")
        result.append((host.strip(), port))

    return result, chroot
