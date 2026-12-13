"""Unit tests (stdlib unittest, no network):  python3 -m unittest discover -s code/tests -v"""
from __future__ import annotations

import csv
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.data import DATASET, load_requests  # noqa: E402
from agent.engine import effective_limit, meets_limit, solve  # noqa: E402
from agent.validator import validate  # noqa: E402
from agent import writer  # noqa: E402

SAMPLES = {r["case_id"]: r for r in load_requests(DATASET / "sample_marketing_requests.csv")}
GOLD = {r["case_id"]: r for r in csv.DictReader(open(DATASET / "sample_output.csv", encoding="utf-8"))}


class EngineGolden(unittest.TestCase):
    def test_sample_allocations_and_unallocated(self):
        for cid, g in GOLD.items():
            s = solve(SAMPLES[cid])
            exp = sorted((a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in json.loads(g["allocations_json"]))
            got = sorted((p.ad_id, p.scope_id, p.allocation) for p in s["pairs"] if p.allocation)
            self.assertEqual(exp, got, cid)
            self.assertEqual(float(g["unallocated_budget_usd"]), float(s["unallocated"]), cid)

    def test_sample_decision_metrics(self):
        for cid, g in GOLD.items():
            pm = {p.key: p for p in solve(SAMPLES[cid])["pairs"]}
            for m in json.loads(g["decision_metrics_json"]):
                p = pm[(m["ad_variant_id"], m["scope"]["scope_id"])]
                self.assertEqual(p.sec_value, m["secondary"]["value"], cid)
                self.assertEqual(p.sec_status, m["secondary"]["status"], cid)
                self.assertEqual(p.meets, m["secondary"]["meets_limit"], cid)
                self.assertAlmostEqual(p.primary_value, m["primary"]["value"], places=2, msg=cid)


class Cutoff(unittest.TestCase):
    def test_report_after_as_of_is_hidden(self):
        # secondary-report_05 (0/28) is dated 2026-06-08 > as_of 2026-06-05: ad_12 Seattle must stay pending
        p = {p.key: p for p in solve(SAMPLES["case_01"])["pairs"]}[("ad_12", "scope_29")]
        self.assertEqual(p.sec_status, "pending")
        self.assertIsNone(p.meets)
        self.assertEqual(p.allocation, 0)

    def test_limit_effective_on_as_of_is_applied(self):
        s = solve(SAMPLES["case_01"])
        lim = effective_limit(s["ev"]["limits_all"], "scope_110", "ad_12", "2026-06-05")
        self.assertEqual(lim["limit_id"], "ad-limit_01")
        self.assertIsNone(effective_limit(s["ev"]["limits_all"], "scope_110", "ad_12", "2026-06-04"))


class Operators(unittest.TestCase):
    def test_equality_passes(self):
        self.assertTrue(meets_limit(47, 50, ">=", 94))
        self.assertTrue(meets_limit(82, 1025, "<=", 8))
        self.assertFalse(meets_limit(3, 25, "<=", 10))
        self.assertFalse(meets_limit(47, 50, ">", 94))


class Validator(unittest.TestCase):
    def test_clean_row_passes(self):
        s = solve(SAMPLES["case_01"])
        self.assertEqual(validate(writer.row(s), s), [])

    def test_budget_and_eligibility_violations(self):
        s = solve(SAMPLES["case_01"])
        row = writer.row(s)
        row["unallocated_budget_usd"] = 0
        self.assertTrue(any("budget" in e for e in validate(row, s)))
        row = writer.row(s)
        al = json.loads(row["allocations_json"])
        al[0]["allocation_usd"] += 500
        row["allocations_json"] = writer.dumps(al)
        row["unallocated_budget_usd"] = s["unallocated"] - 500
        errs = validate(row, s)
        self.assertTrue(any("exceeds" in e for e in errs), errs)


class Directives(unittest.TestCase):
    def setUp(self):
        from agent import llm_layer
        self.L = llm_layer

    def test_versioning_only_delivery_exclusion_dropped(self):
        req = {r["case_id"]: r for r in load_requests(DATASET / "marketing_requests.csv")}["case_604"]
        sol = solve(req)
        raw = {"exclude_deliveries": [{"delivery_id": "delivery_1295", "reason": "Superseded cumulative snapshot is replaced by signed review"}]}
        cleaned, dropped = self.L.clean_directives(raw, req, sol, {})
        self.assertFalse(cleaned.get("exclude_deliveries"))
        raw2 = {"exclude_deliveries": [{"delivery_id": "delivery_1295", "reason": "Refill drawn from outside the assigned cohort"}]}
        cleaned2, _ = self.L.clean_directives(raw2, req, sol, {})
        self.assertEqual(len(cleaned2.get("exclude_deliveries", [])), 1)

    def test_unquoted_number_dropped(self):
        req = SAMPLES["case_01"]
        s = solve(req)
        d, dropped = self.L.clean_directives({"shared_caps": [{"ad_ids": ["ad_12"], "scope_id": None, "cap_usd": 33, "quote": "cap is $33"}]}, req, s, {})
        self.assertNotIn("shared_caps", d)
        self.assertTrue(dropped)

    def test_secondary_relitigation_dropped(self):
        req = SAMPLES["case_01"]
        s = solve(req)
        d, dropped = self.L.clean_directives({"exclude_pairs": [{"ad_id": "ad_13", "scope_id": "scope_29", "reason": "3.33% is too close to the 10% floor"}]}, req, s, {})
        self.assertNotIn("exclude_pairs", d)

    def test_exclusion_changes_decision(self):
        req = SAMPLES["case_01"]
        s = solve(req, {"exclude_pairs": [{"ad_id": "ad_13", "scope_id": "scope_29", "reason": "creative fails the placement condition"}]})
        self.assertEqual({p.key: p.allocation for p in s["pairs"]}[("ad_13", "scope_29")], 0)

    def test_test_economics(self):
        req = dict(SAMPLES["case_01"])
        s = solve(req)
        comps = self.L.finish_comparisons([{"status": "proposed", "comparison_id": None, "arms": ["a", "b"], "varied": ["x"],
                                            "held_fixed": ["y"], "decision_rule": "r", "test_plan": {
                                                "per_arm_usd": 22, "one_time_fees_usd": 6, "start_date": "2026-01-28",
                                                "needed_per_arm": 12, "per_day_capacity": 12, "review_days": 2, "result_by": "2026-01-31"}}], s, req)
        c = comps[0]
        self.assertEqual(c["estimated_cost_usd"], 50)
        self.assertEqual(c["available_for_test_usd"], 15)  # 180 - 165 rollout
        self.assertFalse(c["fits_budget"])
        self.assertEqual(c["result_date"], "2026-01-31")
        self.assertTrue(c["fits_deadline"])

    def test_sentinels_and_string_lists(self):
        out = self.L.parse_prose(self.L.denull({"comparisons_json": '[{"status":"proposed","comparison_id":"","arms":["a"],"varied":[],"held_fixed":[],"test_plan":{"per_arm_usd":-1}}]',
                                                "creative_recommendations_json": "", "evidence_refs": [], "rationale": "x"}))
        self.assertIsNone(out["comparisons"][0]["comparison_id"])
        self.assertIsNone(out["comparisons"][0]["test_plan"]["per_arm_usd"])
        self.assertEqual(out["creative_recommendations"], [])


class FixedBlocks(unittest.TestCase):
    def test_count_objective_picks_block_with_most_projected_outcomes(self):
        # Scored request (no label used): two signed blocks, room for one. Projection per the request's own
        # formula: ad_75 floor(69/432.6*130)=20, ad_76 floor(142/432.6*100)=32 -> ad_76, although ad_75 has
        # the better outcomes-per-dollar.
        req = {r["case_id"]: r for r in load_requests(DATASET / "marketing_requests.csv")}["case_197"]
        d = {"fixed_blocks": [{"ad_id": "ad_75", "scope_id": "scope_417", "amount_usd": 69},
                              {"ad_id": "ad_76", "scope_id": "scope_417", "amount_usd": 142}], "max_pairs": 1}
        sol = solve(req, d)
        self.assertEqual([(p.ad_id, p.allocation) for p in sol["pairs"] if p.allocation], [("ad_76", 142)])
        self.assertEqual(sol["unallocated"], 13)


class SnapshotAsymmetry(unittest.TestCase):
    def test_unreviewed_snapshot_is_pending_not_confirmed(self):
        # delivery_1019's 12-09 count was replaced by a signed review (143); delivery_1020's 12-09 count (195)
        # comes from the same snapshot export and has no review -> pending, so it cannot outrank a signed figure.
        req = {r["case_id"]: r for r in load_requests(DATASET / "marketing_requests.csv")}["case_272"]
        sol = solve(req)
        st = {p.ad_id: (p.primary_status, p.allocation) for p in sol["pairs"]}
        self.assertEqual(st["ad_11"], ("pending", 0))
        self.assertEqual(st["ad_09"], ("confirmed", 125))


class CitationMatch(unittest.TestCase):
    def test_mislabelled_report_is_caught_and_contrast_is_not(self):
        from agent.validator import citation_mismatches
        sol = solve(SAMPLES["case_01"])
        d = next(d for d in sol["ev"]["deliveries"] if d["delivery_id"] == "delivery_03")   # ad_13 delivery
        other = next(x["ad_id"] for x in sol["ev"]["deliveries"] if x["ad_id"] != d["ad_id"])
        bad = [{"source_id": "delivery_03", "detail": f"{other} ran here"}]
        ok = [{"source_id": "delivery_03", "detail": f"{d['ad_id']} beat {other}"},
              {"source_id": d["ad_id"], "detail": f"unlike {other}, opens on the phone"}]
        self.assertEqual(len(citation_mismatches(bad, sol)), 1)
        self.assertEqual(citation_mismatches(ok, sol), [])


class PooledCitations(unittest.TestCase):
    def test_pooled_records_cited_with_own_values(self):
        from agent.validator import pooled_citation_issues
        req = {r["case_id"]: r for r in load_requests(DATASET / "marketing_requests.csv")}["case_161"]
        sol = solve(req)
        self.assertEqual(pooled_citation_issues(writer.evidence_refs(sol), sol), [])     # template: own values
        bad = [{"source_id": "outcome-report_1352", "detail": "ad_173: 113 outcomes on $638.85 spend."}]  # v2 style
        iss = pooled_citation_issues(bad, sol)
        self.assertTrue(any("missing" in i for i in iss) and any("lacks its own value" in i for i in iss))


class LenientJson(unittest.TestCase):
    def test_malformed_model_json_strings_parse(self):
        from agent.llm_layer import loads_lenient
        self.assertEqual(loads_lenient("[{'a': 'b', 'c': None}]"), [{"a": "b", "c": None}])   # python-literal style
        self.assertEqual(loads_lenient(r'[{"a": "x \' y"}]'), [{"a": "x ' y"}])               # invalid escape
        with self.assertRaises(ValueError):
            loads_lenient("[{not json")


class Format(unittest.TestCase):
    def test_timestamps(self):
        self.assertEqual(writer.fmt_ts(3000), "00:03")
        self.assertEqual(writer.fmt_ts(7800), "00:07.8")


if __name__ == "__main__":
    unittest.main()
