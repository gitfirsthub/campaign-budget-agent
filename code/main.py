"""Campaign budget agent — entry point.

    python3 code/main.py                 # 500 scored requests -> ./output.csv (LLM layer on)
    python3 code/main.py --no-llm        # deterministic code-only plans (safety net)
    python3 code/main.py --sample        # 37 sample requests -> ./sample_run.csv (+ golden score)
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.data import DATASET, REPO, load_requests  # noqa: E402
from agent.engine import solve  # noqa: E402
from agent.trace import Trace  # noqa: E402
from agent.validator import validate  # noqa: E402
from agent.writer import COLUMNS, row as make_row  # noqa: E402


def run_case(req: dict, use_llm: bool, trace_dir: Path) -> dict:
    try:
        return _run_case(req, use_llm, trace_dir)
    except Exception as e:  # noqa: BLE001
        from agent.llm import AuthFailure, BudgetExceeded
        if isinstance(e, (AuthFailure, BudgetExceeded)):
            raise
        tr = Trace(req["case_id"], trace_dir)
        tr.step("crash", error=f"{type(e).__name__}: {e}")
        out = make_row(solve(req))
        tr.final("fallback_code_only", out)
        return out


def _run_case(req: dict, use_llm: bool, trace_dir: Path) -> dict:
    tr = Trace(req["case_id"], trace_dir)
    sol = solve(req)
    tr.evidence(sol)
    tr.step("engine_baseline", allocations=[(p.ad_id, p.scope_id, p.allocation) for p in sol["pairs"] if p.allocation],
            unallocated=sol["unallocated"],
            gates={f"{p.ad_id}@{p.scope_id}": p.gate_reasons for p in sol["pairs"]})
    out, mode = None, "code_only"
    if use_llm:
        from agent.llm_layer import plan_with_llm  # lazy: code-only runs need no SDK
        out, mode = plan_with_llm(req, sol, tr)
    if out is None:
        out = make_row(sol)
        errs = validate(out, sol)
        tr.step("validate", errors=errs)
        if use_llm:
            mode = "fallback_code_only"
    tr.final(mode, out)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="run the 37 sample requests")
    ap.add_argument("--no-llm", action="store_true", help="deterministic code-only plans")
    ap.add_argument("--cases", nargs="*", help="only these case_ids")
    ap.add_argument("--out", help="output CSV path")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--label", default="dev", choices=["dev", "full_run", "evaluator"], help="budget cap to charge")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--tag", default="", help="trace sub-directory suffix (ablation variants)")
    a = ap.parse_args(argv)
    import os
    run_id = a.run_id or time.strftime("%Y%m%d-%H%M%S")
    os.environ["RUN_LABEL"], os.environ["RUN_ID"] = a.label, run_id
    os.environ["USAGE_FILE"] = "usage_sample.jsonl" if a.sample else ("usage_scored.jsonl" if a.label == "full_run" else f"usage_{run_id}.jsonl")

    src = DATASET / ("sample_marketing_requests.csv" if a.sample else "marketing_requests.csv")
    reqs = load_requests(src)
    if a.cases:
        if len(a.cases) == 1 and a.cases[0].endswith(".json"):
            a.cases = json.loads(Path(a.cases[0]).read_text())["cases"]
        reqs = [r for r in reqs if r["case_id"] in set(a.cases)]
    out_path = Path(a.out) if a.out else REPO / ("sample_run.csv" if a.sample else "output.csv")
    trace_dir = Path(__file__).resolve().parent / "traces" / (("sample" if a.sample else "scored") + (f"_{a.tag}" if a.tag else ""))
    trace_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    rows = {}
    if a.no_llm or a.workers <= 1:
        for r in reqs:
            rows[r["case_id"]] = run_case(r, not a.no_llm, trace_dir)
    else:
        from concurrent.futures import ThreadPoolExecutor
        from agent.llm import BudgetExceeded, AuthFailure
        with ThreadPoolExecutor(a.workers) as ex:
            futs = {r["case_id"]: ex.submit(run_case, r, True, trace_dir) for r in reqs}
            for cid, f in futs.items():
                try:
                    rows[cid] = f.result()
                except (BudgetExceeded, AuthFailure) as e:
                    print(f"ABORT: {e}", file=sys.stderr)
                    ex.shutdown(cancel_futures=True)
                    raise
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        for r in reqs:
            w.writerow(rows[r["case_id"]])
    print(f"wrote {len(rows)} rows to {out_path} in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
