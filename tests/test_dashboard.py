import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from xhs_agent.dashboard import PROJECT_ROOT, create_server, query_dashboard_data, read_config
from xhs_agent.models import ActionRecord, LeadResult, NoteItem
from xhs_agent.storage import LeadStore


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=PROJECT_ROOT)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = root / "test.db"
        self.config = root / "config.json"
        self.server = create_server(self.db, root, port=0, config_path=self.config)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, status=200):
        conn = HTTPConnection(*self.server.server_address, timeout=10)
        try:
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            conn.request("GET" if data is None else "POST", "/api/" + path,
                         None if data is None else body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            content = response.read()
            self.assertEqual(response.status, status, content)
            return content if path.endswith("csv") else json.loads(content)
        finally:
            conn.close()

    def seed(self):
        with LeadStore(self.db) as store:
            store.finish_run(store.start_run("mock"), "done", 3, 2, 1, 70)
            store.mark_note_seen(NoteItem("n", "GPU", "", "", "算力"))
            store.save_lead(LeadResult("n", True, "token_compute", "high", "GPU", [], [],
                                       " @abc", "=2+2", source_section="算力", note_title="GPU"))
            for i, state in enumerate(["pending", "sent", "failed", "paused_risk", "skipped", "dry_run"]):
                store.record_action(ActionRecord(str(i), "n", "u", "comment", "", state, str(i)))
            store.record_action(ActionRecord("x", "n", "u", "dm", "", "sent", "ok"))

    def test_metrics(self):
        self.assertFalse(self.request("dashboard")["db_exists"])
        self.assertFalse(self.db.exists())
        self.seed()
        result = self.request("dashboard?q=gpu")
        self.assertEqual(result["today"], dict(scanned=3, prefiltered=2, leads=1, high_intent=1,
                                               comments_sent=1, dms_sent=1, tokens=70))
        self.assertEqual(result["quota"]["comments_used"], 4)
        self.assertEqual(result["quota"]["dms_used"], 1)
        self.assertEqual([f["count"] for f in result["funnel"]], [3, 2, 1, 1, 1])
        self.assertEqual(result["by_keyword"], [dict(source_section="算力", scanned=1, leads=1,
                                                   high_intent=1, comments_sent=1, dms_sent=1)])
        self.assertEqual([d["date"] for d in result["daily_trend"]],
                         [str(date.today()-timedelta(days=i)) for i in reversed(range(7))])
        self.assertEqual(result["daily_trend"][-1]["sent"], 2)
        self.assertEqual(result["leads"][0]["action_statuses"],
                         {"comment": dict(status="dry_run", detail="5"), "dm": dict(status="sent", detail="ok")})
        self.assertFalse(query_dashboard_data(self.db, q="other")["leads"])

    def test_config(self):
        self.request("config", {"max_dms_per_day": 0})
        self.assertEqual(self.request("dashboard")["quota"]["dms_limit"], 0)
        cfg = read_config(self.config)
        cfg["deepseek"]["api_key"] = "private-secret"
        cfg["other"] = {"keep": True}
        self.config.write_text(json.dumps(cfg), encoding="utf8")
        for response in (self.request("config"), self.request("config", {"batch_size": 4})):
            self.assertTrue(response["has_api_key"])
            self.assertNotIn("private-secret", str(response))
        cfg["deepseek"]["batch_size"] = 4
        self.assertEqual(read_config(self.config), cfg)

    def test_validation(self):
        for data in ({"enabled": 1}, {"batch_size": True}, {"api_key": "x"}, {"keywords": [0]},
                     {"max_dms_per_day": -1}, b'{"enabled":true,"enabled":false}', b"[", b"null"):
            self.request("config", data, 400)
        self.request("config", b" " * 65537, 413)
        self.request("control/start", {"mode": "mock", "dry_run": 1}, 400)
        self.request("control/stop", {"extra": False}, 400)
        self.assertFalse(self.config.exists())

    def test_process(self):
        real_popen = subprocess.Popen
        barrier = threading.Barrier(2)

        def launch(args, **kwargs):
            self.assertIn("--dry-run", args)
            return real_popen([sys.executable, "-u", "-c",
                               "import time; [print(i) for i in range(350)]; time.sleep(30)"], **kwargs)

        def start():
            barrier.wait()
            conn = HTTPConnection(*self.server.server_address, timeout=10)
            try:
                conn.request("POST", "/api/control/start", '{"mode":"mock","dry_run":true}',
                             {"Content-Type": "application/json"})
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()

        with patch("xhs_agent.dashboard.subprocess.Popen", side_effect=launch) as popen:
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(start) for _ in range(2)]
                self.assertEqual(sorted(f.result() for f in futures), [200, 409])
            popen.assert_called_once()
        for _ in range(100):
            logs = self.request("logs")
            if "349" in logs["logs"]:
                break
            time.sleep(.03)
        self.assertTrue(logs["runtime"]["running"])
        self.assertEqual(len(logs["logs"]), 300)
        self.assertEqual(logs["logs"][-1], "349")
        self.assertFalse(self.request("control/stop", {})["runtime"]["running"])

    def test_mock_runner(self):
        cfg = read_config(self.config)
        cfg["storage"].update(db_path=str(self.db), export_dir=str(self.db.parent / "exports"))
        self.config.write_text(json.dumps(cfg), encoding="utf8")
        self.request("control/start", {"mode": "mock", "dry_run": True})
        for _ in range(150):
            result = self.request("logs")
            if not result["runtime"]["running"]:
                break
            time.sleep(.05)
        self.assertEqual(result["runtime"]["exit_code"], 0, result["logs"])
        self.assertGreater(self.request("dashboard")["today"]["scanned"], 0)

    def test_csv(self):
        self.seed()
        csv = self.request("export/csv")
        self.assertTrue(csv.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"'=2+2", csv)
        self.assertIn(b"' @abc", csv)

    def test_frame_headers(self):
        conn = HTTPConnection(*self.server.server_address, timeout=10)
        try:
            conn.request("GET", "/")
            res = conn.getresponse()
            res.read()
            self.assertEqual(res.status, 200)
            self.assertEqual(res.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(res.getheader("Content-Security-Policy"), "frame-ancestors 'none'")
        finally:
            conn.close()

    def test_leads_pagination(self):
        self.seed()
        with LeadStore(self.db) as store:
            store.save_lead(LeadResult("n2", True, "video_compute", "medium", "视频算力", [], [],
                                       "回复2", "私信2", source_section="视频", note_title="视频算力"))
        p1 = self.request("dashboard?page=1&page_size=1")
        self.assertEqual(len(p1["leads"]), 1)
        self.assertEqual(p1["leads_pagination"], {"page": 1, "page_size": 1, "total": 2, "total_pages": 2})
        p2 = self.request("dashboard?page=2&page_size=1")
        self.assertEqual(len(p2["leads"]), 1)
        self.assertNotEqual(p1["leads"][0]["note_id"], p2["leads"][0]["note_id"])
        clamped = self.request("dashboard?page=99&page_size=1")
        self.assertEqual(clamped["leads_pagination"]["page"], 2)

    def test_platform_switch(self):
        saved = self.request("config", {"platform": "douyin"})
        self.assertEqual(saved["platform"], "douyin")
        self.request("config", {"platform": "invalid"}, 400)
        self.request("control/start", {"mode": "mock", "dry_run": True, "platform": "invalid"}, 400)
        self.request("control/start", {"mode": "mock", "dry_run": True, "platform": "douyin"})
        for _ in range(150):
            result = self.request("logs")
            if not result["runtime"]["running"]:
                break
            time.sleep(.05)
        self.assertEqual(result["runtime"]["platform"], "douyin")
        self.assertEqual(result["runtime"]["exit_code"], 0, result["logs"])

    def test_lan_access(self):
        with self.assertRaises(ValueError):
            create_server(self.db, self.db.parent, host="8.8.8.8", port=0, config_path=self.config)
        lan_server = create_server(self.db, self.db.parent, host="0.0.0.0", port=0, config_path=self.config)
        self.addCleanup(lan_server.server_close)
        thread = threading.Thread(target=lan_server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(lan_server.shutdown)
        port = lan_server.server_port

        def send(method, path, headers, body=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, body, headers)
                res = conn.getresponse()
                res.read()
                return res.status
            finally:
                conn.close()

        self.assertEqual(send("GET", "/api/config", {"Host": f"192.168.1.20:{port}"}), 200)
        self.assertEqual(send("GET", "/api/config", {"Host": f"kelly-mac.local:{port}"}), 200)
        self.assertEqual(send("POST", "/api/config", {
            "Host": f"192.168.1.20:{port}",
            "Origin": f"http://192.168.1.20:{port}",
            "Content-Type": "application/json",
        }, json.dumps({"max_dms_per_day": 0}).encode()), 200)
        self.assertEqual(send("GET", "/api/config", {"Host": f"evil.example:{port}"}), 403)
        self.assertEqual(send("POST", "/api/config", {
            "Host": f"192.168.1.20:{port}",
            "Origin": "http://evil.example",
            "Content-Type": "application/json",
        }, json.dumps({"max_dms_per_day": 0}).encode()), 403)



