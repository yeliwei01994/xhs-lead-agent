from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from xhs_agent.config import ROOT, load_config
from xhs_agent.deepseek_client import DeepSeekClient
from xhs_agent.mac_vision import MacVisionProvider, MockVisionProvider
from xhs_agent.models import BudgetState, OCRBlock, RiskPauseError
from xhs_agent.outreach import OutreachExecutor
from xhs_agent.prefilter import detect_risk_popup, prefilter_note
from xhs_agent.runner import LeadAgentRunner, mock_transport
from xhs_agent.storage import LeadStore


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = self.dir / "test.db"
        with patch.dict(os.environ, DEEPSEEK_API_KEY=""):
            self.cfg = load_config(ROOT / "config.example.json")
        self.cfg["storage"].update(db_path=str(self.db), export_dir=str(self.dir),
                                   screenshot_dir=str(self.dir))
        self.vision = MockVisionProvider()
        self.notes = list(self.vision.discover_notes())
        self.client = DeepSeekClient(self.cfg, mock_transport)

    def test_config(self):
        path = self.dir / "config.json"
        self.cfg["deepseek"]["batch_size"] = 0
        path.write_text(json.dumps(self.cfg))
        with self.assertRaises(ValueError):
            load_config(path)
        with patch.dict(os.environ, DEEPSEEK_API_KEY="test"):
            self.assertEqual(load_config(self.dir / "missing")["deepseek"]["api_key"], "test")

    def test_filter(self):
        ad = self.notes[-1]
        self.assertFalse(prefilter_note(ad, ["gpu"], ["招聘"])[0])
        ad.comments[0].content = "需要 ToKeN"
        self.assertEqual(prefilter_note(ad, ["token"], ["招聘"]), (True, ["token"], "需要 ToKeN"))
        self.assertFalse(prefilter_note(self.notes[-2], ["GPU"], [])[0])

    def test_risk(self):
        for data in ("扫码登录", ["扫码", "登录"], [OCRBlock("扫码登录", 0, 0, 1, 1)]):
            self.assertEqual(detect_risk_popup(data, ["扫码登录"]), "扫码登录")
        result = LeadAgentRunner(self.cfg, inject_risk=True).run()
        self.assertEqual(result["status"], "paused_risk")
        self.assertIn("安全验证", result["stop_reason"])
        self.assertEqual(result["tokens_used"], 0)

    def test_batches(self):
        self.cfg["deepseek"]["batch_size"] = 2
        budget = BudgetState(30000, 1)
        leads = self.client.evaluate_notes_batch(self.notes[:4], budget)
        self.assertEqual(budget.api_calls, 2)
        self.assertEqual(sum(l.tokens_used for l in leads), budget.tokens_used)
        self.assertEqual([l.demand_type for l in leads[:3]], ["token_compute", "video_compute", "both"])
        budget = BudgetState(0, 1)
        self.assertEqual(self.client.evaluate_notes_batch(self.notes, budget), [])
        self.assertTrue(budget.tripped)
        self.assertEqual(budget.api_calls, 0)
        self.client.transport = lambda p: dict(mock_transport(p), usage={"total_tokens": 40000})
        budget = BudgetState(30000, 1)
        over_leads = self.client.evaluate_notes_batch(self.notes, budget)
        self.assertEqual((budget.tokens_used, budget.api_calls, budget.tripped), (40000, 1, True))
        # Already-paid batch results must be preserved so notes are marked seen and not billed again.
        self.assertEqual(len(over_leads), 2)
        # Verify max_tokens cap is passed in request payload.
        captured = {}
        def cap_transport(p):
            captured["max_tokens"] = p.get("max_tokens")
            return mock_transport(p)
        self.client.transport = cap_transport
        self.client.evaluate_notes_batch(self.notes[:1], BudgetState(30000, 1))
        self.assertIsInstance(captured.get("max_tokens"), int)
        self.assertLessEqual(captured["max_tokens"], 1200)

    def test_fallback(self):
        transport = Mock(return_value={"choices": [{"message": {"content": '{"action":"click","x":1,"y":2}'}}]})
        self.cfg["deepseek"].update(fallback_mode="multimodal_api", multimodal_model="vision")
        client = DeepSeekClient(self.cfg, transport)
        budget = BudgetState(30000, 1)
        self.assertEqual(client.plan_fallback_action([], "筛选", budget)["x"], 1)
        self.assertIsInstance(transport.call_args.args[0]["messages"][1]["content"], str)
        self.assertEqual(client.plan_fallback_action([], "筛选", budget),
                         {"action": "pause", "reason": "fallback_budget_exceeded"})
        self.assertTrue(budget.tripped)
        transport.assert_called_once()

    def test_outreach(self):
        a, b = self.client.evaluate_notes_batch(self.notes[:2], BudgetState(30000, 1))
        sleep = Mock()
        with LeadStore(self.db) as store:
            self.cfg["outreach"].update(channels=["comment", "dm"], dry_run=True)
            executor = OutreachExecutor(self.cfg, store, self.vision, sleep)
            self.assertEqual([r.status for r in executor.execute(a)], ["dry_run"]*2)
            self.assertFalse(self.vision.comments or self.vision.dms)
            self.cfg["outreach"].update(enabled=True, dry_run=False, max_comments_per_day=1, max_dms_per_day=1)
            with patch("builtins.print") as log:
                self.assertEqual([r.status for r in executor.execute(a)], ["sent"]*2)
            wait_sec = sleep.call_args.args[0]
            channel = self.cfg["outreach"]["channels"][1]
            log.assert_any_call(f"[等待] 防风控随机间隔 {wait_sec:.0f} 秒后继续下一条触达（{channel}）...", flush=True)
            self.assertEqual([r.detail for r in executor.execute(a)], ["duplicate"]*2)
            self.assertEqual([r.detail for r in executor.execute(b)], ["daily_limit"]*2)
            self.assertEqual(len(self.vision.comments), 1)
            self.assertEqual(len(self.vision.dms), 1)
            sleep.assert_called_once()
            self.cfg["outreach"]["max_comments_per_day"] = 2
            self.vision.inject_risk = True
            with self.assertRaises(RiskPauseError):
                executor.execute(b)
            self.assertEqual(store.list_actions()[0]["status"], "paused_risk")
            # paused_risk conservatively counts toward daily quota and note dedup.
            self.assertEqual(store.count_actions_today("comment"), 2)
            self.assertTrue(store.has_outreach_for_note(b.note_id, "comment"))

    def test_mac_commands(self):
        mac = MacVisionProvider(self.cfg)
        with patch.object(mac, "_run", return_value="[]") as run, patch.object(Path, "is_file", return_value=False):
            path = mac.capture_screen()
            run.assert_called_with("screencapture", "-x", "-m", path)
            self.assertEqual(mac.run_ocr(path), [])
            run.assert_called_with("swift", str(ROOT / "scripts/mac_ocr.swift"), path)
            with patch.object(mac, "run_ocr", return_value=[OCRBlock("验证码", 1, 1, 1, 1)]):
                with self.assertRaises(RiskPauseError):
                    mac._click(["发送"])
                run.assert_called_with("screencapture", "-x", "-m", unittest.mock.ANY)
        with patch.object(mac, "_run") as run, patch.object(Path, "is_file", return_value=True):
            mac._swift("mac_input", "scroll", -4)
            run.assert_called_once_with(str(ROOT / "scripts/bin/mac_input"), "scroll", "-4")
        # URL-level captcha/login detection must raise RiskPauseError.
        with patch.object(mac, "_apple", side_effect=["Google Chrome", "https://www.xiaohongshu.com/login?redirect=1"]):
            with self.assertRaises(RiskPauseError):
                mac._check_focus()

    def test_mock_isolation_with_api_key(self):
        cfg = load_config(ROOT / "config.example.json")
        cfg["deepseek"]["api_key"] = "sk-real-key-should-not-be-called"
        runner = LeadAgentRunner(cfg, mode="mock")
        self.assertIs(runner.client.transport, mock_transport)
        db_path, export_dir = runner._resolve_storage_paths()
        self.assertEqual(db_path.name, "xhs_leads_mock.db")
        self.assertEqual(export_dir.name, "mock")

    def test_pipeline(self):
        self.cfg["outreach"].update(channels=["comment", "dm"], max_dms_per_day=5)
        runner = LeadAgentRunner(self.cfg)
        first = runner.run()
        self.assertEqual((first["notes_scanned"], first["notes_prefiltered"], first["leads_found"]), (6, 4, 4))
        self.assertGreater(first["tokens_used"], 0)
        runner.client.transport = Mock(side_effect=AssertionError("重复调用"))
        self.assertEqual(runner.run()["tokens_used"], 0)
        with LeadStore(self.db) as store:
            self.assertEqual(store.get_summary()["total_seen"], 6)
            self.assertEqual(len(store.list_runs()), 2)
            self.assertEqual(len(store.list_actions()), 6)
            self.assertEqual(store.list_leads(), json.loads((self.dir / "leads.json").read_text(encoding="utf8")))
        with (self.dir / "leads.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 4)

    def test_chrome_js_permission(self):
        import subprocess
        mac = MacVisionProvider(self.cfg)
        error = subprocess.CalledProcessError(1, "osascript", stderr="JavaScript through AppleScript is turned off")
        with patch.object(mac, "_apple", side_effect=error):
            with self.assertRaisesRegex(RuntimeError, "显示 -> 开发者 -> 允许 Apple Events 中的 JavaScript"):
                mac._js("return true")

    def mac_stub(self):
        mac = MacVisionProvider(self.cfg)
        mac._guard = Mock(return_value=([], str(self.dir / "screen.png")))
        mac._check_focus = Mock()
        mac._apple = Mock(return_value="123")
        mac._open = Mock()
        mac._run = Mock()
        mac._swift = Mock()
        mac._click = Mock(return_value=True)
        mac._js = Mock()
        mac.cfg.update(modes=["discover"], discover_channels=["推荐"], scroll_delay_range_sec=[0, 0])
        return mac

    @patch("xhs_agent.mac_vision.time.sleep")
    def test_feed_multiple_screens(self, sleep):
        mac = self.mac_stub()
        base = "https://www.xiaohongshu.com/"
        first = base + "explore/" + "a"*24 + "?xsec_token=abc"
        second = base + "search_result/" + "b"*24
        feed_url = base + "explore"
        mac._url = Mock(side_effect=[first, first, feed_url, second, second, feed_url])
        mac._read_note = Mock(side_effect=lambda nid, title, link, source: link)
        mac._js.side_effect = [
            [[base + "user/profile/" + "c"*24, "头像"], [first, "标题"]],
            True, True,
            dict(bottom=False, x=400, y=300),
            [[first, "重复"], [second, "次屏"]],
            True, True,
            dict(bottom=True),
        ]
        self.assertEqual(list(mac.discover_notes()), [first, second])
        mac._swift.assert_called_once_with("mac_input", "scroll", -4, 400, 300)
        # Only opens the feed page once; individual notes open & close in-page without new tabs.
        self.assertEqual(mac._open.call_count, 1)
        self.assertFalse(any("make new tab" in str(c) for c in mac._apple.call_args_list))

    def test_comment_scroll(self):
        mac = self.mac_stub()
        one = dict(body="正文", author="作者", comments=[["1", "甲", "第一条"]])
        two = dict(comments=[["2", "乙", "第二条"]])
        mac._js.side_effect = [one, True, two, True, two]
        note = mac._read_note("a"*24, "标题", "url", "推荐")
        self.assertEqual([c.content for c in note.comments], ["第一条", "第二条"])
        self.assertEqual((note.body, note.author), ("正文", "作者"))

    @patch("xhs_agent.mac_vision.time.sleep")
    def test_comment_tab(self, sleep):
        mac = self.mac_stub()
        lead = Mock(note_id="a"*24, note_url="https://www.xiaohongshu.com/explore/" + "a"*24)
        mac._url = Mock(return_value=lead.note_url)
        mac._js.side_effect = [False, True, True, "", True, "草稿", "clicked", ""]
        mac.post_comment(lead, "草稿")
        mac._open.assert_called_once_with(lead.note_url)
        mac._run.assert_called_once_with("pbcopy", stdin="草稿")
        self.assertIn("make new tab", mac._apple.call_args_list[0].args[0])
        self.assertIn("close (tab id 123", mac._apple.call_args.args[0])
        mac._js.side_effect = [False, True, True, "错误草稿"]
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            mac.post_comment(lead, "草稿")
        self.assertIn("close (tab id 123", mac._apple.call_args.args[0])
        # Send click ignored (editor still retains draft or modified non-empty text) must raise.
        mac._js.side_effect = [False, True, True, "草稿", "clicked", "草稿", "草稿", "草稿"]
        with self.assertRaisesRegex(RuntimeError, "未清空"):
            mac.post_comment(lead, "草稿")
        mac._js.side_effect = [False, True, True, "草稿", "clicked", "草稿(未发出)", "草稿(未发出)", "草稿(未发出)"]
        with self.assertRaisesRegex(RuntimeError, "未清空"):
            mac.post_comment(lead, "草稿")
        self.assertIn("close (tab id 123", mac._apple.call_args.args[0])

    @patch("xhs_agent.mac_vision.time.sleep")
    def test_comment_in_page_modal(self, sleep):
        lead = Mock(note_id="a"*24, note_url="https://www.xiaohongshu.com/explore/" + "a"*24)
        feed = "https://www.xiaohongshu.com/search_result?keyword=test"
        for start in (feed, lead.note_url):
            with self.subTest(start=start):
                mac = self.mac_stub()
                mac._url = Mock(side_effect=[start, lead.note_url, lead.note_url, feed])
                mac._compose = Mock()
                mac._js.side_effect = [True, True]
                mac.post_comment(lead, "草稿")
                mac._compose.assert_called_once_with(lead, "草稿")
                self.assertIn("target.click()", mac._js.call_args_list[0].args[0])
                self.assertIn("btn.click()", mac._js.call_args.args[0])
                mac._apple.assert_not_called()
                mac._open.assert_not_called()

    def test_dm_no_entry(self):
        mac = self.mac_stub()
        lead = Mock(note_id="a"*24, note_url="https://www.xiaohongshu.com/explore/" + "a"*24, matched_comment="")
        mac._url = Mock(return_value=lead.note_url)
        mac._js.side_effect = [{"status": "not_found", "href": None}, False]
        with self.assertRaisesRegex(RuntimeError, "网页版当前账号无私信入口，已保留话术至看板") as error:
            mac.send_dm(lead, "甲", "你好")
        self.assertNotIsInstance(error.exception, RiskPauseError)
        self.assertIn("close (tab id 123", mac._apple.call_args.args[0])
        # When matched_comment is set and commenter is not in DOM, refuse to fall back to author profile.
        comment_lead = Mock(note_id="a"*24, note_url=lead.note_url, matched_comment="求稳定API")
        mac._js.side_effect = [{"status": "comment_not_found", "href": None}]
        with self.assertRaisesRegex(RuntimeError, "无法唯一确认目标评论者主页"):
            mac.send_dm(comment_lead, "甲", "你好")

    @patch("xhs_agent.mac_vision.time.sleep")
    def test_scroll_feed_native_error_tolerated(self, sleep):
        import subprocess
        mac = self.mac_stub()
        mac._js.return_value = dict(bottom=False, x=-50, y=300)
        mac._swift.side_effect = subprocess.CalledProcessError(2, "mac_input")
        self.assertTrue(mac._scroll_feed())

    @patch("xhs_agent.mac_vision.time.sleep")
    def test_scroll_feed_window_fallback(self, sleep):
        mac = self.mac_stub()
        mac._js.side_effect = [dict(bottom=False, x=50, y=300), dict(bottom=True)]
        self.assertTrue(mac._scroll_feed())
        script = mac._js.call_args.args[0]
        self.assertIn("if (el.scrollTop === topBefore)\n                window.scrollBy(", script)
        self.assertIn("window.scrollY === windowBefore", script)
        self.assertIn("document.scrollingElement.scrollHeight", script)
        self.assertFalse(mac._scroll_feed())
        mac._swift.assert_called_once()

    def test_contact_during_discovery(self):
        self.cfg["deepseek"]["batch_size"] = 1
        events = []

        def scan():
            yield from self.notes
            events.append("done")

        with patch.object(MockVisionProvider, "discover_notes", side_effect=scan), \
             patch.object(OutreachExecutor, "execute", side_effect=lambda lead: events.append(lead.intent_level) or []):
            LeadAgentRunner(self.cfg).run()
        self.assertLess(events.index("high"), events.index("done"))
        self.assertEqual(events.count("high"), 3)
