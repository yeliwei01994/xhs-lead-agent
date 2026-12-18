from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .config import ROOT
from .models import CommentItem, NoteItem, OCRBlock, RiskPauseError
from .prefilter import detect_risk_popup


class BudgetStop(RuntimeError):
    pass


class VisionProvider(ABC):
    @abstractmethod
    def discover_notes(self): ...

    @abstractmethod
    def capture_screen(self): ...

    @abstractmethod
    def run_ocr(self, path): ...

    @abstractmethod
    def post_comment(self, lead, message): ...

    @abstractmethod
    def send_dm(self, lead, user, message): ...


class MockVisionProvider(VisionProvider):
    def __init__(self, fixture_path=None, inject_risk=False):
        self.path = Path(fixture_path or ROOT / "fixtures/mock_feed.json")
        self.feed = json.loads(self.path.read_text(encoding="utf-8-sig"))
        self.inject_risk = inject_risk
        self.comments = []
        self.dms = []

    def capture_screen(self):
        return str(self.path)

    def run_ocr(self, path):
        return [OCRBlock(self.feed["risk_popup"], 0, 0, 100, 20)] if self.inject_risk else []

    def _guard(self):
        if self.inject_risk:
            raise RiskPauseError(self.feed["risk_popup"], "请完成安全验证")

    def discover_notes(self):
        self._guard()
        for item in self.feed["notes"]:
            yield NoteItem(**{**item, "comments": [CommentItem(**c) for c in item["comments"]]})

    def post_comment(self, lead, message):
        self._guard()
        self.comments.append((lead.note_id, message))

    def send_dm(self, lead, user, message):
        self._guard()
        self.dms.append((user, message))


class MacVisionProvider(VisionProvider):
    def __init__(self, config, fallback_planner=None):
        self.cfg = config["discovery"]
        self.risk = config["prefilter"]["risk_popup_keywords"] + [
            "验证码", "请先登录", "滑块验证", "登录后查看", "安全校验", "拼图", "登录/注册"
        ]
        self.folder = ROOT / config["storage"]["screenshot_dir"]
        self.planner = fallback_planner

    def _run(self, *args, stdin=None):
        if sys.platform != "darwin":
            raise RuntimeError("真实视觉仅支持 macOS")
        return subprocess.run(args, input=stdin, text=True, encoding="utf8", check=True,
                              stdout=subprocess.PIPE, timeout=90).stdout.strip()

    def _swift(self, name, *args):
        binary = ROOT / "scripts/bin" / name
        cmd = [str(binary)] if binary.is_file() else ["swift", str(ROOT / "scripts" / (name + ".swift"))]
        return self._run(*cmd, *map(str, args))

    def capture_screen(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        path = str(self.folder / (uuid4().hex + ".png"))
        self._run("screencapture", "-x", "-m", path)
        return path

    def run_ocr(self, path):
        return [OCRBlock(**row) for row in json.loads(self._swift("mac_ocr", path))]

    def _guard(self, keep=False):
        path = self.capture_screen()
        blocks = self.run_ocr(path)
        hit = detect_risk_popup(blocks, self.risk)
        if hit or not blocks:
            raise RiskPauseError(hit or "无法确认屏幕状态", hit or "", path)
        if not keep:
            Path(path).unlink(missing_ok=True)
        return blocks, path

    def _apple(self, script):
        return self._run("osascript", "-e", script)

    def _url(self):
        return self._apple('tell application "Google Chrome" to get URL of active tab of front window')

    def _check_focus(self):
        front = self._apple('tell application "System Events" to get name of first application process whose frontmost is true')
        url = self._url()
        lower_url = url.lower()
        if any(token in lower_url for token in ("/login", "captcha", "verify", "sec-", "risk")):
            raise RiskPauseError("检测到登录或安全验证页面", "url_risk")
        if front != "Google Chrome" or not url.startswith("https://www.xiaohongshu.com/"):
            raise RuntimeError("请将小红书置于主屏 Chrome 前台")

    def _open(self, url):
        if not url.startswith("https://www.xiaohongshu.com/"):
            raise ValueError("无效笔记链接")
        self._apple(
            'tell application "Google Chrome"\n'
            '  activate\n'
            '  if (count of windows) = 0 then make new window\n'
            'end tell'
        )
        time.sleep(0.6)
        self._apple('tell application "Google Chrome" to set URL of active tab of front window to ' + json.dumps(url))
        time.sleep(random.uniform(*self.cfg["note_dwell_range_sec"]))
        self._check_focus()
        self._guard()

    def _image_scale(self, path):
        info = self._run("sips", "-g", "pixelWidth", "-g", "pixelHeight", path)
        width = int(re.search(r"pixelWidth:\s*(\d+)", info).group(1))
        height = int(re.search(r"pixelHeight:\s*(\d+)", info).group(1))
        points = float(self._run("osascript", "-l", "JavaScript", "-e",
            "ObjC.import('AppKit'); $.NSScreen.screens.objectAtIndex(0).frame.size.width"))
        return width, height, points

    def _click_point(self, cx, cy, width, points):
        self._check_focus()
        scale = points / width
        self._swift("mac_input", "click", round(cx * scale), round(cy * scale))
        time.sleep(1.0)

    def _click(self, labels, fallback=False):
        blocks, path = self._guard(keep=True)
        matches = [b for b in blocks if b.text.strip() in labels and b.confidence >= .60]
        if not matches:
            matches = [b for b in blocks if any(lbl in b.text.strip() for lbl in labels) and b.confidence >= .60]
        if not matches and fallback and self.planner:
            plan = self.planner(blocks, "/".join(labels), screenshot_path=path)
            if plan.get("reason") in ("fallback_budget_exceeded", "token_budget_exceeded"):
                Path(path).unlink(missing_ok=True)
                raise BudgetStop(plan["reason"])
            if plan["action"] == "scroll":
                Path(path).unlink(missing_ok=True)
                self._guard()
                self._check_focus()
                self._swift("mac_input", "scroll", -4)
                time.sleep(random.uniform(*self.cfg["scroll_delay_range_sec"]))
                return self._click(labels)
            if plan["action"] == "click":
                blocks, _ = self._guard()
                matches = [b for b in blocks if any(s in b.text for s in labels)
                           and b.x <= plan["x"] <= b.x+b.w and b.y <= plan["y"] <= b.y+b.h]
        if not matches:
            Path(path).unlink(missing_ok=True)
            return False
        target = min(matches, key=lambda b: (len(b.text.strip()), b.y))
        width, _, points = self._image_scale(path)
        Path(path).unlink(missing_ok=True)
        self._click_point(*target.center(), width, points)
        return True

    def discover_notes(self):
        seen = set()
        for mode in self.cfg["modes"]:
            search = mode == "search_hot"
            for term in self.cfg["keywords" if search else "discover_channels"]:
                url = "https://www.xiaohongshu.com/" + (
                    "search_result?keyword=" + quote(term) + "&source=web_search_result_notes" if search else "explore")
                print(f"[浏览] 正在打开{'搜索' if search else '频道'}：{term}", flush=True)
                self._open(url)
                if search:
                    if self._click(["筛选"]):
                        time.sleep(0.5)
                        if not self._click(["最热", "最多点赞"]):
                            print(f"[提示] 未找到“最热/最多点赞”按钮，直接浏览当前搜索结果：{term}", flush=True)
                    else:
                        self._click(["最热", "最多点赞"])
                else:
                    if not self._click([term]):
                        print(f"[提示] 未找到频道“{term}”，直接浏览当前发现页", flush=True)

                blocks, feed_path = self._guard(keep=True)
                width, height, points = self._image_scale(feed_path)
                Path(feed_path).unlink(missing_ok=True)

                # Pick likely post title blocks inside the main feed area (skip top nav & left sidebar).
                raw_candidates = [
                    b for b in blocks
                    if b.x >= width * 0.14 and b.y >= height * 0.16
                    and len(b.text.strip()) >= 6 and b.confidence >= 0.60
                ]
                raw_candidates.sort(key=lambda b: (b.y, b.x))
                candidates = []
                for b in raw_candidates:
                    if any(abs(b.x - prev.x) < width * 0.12 and abs(b.y - prev.y) < height * 0.08 for prev in candidates):
                        continue
                    candidates.append(b)
                print(f"[识别] 当前屏发现 {len(candidates)} 个候选帖子卡片", flush=True)

                consecutive_nav_failures = 0
                for title in candidates:
                    print(f"[进帖] 点击卡片：{title.text[:28]}", flush=True)
                    old_tabs = int(self._apple('tell application "Google Chrome" to count of tabs of front window'))
                    self._click_point(*title.center(), width, points)
                    time.sleep(random.uniform(*self.cfg["note_dwell_range_sec"]))
                    page, path = self._guard(keep=True)
                    self._check_focus()
                    new_tabs = int(self._apple('tell application "Google Chrome" to count of tabs of front window'))
                    link = self._url()
                    match = re.fullmatch(r"/(?:explore|search_result)/([a-f0-9]{24})", urlsplit(link).path)
                    if not match:
                        Path(path).unlink(missing_ok=True)
                        if new_tabs > old_tabs:
                            # Clicked an author name or link that opened a new tab; close it and stay on feed.
                            self._apple('tell application "Google Chrome" to close active tab of front window')
                            time.sleep(0.6)
                            continue
                        consecutive_nav_failures += 1
                        self._apple('tell application "System Events" to key code 53')
                        time.sleep(0.8)
                        self._guard()
                        if consecutive_nav_failures >= 5:
                            raise RiskPauseError("连续点击帖子未进入详情页，疑似存在图形验证或弹窗阻挡")
                        continue
                    consecutive_nav_failures = 0
                    nid = match[1]
                    if nid not in seen:
                        seen.add(nid)
                        # Extract right-hand detail panel (title + body + comments).
                        panel = sorted(
                            [b for b in page if b.x >= width * 0.42 and b.y >= height * 0.08 and b.text.strip()],
                            key=lambda b: (b.y, b.x),
                        )
                        if not panel:
                            panel = sorted([b for b in page if b.text.strip()], key=lambda b: (b.y, b.x))
                        split = next((i for i, b in enumerate(panel) if "评论" in b.text), len(panel))
                        body_lines = [b.text.strip() for b in panel[:split]]
                        tail = panel[split + 1:]
                        comments = [
                            CommentItem(str(i), a.text.strip(), b.text.strip())
                            for i, (a, b) in enumerate(zip(tail[::2], tail[1::2]))
                        ]
                        author = body_lines[0] if body_lines else ""
                        note_title = title.text.strip()
                        body_text = "\n".join(body_lines)
                        print(f"[抓取] 已读取帖子 {nid[:8]}（正文 {len(body_text)} 字，评论 {len(comments)} 条）", flush=True)
                        yield NoteItem(
                            nid, note_title, body_text, author, f"{mode}:{term}",
                            link, path, comments[:self.cfg["max_comments_per_note"]]
                        )
                    else:
                        Path(path).unlink(missing_ok=True)
                    if len(seen) >= self.cfg["max_notes_per_run"]:
                        return
                    self._guard()
                    self._check_focus()
                    self._apple('tell application "System Events" to key code 53')
                    time.sleep(1.0)

    def _send(self, lead, message, user=None):
        print(f"[自动{'私信' if user else '评论'}] 打开帖子 {lead.note_id[:8]}：{lead.note_title[:20]}", flush=True)
        self._open(lead.note_url)
        blocks, _ = self._guard()
        if lead.note_id not in urlsplit(self._url()).path:
            raise RuntimeError("无法确认笔记 URL")
        if user:
            if not self._click([user]) or not self._click(["私信"]):
                raise RuntimeError("无法定位私信入口")
            dm_url = self._url()
            dm_path = urlsplit(dm_url).path.lower()
            if dm_url == lead.note_url or not any(seg in dm_path for seg in ("/im", "/chat", "/message", "/user/")):
                raise RuntimeError("无法确认已进入私信对话页")
            dm_blocks, _ = self._guard()
            max_y = max((b.y + b.h for b in dm_blocks), default=1.0)
            header_users = [b for b in dm_blocks if user in b.text.strip() and b.y <= max_y * 0.25]
            if not header_users:
                raise RuntimeError("无法在私信顶栏确认收件人")
        if not self._click(["发送消息", "输入消息"] if user else ["说点什么...", "说点什么…", "说点什么"]):
            raise RuntimeError("无法确认输入框")
        self._guard()
        self._check_focus()
        # Clear any existing draft before pasting to avoid appending to stale text.
        self._apple('tell application "System Events" to keystroke "a" using command down')
        self._apple('tell application "System Events" to key code 51')
        self._run("pbcopy", stdin=message)
        self._guard()
        self._check_focus()
        self._apple('tell application "System Events" to keystroke "v" using command down')
        time.sleep(.6)
        focused_val = ""
        try:
            focused_val = self._apple(
                'tell application "System Events" to tell process "Google Chrome" to get value of attribute "AXValue" of (value of attribute "AXFocusedUIElement")'
            ).strip()
        except Exception:
            focused_val = ""
        if focused_val:
            if focused_val != message.strip():
                raise RuntimeError("输入框内容与待发草稿不一致，已中止发送")
        else:
            page, _ = self._guard()
            page_text = "".join(b.text for b in page)
            if message.strip()[:8] not in page_text:
                raise RuntimeError("未在输入框检测到已粘贴的草稿内容，已中止发送")
        if not user and lead.note_id not in urlsplit(self._url()).path:
            raise RuntimeError("评论页面已跳转，已中止发送")
        if user:
            cur_dm_blocks, _ = self._guard()
            max_y = max((b.y + b.h for b in cur_dm_blocks), default=1.0)
            if not any(user in b.text.strip() and b.y <= max_y * 0.25 for b in cur_dm_blocks):
                raise RuntimeError("发送前复核失败：当前私信顶栏不再是目标收件人")
        if not self._click(["发送"]):
            raise RuntimeError("无法确认发送按钮")
        print(f"[发送成功] {'私信 ' + user if user else '评论'}：{message[:24]}", flush=True)
        self._guard()

    def post_comment(self, lead, message):
        self._send(lead, message)

    def send_dm(self, lead, user, message):
        self._send(lead, message, user)
