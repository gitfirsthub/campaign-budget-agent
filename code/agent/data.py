"""Read-only data access: all dataset SQLite files attached to one in-memory connection."""
from __future__ import annotations

import csv
import re
import sqlite3
import threading
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATASET = REPO / "dataset"
TABLES = [
    "ads", "case_scopes", "delivery_report", "outcome_reports", "secondary_reports",
    "ad_limits", "ab_tests", "video_segment_metrics",
]


_local = threading.local()


def conn() -> sqlite3.Connection:
    """One connection per thread (sqlite3 connections must not be shared across worker threads)."""
    c = getattr(_local, "c", None)
    if c is not None:
        return c
    c = sqlite3.connect("file::memory:", uri=True)
    c.row_factory = sqlite3.Row
    for t in TABLES:
        uri = f"file:{DATASET / (t + '.sqlite')}?mode=ro"
        c.execute(f"ATTACH DATABASE '{uri}' AS {t}")
    _local.c = c
    return c


def q(sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn().execute(sql, params)]


def _num(v):
    if v is None or str(v).strip() == "":
        return None
    f = float(v)
    return int(f) if f.is_integer() else f


def load_requests(path: Path) -> list[dict]:
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            for k in ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct"):
                r[k] = _num(r.get(k))
            rows.append(r)
    return rows


@lru_cache(maxsize=None)
def brief_for(campaign_id: str) -> tuple[str, str]:
    """Return (filename, text) of the campaign brief that declares this campaign id."""
    for p in sorted((DATASET / "campaign_briefs").glob("*.md")):
        txt = p.read_text(encoding="utf-8")
        if re.search(rf"`{re.escape(campaign_id)}`", txt):
            return p.name, txt
    return "", ""


def media_paths(media_path: str | None) -> list[str]:
    """media_path may hold several newline-separated files (carousels) or be empty."""
    return [m.strip() for m in (media_path or "").splitlines() if m.strip()]
