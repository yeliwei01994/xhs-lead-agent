from __future__ import annotations

import argparse
import json
import signal
import time
from functools import partial
from pathlib import Path

from .config import ROOT, load_config
from .deepseek_client import DeepSeekClient, dump
from .douyin_vision import DouyinVisionProvider
from .mac_vision import BudgetStop, MacVisionProvider, MockVisionProvider
from .models import BudgetState, RiskPauseError
from .outreach import OutreachExecutor
from .prefilter import prefilter_note
from .storage import LeadStore


def mock_transport(payload):
    rows = []
    for item in json.loads(payload["messages"][1]["content"]):
        text = item["title"] + item["body"]
        video = "视频" in text
        demand = ("both" if "API" in text else "video_compute") if video else "token_compute"
        rows.append(dict(note_id=item["note_id"], is_target=True, demand_type=demand,
                         intent_level="medium" if "观望" in text else "high",
                         reason=item["body"], pain_points=[item["body"]],
                         target_users=[item["author"]], suggested_comment="目前主要卡在成本还是并发？",
                         suggested_dm="你好，方便了解一下预计用量和预算吗？"))
    return {"choices": [{"message": {"content": dump(rows)}}]}


class LeadAgentRunner:
    def __init__(self, config, mode="mock", inject_risk=False, transport=None, live_deepseek=False,
                 platform: str | None = None):
        self.platform = config["discovery"].get("platform", "xhs") if platform is None else platform
        if self.platform not in ("xhs", "douyin"):
            raise ValueError("platform")
        self.cfg = config
        self.mode = mode
        self.inject_risk = inject_risk
        if mode == "mock" and not live_deepseek and transport is None:
            transport = mock_transport
        self.client = DeepSeekClient(config, transport)

    def _resolve_storage_paths(self, export_dir=None):
        raw_db = self.cfg["storage"]["db_path"]
        raw_export = self.cfg["storage"]["export_dir"]
        if self.mode == "mock":
            if raw_db == "data/xhs_leads.db":
                raw_db = "data/xhs_leads_mock.db"
            if export_dir is None and raw_export == "exports":
                raw_export = "exports/mock"
        db_path = Path(raw_db) if Path(raw_db).is_absolute() else (ROOT / raw_db)
        folder = Path(export_dir) if export_dir else (
            Path(raw_export) if Path(raw_export).is_absolute() else (ROOT / raw_export)
        )
        return db_path, folder

    def run(self, export_dir=None):
        cfg = self.cfg
        ds = cfg["deepseek"]
        budget = BudgetState(ds["max_tokens_per_run"], ds["max_fallback_calls_per_run"])
        db_path, folder = self._resolve_storage_paths(export_dir)
        with LeadStore(db_path) as store:
            rid = store.start_run(self.mode)
            status, reason = "completed", ""
            scanned = found = total_prefiltered = 0
            notes, samples = {}, {}
            def sync_progress():
                store.update_run_progress(
                    rid, scanned, total_prefiltered, found, budget.tokens_used, budget.fallback_calls
                )

            try:
                if self.mode == "mock":
                    vision = MockVisionProvider(inject_risk=self.inject_risk)
                else:
                    if not ds["api_key"]:
                        raise ValueError("mac 模式需要 DEEPSEEK_API_KEY")
                    provider = DouyinVisionProvider if self.platform == "douyin" else MacVisionProvider
                    vision = provider(
                        cfg,
                        partial(self.client.plan_fallback_action, budget=budget),
                        is_seen_fn=store.is_note_seen,
                    )
                executor = OutreachExecutor(cfg, store, vision,
                                            (lambda _: None) if self.mode == "mock" else time.sleep)
                pf = cfg["prefilter"]
                batch_size = ds["batch_size"]
                pending_batch = []
                seen_ids = set()
                deferred = []

                def contact(lead):
                    for act in executor.execute(lead):
                        print(f"[触达] {act.channel} -> {act.status} ({act.detail or 'ok'})", flush=True)

                def process_batch():
                    nonlocal found, status, reason
                    if not pending_batch or budget.tripped:
                        return
                    batch_notes = list(pending_batch)
                    pending_batch.clear()
                    print(f"[AI评估] 正在将 {len(batch_notes)} 条初筛帖子批量发给 DeepSeek 判断...", flush=True)
                    batch_leads = self.client.evaluate_notes_batch(batch_notes, budget)
                    for lead in batch_leads:
                        lead.matched_comment = samples[lead.note_id]
                        if lead.is_target:
                            store.save_lead(lead)
                            found += 1
                            print(f"[命中] {lead.intent_level} 意向（{lead.demand_type}）：{lead.note_title[:24]}", flush=True)
                        store.mark_note_seen(notes[lead.note_id])
                        seen_ids.add(lead.note_id)
                        if lead.is_target and not budget.tripped:
                            if lead.intent_level == "high":
                                contact(lead)
                            else:
                                deferred.append(lead)
                    if budget.tripped:
                        status, reason = "budget_stopped", budget.trip_reason
                    sync_progress()

                from itertools import islice
                for note in islice(vision.discover_notes(), cfg["discovery"]["max_notes_per_run"]):
                    scanned += 1
                    if budget.tripped:
                        break
                    if note.note_id in notes or store.is_note_seen(note.note_id):
                        continue
                    note.comments = note.comments[:cfg["discovery"]["max_comments_per_note"]]
                    ok, hits, sample = prefilter_note(note, pf["include_keywords"], pf["exclude_keywords"])
                    if ok:
                        notes[note.note_id] = note
                        samples[note.note_id] = sample
                        pending_batch.append(note)
                        total_prefiltered += 1
                        print(f"[初筛通过] 命中词 {hits[:3]}：{note.title[:24]}", flush=True)
                        if len(pending_batch) >= batch_size:
                            process_batch()
                    else:
                        print(f"[初筛跳过] 未命中业务词：{note.title[:24]}", flush=True)
                        store.mark_note_seen(note)
                    sync_progress()
                process_batch()
                if not budget.tripped:
                    for lead in deferred:
                        contact(lead)
                    # Also pick up any previously saved high-intent leads that haven't been contacted yet.
                    from .models import LeadResult
                    for row in store.list_leads():
                        if row["note_id"].startswith("dy_") != (self.platform == "douyin"):
                            continue
                        if not row["is_target"] or row["note_id"] in seen_ids:
                            continue
                        if all(store.has_outreach_for_note(row["note_id"], ch) for ch in cfg["outreach"]["channels"]):
                            continue
                        contact(LeadResult(**row))
            except BudgetStop as exc:
                status, reason = "budget_stopped", str(exc)
            except RiskPauseError as exc:
                status, reason = "paused_risk", exc.reason
            except KeyboardInterrupt:
                status, reason = "stopped", "用户手动停止"
            except Exception as exc:
                status, reason = "failed", str(exc)
                raise
            finally:
                try:
                    store.export_leads_csv(folder / "leads.csv")
                    store.export_leads_json(folder / "leads.json")
                except OSError as exc:
                    status, reason = "failed", reason or str(exc)
                    raise
                finally:
                    store.finish_run(rid, status, scanned, total_prefiltered, found, budget.tokens_used,
                                     budget.fallback_calls, reason)
            return dict(store.db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone())


def main():
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    parser.add_argument("--mode", choices=["mock", "mac"], default="mock")
    parser.add_argument("--platform", choices=["xhs", "douyin"], default=None)
    parser.add_argument("--export-dir")
    for flag in ("inject-risk", "enable-outreach", "live-outreach", "dry-run", "live-deepseek"):
        parser.add_argument("--" + flag, action="store_true")
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.enable_outreach:
        cfg["outreach"]["enabled"] = True
    if args.live_outreach:
        cfg["outreach"]["dry_run"] = False
    if args.dry_run:
        cfg["outreach"]["dry_run"] = True
    result = LeadAgentRunner(cfg, args.mode, args.inject_risk, live_deepseek=args.live_deepseek,
                             platform=args.platform).run(args.export_dir)
    print("状态 {status}，扫描 {notes_scanned}，初筛通过 {notes_prefiltered}，"
          "新增线索 {leads_found}，消耗 {tokens_used} Token，兜底 {fallback_calls} 次 {stop_reason}".format(**result))


if __name__ == "__main__":
    main()
