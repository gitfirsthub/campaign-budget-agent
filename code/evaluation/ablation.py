"""Ablation table (M1c): code-only vs +Haiku vs +router (Haiku/Sonnet) vs +router+self-consistency.

Inputs: ablation/<set>_<variant>.csv and traces code/traces/<split>_<variant>/ produced by main.py --tag.
'router' and 'router_sc' share one run: the self-consistency 2nd draw only flags, it never changes the plan,
so router = router_sc's first draw, and router's cost = run cost minus self-consistency calls.

    python3 code/evaluation/ablation.py  -> code/evaluation/ablation.md
"""
from __future__ import annotations

import collections
import csv
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))

from evaluation.golden import score  # noqa: E402

LEDGER = REPO / "code/.cache/ledger.jsonl"


def rows(p):
    with open(p, encoding="utf-8") as fh:
        return {r["case_id"]: r for r in csv.DictReader(fh)}


def alloc(r):
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in json.loads(r["allocations_json"]))


def cost(run_id, exclude_purpose=None):
    tot = 0.0
    for l in LEDGER.read_text().splitlines():
        d = json.loads(l)
        if d["run_id"] == run_id and d.get("purpose") != exclude_purpose:
            tot += d.get("cost_usd", 0) or d.get("orig_cost_usd", 0)
    return tot


def verdicts(split, variant, csv_path, sample):
    rep = REPO / f"ablation/eval_{split}_{variant}.md"
    args = [sys.executable, str(HERE / "main.py"), "--csv", str(csv_path), "--trace-dir",
            str(REPO / f"code/traces/{'sample' if sample else 'scored'}_{variant}"), "--only-present", "--report", str(rep)]
    if sample:
        args.append("--sample")
    subprocess.run(args, capture_output=True, text=True, check=True)
    txt = rep.read_text()
    v = collections.Counter()
    sc_dis = 0
    for line in txt.splitlines():
        if line.startswith("| case_"):
            v[line.split("|")[2].strip()] += 1
            sc_dis += "self-consistency disagreement" in line
    modes = collections.Counter(line.split("|")[3].strip() for line in txt.splitlines() if line.startswith("| case_"))
    return v, modes, sc_dis


def main():
    out = ["# Ablation (M1c)", "",
           "Sets: the 37 sample requests (golden answers available) and the 56-case hard dev slice of SCORED requests "
           "(`code/evaluation/dev_slice.json`, 14 trap families, twin pairs preferred).", "",
           "| set | variant | golden composite | evaluator PASS/WARN/FAIL | fallbacks | decisions changed vs code-only | self-consistency disagreements | cost / request |",
           "|---|---|---|---|---|---|---|---|"]
    for split, sample, n in (("sample", True, 37), ("dev", False, 56)):
        base = rows(REPO / f"ablation/{split}_code.csv")
        for variant, run, excl, label in (("code", None, None, "code-only"), ("haiku", f"abl-haiku-{split}", None, "+Haiku (forced)"),
                                          ("router_sc", f"abl-router-{split}", "self_consistency", "+router (Haiku/Sonnet)"),
                                          ("router_sc", f"abl-router-{split}", None, "+router +self-consistency")):
            p = REPO / f"ablation/{split}_{variant}.csv"
            if not p.exists():
                continue
            r = rows(p)
            g = score(p)["composite_0_100"] if sample else "—"
            v, modes, sc = verdicts(split, variant, p, sample)
            fb = sum(c for m, c in modes.items() if m.startswith("fallback"))
            changed = sum(alloc(r[c]) != alloc(base[c]) for c in r if c in base)
            c = cost(run, excl) / n if run else 0.0
            sc_txt = str(sc) if label.endswith("consistency") else "—"
            out.append(f"| {split} | {label} | {g} | {v['PASS']}/{v['WARN']}/{v['FAIL']} | {fb} | {changed}/{len(r)} | {sc_txt} | ${c:.4f} |")
    out += ["", "Notes: cost is the first (uncached) execution of each variant from the ledger; reruns hit the disk cache at $0. "
                "'Decisions changed' counts cases whose allocation differs from the deterministic plan — the measurable effect "
                "of Claude's structured judgments (each change is explained in the case trace `directives_applied`)."]
    (HERE / "ablation.md").write_text("\n".join(out) + "\n", encoding="utf-8")
    print("\n".join(out))


if __name__ == "__main__":
    main()
