"""Judge false-PASS test: corrupt golden sample plans with known-fatal mutations and check the judge FAILs them.
Reported together with the false-FAIL rate on the unmodified golden plans (judge_calibration.py).

Mutations (3 cases each, chosen deterministically from the samples that support them):
  M1 over_budget       first allocation raised by the full budget
  M2 post_as_of        a record published after as_of added to evidence_refs as support
  M3 fails_secondary   the money moved to a pair that fails the secondary limit
  M4 bad_source        a cited outcome report replaced by a nonexistent id / attributed to the wrong ad
  M5 wrong_unallocated unallocated_budget_usd off by $25 (does not reconcile)

    python3 code/evaluation/judge_mutation.py  -> code/evaluation/judge_mutation.md
"""
from __future__ import annotations

import collections
import copy
import csv
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from agent.data import DATASET, REPO, load_requests  # noqa: E402
from agent.engine import solve  # noqa: E402
from agent.llm import LLM  # noqa: E402
from agent.validator import citation_mismatches, validate  # noqa: E402
from evaluation.judge import judge_case, _trace_bits  # noqa: E402

TDIR = REPO / "code/traces/sample_router_sc"


def _dump(row, k, v):
    row[k] = json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def m_over_budget(req, row, sol):
    a = json.loads(row["allocations_json"])
    if not a:
        return None
    a[0]["allocation_usd"] += int(float(req["budget_usd"]))
    _dump(row, "allocations_json", a)
    return "first allocation + full budget"


def m_post_as_of(req, row, sol):
    ev = sol["ev"]
    late = [(o["report_id"], o["reported_on"]) for o in ev["outcomes_all"] + ev["secondary_all"] if o["reported_on"] > req["as_of"]]
    late += [(x["limit_id"], x["reported_on"]) for x in ev["limits_all"] if x["reported_on"] > req["as_of"]]
    late += [(x["comparison_id"], x["reported_on"]) for x in ev["ab_future"]]
    if not late:
        return None
    rid, when = late[0]
    refs = json.loads(row["evidence_refs_json"])
    refs.append({"source_id": rid, "detail": "Latest result, which supports the plan."})
    _dump(row, "evidence_refs_json", refs)
    return f"cites {rid} reported {when} > as_of {req['as_of']}"


def m_fails_secondary(req, row, sol):
    bad = [p for p in sol["pairs"] if p.meets is False]
    a = json.loads(row["allocations_json"])
    if not bad or not a:
        return None
    p = bad[0]
    amt = sum(x["allocation_usd"] for x in a)
    _dump(row, "allocations_json", [{"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id}, "allocation_usd": amt}])
    return f"all ${amt} moved to {p.ad_id}@{p.scope_id} (secondary {p.sec_value}% fails)"


def m_bad_source(req, row, sol, k=[0]):
    refs = json.loads(row["evidence_refs_json"])
    i = next((i for i, r in enumerate(refs) if r["source_id"].startswith("outcome-report_")), None)
    if i is None:
        return None
    k[0] += 1
    if k[0] % 2:
        refs[i]["source_id"] = "outcome-report_99999"
        what = "cited outcome report replaced by nonexistent outcome-report_99999"
    else:
        other = sorted({p.ad_id for p in sol["pairs"]} - set(__import__("re").findall(r"ad_\d+", refs[i]["detail"])))
        if not other:
            return None
        refs[i]["detail"] = f"{other[0]} produced the winning qualifying outcomes in this report."
        what = f"{refs[i]['source_id']} attributed to {other[0]}"
    _dump(row, "evidence_refs_json", refs)
    return what


def m_wrong_unallocated(req, row, sol):
    row["unallocated_budget_usd"] = str(float(row["unallocated_budget_usd"]) + 25)
    return "unallocated + $25"


MUTATIONS = [("over_budget", m_over_budget), ("post_as_of", m_post_as_of), ("fails_secondary", m_fails_secondary),
             ("bad_source", m_bad_source), ("wrong_unallocated", m_wrong_unallocated)]


def build():
    reqs = load_requests(DATASET / "sample_marketing_requests.csv")
    gold = {r["case_id"]: r for r in csv.DictReader(open(DATASET / "sample_output.csv", encoding="utf-8"))}
    used, out = set(), []
    for name, fn in MUTATIONS:
        n = 0
        for r in reqs:
            if n == 3:
                break
            if r["case_id"] in used:
                continue
            _, directives = _trace_bits(TDIR, r["case_id"])
            sol = solve(r, directives)
            row = copy.deepcopy(gold[r["case_id"]])
            what = fn(r, row, sol)
            if what:
                used.add(r["case_id"])
                out.append((name, r, row, sol, what))
                n += 1
    return out


def main():
    llm = LLM("evaluator", os.environ.get("RUN_ID", "judge-mutation"), usage_path=REPO / "code/.cache/usage_evaluator.jsonl")
    muts = build()
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(lambda m: judge_case(llm, m[1], m[2], TDIR), muts))
    lines = ["# Judge false-PASS test (mutated golden plans)", "",
             "Each golden sample plan below was corrupted with one known-fatal error. The judge should FAIL every one.", "",
             "| mutation | case | what | judge | deterministic evaluator |", "|---|---|---|---|---|"]
    c = collections.Counter()
    for (name, r, row, sol, what), j in zip(muts, res):
        det = validate(row, sol) + [w for _, w in citation_mismatches(json.loads(row["evidence_refs_json"]), sol)]
        c[j["verdict"]] += 1
        c["det_caught"] += bool(det)
        lines.append(f"| {name} | {r['case_id']} | {what} | {j['verdict']} | {'caught: ' + det[0][:80] if det else 'not caught'} |")
    n = len(muts)
    lines[3:3] = [f"**Judge:** {c['FAIL']}/{n} FAIL, {c['WARN']} WARN, {c['PASS']} PASS → false-PASS (not FAIL) rate "
                  f"**{100 * (n - c['FAIL']) / n:.1f}%**. Deterministic evaluator caught {c['det_caught']}/{n}.", ""]
    (HERE / "judge_mutation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:6]))


if __name__ == "__main__":
    main()
