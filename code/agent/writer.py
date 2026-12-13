"""Turn an engine solution (+ optional LLM prose) into the output.csv row.

Every numeric field comes from the engine. The LLM may only contribute prose fields
(creative recommendations, comparison text, rationale, extra evidence refs), which the
validator checks against the evidence before they are accepted.
"""
from __future__ import annotations

import json
import re

from .engine import Pair, fmt_date, humanize, money

COLUMNS = [
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
]


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def place(scope: dict) -> str:
    return scope.get("region") or scope.get("country") or scope["scope_id"]


def outcome_phrase(req: dict) -> str:
    return req["success_event"].replace("_", " ")


def goal_phrase(req: dict) -> str:
    ev = outcome_phrase(req)
    return {
        "cost_per_outcome": f"Lower cost per {ev}",
        "max_confirmed_outcomes": f"Maximize confirmed results for {ev}",
        "net_value": f"Maximize net value from {ev}",
    }.get(req["objective"], req["objective"])


def unit_for(req):
    return "count" if req["objective"] == "max_confirmed_outcomes" else "USD"


def allocations(sol) -> list[dict]:
    funded = sorted([p for p in sol["pairs"] if p.allocation], key=lambda p: (p.rank_key, p.scope_id))
    return [{"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id}, "allocation_usd": p.allocation} for p in funded]


def decision_metrics(sol) -> list[dict]:
    req = sol["req"]
    out = []
    lim = money(req["secondary_limit_pct"])
    order = sorted(sol["pairs"], key=lambda p: (-p.allocation, p.scope_id, p.ad_id))
    for p in order:
        sec = {
            "name": req["secondary_metric"], "value": p.sec_value, "unit": "percent", "status": p.sec_status,
            "operator": req["secondary_operator"], "limit": lim, "meets_limit": p.meets,
        }
        if p.sec_den is not None:
            sec["numerator"], sec["denominator"] = p.sec_num, p.sec_den
        out.append({
            "ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id},
            "spend_usd": money(p.spend), "qualifying_outcomes": p.outcomes,
            "primary": {"name": req["objective"], "value": p.primary_value, "unit": unit_for(req), "status": p.primary_status},
            "secondary": sec,
        })
    return out


def _sec_detail(req, p: Pair) -> str:
    name = humanize(req["secondary_metric"])
    if p.sec_status == "pending":
        exp = f" Expected {fmt_date(p.sec_settles)}." if p.sec_settles else ""
        return f"{name} for {p.ad_id} in {place(p.scope)} is pending.{exp}"
    if p.sec_status == "confirmed":
        return f"{name} for {p.ad_id} in {place(p.scope)} was {p.sec_num} of {p.sec_den} over {p.sec_window} days ({p.sec_value}%)."
    return f"{name} for {p.ad_id} in {place(p.scope)} has no usable report at the cutoff."


def _delivery_long(d: dict, scope: dict) -> str:
    return (f"{d['ad_id']} ran in {place(scope)} on {fmt_date(d['delivery_date'])}. ${money(d['spend_usd'])} spent, "
            f"{d['impressions']:,} impressions, {d['clicks']:,} clicks.")


def evidence_refs(sol, extra: list[dict] | None = None) -> list[dict]:
    req, ev = sol["req"], sol["ev"]
    refs = [{"source_id": req["case_id"], "detail": (
        f"{goal_phrase(req)}. The budget is ${money(req['budget_usd'])}, the evidence cutoff is {fmt_date(req['as_of'])}, "
        f"and {humanize(req['secondary_metric']).lower()} must be {req['secondary_operator']} {money(req['secondary_limit_pct'])}%.")}]
    seen_scope = set()
    for p in sorted(sol["pairs"], key=lambda p: (-p.allocation, p.scope_id, p.ad_id)):
        if p.scope_id not in seen_scope:
            seen_scope.add(p.scope_id)
            cap = p.scope["max_spend_usd"]
            capt = "no scope spend cap" if cap is None else f"Spend cap ${money(cap)}"
            refs.append({"source_id": p.scope_id, "detail": f"Eligible placement in {place(p.scope)}. {capt}."})
        # Pooled pairs (several deliveries of one ad in one scope): every underlying record is cited with ITS OWN
        # value; the pooled total is context, never attributed to a single record (D21, case_161).
        orows = {o["report_id"]: o for o in ev["outcomes_all"]}
        srows = {x["report_id"]: x for x in ev["secondary_all"]}
        dspend = {d["delivery_id"]: d["spend_usd"] for d in p.deliveries}
        pooled = len(p.outcome_refs) > 1
        for rid in p.outcome_refs:
            o = orows.get(rid, {})
            if p.unreviewed_snapshot == rid:
                det = (f"{place(p.scope)} outcome report for {p.ad_id}: {o.get('count')} from a snapshot export with no signed "
                       f"review yet, so it is not confirmed.")
            elif o.get("count") is None:
                det = f"{place(p.scope)} qualifying outcome report for {p.ad_id} is pending. Expected {fmt_date(o.get('settles_on') or p.outcome_settles)}."
            elif pooled:
                det = (f"{place(p.scope)} qualifying outcome report for {p.ad_id} ({o['delivery_id']}): {o['count']} outcomes on "
                       f"${money(dspend.get(o['delivery_id'], 0))} spend; one of {len(p.outcome_refs)} records pooled to "
                       f"{p.outcomes} outcomes on ${money(p.spend)}.")
            else:
                det = f"{place(p.scope)} qualifying outcome report for {p.ad_id}: {p.outcomes} outcomes on ${money(p.spend)} spend."
            refs.append({"source_id": rid, "detail": det})
        for rid in p.sec_refs:
            x = srows.get(rid, {})
            if len(p.sec_refs) > 1 and x.get("numerator") is not None and p.sec_den:
                det = (f"{humanize(req['secondary_metric'])} for {p.ad_id} ({x['delivery_id']}) in {place(p.scope)}: "
                       f"{x['numerator']} of {x['denominator']}; one of {len(p.sec_refs)} records pooled to {p.sec_num} of "
                       f"{p.sec_den} ({money(p.sec_value)}%).")
            else:
                det = _sec_detail(req, p)
            refs.append({"source_id": rid, "detail": det})
        if p.limit_row:
            refs.append({"source_id": p.limit_row["limit_id"], "detail": p.limit_row["reason"]})
    scopes = {s["scope_id"]: s for s in ev["scopes"]}
    for p in sorted([p for p in sol["pairs"] if p.allocation], key=lambda p: p.rank_key):
        for d in p.deliveries:
            refs.append({"source_id": d["delivery_id"],
                         "detail": f"{d['ad_id']} ran in {place(p.scope)} on {fmt_date(d['delivery_date'])} and spent ${money(d['spend_usd'])}."})
    # contrast: best-looking unfunded or ineligible delivery (where the "obvious" answer comes from)
    contrast = _contrast_delivery(sol)
    if contrast:
        refs.append({"source_id": contrast["delivery_id"], "detail": _delivery_long(contrast, scopes[contrast["scope_id"]])
                     + (" This audience is not eligible." if scopes[contrast["scope_id"]]["eligible"] == 0 else "")})
    have = {r["source_id"] for r in refs}
    for r in extra or []:
        if r.get("source_id") and r["source_id"] not in have:
            refs.append({"source_id": r["source_id"], "detail": r.get("detail", "")})
            have.add(r["source_id"])
    return refs


def _contrast_delivery(sol):
    req, ev = sol["req"], sol["ev"]
    funded = {d["delivery_id"] for p in sol["pairs"] if p.allocation for d in p.deliveries}
    counts = {}
    for o in ev["outcomes"]:
        if o["event"] == req["success_event"] and o["count"] is not None:
            counts[o["delivery_id"]] = max(counts.get(o["delivery_id"], 0), o["count"])
    cands = [d for d in ev["deliveries"] if d["delivery_id"] not in funded and d["ad_source"] == "campaign"]
    if not cands:
        return None
    return max(cands, key=lambda d: (counts.get(d["delivery_id"], -1), d["delivery_id"]))


def default_rationale(sol) -> str:
    req = sol["req"]
    funded = sorted([p for p in sol["pairs"] if p.allocation], key=lambda p: p.rank_key)
    sec = humanize(req["secondary_metric"]).lower()
    unit = {"cost_per_outcome": "per outcome", "net_value": "net value", "max_confirmed_outcomes": "confirmed outcomes"}[req["objective"]]
    parts = []
    if funded:
        bits = []
        for p in funded:
            pv = f"${p.primary_value}" if req["objective"] != "max_confirmed_outcomes" else f"{p.primary_value}"
            bits.append(f"{p.ad_id} in {place(p.scope)} (${p.allocation}, {pv} {unit}, {p.sec_value}% {sec})")
        parts.append("Fund " + "; ".join(bits) + ".")
        parts.append(f"Each funded placement passes the {req['secondary_operator']} {money(req['secondary_limit_pct'])}% limit on settled evidence at the cutoff.")
    else:
        parts.append("Hold the spend: no eligible placement has a settled result that passes the secondary limit.")
    blocked = [p for p in sol["pairs"] if p.gate_reasons and (p.primary_status == "confirmed")]
    if blocked:
        p = min(blocked, key=lambda p: p.rank_key if p.rank_key is not None else 1e9)
        parts.append(f"{p.ad_id} in {place(p.scope)} is not funded because {p.gate_reasons[0]}.")
    if sol["unallocated"]:
        parts.append(f"${sol['unallocated']} stays unallocated because the passing placements are capped.")
    return " ".join(parts)


def fmt_ts(ms: int) -> str:
    s = ms / 1000
    m, sec = divmod(s, 60)
    sec_s = f"{int(sec):02d}" if float(sec).is_integer() else f"{sec:04.1f}"
    return f"{int(m):02d}:{sec_s}"


def default_creative(sol) -> list[dict]:
    """Template creative rec from the best CTA segment, only when the question asks about creative timing."""
    req, ev = sol["req"], sol["ev"]
    if not re.search(r"timestamp|opening|segment|scene|second", req["question"], re.I) or not ev["segments"]:
        return []
    d_ad = {d["delivery_id"]: d["ad_id"] for d in ev["deliveries"]}
    best = max(ev["segments"], key=lambda s: (s["cta_clicks"] or 0) / max(s["playbacks_at_start"], 1))
    return [{
        "ad_variant_id": d_ad.get(best["delivery_id"]),
        "element": "video opening",
        "reference": f"{fmt_ts(best['segment_start_ms'])}–{fmt_ts(best['segment_end_ms'])}",
        "proposed_change": "Test a cut that opens with this segment.",
        "reason": f"{best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} playbacks in this window, the highest rate in the video.",
        "source_id": best["segment_report_id"],
    }]


def default_comparisons(sol) -> list[dict]:
    req, ev = sol["req"], sol["ev"]
    out = []
    pairs_by_delivery = {d["delivery_id"]: p for p in sol["pairs"] for d in p.deliveries}
    comps = {}
    for r in ev["ab"]:
        comps.setdefault(r["comparison_id"], []).append(r)
    for cid, rows in comps.items():
        arms = sorted({r["arm_id"] for r in rows})
        bits = []
        for a in arms:
            ps = {pairs_by_delivery[r["delivery_id"]].key: pairs_by_delivery[r["delivery_id"]]
                  for r in rows if r["arm_id"] == a and r["delivery_id"] in pairs_by_delivery}
            for p in ps.values():
                pv = "pending" if p.primary_value is None else f"{p.primary_value}"
                sv = "pending" if p.sec_value is None else f"{p.sec_value}%"
                bits.append(f"{a} ({p.ad_id}): {req['objective']} {pv}, {req['secondary_metric']} {sv}"
                            + ("" if p.meets is None else (" meets the limit" if p.meets else " misses the limit")))
        held = re.sub(r"^Both arms shared\s*", "", rows[0]["held_fixed"].split(".")[0])
        held_l = [h.strip() for h in re.split(r",\s*(?:and\s+)?|\s+and\s+", held) if h.strip()]
        out.append({
            "status": "analyzed", "comparison_id": cid, "arms": arms,
            "varied": [rows[-1]["changed_element"].split(". ")[-1].rstrip(".")],
            "held_fixed": held_l,
            "finding": "; ".join(bits) + ".",
        })
    return out


def row(sol, prose: dict | None = None) -> dict:
    prose = prose or {}
    return {
        "case_id": sol["req"]["case_id"],
        "allocations_json": dumps(allocations(sol)),
        "unallocated_budget_usd": sol["unallocated"],
        "decision_metrics_json": dumps(decision_metrics(sol)),
        "creative_recommendations_json": dumps(prose.get("creative_recommendations", default_creative(sol))),
        "comparisons_json": dumps(prose.get("comparisons", default_comparisons(sol))),
        "evidence_refs_json": dumps(evidence_refs(sol, prose.get("evidence_refs"))),
        "rationale": prose.get("rationale") or default_rationale(sol),
    }
