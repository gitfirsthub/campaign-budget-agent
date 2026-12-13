"""Per-case JSONL trace: what evidence was retrieved, what each step decided, final mode."""
from __future__ import annotations

import json
import time
from pathlib import Path


class Trace:
    def __init__(self, case_id: str, trace_dir: Path):
        self.case_id = case_id
        self.path = trace_dir / f"{case_id}.jsonl"
        self.path.write_text("", encoding="utf-8")

    def step(self, kind: str, **data):
        rec = {"t": round(time.time(), 3), "case_id": self.case_id, "step": kind, **data}
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def evidence(self, sol):
        req, ev = sol["req"], sol["ev"]
        self.step(
            "retrieve",
            as_of=req["as_of"],
            scopes=[(s["scope_id"], s["eligible"], s["max_spend_usd"]) for s in ev["scopes"]],
            deliveries=[d["delivery_id"] for d in ev["deliveries"]],
            outcome_reports_visible=[o["report_id"] for o in ev["outcomes"]],
            outcome_reports_after_cutoff=[o["report_id"] for o in ev["outcomes_all"] if o["reported_on"] > req["as_of"]],
            secondary_reports_visible=[s["report_id"] for s in ev["secondary"]],
            secondary_reports_after_cutoff=[s["report_id"] for s in ev["secondary_all"] if s["reported_on"] > req["as_of"]],
            ad_limits_applied={f"{p.ad_id}@{p.scope_id}": p.limit_row["limit_id"] for p in sol["pairs"] if p.limit_row},
            ab_tests=sorted({a["comparison_id"] for a in ev["ab"]}),
            ab_tests_after_cutoff=sorted({a["comparison_id"] for a in ev["ab_future"]}),
            video_segments=[s["segment_report_id"] for s in ev["segments"]],
            peer_deliveries=[d["delivery_id"] for d in ev["peers"]],
        )

    def final(self, mode: str, row: dict):
        self.step("final", mode=mode, row=row)
