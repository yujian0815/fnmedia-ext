"""TS 的 PAT/PMT PID 对齐修复（浏览器 hls.js 兼容）回归。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "proxy"))

import quality


def _packet(pid, payload, pusi=False):
    pkt = bytearray(188)
    pkt[0] = 0x47
    pkt[1] = (0x40 if pusi else 0) | ((pid >> 8) & 0x1F)
    pkt[2] = pid & 0xFF
    pkt[3] = 0x10
    pkt[4:4 + len(payload)] = payload
    pkt[4 + len(payload):] = b"\xff" * (184 - len(payload))
    return bytes(pkt)


def _pat_payload(programs):
    """programs: [(program_number, pmt_pid), ...]；CRC 置零，修复不应触碰它。"""
    body = b"".join(bytes([p >> 8, p & 0xFF, 0xE0 | ((pid >> 8) & 0x1F), pid & 0xFF])
                    for p, pid in programs)
    seclen = 5 + len(body) + 4
    return (b"\x00" + bytes([0x00, 0xB0 | ((seclen >> 8) & 0x0F), seclen & 0xFF,
                             0x00, 0x01, 0xC1, 0x00, 0x00]) + body + b"\x00\x00\x00\x00")


def _pmt_payload():
    # 只需 table_id=0x02 且 section 长度自洽；helper 不解析 PMT 内容。
    return bytes([0x00, 0x02, 0xB0, 0x12, 0x00, 0x01, 0xC1, 0x00, 0x00, 0xE1, 0x00,
                  0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])


def _ts(pat_pmt=0x0EFF, pmt_at=0x0FFF, programs=None):
    programs = programs if programs is not None else [(1, pat_pmt)]
    return b"".join([
        _packet(0, _pat_payload(programs), pusi=True),
        _packet(pmt_at, _pmt_payload(), pusi=True),
        _packet(0x0100, b"\x00" * 184),
    ])


class RepairPmtPidTests(unittest.TestCase):
    def test_mismatched_pmt_pid_header_is_rewritten_only(self):
        data = _ts()
        fixed = quality._repair_pmt_pid(data)
        self.assertEqual(len(fixed), len(data))
        self.assertEqual(fixed[189:191], bytes([0x4E, 0xFF]))
        diff = [i for i, (a, b) in enumerate(zip(data, fixed)) if a != b]
        self.assertEqual(diff, [189])
        self.assertEqual(fixed[:188], data[:188])
        self.assertEqual(fixed[191:], data[191:])

    def test_matching_pid_is_returned_unchanged(self):
        data = _ts(pat_pmt=0x0FFF, pmt_at=0x0FFF)
        self.assertIs(quality._repair_pmt_pid(data), data)

    def test_skips_nit_program_zero_and_uses_real_program(self):
        data = _ts(pat_pmt=0x1ABC, pmt_at=0x0FFF, programs=[(0, 0x0010), (1, 0x1ABC)])
        fixed = quality._repair_pmt_pid(data)
        self.assertEqual(fixed[189:191], bytes([0x5A, 0xBC]))

    def test_non_ts_short_and_misaligned_data_untouched(self):
        for data in (b"", b"\x47" * 100, b"\x00" * 600,
                     _ts()[:-1], b"\x47" + b"\x00" * 563):
            self.assertIs(quality._repair_pmt_pid(data), data)

    def test_no_nonzero_program_is_untouched(self):
        data = _ts(pat_pmt=0x0EFF, pmt_at=0x0FFF, programs=[(0, 0x0010)])
        self.assertIs(quality._repair_pmt_pid(data), data)


if __name__ == "__main__":
    unittest.main()
