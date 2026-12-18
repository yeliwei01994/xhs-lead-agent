"""Lightweight local web dashboard for reviewing high-intent Xiaohongshu leads."""

from __future__ import annotations

import argparse
import json
import sqlite3
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"


def _load_config_dict(config_path: Path | None = None) -> dict[str, Any]:
    candidates = [config_path] if config_path else [PROJECT_ROOT / "config.json", PROJECT_ROOT / "config.example.json"]
    for path in candidates:
        if path and path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return {
        "storage": {"db_path": "data/xhs_leads.db", "screenshot_dir": "screenshots"},
        "dashboard": {"host": "127.0.0.1", "port": 8765},
    }


def _resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def query_dashboard_data(
    db_path: Path,
    intent_level: str | None = None,
    demand_type: str | None = None,
    only_targets: bool = True,
) -> dict[str, Any]:
    if not db_path.exists():
        return {
            "db_exists": False,
            "summary": {
                "total_seen": 0,
                "total_leads": 0,
                "high_intent": 0,
                "medium_intent": 0,
                "total_tokens": 0,
                "total_actions": 0,
            },
            "leads": [],
            "runs": [],
            "actions": [],
        }

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()

        def _table_exists(name: str) -> bool:
            row = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            return row is not None

        if not _table_exists("leads"):
            return {
                "db_exists": True,
                "summary": {
                    "total_seen": 0,
                    "total_leads": 0,
                    "high_intent": 0,
                    "medium_intent": 0,
                    "total_tokens": 0,
                    "total_actions": 0,
                },
                "leads": [],
                "runs": [],
                "actions": [],
            }

        total_seen = cur.execute("SELECT COUNT(*) FROM seen_notes").fetchone()[0] if _table_exists("seen_notes") else 0
        total_leads = cur.execute("SELECT COUNT(*) FROM leads WHERE is_target = 1").fetchone()[0]
        high_intent = cur.execute("SELECT COUNT(*) FROM leads WHERE is_target = 1 AND intent_level = 'high'").fetchone()[0]
        medium_intent = cur.execute("SELECT COUNT(*) FROM leads WHERE is_target = 1 AND intent_level = 'medium'").fetchone()[0]
        total_tokens = (
            cur.execute("SELECT COALESCE(SUM(tokens_used), 0) FROM runs").fetchone()[0]
            if _table_exists("runs")
            else 0
        )
        total_actions = cur.execute("SELECT COUNT(*) FROM actions").fetchone()[0] if _table_exists("actions") else 0

        clauses: list[str] = []
        params: list[Any] = []
        if only_targets:
            clauses.append("is_target = 1")
        if intent_level and intent_level != "all":
            clauses.append("intent_level = ?")
            params.append(intent_level)
        if demand_type and demand_type != "all":
            clauses.append("demand_type = ?")
            params.append(demand_type)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lead_rows = cur.execute(
            f"""
            SELECT * FROM leads
            {where_sql}
            ORDER BY
              CASE intent_level WHEN 'high' THEN 1 WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END,
              created_at DESC
            LIMIT 200
            """,
            params,
        ).fetchall()

        leads: list[dict[str, Any]] = []
        for row in lead_rows:
            item = dict(row)
            item["is_target"] = bool(item.get("is_target"))
            try:
                item["pain_points"] = json.loads(item.get("pain_points_json") or "[]")
            except json.JSONDecodeError:
                item["pain_points"] = []
            try:
                item["target_users"] = json.loads(item.get("target_users_json") or "[]")
            except json.JSONDecodeError:
                item["target_users"] = []
            leads.append(item)

        runs = (
            [dict(r) for r in cur.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 20").fetchall()]
            if _table_exists("runs")
            else []
        )
        actions = (
            [dict(r) for r in cur.execute("SELECT * FROM actions ORDER BY created_at DESC LIMIT 50").fetchall()]
            if _table_exists("actions")
            else []
        )

        return {
            "db_exists": True,
            "summary": {
                "total_seen": total_seen,
                "total_leads": total_leads,
                "high_intent": high_intent,
                "medium_intent": medium_intent,
                "total_tokens": total_tokens,
                "total_actions": total_actions,
            },
            "leads": leads,
            "runs": runs,
            "actions": actions,
        }
    finally:
        conn.close()


def create_server(db_path: Path, screenshot_dir: Path, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    resolved_screenshot_dir = screenshot_dir.resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str) -> None:
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_file(WEB_DIR / "index.html", "text/html; charset=utf-8")
                return
            if parsed.path == "/api/dashboard":
                qs = parse_qs(parsed.query)
                intent = qs.get("intent", ["all"])[0]
                demand = qs.get("demand", ["all"])[0]
                include_non_target = qs.get("all", ["0"])[0] == "1"
                data = query_dashboard_data(
                    db_path=db_path,
                    intent_level=intent,
                    demand_type=demand,
                    only_targets=not include_non_target,
                )
                self._send_json(data)
                return
            if parsed.path.startswith("/screenshots/"):
                rel_name = parsed.path.removeprefix("/screenshots/")
                candidate = (resolved_screenshot_dir / rel_name).resolve()
                if not candidate.is_relative_to(resolved_screenshot_dir):
                    self.send_error(HTTPStatus.FORBIDDEN, "Forbidden")
                    return
                ctype = "image/png" if candidate.suffix.lower() == ".png" else "image/jpeg"
                self._send_file(candidate, ctype)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    return ThreadingHTTPServer((host, port), DashboardHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="小红书获客 Agent 本地线索看板")
    parser.add_argument("--config", type=str, default=None, help="配置文件路径（默认 config.json）")
    parser.add_argument("--db", type=str, default=None, help="指定 SQLite 数据库路径（默认按配置，不存在时自动回退 mock 库）")
    parser.add_argument("--host", type=str, default=None, help="监听地址")
    parser.add_argument("--port", type=int, default=None, help="监听端口")
    args = parser.parse_args()

    cfg = _load_config_dict(Path(args.config) if args.config else None)
    db_path = _resolve_path(args.db or cfg.get("storage", {}).get("db_path", "data/xhs_leads.db"))
    if not args.db and not db_path.exists():
        mock_db = _resolve_path("data/xhs_leads_mock.db")
        if mock_db.exists():
            db_path = mock_db
    screenshot_dir = _resolve_path(cfg.get("storage", {}).get("screenshot_dir", "screenshots"))
    host = args.host or cfg.get("dashboard", {}).get("host", "127.0.0.1")
    port = args.port or int(cfg.get("dashboard", {}).get("port", 8765))

    server = create_server(db_path=db_path, screenshot_dir=screenshot_dir, host=host, port=port)
    print(f"小红书获客线索看板已启动: http://{host}:{port}")
    print(f"读取数据库: {db_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n看板已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
