"""Evaluator: one verdict per scored case + twin-pair consistency + fallback rate + usage report.

    python3 code/evaluation/main.py                    # deterministic checks on output.csv + traces
    python3 code/evaluation/main.py --judge            # + LLM judge on flagged cases and all fallbacks
    python3 code/evaluation/main.py --sample           # same, on sample_run.csv (adds golden score)

Checks per case (from evidence retrieval to decision):
  Evidence  - trace shows retrieval for this case_id; no cited source reported after as_of;
              every cited source belongs to the case; reports hidden by the cutoff are not used.
  Reasoning - decision-metric values recomputed from the raw records match; statuses consistent;
              analyzed comparisons exist and use visible tests; proposed tests carry decision rules;
              cost/feasibility fields present when the question prices a test.
  Decision  - budget reconciles; only eligible scopes and campaign ads; caps and ad limits respected;
              every funded pair has a confirmed passing secondary; LLM directives actually applied.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / "code"))

from agent.data import DATASET, REPO, load_requests  # noqa: E402
from agent.engine import solve  # noqa: E402
from agent.validator import validate  # noqa: E402
from agent.writer import decision_metrics  # noqa: E402


def read_trace(trace_dir: Path, cid: str) -> list[dict]:
    p = trace_dir / f"{cid}.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def check_case(req, row, trace) -> tuple[str, list[str], list[str], dict]:
    """Return verdict, issues, steps, info."""
    issues, notes = [], []
    final = next((t for t in reversed(trace) if t["step"] == "final"), None)
    mode = final["mode"] if final else "missing_trace"
    directives = next((t.get("directives") for t in reversed(trace) if t["step"] == "directives_applied"), None) or {}
    sol = solve(req, directives)
    steps = [t["step"] for t in trace]
    # Evidence
    if not any(t["step"] == "retrieve" for t in trace):
        issues.append("evidence: no retrieval step in trace")
    for e in validate(row, sol):
        issues.append(("decision: " if any(k in e for k in ("alloc", "scope", "budget", "limit", "funded", "eligible"))
                       else "reasoning: ") + e)
    # Reasoning: recompute metrics from raw records and compare
    want = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in decision_metrics(sol)}
    got = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in json.loads(row["decision_metrics_json"])}
    for k, m in got.items():
        w = want.get(k)
        if w is None:
            issues.append(f"reasoning: metrics for {k} not an eligible campaign pair")
            continue
        if (m["primary"]["value"], m["secondary"]["value"], m["secondary"]["meets_limit"]) != \
                (w["primary"]["value"], w["secondary"]["value"], w["secondary"]["meets_limit"]):
            issues.append(f"reasoning: metric mismatch for {k}")
    missing = set(want) - set(got)
    if missing:
        notes.append(f"{len(missing)} eligible pairs not reported in decision metrics")
    from agent.validator import citation_mismatches, pooled_citation_issues
    for _, why in citation_mismatches(json.loads(row["evidence_refs_json"]), sol):
        issues.append(f"evidence: citation mismatch — {why}")
    for why in pooled_citation_issues(json.loads(row["evidence_refs_json"]), sol):
        issues.append(f"evidence: {why}")
    q = req["question"]
    comps = json.loads(row["comparisons_json"])
    if sol["ev"]["ab"] and not any(c.get("status") == "analyzed" for c in comps):
        issues.append("reasoning: completed A/B test visible at cutoff but not analyzed")
    if re.search(r"\bpropos\w*\b[^.?]*\b(test|experiment)\b|follow-up (a/b )?test|test next|what to test", q, re.I) and not any(c.get("status") == "proposed" for c in comps):
        issues.append("reasoning: question asks for a test proposal; none given")
    if re.search(r"per arm|setup fee|one-time", q, re.I) and comps and not any("estimated_cost_usd" in c for c in comps):
        issues.append("reasoning: test is priced in the question but no cost estimate")
    if re.search(r"timestamp", q, re.I) and not any(c.get("reference") for c in json.loads(row["creative_recommendations_json"])):
        issues.append("reasoning: question asks for a timestamp; no creative reference")
    sc = [t for t in trace if t["step"] == "self_consistency"]
    if sc and not sc[-1].get("agree"):
        issues.append(f"reasoning: self-consistency disagreement (draw 1 {sc[-1].get('allocation_1')} vs draw 2 {sc[-1].get('allocation_2')})")
    if mode in ("fallback_code_only", "fallback_code_prose"):
        notes.append("code-only fallback used")
    hard = [i for i in issues if i.startswith("decision") or "after as_of" in i or "unknown" in i]
    verdict = "FAIL" if hard else ("WARN" if issues or mode.startswith("fallback") else "PASS")
    return verdict, issues + notes, steps, {"mode": mode, "sol": sol}


def plan_signature(row, sol):
    scopes = {s["scope_id"]: s for s in sol["ev"]["scopes"]}
    return tuple(sorted((a["ad_variant_id"], scopes[a["scope"]["scope_id"]].get("region"), a["allocation_usd"])
                        for a in json.loads(row["allocations_json"]))), row["unallocated_budget_usd"]


def evidence_signature(sol):
    return tuple(sorted((p.ad_id, p.scope.get("region"), p.primary_value, p.sec_value, p.sec_status, bool(p.gate_reasons),
                         p.limit_row["max_spend_usd"] if p.limit_row else None) for p in sol["pairs"]))


def twin_check(reqs, rows, sols):
    groups = collections.defaultdict(list)
    for r in reqs:
        groups[tuple(v for k, v in r.items() if k != "case_id")].append(r["case_id"])
    pairs = [g for g in groups.values() if len(g) == 2]
    res = {"pairs": len(pairs), "identical_plans": 0, "evidence_differs_plan_same": [], "evidence_same_plan_differs": []}
    for a, b in pairs:
        if a not in rows or b not in rows:
            continue
        pa, pb = plan_signature(rows[a], sols[a]), plan_signature(rows[b], sols[b])
        ea, eb = evidence_signature(sols[a]), evidence_signature(sols[b])
        res["identical_plans"] += pa == pb
        if ea != eb and pa == pb and any(p.gate_reasons for p in sols[a]["pairs"] + sols[b]["pairs"]):
            res["evidence_differs_plan_same"].append((a, b))
        if ea == eb and pa != pb:
            res["evidence_same_plan_differs"].append((a, b))
    return res


def usage_report(ledger: Path, n_requests: int, run_id: str | None = None) -> str:
    lines = ["# Token usage and cost report", ""]
    recs = []
    if ledger.exists():
        recs = [json.loads(l) for l in ledger.read_text(encoding="utf-8").splitlines() if l.strip()]
    if run_id:
        recs = [r for r in recs if r.get("run_id") == run_id]
        lines += [f"Run `{run_id}` only (every model call this run made, from the usage ledger).", ""]
    if not recs:
        lines += ["Run: code-only (deterministic) — **0 model calls, 0 tokens, $0.00**.",
                  f"Requests in run: {n_requests}. Average tokens per request: 0. Estimated cost per request: $0.00."]
        return "\n".join(lines) + "\n"
    by = collections.defaultdict(lambda: collections.Counter())
    for r in recs:
        k = (r.get("provider", "anthropic"), r["model"], r.get("purpose", "agent"))
        c = by[k]
        c["calls"] += 1
        c["cache_hits"] += r.get("cache_hit", 0)
        for f in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
            c[f] += r.get(f, 0) or 0
        c["cost_micro"] += int(round(r.get("cost_usd", 0) * 1e6))
    lines += ["| Provider | Model | Purpose | Calls (API) | Disk-cache hits | Input | Cache read | Cache write | Output | Total tokens | Est. cost USD |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    T = collections.Counter()
    for (prov, model, purpose), c in sorted(by.items()):
        tot = c["input_tokens"] + c["cache_read_input_tokens"] + c["cache_creation_input_tokens"] + c["output_tokens"]
        lines.append(f"| {prov} | {model} | {purpose} | {c['calls'] - c['cache_hits']} | {c['cache_hits']} | {c['input_tokens']:,} | "
                     f"{c['cache_read_input_tokens']:,} | {c['cache_creation_input_tokens']:,} | {c['output_tokens']:,} | {tot:,} | {c['cost_micro'] / 1e6:.4f} |")
        T.update(c)
        T["total"] += tot
    lines.append(f"| **all** | | | {T['calls'] - T['cache_hits']} | {T['cache_hits']} | {T['input_tokens']:,} | {T['cache_read_input_tokens']:,} | "
                 f"{T['cache_creation_input_tokens']:,} | {T['output_tokens']:,} | {T['total']:,} | {T['cost_micro'] / 1e6:.4f} |")
    n = max(n_requests, 1)
    lines += ["", f"Requests in run: **{n_requests}**",
              f"Total tokens: **{T['total']:,}** — average per request: **{T['total'] / n:,.0f}**",
              f"Estimated total cost: **${T['cost_micro'] / 1e6:.4f}** — per request: **${T['cost_micro'] / 1e6 / n:.5f}**",
              "", "Prices come from `code/config/prices.json` (USD per 1M tokens). Disk-cache hits cost $0 and are listed separately."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--csv")
    ap.add_argument("--judge", action="store_true", help="LLM judge on flagged cases + fallbacks")
    ap.add_argument("--judge-random", type=int, default=0)
    ap.add_argument("--trace-dir")
    ap.add_argument("--usage-run-id", help="restrict usage_report.md to this run id (e.g. v3)")
    ap.add_argument("--only-present", action="store_true", help="evaluate only cases present in the CSV (subset runs)")
    ap.add_argument("--report", help="write the report here instead of evaluation.md")
    a = ap.parse_args(argv)
    src = DATASET / ("sample_marketing_requests.csv" if a.sample else "marketing_requests.csv")
    csv_path = Path(a.csv) if a.csv else REPO / ("sample_run.csv" if a.sample else "output.csv")
    trace_dir = Path(a.trace_dir) if a.trace_dir else REPO / "code/traces" / ("sample" if a.sample else "scored")
    reqs = load_requests(src)
    with open(csv_path, encoding="utf-8") as fh:
        rows = {r["case_id"]: r for r in csv.DictReader(fh)}
    if a.only_present:
        reqs = [r for r in reqs if r["case_id"] in rows]
    results, sols = {}, {}
    for r in reqs:
        cid = r["case_id"]
        if cid not in rows:
            results[cid] = ("FAIL", ["decision: no output row"], [], {"mode": "missing"})
            continue
        v, iss, steps, info = check_case(r, rows[cid], read_trace(trace_dir, cid))
        sols[cid] = info.pop("sol")
        results[cid] = (v, iss, steps, info)
    judge = {}
    if a.judge:
        from evaluation.judge import run_judge  # noqa: E402
        judge = run_judge(reqs, rows, results, trace_dir, extra_random=a.judge_random)
    twins = twin_check(reqs, rows, sols)
    modes = collections.Counter(info.get("mode") for _, _, _, info in results.values())
    verdicts = collections.Counter(v for v, *_ in results.values())
    n = len(reqs)
    fb = modes.get("fallback_code_only", 0) + modes.get("code_only", 0)
    fbp = modes.get("fallback_code_prose", 0)
    out = ["# Evaluation report", "",
           f"Input: `{csv_path.name}` ({len(rows)} rows) against `{src.name}` ({n} requests). Traces: `{trace_dir.relative_to(REPO)}`.", "",
           "## Summary", "",
           f"- Verdicts: PASS {verdicts['PASS']}, WARN {verdicts['WARN']}, FAIL {verdicts['FAIL']}",
           f"- Plan modes: {dict(modes)}",
           f"- **Code-only fallback rate: {fb}/{n} = {100 * fb / max(n, 1):.1f}%** (every fallback is marked in its trace `final.mode` and below); "
           f"LLM decision with templated prose: {fbp}/{n}",
           f"- Twin pairs (byte-identical requests, different data): {twins['pairs']}; identical plans: {twins['identical_plans']}; "
           f"evidence differs but plan identical (and some option was gated): {len(twins['evidence_differs_plan_same'])}; "
           f"same evidence but different plans: {len(twins['evidence_same_plan_differs'])}",
           ]
    if judge:
        jc = collections.Counter(j["verdict"] for j in judge.values())
        out.append(f"- LLM judge ({len(judge)} cases: flagged + fallbacks + random): {dict(jc)}")
    if a.sample:
        from evaluation.golden import score
        out += ["", "## Golden score vs sample_output.csv", "", "```json", json.dumps(score(csv_path), indent=1), "```"]
    if twins["evidence_same_plan_differs"]:
        out += ["", "Twin pairs with same evidence but different plans: " + ", ".join(f"{a}/{b}" for a, b in twins["evidence_same_plan_differs"])]
    out += ["", "## Per-case verdicts", "", "| case_id | verdict | mode | issues / notes | steps |", "|---|---|---|---|---|"]
    for r in reqs:
        v, iss, steps, info = results[r["case_id"]]
        j = judge.get(r["case_id"])
        if j:
            iss = iss + [f"judge: {j['verdict']} — {j['reason']}"]
            if j["verdict"] == "FAIL" and v == "PASS":
                v = "WARN"
        short_steps = " → ".join(dict.fromkeys(steps))
        out.append(f"| {r['case_id']} | {v} | {info.get('mode')} | {'; '.join(iss) or 'all checks passed'} | {short_steps} |")
    eval_path = Path(a.report) if a.report else HERE / ("evaluation_sample.md" if a.sample else "evaluation.md")
    eval_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    ledger = REPO / "code/.cache" / ("usage_sample.jsonl" if a.sample else "usage_scored.jsonl")
    if not a.sample and not a.report:
        (HERE / "usage_report.md").write_text(usage_report(ledger, n, a.usage_run_id), encoding="utf-8")
    print("\n".join(out[:14]))


if __name__ == "__main__":
    main()
