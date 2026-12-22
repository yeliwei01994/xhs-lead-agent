from __future__ import annotations

import random
import time
from uuid import uuid4

from .models import ActionRecord, RiskPauseError


class OutreachExecutor:
    def __init__(self, config, store, vision_provider, sleep_fn=time.sleep):
        self.cfg = config.get("outreach", config)
        self.store = store
        self.vision = vision_provider
        self.sleep = sleep_fn
        self.attempted = False

    def execute(self, lead):
        levels = ("none", "low", "medium", "high")
        cfg = self.cfg
        if not lead.is_target or levels.index(lead.intent_level) < levels.index(cfg["min_intent_level"]):
            return []
        actions = []
        user = next(iter(lead.target_users), "")
        for channel in cfg["channels"]:
            if channel not in ("comment", "dm"):
                raise ValueError(channel)
            message = getattr(lead, "suggested_" + channel).strip()
            record = ActionRecord(uuid4().hex, lead.note_id, user, channel, message, "skipped")
            actions.append(record)
            if not message or (channel == "dm" and not user):
                record.detail = "missing_message_or_user"
            elif cfg["dry_run"]:
                record.status = "dry_run"
            elif not cfg["enabled"]:
                record.detail = "disabled"
            else:
                def blocked():
                    if self.store.has_outreach_for_note(lead.note_id, channel):
                        return "duplicate"
                    if self.store.count_actions_today(channel) >= cfg[f"max_{channel}s_per_day"]:
                        return "daily_limit"
                    return ""

                record.detail = blocked()
                if record.detail:
                    self.store.record_action(record)
                    continue
                if self.attempted:
                    wait_sec = random.uniform(cfg["min_interval_seconds"], cfg["max_interval_seconds"])
                    print(f"[等待] 防风控随机间隔 {wait_sec:.0f} 秒后继续下一条触达（{channel}）...", flush=True)
                    self.sleep(wait_sec)
                # Reserve atomically before interacting with the browser.
                with self.store.db:
                    self.store.db.execute("BEGIN IMMEDIATE")
                    record.detail = blocked()
                    if not record.detail:
                        record.status = "pending"
                    self.store.record_action(record)
                if record.status != "pending":
                    continue
                self.attempted = True
                try:
                    if channel == "comment":
                        self.vision.post_comment(lead, message)
                    else:
                        self.vision.send_dm(lead, user, message)
                    record.status = "sent"
                except RiskPauseError as exc:
                    record.status, record.detail = "paused_risk", str(exc)
                    self.store.record_action(record)
                    raise
                except Exception as exc:
                    record.status, record.detail = "failed", str(exc)
                    self.store.record_action(record)
                    continue
            self.store.record_action(record)
        return actions
