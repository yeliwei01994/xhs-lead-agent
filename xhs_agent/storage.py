from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from .models import LeadResult


def now():
    return datetime.now().isoformat(timespec="microseconds")


class LeadStore:
    def __init__(self, db_path: str | Path):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS seen_notes(
          note_id TEXT PRIMARY KEY, source_section TEXT, title TEXT, first_seen_at TEXT);
        CREATE TABLE IF NOT EXISTS leads(
          note_id TEXT PRIMARY KEY, is_target INTEGER, demand_type TEXT, intent_level TEXT,
          reason TEXT, pain_points_json TEXT, target_users_json TEXT, suggested_comment TEXT,
          suggested_dm TEXT, tokens_used INTEGER, model_used TEXT, source_section TEXT,
          note_title TEXT, note_url TEXT, screenshot_path TEXT, matched_comment TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS actions(
          action_id TEXT PRIMARY KEY, note_id TEXT, target_user TEXT, channel TEXT,
          message TEXT, status TEXT, detail TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS runs(
          run_id TEXT PRIMARY KEY, mode TEXT, started_at TEXT, finished_at TEXT, status TEXT,
          notes_scanned INTEGER, notes_prefiltered INTEGER, leads_found INTEGER,
          tokens_used INTEGER, fallback_calls INTEGER, stop_reason TEXT);
        """)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.db.close()

    def _write(self, sql, *args):
        with self.db:
            self.db.execute(sql, args)

    def is_note_seen(self, note_id):
        return bool(self.db.execute("SELECT 1 FROM seen_notes WHERE note_id=?", (note_id,)).fetchone())

    def mark_note_seen(self, note):
        self._write("INSERT OR IGNORE INTO seen_notes VALUES(?,?,?,?)",
                    note.note_id, note.source_section, note.title, now())

    def save_lead(self, lead):
        lead.created_at = lead.created_at or now()
        data = lead.to_dict()
        for key in ("pain_points", "target_users"):
            data[key + "_json"] = json.dumps(data.pop(key), ensure_ascii=False)
        self._write(f"INSERT OR REPLACE INTO leads ({','.join(data)}) VALUES ({','.join('?' for _ in data)})",
                    *data.values())

    def _rows(self, table, limit):
        return [dict(r) for r in self.db.execute(
            f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT ?", (limit,))]

    def list_leads(self, limit=-1):
        rows = self._rows("leads", limit)
        for row in rows:
            row["is_target"] = bool(row["is_target"])
            for key in ("pain_points", "target_users"):
                row[key] = json.loads(row.pop(key + "_json"))
        return rows

    def record_action(self, action):
        action.created_at = action.created_at or now()
        self._write("INSERT OR REPLACE INTO actions VALUES(?,?,?,?,?,?,?,?)", *action.to_dict().values())

    def count_actions_today(self, channel):
        return self.db.execute("""SELECT count(*) FROM actions WHERE channel=?
            AND status IN ('sent','pending','paused_risk','failed') AND substr(created_at,1,10)=?""",
            (channel, now()[:10])).fetchone()[0]

    def has_outreach_for_note(self, note_id, channel=None):
        return bool(self.db.execute("""SELECT 1 FROM actions WHERE note_id=?
            AND (? IS NULL OR channel=?) AND status IN ('sent','pending','paused_risk','failed')""",
            (note_id, channel, channel)).fetchone())

    def list_actions(self, limit=-1):
        return self._rows("actions", limit)

    def start_run(self, mode):
        rid = uuid4().hex
        self._write("INSERT INTO runs VALUES(?,?,?,'','running',0,0,0,0,0,'')", rid, mode, now())
        return rid

    def update_run_progress(self, run_id, notes_scanned=0, notes_prefiltered=0,
                            leads_found=0, tokens_used=0, fallback_calls=0):
        self._write("""UPDATE runs SET notes_scanned=?,notes_prefiltered=?,
            leads_found=?,tokens_used=?,fallback_calls=? WHERE run_id=?""",
            notes_scanned, notes_prefiltered, leads_found, tokens_used,
            fallback_calls, run_id)

    def finish_run(self, run_id, status, notes_scanned=0, notes_prefiltered=0,
                   leads_found=0, tokens_used=0, fallback_calls=0, stop_reason=""):
        self._write("""UPDATE runs SET finished_at=?,status=?,notes_scanned=?,notes_prefiltered=?,
            leads_found=?,tokens_used=?,fallback_calls=?,stop_reason=? WHERE run_id=?""",
            now(), status, notes_scanned, notes_prefiltered, leads_found, tokens_used,
            fallback_calls, stop_reason, run_id)

    def list_runs(self, limit=-1):
        return self._rows("runs", limit)

    def get_summary(self):
        return dict(self.db.execute("""SELECT count(*) total_leads,
            count(CASE WHEN intent_level='high' THEN 1 END) high_intent,
            count(CASE WHEN intent_level='medium' THEN 1 END) medium_intent,
            (SELECT count(*) FROM seen_notes) total_seen,
            (SELECT count(*) FROM actions) total_actions,
            (SELECT coalesce(sum(tokens_used),0) FROM runs) total_tokens
            FROM leads WHERE is_target=1""").fetchone())

    def export_leads_csv(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=LeadResult.__dataclass_fields__)
            writer.writeheader()
            for row in self.list_leads():
                for k, v in row.items():
                    if isinstance(v, list):
                        row[k] = json.dumps(v, ensure_ascii=False)
                    elif isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")):
                        row[k] = "'" + v
                writer.writerow(row)

    def export_leads_json(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self.list_leads(), ensure_ascii=False, indent=2), encoding="utf8")
