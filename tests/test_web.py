"""Web 端到端测试（Flask test client，独立临时 SQLite）。"""

from __future__ import annotations

import io
import os
import re
import tempfile
import unittest

from app import db
from app.web import create_app


class WebTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.app = create_app({"TESTING": True, "DATABASE_PATH": self.path,
                               "SECRET_KEY": "test"})
        self.client = self.app.test_client()
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def _upload(self, url, text, filename="f.csv"):
        data = {"file": (io.BytesIO(text.encode("utf-8"), ), filename)}
        return self.client.post(url, data=data, content_type="multipart/form-data")

    def test_full_flow(self):
        tree = "node,parent,households\nS,,0\nA,S,0\nL1,A,100\nB,S,0\nL2,B,40\n"
        self.assertEqual(self._upload("/import/tree", tree).status_code, 302)
        outages = "outage_id,node,start_min,end_min\nX,A,0,100\nY,B,0,50\n"
        resp = self._upload("/import/outages", outages)
        self.assertEqual(resp.status_code, 302)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("v2", page)
        detail = self.client.get("/outage/X")
        self.assertEqual(detail.status_code, 200)
        text = detail.get_data(as_text=True)
        # X 在 A 上：只影响 L1(100 户)；L2 在 B 分支，不在 A 下
        self.assertIn("10,000 户·分钟", text)
        self.assertIn("全部恢复供电", text)

    def test_no_tree_blocks_outage_import(self):
        outages = "outage_id,node,start_min,end_min\nX,A,0,100\n"
        resp = self._upload("/import/outages", outages)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("请先导入馈线树", resp.get_data(as_text=True))

    def test_combined_import_and_downloads(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,L1,A,100,\n"
            "outage,X,A,0,100\n"
        )
        resp = self._upload("/import/combined", combined)
        self.assertEqual(resp.status_code, 302)
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("v1", page)
        ledger = self.client.get("/download/ledger.csv")
        self.assertEqual(ledger.status_code, 200)
        self.assertIn(b"X,A,0,100", ledger.data)
        analysis = self.client.get("/download/analysis.csv")
        self.assertIn(b"100", analysis.data)
        js = self.client.get("/download/analysis.json")
        import json
        payload = json.loads(js.data)
        self.assertEqual(payload["ledger_version"], 1)
        self.assertEqual(payload["analyses"][0]["restored_household_minutes"], 100 * 100)

    def test_failed_correction_shows_original_and_keeps_same_result(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,B,S,0,\n"
            "tree,L1,A,100,\n"
            "tree,L2,B,40,\n"
            "outage,X,A,0,100\n"
            "outage,Y,B,0,50\n"
        )
        self._upload("/import/combined", combined)
        self.assertEqual(db.current_version(self.conn), 1)
        before = self.client.get("/outage/X").get_data(as_text=True)
        # 更正失败：未知节点 -> 400，仍展示原结果，版本不变
        resp = self.client.post("/outage/X/correct", data={
            "node": "NOPE", "start_min": "0", "end_min": "100"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("操作未生效", resp.get_data(as_text=True))
        after = self.client.get("/outage/X").get_data(as_text=True)
        snap = db.load_snapshot(self.conn)
        self.assertEqual(snap.version, 1)
        # 原结果仍可查：可恢复户分钟一致
        def restored(html):
            return re.findall(r"([\d,]+) 户·分钟", html)
        self.assertEqual(restored(before)[:3], restored(after)[:3])

    def test_successful_correction_changes_result_and_version(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,L1,A,100,\n"
            "outage,X,A,0,100\n"
        )
        self._upload("/import/combined", combined)
        resp = self.client.post("/outage/X/correct", data={
            "node": "A", "start_min": "0", "end_min": "50"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(db.current_version(self.conn), 2)
        page = self.client.get("/outage/X").get_data(as_text=True)
        self.assertIn("5,000", page)

    def test_withdraw_then_query_still_available(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,L1,A,100,\n"
            "outage,X,A,0,100\n"
        )
        self._upload("/import/combined", combined)
        resp = self.client.post("/outage/X/withdraw", data={"note": "误报"})
        self.assertEqual(resp.status_code, 302)
        page = self.client.get("/outage/X").get_data(as_text=True)
        self.assertIn("已撤回", page)
        listing = self.client.get("/outages?status=withdrawn").get_data(as_text=True)
        self.assertIn("X", listing)
        # 撤回的单不参与核算：从另一单视角看不到 X
        self._upload("/import/outages", "outage_id,node,start_min,end_min\nZ,A,0,100\n")
        detail = self.client.get("/outage/Z").get_data(as_text=True)
        self.assertIn("全部恢复供电", detail)
        self.assertNotIn("badge blocker", detail)  # 撤回的 X 不再作为阻断单出现
        self.assertIn("10,000 户·分钟", detail)    # Z 单独造成 100 户 × 100 分钟

    def test_404_unknown_outage(self):
        self.assertEqual(self.client.get("/outage/NOPE").status_code, 404)

    def test_page_version_equals_download_version(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,L1,A,100,\n"
            "outage,X,A,0,100\n"
        )
        self._upload("/import/combined", combined)
        page = self.client.get("/").get_data(as_text=True)
        ledger = self.client.get("/download/ledger.json")
        import json
        payload = json.loads(ledger.data)
        self.assertEqual(payload["ledger_version"], 1)
        self.assertIn("v1", page)

    def test_batch_download_after_correction_uses_committed_ledger(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,L1,A,100,\n"
            "outage,X,A,0,100\n"
        )
        self._upload("/import/combined", combined)
        self.client.post("/outage/X/correct", data={
            "node": "A", "start_min": "0", "end_min": "50"})
        import json
        payload = json.loads(self.client.get("/download/analysis.json").data)
        self.assertEqual(payload["ledger_version"], 2)
        self.assertEqual(payload["analyses"][0]["restored_household_minutes"], 5000)
        ledger = self.client.get("/download/ledger.csv")
        self.assertIn(b"X,A,0,50", ledger.data)

    def test_batch_download_consistent_with_single_page(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,S,,0,\n"
            "tree,A,S,0,\n"
            "tree,B,A,0,\n"
            "tree,L1,A,50,\n"
            "tree,L2,B,30,\n"
            "outage,X,A,0,100\n"
            "outage,Y,B,40,60\n"
        )
        self._upload("/import/combined", combined)
        import json
        payload = json.loads(self.client.get("/download/analysis.json").data)
        x = next(a for a in payload["analyses"] if a["outage_id"] == "X")
        self.assertEqual(x["restored_household_minutes"], 50 * 100 + 30 * 80)
        self.assertEqual(x["still_blocked_household_minutes"], 30 * 20)
        page = self.client.get("/outage/X").get_data(as_text=True)
        self.assertIn("7,400 户·分钟", page)
        self.assertIn("600 户·分钟", page)
        self.assertIn("Y", page)



if __name__ == "__main__":
    unittest.main()
