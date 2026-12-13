"""Golden score: compare a sample run against dataset/sample_output.csv (37 worked plans).

Scores are structural (what a grader can check mechanically), not prose similarity:
allocation set exact, unallocated exact, decision-metric values/status, presence of
analyzed/proposed comparisons and creative recs where the worked plan has them, and
evidence-ref recall on report ids.

    python3 code/evaluation/golden.py [sample_run.csv]
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def load(p):
    with open(p, encoding="utf-8") as fh:
        return {r["case_id"]: r for r in csv.DictReader(fh)}


def score(run_path: Path) -> dict:
    gold, run = load(REPO / "dataset/sample_output.csv"), load(run_path)
    tot = {"alloc": 0, "unalloc": 0, "dm": 0, "dm_n": 0, "cmp_analyzed": 0, "cmp_analyzed_n": 0,
           "cmp_proposed": 0, "cmp_proposed_n": 0, "creative": 0, "creative_n": 0, "ref_recall": 0.0, "n": 0,
           "test_fields": 0, "test_fields_n": 0}
    per_case = {}
    for cid, g in gold.items():
        r = run.get(cid)
        if r is None:
            continue
        tot["n"] += 1
        J = lambda row, c: json.loads(row[c])  # noqa: E731
        ga = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in J(g, "allocations_json"))
        ra = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in J(r, "allocations_json"))
        ok_alloc = ga == ra
        ok_un = float(g["unallocated_budget_usd"]) == float(r["unallocated_budget_usd"])
        tot["alloc"] += ok_alloc
        tot["unalloc"] += ok_un
        rdm = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in J(r, "decision_metrics_json")}
        for m in J(g, "decision_metrics_json"):
            tot["dm_n"] += 1
            x = rdm.get((m["ad_variant_id"], m["scope"]["scope_id"]))
            if x and x["primary"]["value"] == m["primary"]["value"] and x["secondary"]["value"] == m["secondary"]["value"] \
                    and x["secondary"]["status"] == m["secondary"]["status"] and x["secondary"]["meets_limit"] == m["secondary"]["meets_limit"]:
                tot["dm"] += 1
        gc, rc = J(g, "comparisons_json"), J(r, "comparisons_json")
        for st in ("analyzed", "proposed"):
            want = [c for c in gc if c["status"] == st]
            if want:
                tot[f"cmp_{st}_n"] += 1
                have = [c for c in rc if c.get("status") == st]
                if st == "analyzed":
                    tot["cmp_analyzed"] += {c["comparison_id"] for c in want} <= {c.get("comparison_id") for c in have}
                else:
                    tot["cmp_proposed"] += bool(have)
        for c in gc:
            if "fits_budget" in c:
                tot["test_fields_n"] += 1
                tot["test_fields"] += any(x.get("fits_budget") == c["fits_budget"] and x.get("estimated_cost_usd") == c.get("estimated_cost_usd")
                                          for x in rc)
        if J(g, "creative_recommendations_json"):
            tot["creative_n"] += 1
            gref = {c.get("reference") for c in J(g, "creative_recommendations_json") if c.get("reference")}
            rref = {c.get("reference") for c in J(r, "creative_recommendations_json")}
            tot["creative"] += bool(J(r, "creative_recommendations_json")) and (not gref or bool(gref & rref))
        gids = {e["source_id"] for e in J(g, "evidence_refs_json")}
        rids = {e["source_id"] for e in J(r, "evidence_refs_json")}
        tot["ref_recall"] += len(gids & rids) / len(gids) if gids else 1
        per_case[cid] = {"alloc": ok_alloc, "unalloc": ok_un}
    n = tot["n"] or 1
    summary = {
        "cases": tot["n"],
        "allocation_exact": f"{tot['alloc']}/{tot['n']}",
        "unallocated_exact": f"{tot['unalloc']}/{tot['n']}",
        "decision_metrics_exact": f"{tot['dm']}/{tot['dm_n']}",
        "analyzed_comparisons": f"{tot['cmp_analyzed']}/{tot['cmp_analyzed_n']}",
        "proposed_comparisons": f"{tot['cmp_proposed']}/{tot['cmp_proposed_n']}",
        "test_feasibility_fields": f"{tot['test_fields']}/{tot['test_fields_n']}",
        "creative_recs_with_matching_reference": f"{tot['creative']}/{tot['creative_n']}",
        "evidence_ref_recall": round(tot["ref_recall"] / n, 3),
    }
    weights = {"alloc": 0.35, "unalloc": 0.1, "dm": 0.2, "cmp": 0.15, "creative": 0.1, "refs": 0.1}
    cmp_n = tot["cmp_analyzed_n"] + tot["cmp_proposed_n"] + tot["test_fields_n"]
    composite = (weights["alloc"] * tot["alloc"] / n + weights["unalloc"] * tot["unalloc"] / n
                 + weights["dm"] * tot["dm"] / max(tot["dm_n"], 1)
                 + weights["cmp"] * (tot["cmp_analyzed"] + tot["cmp_proposed"] + tot["test_fields"]) / max(cmp_n, 1)
                 + weights["creative"] * tot["creative"] / max(tot["creative_n"], 1)
                 + weights["refs"] * tot["ref_recall"] / n)
    summary["composite_0_100"] = round(100 * composite, 1)
    return summary


if __name__ == "__main__":
    p = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "sample_run.csv"
    print(json.dumps(score(p), indent=1))
