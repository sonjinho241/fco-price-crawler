"""전 카드 목록: 바뀌지 않았으면 지문만 확인하고 다시 받지 않는다(Supabase egress)."""
import unittest
from unittest import mock

import crawler_job as cj


class FakeConn:
    def __init__(self, fingerprint, raw):
        self.fingerprint, self.raw, self.loads = fingerprint, raw, 0

    def execute(self, sql):
        if sql is cj._SPIDS_FINGERPRINT_SQL:
            return mock.Mock(scalar_one=lambda: self.fingerprint)
        self.loads += 1
        return mock.Mock(scalar_one=lambda: self.raw)


class ReadSpidsTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(cj, "_spids_cache", (None, []))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reloads_only_when_changed(self):
        conn = FakeConn("a", "101,102")
        self.assertEqual(cj.read_spids(conn), [101, 102])
        cj.read_spids(conn).append(999)  # 받은 쪽이 고쳐도 캐시는 그대로
        self.assertEqual(cj.read_spids(conn), [101, 102])
        self.assertEqual(conn.loads, 1)
        conn.fingerprint, conn.raw = "b", "101,102,103"
        self.assertEqual(cj.read_spids(conn), [101, 102, 103])
        self.assertEqual(conn.loads, 2)

    def test_empty_table(self):
        self.assertEqual(cj.read_spids(FakeConn("0", None)), [])


if __name__ == "__main__":
    unittest.main()
