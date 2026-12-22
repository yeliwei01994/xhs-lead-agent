from __future__ import annotations

import json
import random
import re
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from .mac_vision import MacVisionProvider
from .models import CommentItem, NoteItem, RiskPauseError

BASE = "https://www.douyin.com/"
NO_DM = "抖音未开放私信入口或受陌生人限制"
CARDS = 'a[href*="/video/"],a[href*="/note/"],a[href*="modal_id="]'
COMMENTS = '[data-e2e="comment-item"],.comment-item'


COMMENT_DOM = r"""
    const visible = e => {
        if (!e || e.closest('[hidden],[inert],[aria-hidden="true"]')) return false
        const r = e.getBoundingClientRect()
        if (!r.width || !r.height || r.right <= 0 || r.left >= innerWidth ||
            r.bottom <= 0 || r.top >= innerHeight) return false
        for (let n = e; n; n = n.parentElement) {
            const style = getComputedStyle(n)
            if (style.visibility !== 'visible' || style.opacity === '0') return false
        }
        const hit = document.elementFromPoint((Math.max(0,r.left)+Math.min(innerWidth,r.right))/2,
            (Math.max(0,r.top)+Math.min(innerHeight,r.bottom))/2)
        return !!hit && e.contains(hit)
    }
    const right = e => {
        const r = e.getBoundingClientRect()
        return r.left + r.width/2 >= innerWidth*.5 && visible(e)
    }
    const excluded = e => e.closest('[role="search"],[role="searchbox"],[type="search"],[data-e2e*="search" i],[class*="search-input" i],[class*="searchInput" i],[class*="danmu" i],[class*="barrage" i],[class*="bullet" i],[class*="xg-controls" i],xg-controls') ||
        /弹幕|搜索/.test([e.placeholder,e.ariaLabel,e.getAttribute('data-placeholder')].join(' '))
    const bottom = e => e.getBoundingClientRect().bottom >= innerHeight*.55 && right(e) && !excluded(e)
    const editSel = '.public-DraftEditor-content,[contenteditable]:not([contenteditable="false"]),textarea,[role="textbox"]'
    const usable = e => e && !e.disabled && !e.readOnly && !e.matches('[aria-readonly=true],[aria-disabled=true]') &&
        bottom(e) && !/弹幕/.test(e.getAttribute('title') || '') &&
        (e.isContentEditable || e.matches('textarea,input,[role="textbox"]'))
    const fields = [...document.querySelectorAll(editSel)].filter(usable)
        .sort((a,b) => b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom)
    const active = document.activeElement
    const focused = active && active !== document.body && active !== document.documentElement &&
        (usable(active) ? active : [...active.querySelectorAll(editSel)].find(usable))
    const field = focused || fields[0]
    const tab = () => [...document.querySelectorAll('div,span,button,a,[role="tab"]')].find(e =>
        /^评论(?:\s*[（(]?[\d.万千kKwW]+[）)]?)?$/.test(e.textContent.trim()) &&
        e.getBoundingClientRect().top <= innerHeight*.3 && e.getBoundingClientRect().height <= 60 &&
        right(e) && !excluded(e))
    const hint = () => [...document.querySelectorAll('div,span,p')].find(e =>
        /^(留下你的精彩评论|善语结善缘|说点什么)/.test(e.textContent.trim()) &&
        e.getBoundingClientRect().height <= 100 && bottom(e))
    const diagnostic = () => 'path=' + location.pathname.slice(0,80) + ' fields=' + fields.length +
        ' active=' + active?.tagName + '.' + String(active?.className || '').slice(0,60).replace(/\s+/g,'.') +
        ' tab=' + !!tab()
"""


class DouyinVisionProvider(MacVisionProvider):
    def __init__(self, config, fallback_planner=None, is_seen_fn=None):
        super().__init__(config, fallback_planner, is_seen_fn)
        self.risk.extend(["请完成验证", "旋转图片", "拖动滑块", "登录即可查看", "验证身份"])

    @staticmethod
    def _note_id(link):
        if not link.startswith(BASE):
            return None
        url = urlsplit(link)
        match = re.fullmatch(r"/(?:video|note)/([0-9]+)/?", url.path)
        ids = parse_qs(url.query).get("modal_id", [])
        if match:
            ids.append(match[1])
        if len(set(ids)) == 1 and re.fullmatch("[0-9]+", ids[0]):
            return "dy_" + ids[0]

    def _check_focus(self):
        front = self._apple('tell application "System Events" to get name of first application process whose frontmost is true')
        url = self._url()
        if front == "Google Chrome" and url.startswith(("http://127.0.0.1:", "http://localhost:")):
            self._focus_douyin_window()
            url = self._url()
        lower_url = url.lower()
        if any(token in lower_url for token in ("login", "passport", "captcha", "verify", "sec-", "risk")):
            raise RiskPauseError("检测到登录或安全验证页面", "url_risk")
        if front != "Google Chrome" or not url.startswith(BASE):
            raise RuntimeError("请将抖音置于主屏 Chrome 前台")

        if self._tab_id is not None:
            active = self._apple('tell application "Google Chrome" to get id of active tab of front window')
            if int(active) != self._tab_id:
                raise RuntimeError("临时标签页已切换，已中止操作")

    def _open(self, url):
        self._open_platform_url(url, BASE)

    @contextmanager
    def _temporary_tab(self, url):
        if not url.startswith(BASE):
            raise ValueError("无效链接")
        tab = int(self._apple('''tell application "Google Chrome"
            activate
            if (count of windows) = 0 then make new window
            repeat with w in windows
                if (URL of active tab of w as text) starts with "https://www.douyin.com/" then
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

    def _scroll(self, selector, feed=False):
        self._check_focus()
        self._guard()
        moved = self._js("let el = document.querySelector(" + json.dumps(selector) + ");" + """
            while (el && !(el.scrollHeight > el.clientHeight && /auto|scroll/.test(getComputedStyle(el).overflowY)))
                el = el.parentElement
        """ + ("el ||= document.scrollingElement;" if feed else "") + """
            if (el) {
                const before = el.scrollTop
                const atBottom = before + el.clientHeight >= el.scrollHeight - 2
                if (!atBottom) {
                    el.scrollBy(0, Math.max(400, el.clientHeight * .75))
                    if (el.scrollTop > before + 2) return true
                }
            }
        """ + ("""
            const winBefore = window.scrollY
            const winBottom = winBefore + window.innerHeight >= document.documentElement.scrollHeight - 2
            if (!winBottom) {
                window.scrollBy(0, Math.max(400, window.innerHeight * .75))
                if (window.scrollY > winBefore + 2) return true
            }
        """ if feed else "") + """
            return false
        """)
        if moved:
            time.sleep(random.uniform(*self.cfg["scroll_delay_range_sec"]))
        return moved

    def _focus_douyin_window(self):
        try:
            self._apple(
                'tell application "Google Chrome"\n'
                '  repeat with w in windows\n'
                '    if (URL of active tab of w as text) starts with "https://www.douyin.com/" then\n'
                '      set index of w to 1\n'
                '      exit repeat\n'
                '    end if\n'
                '  end repeat\n'
                'end tell'
            )
        except Exception:
            pass

    @contextmanager
    def _video_modal(self, nid):
        """Try opening a Douyin video card in-page without spawning a new tab."""
        raw_id = nid.removeprefix("dy_")
        clicked = self._js("const rawId = " + json.dumps(raw_id) + ";" + r"""
            const links = [...document.querySelectorAll('a[href]')].filter(a =>
                a.origin === location.origin &&
                (a.pathname.includes('/video/' + rawId) || a.pathname.includes('/note/' + rawId)
                 || a.search.includes('modal_id=' + rawId)))
            if (!links.length) return false
            const target = links.find(a => a.getClientRects().length) || links[0]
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
                    const btn = document.querySelector('[data-e2e="video-close"], .close-btn, [aria-label="关闭"]')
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

    def _scroll_feed(self):
        return self._scroll(CARDS, feed=True)

    def discover_notes(self):
        seen = set()
        count = 0
        for mode in self.cfg["modes"]:
            search = mode == "search_hot"
            terms = list(self.cfg["keywords" if search else "discover_channels"])
            random.shuffle(terms)
            for term in terms:
                print(f"[浏览] 抖音 {term}", flush=True)
                self._open(BASE + ("search/" + quote(term, safe="") + "?type=video" if search else "hot"))
                if search:
                    self._click(["筛选"])
                    self._click(["最多点赞", "最热"])
                limit = self.cfg.get("max_feed_scrolls_per_term", 5)
                for turn in range(limit + 1):
                    self._check_focus()
                    self._guard()
                    cards = self._js("const selector = " + json.dumps(CARDS) + ";" + """
                        return [...document.querySelectorAll(selector)].filter(a => {
                            const r = a.getBoundingClientRect()
                            return a.origin === location.origin && r.width && r.height &&
                                r.bottom > 0 && r.top < innerHeight && r.left < innerWidth && r.right > 0
                        }).map(a => [a.href, a.title || a.innerText || a.querySelector('img')?.alt || ''])
                    """)
                    print(f"[翻页] 第 {turn+1} 屏，共 {len(cards)} 个链接", flush=True)
                    for link, title in cards:
                        nid = self._note_id(link)
                        if not nid or nid in seen:
                            continue
                        seen.add(nid)
                        if self.is_seen_fn and self.is_seen_fn(nid):
                            continue
                        print(f"[进帖] {nid} {title[:24]}", flush=True)
                        note = None
                        with self._video_modal(nid) as opened:
                            if opened:
                                note = self._read_note(nid, title, self._url(), f"douyin:{mode}:{term}")
                        if note is None:
                            with self._temporary_tab(link):
                                if self._note_id(self._url()) != nid:
                                    continue
                                note = self._read_note(nid, title, link, f"douyin:{mode}:{term}")
                        print(f"[抓取] {nid} 评论 {len(note.comments)} 条", flush=True)
                        yield note
                        count += 1
                        if count >= self.cfg["max_notes_per_run"]:
                            return
                    if turn == limit or not self._scroll_feed():
                        break
                    print("[滚动] 继续浏览视频", flush=True)

    def _expand_comments(self):
        self._check_focus()
        self._guard()
        probe = COMMENT_DOM + r"""
            return !!field || !!hint() ||
                [...document.querySelectorAll('[data-e2e="comment-item"],.comment-item')].some(right)
        """
        if self._js(probe):
            return True
        for _ in range(2):
            for action in ("tab", "icon", "ocr"):
                self._check_focus()
                if action == "ocr":
                    clicked = self._click(["评论"])
                else:
                    target = ("tab()" if action == "tab" else
                              """[...document.querySelectorAll('[data-e2e="feed-comment-icon"],[aria-label="评论"]')]
                                  .find(e => right(e) && !excluded(e))""")
                    clicked = self._js(COMMENT_DOM + "const el = " + target + ";" + r"""
                        if (!el) return false
                        const r = el.getBoundingClientRect()
                        const opts = {bubbles:true, cancelable:true, view:window, pointerType:'mouse',
                            clientX:r.left+r.width/2, clientY:r.top+r.height/2}
                        for (const type of ['pointerdown','mousedown','pointerup','mouseup','click']) {
                            const EventType = type.startsWith('pointer') ? PointerEvent : MouseEvent
                            el.dispatchEvent(new EventType(type, opts))
                        }
                        return true
                    """)
                if clicked:
                    time.sleep(0.8)
                if self._js(probe):
                    return True
        return False

    def _read_note(self, nid, title, link, source):
        self._expand_comments()
        comments = {}
        author = body = ""
        limit = self.cfg.get("max_comment_scrolls", 3)
        cap = self.cfg["max_comments_per_note"]
        for turn in range(limit + 1):
            self._check_focus()
            blocks, path = self._guard(keep=True)
            if self._note_id(self._url()) != nid:
                raise RuntimeError("视频已切换")
            data = self._js("const selector = " + json.dumps(COMMENTS) + ";" + """
                const text = (root, sel) => root.querySelector(sel)?.innerText.trim() || ''
                return {
                    title:text(document,'[data-e2e="video-title"],h1'),
                    body:text(document,'[data-e2e="video-desc"],[data-e2e="video-info-detail"]'),
                    author:text(document,'[data-e2e="video-author-name"],[data-e2e="user-info"] a'),
                    comments:[...document.querySelectorAll(selector)].map(c =>
                        [c.dataset.commentId || c.id, text(c,'a[href*="/user/"]'),
                         text(c,'[data-e2e="comment-level-1"],[data-e2e="comment-content"],.comment-content')])
                }
            """) or {}
            title = data.get("title") or title
            body = data.get("body") or body
            author = data.get("author") or author
            for cid, name, content in data.get("comments", []):
                if name and content:
                    key = cid or (name, content)
                    comments.setdefault(key, CommentItem(cid or str(len(comments)), name, content))
            if turn == limit or len(comments) >= cap or not self._scroll(COMMENTS):
                break
            Path(path).unlink(missing_ok=True)
            print("[滚动] 读取更多评论", flush=True)
        if not body and not comments:
            width, height, _ = self._image_scale(path)
            panel = sorted((b for b in blocks if b.x >= width*.42 and b.y >= height*.08),
                           key=lambda b: (b.y, b.x))
            split = next((i for i, b in enumerate(panel) if "评论" in b.text), len(panel))
            body = "\n".join(b.text for b in panel[:split])
            tail = panel[split+1:]
            for i, (a, b) in enumerate(zip(tail[::2], tail[1::2])):
                comments[i] = CommentItem(str(i), a.text.strip(), b.text.strip())
        return NoteItem(nid, title, body, author, source, link, path, list(comments.values())[:cap])

    def _compose(self, lead, message, user=None):
        def verify():
            self._check_focus()
            self._guard()
            if user is None:
                self._verify_note(lead)
            else:
                self._verify_recipient(user)

        verify()
        scope = (
            '[data-e2e="comment-input"],.comment-input,[class*="comment-input"],[class*="commentInput"],[class*="DraftEditor"],.public-DraftEditor-content'
            if user is None else '[data-e2e="chat-input"],.chat-input,.im-input,[class*="chatInput"],[class*="chat-input"]'
        )
        editor = "const scope = " + json.dumps(scope) + ";" + r"""
            const visible = e => {
                if (!e) return false
                const s = getComputedStyle(e)
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false
                const r = e.getBoundingClientRect()
                return r.width > 10 && r.height > 10 && r.left >= 0 && r.right <= window.innerWidth + 10
                    && r.top >= 0 && r.bottom <= window.innerHeight + 10
            }
            const isExcluded = e => e.type === 'search' || e.getAttribute('role') === 'searchbox'
                || !!e.closest('form[role="search"],[data-e2e="searchbar-input"],[class*="search-input"],[class*="searchInput"],[class*="danmu"],[class*="barrage"],[class*="bullet"],xg-controls')
                || /弹幕/.test(e.placeholder || e.getAttribute('aria-label') || '')
                || e.getBoundingClientRect().top < 90
            const editSel = 'textarea,input[type="text"],input:not([type]),[contenteditable]:not([contenteditable="false"]),[role="textbox"]'
            const fields = [...document.querySelectorAll(editSel)]
                .filter(e => visible(e) && !e.disabled && !e.readOnly && !isExcluded(e))
            const active = document.activeElement
            const activeEditor = active && (active.matches?.(editSel)
                ? active : active.closest?.('[contenteditable]:not([contenteditable="false"]),[role="textbox"]'))
            const candidates = fields.filter(e => e.matches?.(scope) || e.closest(scope))
                .sort((a, b) => b.getBoundingClientRect().left - a.getBoundingClientRect().left || b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom)
            const rightFields = fields.filter(e => e.getBoundingClientRect().left >= window.innerWidth * 0.52)
                .sort((a, b) => b.getBoundingClientRect().left - a.getBoundingClientRect().left || b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom)
            const field = (activeEditor && visible(activeEditor) && !isExcluded(activeEditor))
                ? activeEditor
                : (candidates[0] || rightFields[0] || (fields.length === 1 ? fields[0] : null))
        """
        if user is None:
            editor = "const scope = " + json.dumps(scope) + ";" + COMMENT_DOM
        if not message.strip():
            raise RuntimeError("草稿为空")
        if not self._js(editor + r"""
            if (!field) return false
            field.click()
            field.focus()
            return document.activeElement === field || field.contains(document.activeElement)
        """):
            if user is not None:
                raise RuntimeError("无法确认私信输入框")
            detail = self._js(COMMENT_DOM + "return focused ? true : diagnostic()")
            if detail is not True:
                raise RuntimeError(f"无法确认输入框（{detail}）")
        time.sleep(0.4)
        if user is None:
            self._check_focus()
            detail = self._js(COMMENT_DOM + "return focused ? true : diagnostic()")
            if detail is not True:
                raise RuntimeError(f"无法确认输入框（{detail}）")
        # Clear via keyboard (safe for React/Draft.js contenteditable editors).
        self._apple('tell application "System Events" to keystroke "a" using command down')
        self._apple('tell application "System Events" to key code 51')
        time.sleep(0.2)
        self._run("pbcopy", stdin=message)
        self._check_focus()
        self._apple('tell application "System Events" to keystroke "v" using command down')
        time.sleep(0.8)
        editor += r"""
            const draftText = () => (field.value ?? field.innerText ?? '').replace(/[\u200B\uFEFF]/g, '').trim()
        """
        read = editor + r"""
            const ok = field && (document.activeElement === field || field.contains(document.activeElement) ||
                (typeof focused !== "undefined" && focused === field))
            return ok ? draftText() : null
        """
        verify()
        actual = self._js(read)
        if actual != message.strip():
            raise RuntimeError(f"输入框内容与待发草稿不一致（实际：{str(actual)[:20]}），已中止发送")
        result = self._js(editor + "const expected = " + json.dumps(message.strip()) + ";" + r"""
            const ok = field && (document.activeElement === field || field.contains(document.activeElement) ||
                (typeof focused !== "undefined" && focused === field))
            if (!ok || draftText() !== expected) return 'invalid'
            const container = field.closest(scope)?.parentElement || field.closest('form') || field.parentElement
            if (!container) return 'missing'
            const direct = [...container.querySelectorAll('[data-e2e="comment-post"],[data-e2e="comment-post-button"],.send-btn')]
                .filter(b => visible(b) && !b.disabled && !b.matches('[aria-disabled=true],.disabled'))
            const byText = [...container.querySelectorAll('button,[role="button"],span')]
                .filter(b => visible(b) && (b.innerText.trim() === '发送' || b.ariaLabel === '发送')
                    && !b.disabled && !b.matches('[aria-disabled=true],.disabled'))
            const buttons = direct.length ? direct : byText
            if (!buttons.length) return 'missing'
            const b = buttons[0]
            b.click()
            return 'clicked'
        """)
        if result == "invalid":
            raise RuntimeError("无法在当前输入区域确认发送按钮")
        if result == "missing":
            # Douyin comment/chat composer submits on Enter when no explicit text send button is rendered.
            verify()
            if self._js(read) != message.strip():
                raise RuntimeError("发送前草稿校验不一致，已中止发送")
            self._apple('tell application "System Events" to key code 36')
        last_remaining = ""
        snippet = message.strip()[:12]
        for _ in range(5):
            time.sleep(0.8)
            self._check_focus()
            self._guard()
            remaining = self._js(editor + "const snippet = " + json.dumps(snippet, ensure_ascii=False) + ";" + r"""
                if (!field && typeof hint !== 'undefined') {
                    if (hint() || [...document.querySelectorAll('[data-e2e="comment-item"],.comment-item')]
                        .some(c => right(c) && c.innerText.includes(snippet))) return ''
                    return '未检测到编辑器或已发布评论'
                }
                if (!field) return ''
                const raw = (field.value ?? field.innerText ?? '').replace(/[\u200B-\u200D\uFEFF\u00A0]/g, '').trim()
                if (!raw) return ''
                if (/^(善语结善缘|留下你的精彩评论|说点什么|发一条友善)/.test(raw)) return ''
                if (snippet && [...document.querySelectorAll('[data-e2e="comment-item"],.comment-item')]
                    .some(c => visible(c) && (c.innerText || '').includes(snippet))) return ''
                return raw
            """)
            last_remaining = "" if remaining is None else str(remaining)
            if last_remaining == "" or last_remaining.startswith(("善语结善缘", "留下你的精彩评论", "说点什么")):
                print(f"[发送成功] 抖音{'私信 ' + user if user else '评论'}：{message[:24]}", flush=True)
                return
        raise RuntimeError(f"发送后输入框未清空（残留：{last_remaining[:20]}），无法确认已成功提交")

    def _comment_in_current_view(self, lead, message):
        self._verify_note(lead)
        if not self._expand_comments():
            detail = self._js(COMMENT_DOM + "return diagnostic()")
            raise RuntimeError(f"无法确认评论区已展开（{detail}）")
        if not self._js(COMMENT_DOM + r"""
            if (!field) return false
            field.click()
            field.focus()
            return document.activeElement === field || field.contains(document.activeElement)
        """):
            self._click(["留下你的精彩评论吧", "留下你的精彩评论", "善语结善缘", "说点什么"])
        time.sleep(0.8)
        self._verify_note(lead)
        self._compose(lead, message)

    def post_comment(self, lead, message):
        print(f"[自动评论] 抖音正在打开视频 {lead.note_id} 准备留言：{message[:20]}", flush=True)
        try:
            url = self._url()
            if url.startswith(("http://127.0.0.1:", "http://localhost:")):
                self._focus_douyin_window()
                url = self._url()
        except Exception:
            url = ""
        opened = False
        if url.startswith(BASE):
            if self._note_id(url) == lead.note_id:
                opened = True
                self._comment_in_current_view(lead, message)
            else:
                with self._video_modal(lead.note_id) as opened:
                    if opened:
                        self._comment_in_current_view(lead, message)
        if not opened:
            with self._temporary_tab(lead.note_url):
                self._comment_in_current_view(lead, message)

    def _verify_recipient(self, user):
        self._check_focus()
        self._guard()
        if self._note_id(self._url()) or not user.strip():
            raise RuntimeError("无法确认已离开视频页并进入目标私信")
        status = self._js("const user = " + json.dumps(user) + ";" + r"""
            if (/无法发送私信|不能发送私信|仅允许互关|陌生人消息限制|对方设置了隐私/.test(document.body.innerText))
                return 'restricted'
            const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden'
            const headers = [...document.querySelectorAll('[data-e2e="chat-header"],.chat-header,.im-header,.conversation-header,[class*="chatHeader"]')].filter(visible)
            if (headers.length !== 1) return false
            return headers[0].innerText.split('\n').some(line => line.trim() === user)
        """)
        if status == "restricted":
            raise RuntimeError(NO_DM)
        if not status:
            raise RuntimeError("无法在私信顶栏确认收件人")

    def send_dm(self, lead, user, message):
        with self._temporary_tab(lead.note_url):
            self._verify_note(lead)
            snippet = (getattr(lead, "matched_comment", "") or "").strip()
            if snippet:
                self._expand_comments()
            self._verify_note(lead)
            self._guard()
            href = self._js("const [user, snippet] = " + json.dumps([user, snippet]) + ";" + """
                const links = [...document.querySelectorAll('a[href*="/user/"]')].filter(a =>
                    a.origin === location.origin && a.pathname.startsWith('/user/') &&
                    a.innerText.trim() === user && (!snippet ||
                    a.closest('[data-e2e="video-author-name"],[data-e2e="user-info"]') ||
                    a.closest('[data-e2e="comment-item"],.comment-item')?.innerText.includes(snippet)))
                return new Set(links.map(a => a.pathname)).size === 1 ? links[0].href : null
            """)
            if not href or not href.startswith(BASE + "user/"):
                raise RuntimeError(NO_DM)
            self._open(href)
            if urlsplit(self._url()).path != urlsplit(href).path:
                raise RuntimeError("无法确认目标用户主页")
            if not self._js("""
                const buttons = [...document.querySelectorAll('button,a,[role="button"],span')]
                    .filter(b => b.getClientRects().length && !b.disabled &&
                        b.getAttribute('aria-disabled') !== 'true' && b.innerText.trim() === '私信')
                const targets = new Set(buttons.map(b => b.closest('button,a,[role="button"]') || b))
                if (targets.size !== 1) return false
                const [b] = targets
                if (b.disabled || b.getAttribute('aria-disabled') === 'true') return false
                if (b.tagName === 'A') {
                    if (b.origin !== location.origin) return false
                    b.target = '_self'
                }
                b.click()
                return true
            """):
                raise RuntimeError(NO_DM)
            time.sleep(1.5)
            self._verify_recipient(user)
            self._compose(lead, message, user)
