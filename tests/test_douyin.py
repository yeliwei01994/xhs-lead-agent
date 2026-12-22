from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from xhs_agent.config import ROOT, load_config
from xhs_agent.douyin_vision import BASE, NO_DM, DouyinVisionProvider
from xhs_agent.models import LeadResult, OCRBlock, RiskPauseError
from xhs_agent.runner import LeadAgentRunner


class DouyinTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(ROOT / "config.example.json")
        self.cfg["discovery"].update(modes=["search_hot"], keywords=["测试"],
                                     max_feed_scrolls_per_term=1, max_comment_scrolls=1)
        self.v = DouyinVisionProvider(self.cfg)
        self.lead = SimpleNamespace(note_id="dy_2", note_url=BASE + "video/2")
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_config(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            self.cfg["discovery"].pop("platform")
            for platform in (None, "douyin", "other"):
                if platform:
                    self.cfg["discovery"]["platform"] = platform
                path.write_text(json.dumps(self.cfg), encoding="utf8")
                if platform == "other":
                    with self.assertRaisesRegex(ValueError, "^platform$"):
                        load_config(path)
                else:
                    self.assertEqual(load_config(path)["discovery"]["platform"], platform or "xhs")
        with self.assertRaisesRegex(ValueError, "^platform$"):
            LeadAgentRunner(self.cfg, platform="")

    def test_urls(self):
        for path in ("video/123", "note/123?foo=1", "search/a?modal_id=123"):
            self.assertEqual(self.v._note_id(BASE + path), "dy_123")
        self.v._apple = Mock()
        for link in ("https://www.douyin.com.fake/video/123", "http://www.douyin.com/video/1"):
            self.assertIsNone(self.v._note_id(link))
            with self.assertRaises(ValueError):
                self.v._open(link)
            with self.assertRaises(ValueError), self.v._temporary_tab(link):
                pass
        self.v._apple.assert_not_called()

    def test_risk(self):
        for token in ("login", "captcha", "verify", "passport", "risk"):
            self.v._apple = Mock(side_effect=["Google Chrome", BASE + token])
            with self.assertRaises(RiskPauseError):
                self.v._check_focus()
        self.v.capture_screen = Mock(return_value="mock.png")
        self.v.run_ocr = Mock(return_value=[OCRBlock("旋转图片", 0, 0, 1, 1)])
        with self.assertRaises(RiskPauseError):
            self.v._guard()

    def prepare(self):
        v = self.v
        v._apple = Mock(return_value="42")
        v._run = Mock()
        v._open = Mock()
        v._url = Mock(return_value=self.lead.note_url)
        v._check_focus = Mock()
        v._guard = Mock(return_value=([], "mock.png"))
        v._click = Mock(return_value=False)
        return v

    @patch("xhs_agent.douyin_vision.time.sleep")
    def test_discovery(self, sleep):
        v = self.prepare()
        v.is_seen_fn = Mock(side_effect=lambda nid: nid == "dy_1")
        v._url = Mock(side_effect=[self.lead.note_url, self.lead.note_url, self.lead.note_url, self.lead.note_url, BASE + "search/test"])
        v._js = Mock(side_effect=[[[BASE+"video/1", "旧"]], True,
                                  [[self.lead.note_url, "新"]], True, True,
                                  {"comments": [["a", "甲", "一"]]}, True,
                                  {"body": "描述", "comments": [["b", "乙", "二"]]}, True])
        with patch.object(Path, "unlink"):
            note, = v.discover_notes()
        self.assertEqual(note.source_section, "douyin:search_hot:测试")
        self.assertEqual([c.content for c in note.comments], ["一", "二"])
        # Only opens the search feed once; video opens & closes in-page modal without new tabs.
        self.assertEqual(v._open.call_count, 1)
        self.assertIsNone(v._tab_id)

    @patch("xhs_agent.douyin_vision.time.sleep")
    def test_comment(self, sleep):
        v = self.prepare()
        # In-page comment when already on target video URL (no new tab).
        v._js = Mock(side_effect=[False, True, True, "草稿", "clicked", ""])
        v.post_comment(self.lead, "草稿")
        v._run.assert_called_once_with("pbcopy", stdin="草稿")
        self.assertFalse(any("make new tab" in str(c) for c in v._apple.call_args_list))
        # Fallback to temporary tab when current page is not Douyin.
        v._url.side_effect = ["https://example.com/", self.lead.note_url, self.lead.note_url, self.lead.note_url, self.lead.note_url]
        v._js = Mock(side_effect=[False, True, True, "错误"])
        with self.assertRaisesRegex(RuntimeError, "不一致"):
            v.post_comment(self.lead, "草稿")
        self.assertIn("close (tab id 42", v._apple.call_args.args[0])
        self.assertEqual(v._js.call_count, 4)

    def test_no_dm(self):
        v = self.prepare()
        v._url.side_effect = [self.lead.note_url, self.lead.note_url, BASE+"user/abc"]
        v._js = Mock(side_effect=[BASE+"user/abc", False])
        with self.assertRaisesRegex(RuntimeError, NO_DM):
            v.send_dm(self.lead, "甲", "你好")
        v._run.assert_not_called()

    def test_dm_recipient(self):
        v = self.prepare()
        with self.assertRaisesRegex(RuntimeError, "离开视频页"):
            v._verify_recipient("甲")
        v._url.return_value = BASE + "user/abc"
        v._js = Mock(side_effect=["restricted", False, True])
        with self.assertRaisesRegex(RuntimeError, NO_DM):
            v._verify_recipient("甲")
        with self.assertRaisesRegex(RuntimeError, "顶栏"):
            v._verify_recipient("甲")
        v._verify_recipient("甲")
        v._run.assert_not_called()

    def test_platform_history(self):
        self.cfg["deepseek"]["api_key"] = "mock"
        for platform, expected, provider in (("douyin", "dy_2", "DouyinVisionProvider"),
                                             ("xhs", "a"*24, "MacVisionProvider")):
            with self.subTest(platform=platform), patch("xhs_agent.runner.LeadStore") as db, \
                    patch("xhs_agent.runner." + provider) as vision, \
                    patch("xhs_agent.runner.OutreachExecutor") as executor:
                store = db.return_value.__enter__.return_value
                store.list_leads.return_value = [
                    LeadResult(nid, True, "both", "high", "", [], [], "", "").to_dict()
                    for nid in ("dy_2", "a"*24)]
                store.has_outreach_for_note.return_value = False
                LeadAgentRunner(self.cfg, mode="mac", platform=platform).run()
                store.start_run.assert_called_once_with("mac")
                self.assertIs(vision.call_args.kwargs["is_seen_fn"], store.is_note_seen)
                execute = executor.return_value.execute
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[0].note_id, expected)
