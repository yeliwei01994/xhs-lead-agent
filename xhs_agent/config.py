from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_config(config_path: str | Path | None = None) -> dict:
    path = Path(config_path or ROOT / "config.json")
    if not path.exists():
        path = ROOT / "config.example.json"
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if cfg["discovery"].setdefault("platform", "xhs") not in ("xhs", "douyin"):
        raise ValueError("platform")
    key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if key:
        cfg["deepseek"]["api_key"] = key
    for section, fields in (
        ("deepseek", ("batch_size", "max_tokens_per_run", "max_fallback_calls_per_run")),
        ("outreach", ("max_comments_per_day", "max_dms_per_day")),
    ):
        for name in fields:
            value = cfg[section][name]
            if type(value) is not int or value < int(name == "batch_size"):
                raise ValueError(name)
    return cfg
