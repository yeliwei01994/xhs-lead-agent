from __future__ import annotations

import json
import random
import re
import subprocess
import sys
import time
from contextlib import contextmanager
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
    def __init__(self, config, fallback_planner=None, is_seen_fn=None):
        self.cfg = config["discovery"]
        self.risk = config["prefilter"]["risk_popup_keywords"] + [
            "验证码", "请先登录", "滑块验证", "登录后查看", "安全校验", "拼图", "登录/注册"
        ]
        self.folder = ROOT / config["storage"]["screenshot_dir"]
        self.planner = fallback_planner
        self.is_seen_fn = is_seen_fn
        self._tab_id = None
        self._work_left_ratio = 0.0

    def _run(self, *args, stdin=None):
        if sys.platform != "darwin":
            raise RuntimeError("真实视觉仅支持 macOS")
        return subprocess.run(args, input=stdin, text=True, encoding="utf8", check=True,
                              stderr=subprocess.PIPE, stdout=subprocess.PIPE, timeout=90).stdout.strip()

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
        check_blocks = blocks
        if blocks and self._work_left_ratio > 0:
            max_x = max(b.x + b.w for b in blocks)
            cutoff = max_x * max(0.0, self._work_left_ratio - 0.02)
            right_blocks = [b for b in blocks if (b.x + b.w) >= cutoff]
            if right_blocks:
                check_blocks = right_blocks
        hit = detect_risk_popup(check_blocks, self.risk)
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
        if front == "Google Chrome" and url.startswith(("http://127.0.0.1:", "http://localhost:")):
            self._focus_xhs_window()
            url = self._url()
        lower_url = url.lower()
        if any(token in lower_url for token in ("/login", "captcha", "verify", "sec-", "risk")):
            raise RiskPauseError("检测到登录或安全验证页面", "url_risk")
        if front != "Google Chrome" or not url.startswith("https://www.xiaohongshu.com/"):
            raise RuntimeError("请将小红书置于主屏 Chrome 前台")

        if self._tab_id is not None:
            active = self._apple('tell application "Google Chrome" to get id of active tab of front window')
            if int(active) != self._tab_id:
                raise RuntimeError("临时标签页已切换，已中止操作")

    def _open_platform_url(self, url, base_url):
        if not url.startswith(base_url):
            raise ValueError("无效笔记链接")
        if self._tab_id is not None:
            self._apple(
                'tell application "Google Chrome"\n'
                '  activate\n'
                '  if (count of windows) = 0 then make new window\n'
                'end tell'
            )
            time.sleep(0.6)
            self._apple(f'tell application "Google Chrome" to set URL of tab id {self._tab_id} of front window to '
                        + json.dumps(url, ensure_ascii=False))
        else:
            # Keep the local dashboard (127.0.0.1 / localhost) visible on the left half of the screen
            # and run Xiaohongshu / Douyin in a separate Chrome window on the right half.
            tiled = self._apple(
                'tell application "Finder" to set screenBounds to bounds of window of desktop\n'
                'set screenW to item 3 of screenBounds\n'
                'set screenH to item 4 of screenBounds\n'
                'set splitX to round (screenW * 0.42)\n'
                'tell application "Google Chrome"\n'
                '  activate\n'
                '  if (count of windows) = 0 then make new window\n'
                f'  set targetBase to {json.dumps(base_url, ensure_ascii=False)}\n'
                f'  set targetUrl to {json.dumps(url, ensure_ascii=False)}\n'
                '  set consoleWinId to -1\n'
                '  repeat with w in windows\n'
                '    repeat with t in tabs of w\n'
                '      set u to (URL of t as text)\n'
                '      if u starts with "http://127.0.0.1:" or u starts with "http://localhost:" then\n'
                '        set consoleWinId to id of w\n'
                '        exit repeat\n'
                '      end if\n'
                '    end repeat\n'
                '    if consoleWinId is not -1 then exit repeat\n'
                '  end repeat\n'
                '  set workWinId to -1\n'
                '  repeat with w in windows\n'
                '    if (id of w) is not consoleWinId then\n'
                '      set tabIdx to 0\n'
                '      repeat with t in tabs of w\n'
                '        set tabIdx to tabIdx + 1\n'
                '        if (URL of t as text) starts with targetBase then\n'
                '          set workWinId to id of w\n'
                '          set active tab index of w to tabIdx\n'
                '          set URL of t to targetUrl\n'
                '          exit repeat\n'
                '        end if\n'
                '      end repeat\n'
                '    end if\n'
                '    if workWinId is not -1 then exit repeat\n'
                '  end repeat\n'
                '  if workWinId is -1 then\n'
                '    if consoleWinId is not -1 then\n'
                '      set wNew to make new window\n'
                '      set URL of active tab of wNew to targetUrl\n'
                '      set workWinId to id of wNew\n'
                '    else\n'
                '      set foundTab to false\n'
                '      repeat with w in windows\n'
                '        set tabIdx to 0\n'
                '        repeat with t in tabs of w\n'
                '          set tabIdx to tabIdx + 1\n'
                '          if (URL of t as text) starts with targetBase then\n'
                '            set workWinId to id of w\n'
                '            set active tab index of w to tabIdx\n'
                '            set URL of t to targetUrl\n'
                '            set foundTab to true\n'
                '            exit repeat\n'
                '          end if\n'
                '        end repeat\n'
                '        if foundTab then exit repeat\n'
                '      end repeat\n'
                '      if not foundTab then\n'
                '        tell front window\n'
                '          set t to make new tab at end of tabs\n'
                '          set active tab index to count of tabs\n'
                '          set URL of t to targetUrl\n'
                '        end tell\n'
                '      end if\n'
                '    end if\n'
                '  end if\n'
                '  if consoleWinId is not -1 and workWinId is not -1 then\n'
                '    set bounds of (first window whose id is consoleWinId) to {0, 25, splitX, screenH}\n'
                '    set bounds of (first window whose id is workWinId) to {splitX, 25, screenW, screenH}\n'
                '    set index of (first window whose id is workWinId) to 1\n'
                '    return "tiled"\n'
                '  end if\n'
                '  if workWinId is not -1 then set index of (first window whose id is workWinId) to 1\n'
                '  return "single"\n'
                'end tell'
            )
            self._work_left_ratio = 0.42 if tiled == "tiled" else 0.0
        time.sleep(random.uniform(*self.cfg["note_dwell_range_sec"]))
        self._check_focus()
        self._guard()

    def _open(self, url):
        self._open_platform_url(url, "https://www.xiaohongshu.com/")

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
        scale = self._image_scale(path) if self._work_left_ratio > 0 else None
        cutoff = scale[0] * (self._work_left_ratio - 0.02) if scale else None
        if cutoff is not None:
            blocks = [b for b in blocks if b.x + b.w >= cutoff]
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
                           and (cutoff is None or b.x + b.w >= cutoff)
                           and b.x <= plan["x"] <= b.x+b.w and b.y <= plan["y"] <= b.y+b.h]
        if not matches:
            Path(path).unlink(missing_ok=True)
            return False
        target = min(matches, key=lambda b: (len(b.text.strip()), b.y))
        width, _, points = scale or self._image_scale(path)
        Path(path).unlink(missing_ok=True)
        self._click_point(*target.center(), width, points)
        return True

    def discover_notes(self):
        seen = set()
        for mode in self.cfg["modes"]:
            search = mode == "search_hot"
            terms = list(self.cfg["keywords" if search else "discover_channels"])
            if len(terms) > 1:
                random.shuffle(terms)
            for term in terms:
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

                limit = self.cfg.get("max_feed_scrolls_per_term", 5)
                stale = 0
                term_seen_ids = set()
                for turn in range(limit + 1):
                    self._check_focus()
                    self._guard()
                    cards = self._js(r"""
                        return Array.from(document.querySelectorAll('a[href]'))
                          .filter(a => a.origin === location.origin &&
                            /^\/(explore|search_result)\/[a-f0-9]{24}$/i.test(a.pathname))
                          .map(a => [a.href, a.closest('section,.note-item')?.querySelector('.title')?.innerText
                              || a.innerText || a.querySelector('img')?.alt || ''])
                    """)
                    fresh = {}
                    skipped_old = 0
                    new_on_page = 0
                    for link, title in cards:
                        nid = self._note_id(link)
                        if not nid:
                            continue
                        if nid not in term_seen_ids:
                            term_seen_ids.add(nid)
                            new_on_page += 1
                        if nid in seen:
                            continue
                        if self.is_seen_fn and self.is_seen_fn(nid):
                            skipped_old += 1
                            continue
                        if nid not in fresh or "xsec_token=" in link:
                            fresh[nid] = link, title
                    print(
                        f"[翻页] 第 {turn + 1} 屏发现 {len(fresh)} 篇未读新笔记"
                        f"（跳过 {skipped_old} 篇已看，本轮累计 {len(seen)}/{self.cfg['max_notes_per_run']}）",
                        flush=True,
                    )
                    stale = 0 if new_on_page else stale + 1
                    for nid, (link, title) in fresh.items():
                        seen.add(nid)
                        print(f"[进帖] 页内打开笔记 {nid[:8]}：{title[:24]}", flush=True)
                        with self._note_modal(nid) as opened:
                            if not opened:
                                continue
                            note = self._read_note(nid, title, self._url(), f"{mode}:{term}")
                        print(f"[抓取] 已读取笔记 {nid[:8]}（正文 {len(getattr(note, 'body', ''))} 字，评论 {len(getattr(note, 'comments', ()))} 条）", flush=True)
                        yield note
                        if len(seen) >= self.cfg["max_notes_per_run"]:
                            return
                    if stale >= 2 or turn == limit or not self._scroll_feed():
                        break
                    print(f"[滚动] 已向下翻页，准备扫描第 {turn + 2} 屏...", flush=True)

    @staticmethod
    def _note_id(link):
        url = urlsplit(link)
        match = re.fullmatch(r"/(?:explore|search_result)/([a-fA-F0-9]{24})", url.path)
        if match and link.startswith("https://www.xiaohongshu.com/"):
            return match[1]

    def _js(self, script):
        code = "JSON.stringify((()=>{\n" + script + "\n})())"
        try:
            raw = self._apple('tell application "Google Chrome" to execute active tab of front window javascript '
                              + json.dumps(code, ensure_ascii=False))
        except subprocess.CalledProcessError as exc:
            error = str(exc.stderr or exc.output or exc)
            if any(t in error.lower() for t in ("applescript is turned off", "javascript through applescript",
                                                 "javascript from apple events", "允许 apple events", "通过 applescript")):
                raise RuntimeError("请在 Mac 顶部菜单栏开启「显示 -> 开发者 -> 允许 Apple Events 中的 JavaScript」") from exc
            raise
        return json.loads(raw)

    @contextmanager
    def _note_modal(self, nid):
        """Open a Xiaohongshu note card as an in-page modal and close it without creating new tabs."""
        clicked = self._js("const nid = " + json.dumps(nid) + ";" + r"""
            if (location.origin !== 'https://www.xiaohongshu.com') return false
            if (location.pathname === '/explore/' + nid || location.pathname === '/search_result/' + nid)
                return !!document.querySelector('.close-circle, .close-box, .close-mask-dark, [class*="close-circle"], [aria-label="关闭"]')?.getClientRects().length
            if (!['/explore', '/search_result', '/'].includes(location.pathname)) return false
            const links = [...document.querySelectorAll('a[href]')].filter(a =>
                a.origin === location.origin &&
                (a.pathname === '/explore/' + nid || a.pathname === '/search_result/' + nid))
            if (!links.length) return false
            const target = links.find(a => a.classList.contains('cover') && a.getClientRects().length)
                || links.find(a => a.getClientRects().length) || links[0]
            target.scrollIntoView({block: 'center', behavior: 'instant'})
            target.click()
            return true
        """)
        if not clicked:
            yield False
            return
        time.sleep(random.uniform(*self.cfg["note_dwell_range_sec"]))
        self._check_focus()
        self._guard()
        opened = self._note_id(self._url()) == nid
        try:
            yield opened
        finally:
            closed = False
            try:
                closed = bool(self._js(r"""
                    const btn = document.querySelector('.close-circle, .close-box, .close-mask-dark, [class*="close-circle"], [aria-label="关闭"]')
                    if (btn && btn.getClientRects().length) { btn.click(); return true }
                    return false
                """))
            except Exception:
                closed = False
            if not closed:
                self._apple('tell application "System Events" to key code 53')
            time.sleep(0.6)
            if self._note_id(self._url()) == nid:
                self._apple('tell application "System Events" to key code 53')
                time.sleep(0.5)

    @contextmanager
    def _temporary_tab(self, url):
        if not url.startswith("https://www.xiaohongshu.com/"):
            raise ValueError("无效链接")
        tab = int(self._apple('''tell application "Google Chrome"
            activate
            if (count of windows) = 0 then make new window
            repeat with w in windows
                if (URL of active tab of w as text) starts with "https://www.xiaohongshu.com/" then
                    set index of w to 1
                    exit repeat
                end if
            end repeat
            tell front window
                set t to make new tab at end of tabs
                set active tab index to count of tabs
                return id of t
            end tell
        end tell'''))
        self._tab_id = tab
        try:
            self._open(url)
            yield
        finally:
            self._tab_id = None
            self._apple(f'''tell application "Google Chrome"
                repeat with w in windows
                    if exists (tab id {tab} of w) then
                        close (tab id {tab} of w)
                        exit repeat
                    end if
                end repeat
            end tell''')

    def _scroll_feed(self):
        self._check_focus()
        self._guard()
        state = self._js("""
            let el = document.querySelector('.note-item, .feeds-container, a[href*="/explore/"]')
            while (el && !(el.scrollHeight > el.clientHeight && /auto|scroll/.test(getComputedStyle(el).overflowY)))
                el = el.parentElement
            el = el || document.scrollingElement
            const r = el === document.scrollingElement ? {left:0,top:0} : el.getBoundingClientRect()
            const x = r.left + el.clientWidth/2, y = r.top + el.clientHeight/2
            const topBefore = el.scrollTop, windowBefore = window.scrollY
            el.scrollBy(0, Math.max(400, el.clientHeight * 0.75))
            if (el.scrollTop === topBefore)
                window.scrollBy(0, Math.max(400, window.innerHeight * 0.75))
            const bottom = el.scrollTop === topBefore && window.scrollY === windowBefore
                && el.scrollTop + el.clientHeight >= el.scrollHeight - 2
                && window.scrollY + window.innerHeight >= document.scrollingElement.scrollHeight - 2
            return {bottom, x: Math.round(screenX + x), y: Math.round(screenY + outerHeight - innerHeight + y)}
        """)
        if state["bottom"]:
            return False
        self._check_focus()
        try:
            self._swift("mac_input", "scroll", -4, state["x"], state["y"])
        except subprocess.CalledProcessError:
            pass
        time.sleep(random.uniform(*self.cfg["scroll_delay_range_sec"]))
        return True

    def _read_note(self, nid, title, link, source):
        comments = {}
        author = body = ""
        limit = self.cfg.get("max_comment_scrolls", 3)
        for turn in range(limit + 1):
            self._check_focus()
            blocks, path = self._guard(keep=True)
            data = self._js("""
                const root = document.querySelector('#noteContainer,.note-container,.note-detail-mask') || document
                const text = (el, sel) => el.querySelector(sel)?.innerText.trim() || ''
                return {title:text(root,'#detail-title,.note-content .title'),
                    body:text(root,'#detail-desc,.note-content .desc'),
                    author:text(root,'.author-wrapper .name,.author-container .name,.note-author .name'),
                    comments:Array.from(root.querySelectorAll('.comment-item')).map(c =>
                        [c.id,text(c,'.author .name,.author a,.user-name'),text(c,'.content,.comment-content')])}
            """) or {}
            title = data.get("title") or title
            author = data.get("author") or author
            body = data.get("body") or body
            before = len(comments)
            for cid, name, content in data.get("comments", []):
                if content:
                    comments[cid or (name, content)] = CommentItem(cid or str(len(comments)), name, content)
            if turn == limit or (turn and len(comments) == before) or len(comments) >= self.cfg["max_comments_per_note"]:
                break
            if not self._js("""
                let el = document.querySelector('.comments-container,.comments-list,.comment-item,.note-scroller')
                while (el && !(el.scrollHeight > el.clientHeight && /auto|scroll/.test(getComputedStyle(el).overflowY)))
                    el = el.parentElement
                if (!el || el.scrollTop + el.clientHeight >= el.scrollHeight - 2) return false
                el.scrollBy(0, el.clientHeight * .9)
                return true
            """):
                break
            Path(path).unlink(missing_ok=True)
            time.sleep(random.uniform(*self.cfg["scroll_delay_range_sec"]))
        if not body and not comments:
            width, height, _ = self._image_scale(path)
            panel = sorted((b for b in blocks if b.x >= width*.42 and b.y >= height*.08 and b.text.strip()),
                           key=lambda b: (b.y, b.x))
            split = next((i for i, b in enumerate(panel) if "评论" in b.text), len(panel))
            body = "\n".join(b.text.strip() for b in panel[:split])
            author = author or (panel[0].text.strip() if split else "")
            tail = panel[split+1:]
            for i, (a, b) in enumerate(zip(tail[::2], tail[1::2])):
                comments[i] = CommentItem(str(i), a.text.strip(), b.text.strip())
        return NoteItem(nid, title, body, author, source, link, path,
                        list(comments.values())[:self.cfg["max_comments_per_note"]])

    def _verify_note(self, lead):
        self._check_focus()
        if self._note_id(self._url()) != lead.note_id:
            raise RuntimeError("无法确认笔记 URL")

    def _verify_recipient(self, user):
        self._guard()
        ok = self._js("const user = " + json.dumps(user, ensure_ascii=False) + """
            const headers = [...document.querySelectorAll('.chat-header,.im-header,.conversation-header,header,[class*="chat"][class*="header"],[class*="im"][class*="header"]')]
                .filter(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')
            if (!headers.length) return false
            return headers.some(h => [...h.querySelectorAll('a,span,div,p,h1,h2,h3')].some(e => e.innerText.trim() === user) || h.innerText.trim() === user)
        """)
        if not ok:
            raise RuntimeError("无法在私信顶栏确认收件人")

    def _compose(self, lead, message, user=None):
        self._check_focus()
        self._guard()
        visible = """
            const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden'
        """
        editor = visible + """
            const fields = [...document.querySelectorAll('#content-textarea,[contenteditable="true"],textarea')]
                .filter(e => visible(e) && !e.disabled && !e.readOnly && !e.closest('.search-input,.search-box'))
            const field = fields.find(e => e.id === 'content-textarea') ||
                (fields.length === 1 ? fields[0] : null)
        """
        if not user:
            self._js(editor + """
                if (!field) document.querySelector('.chat-wrapper .input-box,.engage-bar .input-box')?.click()
                if (!field) [...document.querySelectorAll('span,p,div[role="textbox"]')]
                    .find(e => visible(e) && /^说点什么[.…]*$/.test(e.innerText.trim()))?.click()
                return true
            """)
            time.sleep(.4)
        if not self._js(editor + """
            if (!field) return false
            field.focus()
            if (document.activeElement !== field) return false
            if ('value' in field) field.value = ''
            else field.textContent = ''
            field.dispatchEvent(new Event('input',{bubbles:true}))
            return true
        """):
            raise RuntimeError("无法确认输入框")
        self._run("pbcopy", stdin=message)
        self._check_focus()
        self._apple('tell application "System Events" to keystroke "v" using command down')
        time.sleep(.6)
        read = editor + """
            if (!field || document.activeElement !== field) return null
            return (field.value ?? field.innerText).trim()
        """
        value = self._js(read)
        if value == "":
            self._js(editor + "const draft = " + json.dumps(message, ensure_ascii=False) + """
                if (!field || document.activeElement !== field) return false
                if ('value' in field) field.value = draft
                else field.textContent = draft
                field.dispatchEvent(new InputEvent('input',{bubbles:true,data:draft,inputType:'insertText'}))
                return true
            """)
            time.sleep(.3)
            value = self._js(read)
        if not message.strip() or value != message.strip():
            raise RuntimeError("输入框内容与待发草稿不一致，已中止发送")
        if user:
            self._verify_recipient(user)
        else:
            self._verify_note(lead)
        self._guard()
        self._check_focus()
        result = self._js(editor + "const expected = " + json.dumps(message.strip(), ensure_ascii=False) + """
            if (field && (field.value ?? field.innerText).trim() !== expected) return 'invalid'
            if (!field || document.activeElement !== field) return 'invalid'
            const buttons = [...document.querySelectorAll('button,[role="button"],.send,.send-btn')]
                .filter(e => visible(e) && e.innerText.trim() === '发送')
            if (!buttons.length) return 'missing'
            const b = buttons[0]
            if (buttons.length !== 1 || b.disabled || b.matches('.disabled,[aria-disabled=true]') ||
                getComputedStyle(b).pointerEvents === 'none') return 'invalid'
            b.click()
            return 'clicked'
        """)
        if result != "clicked" and not (result == "missing" and self._click(["发送"])):
            raise RuntimeError("无法确认发送按钮")
        cleared = False
        last_remaining = ""
        snippet = message.strip()[:12]
        for _ in range(3):
            time.sleep(1.0)
            remaining = self._js(editor + "const snippet = " + json.dumps(snippet, ensure_ascii=False) + ";" + r"""
                if (!field) return ''
                const raw = (field.value ?? field.innerText ?? '').replace(/[\u200B-\u200D\uFEFF\u00A0]/g, '').trim()
                if (!raw) return ''
                if (/^(说点什么|爱评论的人|发一条友善|留下你的)/.test(raw)) return ''
                if (snippet && [...document.querySelectorAll('.comment-item,.comments-container,.list-container')]
                    .some(c => (c.innerText || '').includes(snippet))) return ''
                return raw
            """)
            last_remaining = str(remaining or "")
            if last_remaining == "" or last_remaining.startswith(("说点什么", "爱评论的人", "发一条友善")):
                cleared = True
                break
        if not cleared:
            raise RuntimeError(f"点击发送后输入框未清空（残留：{last_remaining[:20]}），无法确认已成功提交")
        self._guard()

    def _focus_xhs_window(self):
        try:
            self._apple(
                'tell application "Google Chrome"\n'
                '  repeat with w in windows\n'
                '    if (URL of active tab of w as text) starts with "https://www.xiaohongshu.com/" then\n'
                '      set index of w to 1\n'
                '      exit repeat\n'
                '    end if\n'
                '  end repeat\n'
                'end tell'
            )
        except Exception:
            pass

    def post_comment(self, lead, message):
        print(f"[自动评论] 正在打开笔记 {lead.note_id[:8]} 准备留言：{message[:24]}", flush=True)
        try:
            url = self._url()
            if url.startswith(("http://127.0.0.1:", "http://localhost:")):
                self._focus_xhs_window()
                url = self._url()
        except subprocess.CalledProcessError:
            url = ""
        opened = False
        norm_path = urlsplit(url).path.rstrip("/") or "/"
        if url.startswith("https://www.xiaohongshu.com/") and (
                norm_path in ("/", "/explore", "/search_result") or self._note_id(url) == lead.note_id):
            self._check_focus()
            with self._note_modal(lead.note_id) as opened:
                if opened:
                    self._verify_note(lead)
                    self._compose(lead, message)
        if not opened:
            with self._temporary_tab(lead.note_url):
                self._verify_note(lead)
                self._compose(lead, message)
        print(f"[发送成功] 评论已发出：{message[:24]}", flush=True)

    def send_dm(self, lead, user, message):
        print(f"[自动私信] 正在检查用户 {user} 是否有私信入口...", flush=True)
        with self._temporary_tab(lead.note_url):
            self._verify_note(lead)
            matched_comment = (getattr(lead, "matched_comment", "") or "").strip()
            profile = self._js(
                "const user = " + json.dumps(user, ensure_ascii=False) + ";\n"
                "const snippet = " + json.dumps(matched_comment[:12], ensure_ascii=False) + ";\n"
                """
                const pickUnique = links => {
                    const valid = links.filter(a => a && a.origin === location.origin && a.innerText.trim() === user)
                    return new Set(valid.map(a => a.pathname)).size === 1 ? valid[0].href : null
                }
                if (snippet) {
                    const items = [...document.querySelectorAll('.comment-item')]
                        .filter(c => (c.innerText || '').includes(snippet))
                    if (!items.length) return {status: 'comment_not_found', href: null}
                    const links = items.flatMap(c => [...c.querySelectorAll('a[href*="/user/profile/"]')])
                    const href = pickUnique(links)
                    return href ? {status: 'ok', href} : {status: 'ambiguous', href: null}
                }
                const links = [...document.querySelectorAll('a[href*="/user/profile/"]')]
                const href = pickUnique(links)
                return href ? {status: 'ok', href} : {status: 'not_found', href: null}
                """
            ) or {}
            if profile.get("status") in ("comment_not_found", "ambiguous"):
                raise RuntimeError("当前页面无法唯一确认目标评论者主页，已取消私信并保留话术至看板")
            href = profile.get("href")
            if href:
                self._open(href)
                if urlsplit(self._url()).path != urlsplit(href).path:
                    raise RuntimeError("无法确认目标用户主页")
            if not self._js("const user = " + json.dumps(user, ensure_ascii=False) + """
                const root = location.pathname.startsWith('/user/profile/') ? document :
                    [...document.querySelectorAll('.author-wrapper,.author-container,.comment-item')]
                        .find(e => e.querySelector('a[href*="/user/profile/"]')?.innerText.trim() === user)
                if (!root) return false
                const b = [...root.querySelectorAll('button,a,span,div[role="button"],.message-btn')]
                    .find(e => e.getClientRects().length && !e.disabled && e.innerText.trim() === '私信')
                if (!b) return false
                const a = b.closest('a')
                if (a) a.target = '_self'
                b.click()
                return true
            """):
                raise RuntimeError("网页版当前账号无私信入口，已保留话术至看板")
            time.sleep(1.5)
            self._check_focus()
            self._verify_recipient(user)
            self._compose(lead, message, user)
