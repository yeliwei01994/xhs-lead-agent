"""Local console for the lead agent."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from collections import deque
from contextlib import closing
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import parse_qs, urlparse

from .storage import LeadStore

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG = PROJECT_ROOT / "config.json"
EXAMPLE = PROJECT_ROOT / "config.example.json"
FIELDS = {
    "platform": "discovery",
    "keywords": "discovery", "max_notes_per_run": "discovery",
    "include_keywords": "prefilter", "exclude_keywords": "prefilter",
    "batch_size": "deepseek", "min_intent_level": "outreach",
    "max_comments_per_day": "outreach", "max_dms_per_day": "outreach",
    "enabled": "outreach", "dry_run": "outreach",
}


def read_config(path):
    cfg = json.loads((path if path.exists() else EXAMPLE).read_text(encoding="utf-8-sig"))
    cfg.setdefault("discovery", {}).setdefault("platform", "xhs")
    return cfg


def public_config(cfg):
    values = {key: cfg[section][key] for key, section in FIELDS.items()}
    values["has_api_key"] = bool(os.getenv("DEEPSEEK_API_KEY", "").strip()
                                 or cfg["deepseek"].get("api_key", "").strip())
    return values


def save_config(path, changes):
    if not changes or changes.keys() - FIELDS.keys():
        raise ValueError
    cfg = read_config(path)
    for key, value in changes.items():
        if key == "platform":
            valid = value in ("xhs", "douyin")
        elif key.endswith("keywords"):
            valid = isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
        elif key in ("dry_run", "enabled"):
            valid = type(value) is bool
        elif key == "min_intent_level":
            valid = value in ("high", "medium", "low")
        else:
            valid = type(value) is int and value >= int(key in ("batch_size", "max_notes_per_run"))
        if not valid:
            raise ValueError
        cfg[FIELDS[key]][key] = value
    payload = (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode()
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        temp.write_bytes(payload)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return public_config(cfg)


def query_dashboard_data(db_path: Path, intent_level=None, demand_type=None, only_targets=True,
                         q=None, config_path=CONFIG, page=1, page_size=10):
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(100, max(1, int(page_size)))
    except (TypeError, ValueError):
        page_size = 10
    exists = db_path.exists()
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro" if exists else ":memory:",
                                 uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # Supply empty temporary tables for a new or partially initialized database.
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"runs", "actions", "leads", "seen_notes"} <= tables:
            with LeadStore(":memory:") as schema:
                for name, sql in schema.db.execute("SELECT name,sql FROM sqlite_master WHERE type='table'"):
                    if name not in tables:
                        db.execute(sql.replace("CREATE TABLE", "CREATE TEMP TABLE", 1))
        result = metrics(db, read_config(config_path)["outreach"])
        result["db_exists"] = exists
        clauses, args = ["1"], []
        if only_targets:
            clauses.append("is_target=1")
        for field, value in (("intent_level", intent_level), ("demand_type", demand_type)):
            if value and value != "all":
                clauses.append(field + "=?")
                args.append(value)
        if q:
            fields = ("note_id", "note_title", "source_section", "reason", "matched_comment",
                      "pain_points_json", "target_users_json", "suggested_comment", "suggested_dm")
            clauses.append("(" + " OR ".join(f"instr(lower({k}),lower(?))" for k in fields) + ")")
            args.extend([q] * len(fields))
        where_sql = " AND ".join(clauses)
        total_leads = db.execute(f"SELECT COUNT(*) FROM leads WHERE {where_sql}", args).fetchone()[0]
        total_pages = max(1, (total_leads + page_size - 1) // page_size)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        leads = [dict(r) for r in db.execute(f"""
            SELECT * FROM leads WHERE {where_sql}
            ORDER BY CASE intent_level WHEN 'high' THEN 1 WHEN 'medium' THEN 2
                WHEN 'low' THEN 3 ELSE 4 END, created_at DESC LIMIT ? OFFSET ?""",
            [*args, page_size, offset])]
        index = {}
        for lead in leads:
            lead["is_target"] = bool(lead["is_target"])
            for key in ("pain_points", "target_users"):
                try:
                    lead[key] = json.loads(lead[key + "_json"] or "[]")
                except ValueError:
                    lead[key] = []
            index[lead["note_id"]] = lead["action_statuses"] = {}
        if index:
            placeholders = ",".join("?" for _ in index)
            for note, channel, status, detail in db.execute(f"""
                SELECT note_id,channel,status,detail FROM actions WHERE note_id IN ({placeholders})
                ORDER BY created_at DESC,rowid DESC""", tuple(index)):
                index[note].setdefault(channel, dict(status=status, detail=detail))
        result["leads"] = leads
        result["leads_pagination"] = dict(page=page, page_size=page_size, total=total_leads, total_pages=total_pages)
        result["runs"] = [dict(r) for r in db.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 20")]
        result["actions"] = [dict(r) for r in db.execute("SELECT * FROM actions ORDER BY created_at DESC LIMIT 50")]
        return result


def metrics(db, limits):
    days = {(date.today() - timedelta(days=i)).isoformat(): dict(scanned=0, leads=0, sent=0, tokens=0)
            for i in reversed(range(7))}
    today = dict(prefiltered=0, high_intent=0, comments_sent=0, dms_sent=0)
    current = list(days)[-1]
    scanned, passed, tokens = db.execute("""
        SELECT coalesce(sum(notes_scanned),0),coalesce(sum(notes_prefiltered),0),
               coalesce(sum(tokens_used),0) FROM runs""").fetchone()
    for day, count, pre, cost in db.execute("""
        SELECT substr(started_at,1,10),sum(notes_scanned),sum(notes_prefiltered),sum(tokens_used)
        FROM runs WHERE started_at>=? GROUP BY 1""", (min(days),)):
        if day in days:
            days[day].update(scanned=count or 0, tokens=cost or 0)
            if day == current:
                today["prefiltered"] = pre or 0
    for day, count, high in db.execute("""
        SELECT substr(created_at,1,10),count(*),sum(intent_level='high')
        FROM leads WHERE is_target=1 AND created_at>=? GROUP BY 1""", (min(days),)):
        if day in days:
            days[day]["leads"] = count
            if day == current:
                today["high_intent"] = high or 0
    quota = dict(comments_limit=limits["max_comments_per_day"], dms_limit=limits["max_dms_per_day"],
                 comments_used=0, dms_used=0)
    for day, channel, sent, used in db.execute("""
        SELECT substr(created_at,1,10),channel,sum(status='sent'),
               sum(status IN ('sent','pending','paused_risk','failed'))
        FROM actions WHERE created_at>=? GROUP BY 1,2""", (min(days),)):
        if day in days:
            days[day]["sent"] += sent or 0
            if day == current and channel in ("comment", "dm"):
                today[channel + "s_sent"] = sent or 0
                quota[channel + "s_used"] = used or 0
    today.update({k: days[current][k] for k in ("scanned", "leads", "tokens")})
    summary = dict(db.execute("""
        SELECT count(*) total_leads,count(CASE WHEN intent_level='high' THEN 1 END) high_intent,
        count(CASE WHEN intent_level='medium' THEN 1 END) medium_intent,
        (SELECT count(*) FROM seen_notes) total_seen,(SELECT count(*) FROM actions) total_actions
        FROM leads WHERE is_target=1""").fetchone(), total_tokens=tokens)
    reached = db.execute("SELECT count(DISTINCT note_id) FROM actions WHERE status='sent'").fetchone()[0]
    funnel = []
    previous = scanned
    for stage, label, count in (
        ("scanned", "累计扫描", scanned), ("prefiltered", "初筛通过", passed),
        ("leads", "AI 命中", summary["total_leads"]), ("high_intent", "高意向", summary["high_intent"]),
        ("sent", "成功触达", reached),
    ):
        funnel.append(dict(stage=stage, label=label, count=count,
                           rate=round(count * 100 / previous, 1) if previous else 0))
        previous = count
    by_keyword = [dict(r) for r in db.execute("""
        WITH sent AS (SELECT note_id,sum(channel='comment') c,sum(channel='dm') d
                      FROM actions WHERE status='sent' GROUP BY note_id)
        SELECT s.source_section,count(*) scanned,count(l.note_id) leads,
               count(CASE WHEN l.intent_level='high' THEN 1 END) high_intent,
               coalesce(sum(c),0) comments_sent,coalesce(sum(d),0) dms_sent
        FROM seen_notes s LEFT JOIN leads l ON l.note_id=s.note_id AND l.is_target=1
        LEFT JOIN sent ON sent.note_id=s.note_id GROUP BY s.source_section
        ORDER BY leads DESC,high_intent DESC,scanned DESC,s.source_section LIMIT 15""")]
    return dict(summary=summary, today=today, quota=quota, funnel=funnel, by_keyword=by_keyword,
                daily_trend=[dict(date=k, **v) for k, v in days.items()])


class TaskController:
    def __init__(self, config_path=CONFIG):
        self.config_path = config_path
        self.lock = threading.RLock()
        self.lines = deque(maxlen=300)
        self.process = self.mode = self.dry_run = self.platform = None

    def snapshot(self):
        with self.lock:
            p = self.process
            code = p.poll() if p else None
            running = p is not None and code is None
            return dict(runtime=dict(running=running, mode=self.mode, platform=self.platform, dry_run=self.dry_run,
                                     pid=p.pid if running else None, exit_code=code), logs=list(self.lines))

    def start(self, mode, dry_run, platform=None):
        with self.lock:
            if self.process and self.process.poll() is None:
                return False
            cfg = read_config(self.config_path)
            target_platform = platform or cfg["discovery"].get("platform", "xhs")
            args = [sys.executable, "-u", "-m", "xhs_agent.runner", "--config", str(self.config_path),
                    "--mode", mode, "--platform", target_platform,
                    "--dry-run" if dry_run else "--live-outreach"]
            secrets = [os.getenv("DEEPSEEK_API_KEY", "").strip(), cfg["deepseek"].get("api_key", "")]
            p = subprocess.Popen(args, cwd=PROJECT_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 encoding="utf-8", errors="replace", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            self.process, self.mode, self.dry_run, self.platform = p, mode, dry_run, target_platform
            self.lines.append(f"启动 {target_platform} · {mode} · {'演练' if dry_run else '执行'} · PID {p.pid}")
            threading.Thread(target=self._collect, args=(p, secrets), daemon=True).start()
            return True

    def _collect(self, p, secrets):
        with p.stdout:
            for line in p.stdout:
                for secret in secrets:
                    if secret:
                        line = line.replace(secret, "***")
                with self.lock:
                    self.lines.append(line.rstrip())
        code = p.wait()
        with self.lock:
            self.lines.append(f"进程 {p.pid} 已退出，退出码 {code}")

    def stop(self):
        with self.lock:
            p = self.process
            if not p or p.poll() is not None:
                return
            p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _is_lan_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _is_lan_host(hostname: str) -> bool:
    name = hostname.strip().lower()
    if name in ("localhost", "127.0.0.1", "::1"):
        return True
    if name.endswith(".local") and len(name) > 6 and "/" not in name and " " not in name:
        return True
    return _is_lan_ip(name)


def detect_lan_ips() -> list[str]:
    found: list[str] = []
    for target in (("10.255.255.255", 1), ("192.168.255.255", 1), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(target)
            ip = sock.getsockname()[0]
            if _is_lan_ip(ip) and not ip.startswith("127.") and ip not in found:
                found.append(ip)
        except OSError:
            pass
        finally:
            sock.close()
    return found


def create_server(db_path: Path, screenshot_dir: Path, host="127.0.0.1", port=8765,
                  config_path=CONFIG, follow_mode=False):
    if host not in ("localhost", "127.0.0.1", "0.0.0.0") and not _is_lan_ip(host):
        raise ValueError("仅支持本机或局域网地址")
    allow_lan = host == "0.0.0.0" or (host not in ("localhost", "127.0.0.1") and _is_lan_ip(host))
    config_path = Path(config_path).resolve()
    root = screenshot_dir.resolve()
    controller = TaskController(config_path)
    config_lock = threading.Lock()

    def active_db():
        if follow_mode and db_path == PROJECT_ROOT / "data/xhs_leads.db":
            mock = PROJECT_ROOT / "data/xhs_leads_mock.db"
            mode = controller.snapshot()["runtime"]["mode"]
            if mode == "mock" or (mode is None and not db_path.exists() and mock.exists()):
                return mock
        return db_path

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, body, mime, status=200):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            if mime.startswith("text/csv"):
                self.send_header("Content-Disposition", 'attachment; filename="leads.csv"')
            self.end_headers()
            self.wfile.write(body)

        def reply(self, data, status=200):
            self.send(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

        def allowed(self):
            peer_ip = self.client_address[0] if self.client_address else ""
            if not _is_lan_ip(peer_ip):
                return False
            host_header = self.headers.get("Host", "").strip()
            port = self.server.server_port
            if ":" not in host_header:
                return False
            host_name, port_str = host_header.rsplit(":", 1)
            if port_str != str(port):
                return False
            if allow_lan:
                host_ok = _is_lan_host(host_name)
            else:
                host_ok = host_name in ("localhost", "127.0.0.1")
            return host_ok and self.headers.get("Origin", "http://" + host_header) == "http://" + host_header

        def do_POST(self):
            if not self.allowed():
                return self.reply({"error": "仅允许本机同源请求"}, 403)
            try:
                sizes = self.headers.get_all("Content-Length", [])
                if len(sizes) != 1 or not sizes[0].isascii() or not sizes[0].isdigit() or "Transfer-Encoding" in self.headers:
                    raise ValueError
                size = int(sizes[0])
                if size > 65536:
                    return self.reply({"error": "请求超过 64 KB"}, 413)
                if self.headers.get_content_type() != "application/json":
                    raise ValueError
                data = json.loads(self.rfile.read(size).decode(), object_pairs_hook=unique_object)
                if not isinstance(data, dict):
                    raise ValueError
                if self.path == "/api/config":
                    with config_lock:
                        saved = save_config(config_path, data)
                    return self.reply(saved)
                if self.path == "/api/control/start":
                    extra = data.keys() - {"mode", "dry_run", "platform"}
                    if (extra or {"mode", "dry_run"} - data.keys() or data["mode"] not in ("mock", "mac")
                            or type(data["dry_run"]) is not bool
                            or ("platform" in data and data["platform"] not in ("xhs", "douyin"))):
                        raise ValueError
                    if not controller.start(data["mode"], data["dry_run"], data.get("platform")):
                        return self.reply({"error": "已有任务运行中"}, 409)
                elif self.path == "/api/control/stop":
                    if data:
                        raise ValueError
                    controller.stop()
                else:
                    return self.reply({"error": "未知接口"}, 404)
                self.reply(controller.snapshot())
            except (ValueError, RecursionError):
                self.reply({"error": "请检查 JSON 和参数类型、范围"}, 400)
            except OSError:
                self.reply({"error": "配置写入或任务操作失败"}, 500)

        def do_GET(self):
            if not self.allowed():
                return self.reply({"error": "仅允许本机同源请求"}, 403)
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self.send((PROJECT_ROOT / "web/index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/config":
                return self.reply(public_config(read_config(config_path)))
            if url.path == "/api/logs":
                return self.reply(controller.snapshot())
            if url.path == "/api/dashboard":
                qs = parse_qs(url.query)
                return self.reply(query_dashboard_data(
                    active_db(), qs.get("intent", [None])[0], qs.get("demand", [None])[0],
                    qs.get("all", ["0"])[0] != "1", qs.get("q", [None])[0], config_path,
                    qs.get("page", ["1"])[0], qs.get("page_size", ["10"])[0]))
            if url.path == "/api/export/csv":
                path = active_db()
                with TemporaryDirectory(dir=PROJECT_ROOT) as folder, LeadStore(":memory:") as store:
                    if path.exists():
                        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                            if source.execute("SELECT 1 FROM sqlite_master WHERE name='leads'").fetchone():
                                source.backup(store.db)
                    csv = Path(folder) / "leads.csv"
                    store.export_leads_csv(csv)
                    return self.send(csv.read_bytes(), "text/csv; charset=utf-8")
            if url.path.startswith("/screenshots/"):
                candidate = (root / url.path.removeprefix("/screenshots/")).resolve()
                if not candidate.is_relative_to(root):
                    return self.send_error(403)
                if candidate.is_file() and candidate.suffix.lower() in (".png", ".jpg", ".jpeg"):
                    return self.send(candidate.read_bytes(), "image/png" if candidate.suffix.lower() == ".png" else "image/jpeg")
            self.send_error(404)

    class Server(ThreadingHTTPServer):
        def server_close(self):
            controller.stop()
            super().server_close()

    return Server((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description="小红书获客总控台")
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--db")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    cfg = read_config(args.config)
    storage = cfg["storage"]
    dashboard = cfg.get("dashboard", {})
    server = create_server(PROJECT_ROOT / (args.db or storage["db_path"]),
                           PROJECT_ROOT / storage.get("screenshot_dir", "screenshots"),
                           args.host or dashboard.get("host", "127.0.0.1"),
                           args.port or dashboard.get("port", 8765), args.config, follow_mode=not args.db)
    with server:
        bind_host, bind_port = server.server_address
        local_url = f"http://127.0.0.1:{bind_port}" if bind_host == "0.0.0.0" else f"http://{bind_host}:{bind_port}"
        print(f"小红书 & 抖音获客总控台已启动（本机）：{local_url}", flush=True)
        if bind_host == "0.0.0.0":
            for ip in detect_lan_ips():
                print(f"同一局域网 Windows 访问地址：http://{ip}:{bind_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
