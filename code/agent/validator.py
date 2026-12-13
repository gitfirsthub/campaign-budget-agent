"""Contract + hard-constraint validator. Used by the agent (repair loop) and the evaluator."""
from __future__ import annotations

import json
import re
import math

from .writer import COLUMNS

STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def known_sources(sol) -> dict[str, str | None]:
    """source_id -> reported_on (None when undated) for everything the case may cite."""
    req, ev = sol["req"], sol["ev"]
    src = {req["case_id"]: None}
    for s in ev["scopes"]:
        src[s["scope_id"]] = None
    for d in ev["deliveries"] + ev["peers"]:
        src[d["delivery_id"]] = None
        src[d["ad_id"]] = None
    for o in ev["outcomes_all"]:
        src[o["report_id"]] = o["reported_on"]
    for s in ev["secondary_all"]:
        src[s["report_id"]] = s["reported_on"]
    for l in ev["limits_all"]:
        src[l["limit_id"]] = l["reported_on"]
    for a in ev["ab"] + ev["ab_future"]:
        src[a["comparison_id"]] = a["reported_on"]
    for s in ev["segments"]:
        src[s["segment_report_id"]] = s["reported_on"]
    return src


def validate(row: dict, sol) -> list[str]:
    errs: list[str] = []
    req = sol["req"]
    if list(row.keys()) != COLUMNS:
        errs.append("columns out of order")
    parsed = {}
    for c in COLUMNS:
        if c.endswith("_json"):
            try:
                v = json.loads(row[c])
            except Exception as e:  # noqa: BLE001
                errs.append(f"{c}: invalid JSON ({e})")
                continue
            if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
                errs.append(f"{c}: must be an array of objects")
            parsed[c] = v
    if errs:
        return errs
    budget = float(req["budget_usd"] or 0)
    allocs = parsed["allocations_json"]
    total = sum(float(a.get("allocation_usd", 0)) for a in allocs)
    try:
        un = float(row["unallocated_budget_usd"])
    except (TypeError, ValueError):
        return errs + ["unallocated_budget_usd not numeric"]
    if not math.isclose(total + un, budget, abs_tol=0.01):
        errs.append(f"allocations {total} + unallocated {un} != budget {budget}")
    if un < -0.005:
        errs.append("negative unallocated budget")
    scopes = {s["scope_id"]: s for s in sol["ev"]["scopes"]}
    pairs = {p.key: p for p in sol["pairs"]}
    per_scope: dict[str, float] = {}
    for a in allocs:
        sid = (a.get("scope") or {}).get("scope_id")
        key = (a.get("ad_variant_id"), sid)
        amt = float(a.get("allocation_usd", 0))
        if amt <= 0:
            errs.append(f"non-positive allocation {key}")
        s = scopes.get(sid)
        if s is None:
            errs.append(f"scope {sid} not in case")
            continue
        if s["eligible"] != 1:
            errs.append(f"scope {sid} is not eligible")
        p = pairs.get(key)
        if p is None:
            errs.append(f"{key} has no eligible campaign delivery")
            continue
        if p.sec_status != "confirmed" or not p.meets:
            errs.append(f"{key} funded without a confirmed passing secondary")
        if p.primary_status != "confirmed":
            errs.append(f"{key} funded on a {p.primary_status} primary result")
        if p.limit_row and p.limit_row["max_spend_usd"] is not None and amt > p.limit_row["max_spend_usd"] + 1e-6:
            errs.append(f"{key} exceeds ad limit {p.limit_row['limit_id']}")
        per_scope[sid] = per_scope.get(sid, 0) + amt
    for sid, amt in per_scope.items():
        cap = scopes[sid]["max_spend_usd"]
        if cap is not None and amt > cap + 1e-6:
            errs.append(f"scope {sid} total {amt} exceeds cap {cap}")
    for m in parsed["decision_metrics_json"]:
        for side in ("primary", "secondary"):
            blk = m.get(side) or {}
            st = blk.get("status")
            if st not in STATUSES:
                errs.append(f"decision metric {side} status {st!r} invalid")
            if st in ("pending", "unavailable") and blk.get("value") is not None:
                errs.append(f"{side} {st} but value is not null")
        sec = m.get("secondary") or {}
        if sec.get("status") != "confirmed" and sec.get("meets_limit") is not None and sec.get("status") != "partial_window":
            errs.append("meets_limit set on an unsettled secondary")
    src = known_sources(sol)
    for r in parsed["evidence_refs_json"]:
        sid = r.get("source_id")
        if sid not in src:
            errs.append(f"evidence ref {sid!r} unknown for this case")
        elif src[sid] and src[sid] > req["as_of"]:
            errs.append(f"evidence ref {sid} reported after as_of")
    for c in parsed["comparisons_json"]:
        if c.get("status") not in ("analyzed", "proposed"):
            errs.append("comparison status must be analyzed|proposed")
        for k in ("arms", "varied", "held_fixed"):
            if not isinstance(c.get(k), list) or not all(isinstance(x, str) for x in c.get(k, [])):
                errs.append(f"comparison {k} must be a list of strings")
        if c.get("status") == "analyzed" and c.get("comparison_id") not in src:
            errs.append(f"analyzed comparison {c.get('comparison_id')} unknown")
        if c.get("status") == "proposed" and c.get("comparison_id") is not None:
            errs.append("proposed comparison must have null comparison_id")
    for cr in parsed["creative_recommendations_json"]:
        if not cr.get("element") or not cr.get("proposed_change"):
            errs.append("creative rec missing element/proposed_change")
    if not str(row.get("rationale") or "").strip():
        errs.append("empty rationale")
    return errs


ID_RX = {"ad": re.compile(r"\bad_\d+\b"), "scope": re.compile(r"\bscope_\d+\b"), "case": re.compile(r"\bcase_\d+\b")}


def record_index(sol) -> dict[str, dict]:
    """source_id -> {"ad": {...}, "scope": {...}, "describe": str} for citable records (deterministic facts)."""
    req, ev = sol["req"], sol["ev"]
    dl = {d["delivery_id"]: d for d in ev["deliveries"] + ev["peers"]}
    idx = {req["case_id"]: {"ad": set(), "scope": set(), "describe": f"{req['case_id']}: ${req['budget_usd']} budget, as of {req['as_of']}"}}
    for s in ev["scopes"]:
        idx[s["scope_id"]] = {"ad": set(), "scope": {s["scope_id"]},
                              "describe": f"{s['scope_id']} {'eligible' if s['eligible'] else 'not eligible'}, cap "
                                          f"{'none' if s['max_spend_usd'] is None else '$' + format(s['max_spend_usd'], 'g')}"}
    for d in dl.values():
        idx[d["delivery_id"]] = {"ad": {d["ad_id"]}, "scope": {d["scope_id"]},
                                 "describe": f"{d['ad_id']} delivery in {d['scope_id']}, ${d['spend_usd']:g} spend"}
        idx.setdefault(d["ad_id"], {"ad": {d["ad_id"]}, "scope": set(), "describe": f"{d['ad_id']} creative"})
    for o in ev["outcomes_all"]:
        d = dl.get(o["delivery_id"], {})
        idx[o["report_id"]] = {"ad": {d.get("ad_id")} - {None}, "scope": {d.get("scope_id")} - {None},
                               "describe": f"{o['event']} for {d.get('ad_id')} in {d.get('scope_id')}: "
                                           f"{'pending' if o['count'] is None else o['count']}"}
    for s in ev["secondary_all"]:
        d = dl.get(s["delivery_id"], {})
        idx[s["report_id"]] = {"ad": {d.get("ad_id")} - {None}, "scope": {d.get("scope_id")} - {None},
                               "describe": f"{s['metric']} for {d.get('ad_id')} in {d.get('scope_id')}: "
                                           f"{'pending' if s['numerator'] is None else str(s['numerator']) + '/' + str(s['denominator'])}"}
    for l in ev["limits_all"]:
        idx[l["limit_id"]] = {"ad": {l["ad_id"]} - {None}, "scope": {l["scope_id"]} - {None},
                              "describe": f"{l['limit_id']} for {l['ad_id']} in {l['scope_id']}"}
    for a in ev["ab"] + ev["ab_future"]:
        d = dl.get(a["delivery_id"], {})
        e = idx.setdefault(a["comparison_id"], {"ad": set(), "scope": set(), "describe": f"{a['comparison_id']} completed comparison"})
        e["ad"] |= {d.get("ad_id")} - {None}
        e["scope"] |= {d.get("scope_id")} - {None}
    for s in ev["segments"]:
        d = dl.get(s["delivery_id"], {})
        idx[s["segment_report_id"]] = {"ad": {d.get("ad_id")} - {None}, "scope": {d.get("scope_id")} - {None},
                                       "describe": f"{d.get('ad_id')} video segment {s['segment_start_ms']}-{s['segment_end_ms']} ms"}
    return idx


def citation_mismatches(refs: list[dict], sol) -> list[tuple[int, str]]:
    """Deterministic citation-match check: a ref whose detail names ad / scope / case ids, none of which belong to
    the cited record, is a mislabel (e.g. a delivery of ad_58 described as ad_61's). Mentioning an extra contrast
    id is allowed as long as one named id matches the record."""
    idx, case_id = record_index(sol), sol["req"]["case_id"]
    bad = []
    for i, r in enumerate(refs):
        sid = r.get("source_id") or ""
        rec, det = idx.get(sid), r.get("detail") or ""
        # ad / comparison records: the cited creative is the implied subject and details often contrast it with
        # another ad ("unlike ad_21's opening") -> only report-type records are checked for ad/scope labels.
        if not rec or not re.match(r"(delivery|outcome-report|secondary-report|ad-limit|video-segment)_", sid):
            continue
        for kind in ("ad", "scope"):
            named = set(ID_RX[kind].findall(det))
            if named and rec[kind] and not (named & rec[kind]):
                bad.append((i, f"{r['source_id']} detail names {sorted(named)} but the record is {sorted(rec[kind])}"))
                break
        else:
            named = set(ID_RX["case"].findall(det))
            if named and case_id not in named:
                bad.append((i, f"{r['source_id']} detail names {sorted(named)}, not {case_id}"))
    return bad


def pooled_citation_issues(refs: list[dict], sol) -> list[str]:
    """Pooled pairs (several deliveries of one ad in one scope): if any underlying report is cited, all must be,
    and each cited record's detail must carry its own value (not only the pooled total). D21, case_161."""
    ev = sol["ev"]
    orows = {o["report_id"]: o for o in ev["outcomes_all"]}
    srows = {x["report_id"]: x for x in ev["secondary_all"]}
    cited = {r.get("source_id"): r.get("detail") or "" for r in refs}
    out = []
    for p in sol["pairs"]:
        for group, rows, own in ((p.outcome_refs, orows, lambda x: [str(x["count"])] if x.get("count") is not None else []),
                                 (p.sec_refs, srows, lambda x: [f"{x['numerator']}", f"{x['denominator']}"] if x.get("numerator") is not None else [])):
            if len(group) < 2 or not any(g in cited for g in group):
                continue
            missing = [g for g in group if g not in cited]
            if missing:
                out.append(f"pooled {p.ad_id}@{p.scope_id}: cites part of the pooled records, missing {missing}")
            for g in group:
                vals = own(rows.get(g, {}))
                if g in cited and vals and not all(re.search(rf"(?<![\d.]){re.escape(v)}(?![\d.])", cited[g]) for v in vals):
                    out.append(f"pooled {p.ad_id}@{p.scope_id}: {g} detail lacks its own value {'/'.join(vals)}")
    return out
