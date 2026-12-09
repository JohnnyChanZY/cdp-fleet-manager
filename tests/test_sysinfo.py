"""Tests for cdp_fleet.sysinfo - pure parsers plus file readers against a temp proc root."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cdp_fleet.sysinfo import (
    MemInfo,
    SysinfoError,
    TcpEntry,
    parse_meminfo,
    parse_tcp_table,
    port_usage,
    read_meminfo,
    read_tcp_tables,
)

MEMINFO_SAMPLE = """MemTotal:        7987236 kB
MemFree:         1234567 kB
MemAvailable:    3987236 kB
Buffers:          234567 kB
Cached:          1987236 kB
SwapCached:            0 kB
SwapTotal:             0 kB
SwapFree:              0 kB
HugePages_Total:       0
"""

# Realistic /proc/net/tcp rows: header, wildcard LISTEN on 9241 (0x2419),
# loopback ESTABLISHED to 9241 (server side), client ESTABLISHED to 9241,
# IPv6 wildcard LISTEN on 8080 (0x1F90), IPv4-mapped ESTABLISHED on 8080,
# and one malformed line.
TCP_SAMPLE = """  sl  local_address rem_address   st tx_queue:rx_queue tr:tm->when retrnsmt   uid  timeout inode
   0: 00000000:2419 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 10001 1 ffff8800a1b2c3d0 100 0 0 10 0
   1: 0100007F:2419 0100007F:D0C6 01 00000000:00000000 00:00000000 00000000  1000        0 10002 1 ffff8800a1b2c3d1 100 0 0 10 0
   2: 0100007F:C350 0100007F:2419 01 00000000:00000000 00:00000000 00000000  1000        0 10003 1 ffff8800a1b2c3d2 100 0 0 10 0
   3: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 10004 1 ffff8800a1b2c3d3 100 0 0 10 0
   4: 0000000000000000FFFF00000100007F:1F90 0000000000000000FFFF00000200007F:9C41 01 00000000:00000000 00:00000000 00000000  1000        0 10005 1 ffff8800a1b2c3d4 100 0 0 10 0
   5: this line is garbage
"""


class TestMemInfo(unittest.TestCase):
    def test_parse_meminfo(self) -> None:
        info = parse_meminfo(MEMINFO_SAMPLE)
        self.assertEqual(info.total_kb, 7987236)
        self.assertEqual(info.available_kb, 3987236)
        self.assertEqual(info.used_kb, 4000000)
        self.assertAlmostEqual(info.usage_pct(), 4000000 / 7987236 * 100.0, places=6)

    def test_usage_pct_zero_total(self) -> None:
        self.assertEqual(MemInfo(total_kb=0, available_kb=0).usage_pct(), 0.0)
        self.assertEqual(MemInfo().usage_pct(), 0.0)

    def test_parse_meminfo_missing_total_raises(self) -> None:
        with self.assertRaises(SysinfoError):
            parse_meminfo("MemFree: 123 kB\n")

    def test_read_meminfo_temp_proc_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "meminfo").write_text(MEMINFO_SAMPLE, encoding="utf-8")
            info = read_meminfo(str(root))
            self.assertEqual(info.total_kb, 7987236)

    def test_read_meminfo_missing_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SysinfoError):
                read_meminfo(tmp)


class TestTcpTable(unittest.TestCase):
    def setUp(self) -> None:
        self.entries = parse_tcp_table(TCP_SAMPLE)

    def test_row_count_and_skipped_lines(self) -> None:
        # header + garbage line are skipped, 5 data rows remain
        self.assertEqual(len(self.entries), 5)

    def test_ipv4_listen_entry(self) -> None:
        entry = self.entries[0]
        self.assertEqual(entry.local_addr, "0.0.0.0")
        self.assertEqual(entry.local_port, 9241)
        self.assertEqual(entry.remote_addr, "0.0.0.0")
        self.assertEqual(entry.remote_port, 0)
        self.assertEqual(entry.state, "0A")
        self.assertEqual(entry.inode, 10001)

    def test_established_loopback(self) -> None:
        entry = self.entries[1]
        self.assertEqual((entry.local_addr, entry.local_port), ("127.0.0.1", 9241))
        self.assertEqual((entry.remote_addr, entry.remote_port), ("127.0.0.1", 0xD0C6))
        self.assertEqual(entry.state, "01")

    def test_ipv6_raw_hex_kept(self) -> None:
        entry = self.entries[3]
        self.assertEqual(entry.local_addr, "0" * 32)
        self.assertEqual(entry.local_port, 8080)
        self.assertEqual(entry.state, "0A")

    def test_ipv4_mapped_decoded(self) -> None:
        entry = self.entries[4]
        self.assertEqual(entry.local_addr, "127.0.0.1")
        self.assertEqual(entry.remote_addr, "127.0.0.2")
        self.assertEqual(entry.remote_port, 0x9C41)
        self.assertEqual(entry.state, "01")

    def test_port_usage_9241(self) -> None:
        usage = port_usage(self.entries, 9241)
        self.assertTrue(usage.listening)
        self.assertEqual(usage.listen_inode, 10001)
        self.assertEqual(usage.server_established_inodes, [10002])
        self.assertEqual(usage.client_established_inodes, [10003])

    def test_port_usage_8080(self) -> None:
        usage = port_usage(self.entries, 8080)
        self.assertTrue(usage.listening)
        self.assertEqual(usage.listen_inode, 10004)
        self.assertEqual(usage.server_established_inodes, [10005])
        self.assertEqual(usage.client_established_inodes, [])

    def test_port_usage_unused_port(self) -> None:
        usage = port_usage(self.entries, 1)
        self.assertFalse(usage.listening)
        self.assertIsNone(usage.listen_inode)
        self.assertEqual(usage.server_established_inodes, [])
        self.assertEqual(usage.client_established_inodes, [])


class TestReadTcpTables(unittest.TestCase):
    def test_reads_tcp_and_tolerates_missing_tcp6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "net").mkdir()
            (root / "net" / "tcp").write_text(TCP_SAMPLE, encoding="utf-8")
            entries = read_tcp_tables(str(root))
            self.assertEqual(len(entries), 5)

    def test_missing_tcp_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SysinfoError):
                read_tcp_tables(tmp)


if __name__ == "__main__":
    unittest.main()
