"""Judge calibration: run judge v1 (no facts, single verdict) and v2 (verified facts, typed findings) on the 37
golden sample rows. A golden plan should PASS, so FAIL on a golden row = false FAIL.
    python3 code/evaluation/judge_calibration.py  -> code/evaluation/judge_calibration.md"""
from __future__ import annotations

import collections
import csv
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.data import DATASET, REPO, load_requests  # noqa: E402
from agent.llm import LLM  # noqa: E402
from evaluation.judge import judge_case  # noqa: E402


def main():
    llm = LLM("evaluator", os.environ.get("RUN_ID", "judge-calib"), usage_path=REPO / "code/.cache/usage_evaluator.jsonl")
    reqs = load_requests(DATASET / "sample_marketing_requests.csv")
    gold = {r["case_id"]: r for r in csv.DictReader(open(DATASET / "sample_output.csv", encoding="utf-8"))}
    tdir = REPO / "code/traces/sample_router_sc"
    import json as _j
    prev = HERE / "judge_calibration_v1.json"
    res = {1: _j.loads(prev.read_text())} if os.environ.get("ONLY_V2") and prev.exists() else {}
    for v in ([2] if os.environ.get("ONLY_V2") else [1, 2]):
        with ThreadPoolExecutor(6) as ex:
            out = list(ex.map(lambda r: (r["case_id"], judge_case(llm, r, gold[r["case_id"]], tdir, version=v)), reqs))
        res[v] = dict(out)
    if 1 in res and not prev.exists():
        prev.write_text(_j.dumps(res[1]))
    lines = ["# Judge calibration on the 37 golden sample plans", "",
             "Golden plans are correct by construction, so any FAIL is a false FAIL.", "",
             "| judge | PASS | WARN | FAIL | false-FAIL rate |", "|---|---|---|---|---|"]
    for v, name in ((1, "v1: plan + evidence context, single verdict"), (2, "v2: + verified deterministic facts, typed findings with severity, rule-based verdict")):
        c = collections.Counter(x.get("verdict") for x in res[v].values())
        lines.append(f"| {name} | {c['PASS']} | {c['WARN']} | {c['FAIL']} | {100 * c['FAIL'] / len(reqs):.1f}% |")
    kinds = collections.Counter((f["type"], f["severity"]) for x in res[2].values() for f in x.get("findings") or [])
    lines += ["", "v2 findings on golden plans by type/severity: " + ", ".join(f"{t}/{s}: {n}" for (t, s), n in sorted(kinds.items())), "",
              "| case | v1 | v2 | v2 findings |", "|---|---|---|---|"]
    for r in reqs:
        c = r["case_id"]
        lines.append(f"| {c} | {res[1][c].get('verdict')} | {res[2][c].get('verdict')} | {(res[2][c].get('reason') or '')[:220].replace('|', '/')} |")
    (HERE / "judge_calibration.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:9]))


if __name__ == "__main__":
    main()
