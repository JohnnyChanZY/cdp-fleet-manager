"""cdp_fleet.sysinfo - pure parsers and small readers for /proc based system info.

Everything here is intentionally side-effect free apart from reading files, so
the parsers are unit-testable on any platform with canned sample text. The
readers take a ``proc_root`` parameter (default "/proc") so tests can point
them at a temporary directory instead of the real procfs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


class SysinfoError(Exception):
    """Raised when a system information file cannot be read or parsed."""


@dataclass
class MemInfo:
    """Memory usage snapshot from /proc/meminfo (values in kB)."""

    total_kb: int = 0
    available_kb: int = 0

    @property
    def used_kb(self) -> int:
        return max(0, self.total_kb - self.available_kb)

    def usage_pct(self) -> float:
        """Used memory as a percentage of total; 0.0 when the total is unknown."""
        if self.total_kb <= 0:
            return 0.0
        return (self.used_kb / self.total_kb) * 100.0


_MEMINFO_LINE = re.compile(r"^([A-Za-z]\w*):\s+(\d+)\s*kB\s*$")


def parse_meminfo(text: str) -> MemInfo:
    """Parse /proc/meminfo content ("MemTotal:        7987236 kB" lines)."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        match = _MEMINFO_LINE.match(line.strip())
        if match:
            values[match.group(1)] = int(match.group(2))
    if "MemTotal" not in values:
        raise SysinfoError("meminfo text has no MemTotal line")
    return MemInfo(total_kb=values["MemTotal"], available_kb=values.get("MemAvailable", 0))


def read_meminfo(proc_root: str = "/proc") -> MemInfo:
    """Read and parse {proc_root}/meminfo; raises SysinfoError on I/O failure."""
    path = Path(proc_root) / "meminfo"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise SysinfoError(f"cannot read {path}: {exc}") from exc
    return parse_meminfo(text)


@dataclass
class TcpEntry:
    """One row of /proc/net/tcp (or tcp6). ``state`` is the raw 2-hex code."""

    local_addr: str
    local_port: int
    remote_addr: str
    remote_port: int
    state: str  # "01" = ESTABLISHED, "0A" = LISTEN, ...
    inode: int


TCP_LISTEN = "0A"
TCP_ESTABLISHED = "01"


def _decode_addr(raw: str) -> str:
    """Decode a /proc/net/tcp hex address (little-endian) into readable form.

    8 hex digits are IPv4 (byte-reversed); 32 hex digits are IPv6 (four
    little-endian words). IPv4-mapped IPv6 (::ffff:a.b.c.d) is folded back to
    dotted IPv4, everything else stays raw hex.
    """
    raw = raw.strip()
    if len(raw) == 8:
        try:
            data = bytes.fromhex(raw)
        except ValueError:
            return raw.lower()
        return ".".join(str(b) for b in data[::-1])
    if len(raw) == 32:
        # ::ffff:a.b.c.d shows up as 16 zeros, then "FFFF0000", then the IPv4 word.
        if raw[:16].upper() == "0" * 16 and raw[16:20].upper() == "FFFF":
            try:
                tail = bytes.fromhex(raw[24:32])
            except ValueError:
                return raw.lower()
            return ".".join(str(b) for b in tail[::-1])
        return raw.lower()
    return raw.lower()


def _split_addr(token: str) -> tuple[str, int]:
    addr_hex, _, port_hex = token.rpartition(":")
    if not addr_hex:
        raise ValueError(f"bad address token: {token!r}")
    return _decode_addr(addr_hex), int(port_hex, 16)


def parse_tcp_table(text: str) -> list[TcpEntry]:
    """Parse /proc/net/tcp content; malformed lines are skipped silently."""
    entries: list[TcpEntry] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10 or not parts[0].endswith(":"):
            continue  # header line or garbage
        try:
            local_addr, local_port = _split_addr(parts[1])
            remote_addr, remote_port = _split_addr(parts[2])
            state = parts[3]
            inode = int(parts[9])
        except ValueError:
            continue
        entries.append(
            TcpEntry(
                local_addr=local_addr,
                local_port=local_port,
                remote_addr=remote_addr,
                remote_port=remote_port,
                state=state,
                inode=inode,
            )
        )
    return entries


def read_tcp_tables(proc_root: str = "/proc") -> list[TcpEntry]:
    """Read /proc/net/tcp plus /proc/net/tcp6 (a missing tcp6 is fine)."""
    base = Path(proc_root) / "net"
    try:
        text = (base / "tcp").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise SysinfoError(f"cannot read {base / 'tcp'}: {exc}") from exc
    entries = parse_tcp_table(text)
    try:
        entries.extend(parse_tcp_table((base / "tcp6").read_text(encoding="utf-8", errors="replace")))
    except OSError:
        pass  # tcp6 is optional (IPv6 disabled kernels, other platforms, tests)
    return entries


@dataclass
class PortUsage:
    """How a given TCP port is used in the socket tables."""

    listening: bool = False
    listen_inode: Optional[int] = None
    server_established_inodes: list[int] = field(default_factory=list)
    client_established_inodes: list[int] = field(default_factory=list)


def port_usage(entries: list[TcpEntry], port: int) -> PortUsage:
    """Classify table entries for one port: listener, server side, client side."""
    usage = PortUsage()
    for entry in entries:
        if entry.state == TCP_LISTEN and entry.local_port == port:
            usage.listening = True
            if usage.listen_inode is None:
                usage.listen_inode = entry.inode
        elif entry.state == TCP_ESTABLISHED and entry.local_port == port:
            usage.server_established_inodes.append(entry.inode)
        elif entry.state == TCP_ESTABLISHED and entry.remote_port == port and entry.local_port != port:
            usage.client_established_inodes.append(entry.inode)
    return usage
