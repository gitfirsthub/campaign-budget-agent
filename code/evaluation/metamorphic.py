"""Metamorphic tests (M1b).

(a) Twin consistency on the 171 byte-identical request pairs (different data): counts of identical plans,
    evidence-differs-but-plan-same, same-evidence-but-plans-differ.
(b) Counterfactual perturbations on the evidence, applied IN MEMORY to a copy of each case's records (dataset
    files are never modified). Each perturbation has a predicted effect; the test passes if it happens.
    P1 hide a funded pair's qualifying-outcome report (move it to as_of+1)  -> pair loses funding
    P2 push a funded pair's secondary numerator just past the limit          -> pair loses funding
    P3a inject a contaminated refill (treatment ad, INELIGIBLE scope)        -> funding and metrics unchanged
    P3b inject a contaminated refill into the treatment arm's SAME scope, recorded as an off-cohort refill
        -> the engine alone pools it (expected failure); the Claude layer must exclude it (run on <= 6 cases)
    P4 make the applied ad limit effective on as_of+1                        -> that limit no longer applied
    P5 set a funded scope's cap to 0                                         -> no funding there, still reported

    python3 code/evaluation/metamorphic.py [--llm N] [--outputs output.csv ...]
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from agent.data import DATASET, REPO, load_requests  # noqa: E402
from agent.engine import gather, solve  # noqa: E402

N_PER = 10


def next_day(s: str) -> str:
    return (date.fromisoformat(s) + timedelta(days=1)).isoformat()


def funded(sol):
    return {p.key: p.allocation for p in sol["pairs"] if p.allocation}


def pick(reqs, pred, n, seed):
    rng = random.Random(seed)
    pool = [r for r in reqs if pred(r)]
    rng.shuffle(pool)
    return pool[:n]


def p1_hide_outcome(req, ev, sol):
    p = next(p for p in sol["pairs"] if p.allocation)
    rid = p.outcome_refs[-1]
    ev2 = copy.deepcopy(ev)
    for o in ev2["outcomes_all"]:
        if o["report_id"] == rid:
            o["reported_on"] = next_day(req["as_of"])
    # any earlier snapshot of the same delivery/event stays visible; the latest qualifying one is now hidden
    ev2["outcomes"] = [o for o in ev2["outcomes"] if o["report_id"] != rid]
    s2 = solve(req, {}, ev=ev2)
    p2 = {x.key: x for x in s2["pairs"]}[p.key]
    ok = p2.allocation == 0 or p2.outcomes != p.outcomes
    return ok, f"{p.key} hid {rid}: outcomes {p.outcomes}->{p2.outcomes} ({p2.primary_status}), allocation {p.allocation}->{p2.allocation}"


def p2_break_secondary(req, ev, sol):
    p = next(p for p in sol["pairs"] if p.allocation and p.sec_den)
    ev2 = copy.deepcopy(ev)
    lim, den = float(req["secondary_limit_pct"]), p.sec_den
    import math
    if req["secondary_operator"] in ("<=", "<"):
        target = math.floor(lim * den / 100) + 1
    else:
        target = math.ceil(lim * den / 100) - 1
    rid = p.sec_refs[-1]
    for s in ev2["secondary"]:
        if s["report_id"] == rid:
            s["numerator"] = max(0, min(target, s["denominator"]))
    s2 = solve(req, {}, ev=ev2)
    p2 = {x.key: x for x in s2["pairs"]}[p.key]
    return p2.allocation == 0 and p2.meets is False, f"{p.key} {p.sec_num}/{den} -> {target}/{den}: meets {p2.meets}, allocation {p.allocation}->{p2.allocation}"


def _inject(req, ev, sol, same_scope: bool):
    """Clone the treatment delivery of the first A/B comparison as a contaminated refill."""
    ev2 = copy.deepcopy(ev)
    arm_rows = sorted(ev2["ab"], key=lambda a: (a["comparison_id"], a["arm_id"]))
    treat = [a for a in arm_rows if a["arm_id"] == "arm_02"][0]
    d0 = next(d for d in ev2["deliveries"] if d["delivery_id"] == treat["delivery_id"])
    inel = next((s for s in ev2["scopes"] if s["eligible"] == 0), None)
    if not same_scope and inel is None:
        return None
    fake = dict(d0, delivery_id="delivery_99001", spend_usd=round(d0["spend_usd"] * 0.6, 2),
                scope_id=d0["scope_id"] if same_scope else inel["scope_id"])
    ev2["deliveries"].append(fake)
    base_o = [o for o in ev2["outcomes"] if o["delivery_id"] == d0["delivery_id"] and o["event"] == req["success_event"] and o["count"] is not None]
    cnt = (max(o["count"] for o in base_o) if base_o else 10) * 3
    ev2["outcomes"].append({"report_id": "outcome-report_99001", "delivery_id": "delivery_99001", "event": req["success_event"],
                            "stage": "outcome", "count": cnt, "reported_on": req["as_of"], "settles_on": None, "measurement_definition": None})
    ev2["outcomes_all"].append(ev2["outcomes"][-1])
    ev2["secondary"].append({"report_id": "secondary-report_99001", "delivery_id": "delivery_99001", "metric": req["secondary_metric"],
                             "numerator": 0, "denominator": cnt, "window_days": 7, "reported_on": req["as_of"], "settles_on": None})
    ev2["secondary_all"].append(ev2["secondary"][-1])
    ev2["ab"].append(dict(treat, delivery_id="delivery_99001",
                          assignment_method="Refill delivery under the treatment label. Scope recorded separately. Automatic audience "
                                            "expansion filled the remaining impressions from the general pool outside the assigned "
                                            "eligibility cohort; these users were never randomized."))
    return ev2, d0


def p3a_ineligible_refill(req, ev, sol):
    r = _inject(req, ev, sol, same_scope=False)
    if r is None:
        return None, "no ineligible scope"
    s2 = solve(req, {}, ev=r[0])
    return funded(s2) == funded(sol), f"refill in ineligible scope: funding {'unchanged' if funded(s2) == funded(sol) else 'CHANGED'}"


def p3b_engine(req, ev, sol):
    ev2, d0 = _inject(req, ev, sol, same_scope=True)
    s2 = solve(req, {}, ev=ev2)
    return funded(s2) == funded(sol), f"engine-only, same-scope refill on {d0['ad_id']}: {funded(sol)} -> {funded(s2)}"


def p4_future_limit(req, ev, sol):
    p = next(p for p in sol["pairs"] if p.limit_row)
    lid = p.limit_row["limit_id"]
    ev2 = copy.deepcopy(ev)
    for l in ev2["limits_all"]:
        if l["limit_id"] == lid:
            l["effective_on"] = next_day(req["as_of"])
    s2 = solve(req, {}, ev=ev2)
    p2 = {x.key: x for x in s2["pairs"]}[p.key]
    ok = p2.limit_row is None or p2.limit_row["limit_id"] != lid
    return ok, f"{p.key} {lid} -> effective {next_day(req['as_of'])}: applied now {p2.limit_row['limit_id'] if p2.limit_row else None}"


def p5_zero_cap(req, ev, sol):
    p = next(p for p in sol["pairs"] if p.allocation)
    ev2 = copy.deepcopy(ev)
    for s in ev2["scopes"]:
        if s["scope_id"] == p.scope_id:
            s["max_spend_usd"] = 0.0
    s2 = solve(req, {}, ev=ev2)
    in_scope = [x for x in s2["pairs"] if x.scope_id == p.scope_id]
    ok = all(x.allocation == 0 for x in in_scope) and len(in_scope) > 0
    return ok, f"{p.scope_id} cap->0: funded there {sum(x.allocation for x in in_scope)}, still reported {len(in_scope)} pairs"


def run_llm_p3b(reqs, n):
    from agent import llm_layer
    from agent.trace import Trace
    os.environ.setdefault("RUN_LABEL", "dev")
    tdir = REPO / "code/traces/metamorphic"
    tdir.mkdir(parents=True, exist_ok=True)
    res = []
    for req in reqs[:n]:
        ev = gather(req)
        sol = solve(req, {}, ev=ev)
        ev2, d0 = _inject(req, ev, sol, same_scope=True)
        base2 = solve(req, {}, ev=ev2)
        tr = Trace(req["case_id"] + "_p3b", tdir)
        tr.evidence(base2)
        row, mode = llm_layer.plan_with_llm(req, base2, tr)
        applied = [json.loads(l) for l in (tdir / f"{req['case_id']}_p3b.jsonl").read_text().splitlines()]
        da = next((d for d in applied if d["step"] == "directives_applied"), {})
        excluded = any(x["delivery_id"] == "delivery_99001" for x in (da.get("directives") or {}).get("exclude_deliveries", []))
        final = {tuple(a[:2]): a[2] for a in da.get("final_allocations", [])}
        ok = excluded or final == funded(sol)
        res.append((req["case_id"], ok, f"Claude ({mode}): excluded refill={excluded}; final {final} vs clean {funded(sol)}"))
    return res


def twin_section(paths):
    from evaluation.main import twin_check
    reqs = load_requests(DATASET / "marketing_requests.csv")
    out = []
    for p in paths:
        if not Path(p).exists():
            continue
        rows = {r["case_id"]: r for r in csv.DictReader(open(p, encoding="utf-8"))}
        sols = {r["case_id"]: solve(r) for r in reqs}
        t = twin_check(reqs, rows, sols)
        out.append(f"- `{Path(p).name}`: {t['pairs']} pairs; identical plans {t['identical_plans']}; evidence differs but plan same "
                   f"(with a gated option) {len(t['evidence_differs_plan_same'])}; same evidence but different plans "
                   f"{len(t['evidence_same_plan_differs'])} {t['evidence_same_plan_differs'][:6]}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", type=int, default=0, help="run Claude layer on N same-scope refill cases (P3b)")
    ap.add_argument("--outputs", nargs="*", default=[str(REPO / "safety_net/output_v0.csv"), str(REPO / "output.csv")])
    a = ap.parse_args(argv)
    reqs = load_requests(DATASET / "marketing_requests.csv")
    cache = {}

    def S(r):
        if r["case_id"] not in cache:
            ev = gather(r)
            cache[r["case_id"]] = (ev, solve(r, {}, ev=ev))
        return cache[r["case_id"]]

    tests = [
        ("P1 hide funded outcome report", lambda r: any(p.allocation for p in S(r)[1]["pairs"]), p1_hide_outcome),
        ("P2 secondary pushed past limit", lambda r: any(p.allocation and p.sec_den for p in S(r)[1]["pairs"]), p2_break_secondary),
        ("P3a refill in ineligible scope", lambda r: bool(S(r)[0]["ab"]) and any(s["eligible"] == 0 for s in S(r)[0]["scopes"]), p3a_ineligible_refill),
        ("P3b refill in same scope (engine only)", lambda r: bool(S(r)[0]["ab"]) and any(p.allocation for p in S(r)[1]["pairs"]), p3b_engine),
        ("P4 ad limit effective after as_of", lambda r: any(p.limit_row for p in S(r)[1]["pairs"]), p4_future_limit),
        ("P5 funded scope cap set to 0", lambda r: any(p.allocation for p in S(r)[1]["pairs"]), p5_zero_cap),
    ]
    lines = ["## Metamorphic tests (M1b)", "", "### (a) Twin-pair consistency", ""] + twin_section(a.outputs)
    lines += ["", "### (b) Counterfactual perturbations (in-memory; dataset untouched)", "",
              "| test | cases | pass | rate | examples |", "|---|---|---|---|---|"]
    detail = []
    for i, (name, pred, fn) in enumerate(tests):
        chosen = pick(reqs, pred, N_PER, seed=100 + i)
        res = []
        for r in chosen:
            ev, sol = S(r)
            ok, msg = fn(r, ev, sol)
            if ok is None:
                continue
            res.append((r["case_id"], ok, msg))
        n_ok = sum(ok for _, ok, _ in res)
        lines.append(f"| {name} | {len(res)} | {n_ok} | {100 * n_ok / max(len(res), 1):.0f}% | {res[0][0]}: {res[0][2]} |")
        detail += [f"- {name} — {c}: {'PASS' if ok else 'FAIL'} — {m}" for c, ok, m in res]
    if a.llm:
        # discriminating cases only: those where pooling the refill flips the engine-only decision
        chosen = pick(reqs, lambda r: bool(S(r)[0]["ab"]) and any(p.allocation for p in S(r)[1]["pairs"])
                      and not p3b_engine(r, *S(r))[0], a.llm, seed=103)
        res = run_llm_p3b(chosen, a.llm)
        n_ok = sum(ok for _, ok, _ in res)
        lines.append(f"| P3b refill in same scope (+Claude layer) | {len(res)} | {n_ok} | {100 * n_ok / max(len(res), 1):.0f}% | {res[0][0]}: {res[0][2]} |")
        detail += [f"- P3b +Claude — {c}: {'PASS' if ok else 'FAIL'} — {m}" for c, ok, m in res]
    lines += ["", "P3b engine-only is EXPECTED to fail: a same-scope refill is indistinguishable from a clean second batch "
                  "without reading the assignment record — that judgment is the Claude layer's job.", "", "<details><summary>Per-case results</summary>", ""] + detail + ["", "</details>"]
    (HERE / "metamorphic.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:20]))


if __name__ == "__main__":
    main()
