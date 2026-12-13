"""LLM judgment layer.

Per case:
  1. intent parse (Haiku, cached by question text -> the 171 twin pairs share one call)
  2. route: Haiku by default, Sonnet when intent or data flags a hard judgment
  3. creative inspection (Haiku vision, cached per ad_id) when the case needs it
  4. ONE main structured call over a compact, code-prepared evidence table -> directives + written parts
  5. engine re-solves with validated directives (the LLM can change the decision only this way)
  6. if the allocation changed, a cheap revise call (cached prefix) rewrites the prose for the final plan
  7. validator; on failure one repair call (escalated model); else code-only fallback
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import date, timedelta

from . import writer
from .data import REPO, brief_for, q
from .engine import fmt_date, money, solve
from .llm import LLM, AuthFailure, BudgetExceeded
from .validator import validate

PROMPTS = REPO / "code/prompts"
HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"
SYSTEM = (PROMPTS / "system.md").read_text(encoding="utf-8")
INTENT_SYS = (PROMPTS / "intent.md").read_text(encoding="utf-8")
VISION_SYS = (PROMPTS / "vision.md").read_text(encoding="utf-8")

_llm: LLM | None = None


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        _llm = LLM(os.environ.get("RUN_LABEL", "dev"), os.environ.get("RUN_ID", "adhoc"),
                   usage_path=REPO / "code/.cache" / os.environ.get("USAGE_FILE", "usage_adhoc.jsonl"))
    return _llm


# ---------------------------------------------------------------- schemas
def N(t):  # nullable
    return {"anyOf": [t, {"type": "null"}]}


S, I, NUM, B = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}


def A(t):
    return {"type": "array", "items": t}


def O(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


HARD = ["ab_validity", "pooling", "conditional_limits", "test_feasibility", "conflicting_reports",
        "creative_inspection", "peer_comparability"]
INTENT_SCHEMA = O(
    deliverables=O(test_proposal=B, analyze_completed_test=B, creative_recommendation=B, timestamp_reference=B,
                   new_creative_brief=B, peer_benchmark=B, test_cost_estimate=B, test_deadline_check=B),
    constraints=O(
        min_outcomes=N(I), max_pairs=N(I),
        shared_caps=A(O(ad_ids=A(S), cap_usd=NUM, effective_on=N(S), quote=S)),
        value_per_outcome=A(O(ad_id=S, usd=NUM, effective_on=N(S), quote=S)),
        test_pricing=N(O(per_arm_usd=N(NUM), one_time_fees_usd=N(NUM), quote=S)),
        result_by_date=N(S), required_label=N(S), language_requirement=N(S), metric_formula=N(S)),
    hard_flags=A({"type": "string", "enum": HARD}),
    summary=S,
)
VISION_SCHEMA = O(summary=S, frames=A(O(t=S, description=S, on_screen_text=S)), notable_details=A(S))
# Main-call schema avoids nullable unions (API limit: 16 per schema): "" = none for strings, -1 = not given for numbers.
TEST_PLAN = O(per_arm_usd=NUM, one_time_fees_usd=NUM, start_date=S, needed_per_arm=I, per_day_capacity=I,
              review_days=I, result_by=S, fits_deadline_judgment={"type": "string", "enum": ["yes", "no", "unknown"]},
              timing_note=S)
COMPARISON = O(status={"type": "string", "enum": ["analyzed", "proposed"]}, comparison_id=S, arms=A(S),
               varied=A(S), held_fixed=A(S), finding=S, decision_rule=S, pooled_deliveries=A(S),
               test_plan=TEST_PLAN)
CREATIVE = O(ad_variant_id=S, element=S, proposed_change=S, reference=S, reason=S, source_id=S)
REF = O(source_id=S, detail=S)
# Comparisons / creative recs are returned as JSON text inside a string field (keeps the grammar small);
# shapes are documented in the prompt and checked by parse_prose() + the validator.
PROSE_PROPS = dict(comparisons_json=S, creative_recommendations_json=S, evidence_refs=A(REF), rationale=S)
DIRECTIVES = O(
    exclude_pairs=A(O(ad_id=S, scope_id=S, reason=S)),
    exclude_deliveries=A(O(delivery_id=S, reason=S)),
    shared_caps=A(O(ad_ids=A(S), scope_id=S, cap_usd=NUM, quote=S)),
    value_per_outcome=A(O(ad_id=S, usd=NUM, quote=S)),
    min_outcomes=I, max_pairs=I,
    fixed_blocks=A(O(ad_id=S, scope_id=S, amount_usd=NUM, quote=S)),
)
MAIN_SCHEMA = O(judgments=A(S), directives=DIRECTIVES, **PROSE_PROPS, escalate=B)
PROSE_SCHEMA = O(**PROSE_PROPS)


# ---------------------------------------------------------------- helpers
_BAD_ESCAPE = re.compile(r'\\(?!["\\/bfnrtu])')


def loads_lenient(raw: str):
    """JSON-in-string fields cannot be grammar-enforced (schema size limit, D9), so parse tolerantly:
    strict JSON -> control chars allowed -> invalid backslash escapes doubled -> Python-literal dict/list
    (single quotes, True/False/None). Raises ValueError if all fail (caller then runs one repair call)."""
    import ast
    tries = [lambda r: json.loads(r), lambda r: json.loads(r, strict=False),
             lambda r: json.loads(_BAD_ESCAPE.sub("", r), strict=False),
             lambda r: ast.literal_eval(re.sub(r"\bnull\b", "None", re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", r))))]
    err = None
    for t in tries:
        try:
            return t(raw)
        except Exception as e:  # noqa: BLE001
            err = err or e
    raise ValueError(f"unparseable JSON string field: {err}")


def parse_prose(d: dict) -> dict:
    """Turn the model's string-encoded lists into Python lists (raises on malformed JSON -> repair/fallback)."""
    out = {"evidence_refs": d.get("evidence_refs") or [], "rationale": d.get("rationale") or ""}
    for k_in, k_out in (("comparisons_json", "comparisons"), ("creative_recommendations_json", "creative_recommendations")):
        raw = (d.get(k_in) or "").strip() or "[]"
        v = loads_lenient(raw)
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list) or not all(isinstance(x, dict) for x in v):
            raise ValueError(f"{k_in} must be a JSON array of objects")
        out[k_out] = denull(v)
    for c in out["comparisons"]:
        for k in ("arms", "varied", "held_fixed", "pooled_deliveries"):
            c[k] = [str(x) for x in (c.get(k) or [])]
        c.setdefault("status", "proposed")
    return out


def _tok(meta: dict) -> dict:
    return {k: meta.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")}


def denull(x):
    """Map schema sentinels back to None: "" strings and negative numbers mean 'not given'."""
    if isinstance(x, dict):
        return {k: denull(v) for k, v in x.items()}
    if isinstance(x, list):
        return [denull(v) for v in x]
    if isinstance(x, str) and x.strip() == "":
        return None
    if isinstance(x, (int, float)) and not isinstance(x, bool) and x < 0:
        return None
    return x


def _norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-")
    return re.sub(r"\s+", " ", s).strip().lower()


def code_flags(sol) -> list[str]:
    ev, req = sol["ev"], sol["req"]
    flags = []
    arms = {}
    for r in ev["ab"]:
        arms.setdefault((r["comparison_id"], r["arm_id"]), []).append(r)
    if ev["ab"]:
        flags.append("ab_validity")
    if any(len(v) > 1 for v in arms.values()):
        flags.append("pooling")
    reasons = " ".join(l["reason"] for l in ev["limits_all"] if l["reported_on"] <= req["as_of"])
    if re.search(r"requir|must|only if|use the|creative|footage|cut\b|label|language|copy|image|view|shows?\b|played|no partial|contribution|signed", reasons, re.I):
        flags.append("conditional_limits")
    if re.search(r"per arm|setup fee|one-time|by (jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*", req["question"], re.I):
        flags.append("test_feasibility")
    return flags


# Sonnet only where Haiku-level judgment measurably fails (see DECISIONS.md D12); default Haiku.
SONNET_FLAGS = set(os.environ.get("SONNET_FLAGS", "pooling,conditional_limits,test_feasibility").split(","))


def route(flags: list[str]) -> str:
    return SONNET if SONNET_FLAGS & set(flags) else HAIKU


def segment_bounds_for_ad(ad_id: str) -> list[int]:
    rows = q("SELECT DISTINCT v.segment_start_ms FROM video_segment_metrics v JOIN delivery_report d USING(delivery_id) "
             "WHERE d.ad_id=? ORDER BY 1", (ad_id,))
    return [r["segment_start_ms"] for r in rows]


def vision(ad: dict, case_id: str, tr) -> dict | None:
    from .media import ad_media_block
    blk = ad_media_block(ad, segment_bounds_for_ad(ad["ad_id"]))
    if blk is None:
        return None
    images, info = blk
    msg = [{"role": "user", "content": images + [{"type": "text", "text": f"Ad {ad['ad_id']} ({ad.get('brand')}). Media: {json.dumps(info)}. Copy: {ad.get('ad_copy')!r}. CTA: {ad.get('cta')!r}."}]}]
    data, meta = get_llm().call(purpose="vision", model=HAIKU, system=VISION_SYS, messages=msg, schema=VISION_SCHEMA,
                                max_tokens=3000, effort="low", case_id=case_id)
    tr.step("llm_call", purpose="vision", ad_id=ad["ad_id"], model=HAIKU, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta))
    return {"media": info, **data}


def intent(req: dict, tr) -> dict:
    fields = {k: req[k] for k in ("objective", "success_event", "secondary_metric", "secondary_operator",
                                  "secondary_limit_pct", "budget_usd", "as_of", "decision_deadline",
                                  "outcome_value_usd", "incentive_cost_usd")}
    msg = [{"role": "user", "content": f"REQUEST FIELDS: {json.dumps(fields)}\nREQUEST TEXT: {req['question']}"}]
    data, meta = get_llm().call(purpose="intent", model=HAIKU, system=INTENT_SYS, messages=msg, schema=INTENT_SCHEMA,
                                max_tokens=2500, effort="low", case_id=req["case_id"])
    tr.step("llm_call", purpose="intent", model=HAIKU, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta), intent=data)
    return data


def _fmt_rows(rows, cols):
    return "\n".join(" | ".join("" if r.get(c) is None else str(r.get(c)) for c in cols) for r in rows)


def arm_metrics(sol) -> list[dict]:
    """Per arm: each delivery's own result and the pooled result (spend, outcomes, secondary counts)."""
    req, ev = sol["req"], sol["ev"]
    out = []
    by = {}
    for r in ev["ab"]:
        by.setdefault((r["comparison_id"], r["arm_id"]), []).append(r["delivery_id"])
    dmap = {d["delivery_id"]: d for d in ev["deliveries"]}
    for (cid, arm), dids in by.items():
        rows = []
        for did in dids:
            d = dmap.get(did)
            if not d:
                continue
            o = [x for x in ev["outcomes"] if x["delivery_id"] == did and x["event"] == req["success_event"] and x["stage"] == "outcome"]
            o = sorted(o, key=lambda x: x["reported_on"])[-1] if o else None
            s = [x for x in ev["secondary"] if x["delivery_id"] == did and x["metric"] == req["secondary_metric"]]
            s = sorted(s, key=lambda x: x["reported_on"])[-1] if s else None
            rows.append({"delivery_id": did, "ad_id": d["ad_id"], "scope_id": d["scope_id"], "spend": d["spend_usd"],
                         "outcomes": o["count"] if o else None, "outcome_report": o["report_id"] if o else None,
                         "sec_num": s["numerator"] if s else None, "sec_den": s["denominator"] if s else None,
                         "sec_report": s["report_id"] if s else None})
        pooled = None
        if rows and all(r["outcomes"] is not None for r in rows):
            sp = sum(r["spend"] for r in rows)
            oc = sum(r["outcomes"] for r in rows)
            sn = sum(r["sec_num"] or 0 for r in rows) if all(r["sec_num"] is not None for r in rows) else None
            sd = sum(r["sec_den"] or 0 for r in rows)
            pooled = {"spend": money(sp), "outcomes": oc, "cpo": round(sp / oc, 2) if oc else None,
                      "secondary_pct": round(100 * sn / sd, 2) if sn is not None and sd else None}
        out.append({"comparison_id": cid, "arm": arm, "deliveries": rows, "pooled_if_all_counted": pooled})
    return out


def build_context(req: dict, sol, intent_data: dict, creative: dict) -> str:
    ev = sol["ev"]
    bname, btxt = brief_for(req["campaign_id"])
    parts = [
        f"REQUEST {req['case_id']} campaign={req['campaign_id']} as_of={req['as_of']} decision_deadline={req['decision_deadline']} "
        f"budget_usd={req['budget_usd']} objective={req['objective']} success_event={req['success_event']} "
        f"outcome_value_usd={req['outcome_value_usd']} incentive_cost_usd={req['incentive_cost_usd']} "
        f"secondary={req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}%",
        f"QUESTION: {req['question']}",
        f"BRIEF ({bname}):\n{btxt.strip()}",
        f"PARSED INTENT: {json.dumps(intent_data, ensure_ascii=False)}",
        "SCOPES (scope_id | eligible | cap_usd | country | region | audience | platform | channel | device | os | language | age_band):\n"
        + _fmt_rows(ev["scopes"], ["scope_id", "eligible", "max_spend_usd", "country", "region", "audience", "platform",
                                    "channel", "device", "os", "language", "age_band"]),
    ]
    ads = {}
    for d in ev["deliveries"]:
        ads.setdefault(d["ad_id"], d)
    parts.append("ADS (ad_id | source | cta | copy | media_path):\n" + "\n".join(
        f"{a} | {d['ad_source']} | {d['cta']} | {d['ad_copy']!r} | {(d['media_path'] or 'none').replace(chr(10), ' + ')}"
        for a, d in sorted(ads.items())))
    if creative:
        parts.append("CREATIVE NOTES (from inspecting the media; timestamps are offsets in the original file):\n" + "\n".join(
            f"{a}: {json.dumps(c, ensure_ascii=False)}" for a, c in creative.items()))
    parts.append("DELIVERIES (delivery_id | ad | scope | date | spend | impressions | clicks | interactions | video_starts):\n"
                 + _fmt_rows(ev["deliveries"], ["delivery_id", "ad_id", "scope_id", "delivery_date", "spend_usd",
                                                 "impressions", "clicks", "interactions", "video_starts"]))
    parts.append("OUTCOME/FUNNEL REPORTS visible at cutoff (report_id | delivery | event | stage | count | reported_on | settles_on | definition):\n"
                 + _fmt_rows(sorted(ev["outcomes"], key=lambda r: (r["delivery_id"], r["event"], r["reported_on"])),
                             ["report_id", "delivery_id", "event", "stage", "count", "reported_on", "settles_on", "measurement_definition"]))
    parts.append("SECONDARY REPORTS visible at cutoff (report_id | delivery | metric | numerator | denominator | window_days | reported_on | settles_on):\n"
                 + _fmt_rows(sorted(ev["secondary"], key=lambda r: (r["delivery_id"], r["reported_on"])),
                             ["report_id", "delivery_id", "metric", "numerator", "denominator", "window_days", "reported_on", "settles_on"]))
    hidden = len([o for o in ev["outcomes_all"] if o["reported_on"] > req["as_of"]]) + \
        len([s for s in ev["secondary_all"] if s["reported_on"] > req["as_of"]])
    if hidden:
        parts.append(f"({hidden} report rows dated after as_of were withheld and must not be used.)")
    lim_rows = []
    applied = {p.limit_row["limit_id"] for p in sol["pairs"] if p.limit_row}
    for l in ev["limits_all"]:
        if l["reported_on"] > req["as_of"]:
            continue
        state = "IN FORCE" if l["limit_id"] in applied else ("future-effective (not in force)" if l["effective_on"] > req["as_of"] else "superseded/not applied")
        lim_rows.append({**l, "state": state})
    if lim_rows:
        parts.append("AD LIMITS visible at cutoff (limit_id | scope | ad | max_spend_usd | remaining_capacity | effective_on | reported_on | state | reason):\n"
                     + _fmt_rows(lim_rows, ["limit_id", "scope_id", "ad_id", "max_spend_usd", "remaining_capacity",
                                            "effective_on", "reported_on", "state", "reason"]))
    if ev["ab"]:
        seen, txt = set(), []
        for r in ev["ab"]:
            k = (r["comparison_id"], r["arm_id"])
            if k in seen:
                continue
            seen.add(k)
            txt.append(f"{r['comparison_id']} {r['arm_id']} reported {r['reported_on']}\n  assignment: {r['assignment_method']}\n"
                       f"  changed: {r['changed_element']}\n  held fixed: {r['held_fixed']}")
        parts.append("COMPLETED A/B TESTS:\n" + "\n".join(txt) + "\nARM RESULTS (engine): " + json.dumps(arm_metrics(sol)))
    if ev["ab_future"]:
        parts.append("A/B results reported after as_of (not usable): " + ", ".join(sorted({a["comparison_id"] for a in ev["ab_future"]})))
    if ev["segments"]:
        dad = {d["delivery_id"]: d["ad_id"] for d in ev["deliveries"]}
        parts.append("VIDEO SEGMENTS (segment_id | delivery | ad | window | playbacks start->end | cta_clicks | cta per 100 starts):\n" + "\n".join(
            f"{s['segment_report_id']} | {s['delivery_id']} | {dad.get(s['delivery_id'])} | {writer.fmt_ts(s['segment_start_ms'])}–{writer.fmt_ts(s['segment_end_ms'])} | "
            f"{s['playbacks_at_start']}->{s['playbacks_at_end']} | {s['cta_clicks']} | {round(100 * (s['cta_clicks'] or 0) / max(s['playbacks_at_start'], 1), 2)}"
            for s in ev["segments"]))
        played = {}
        for s in ev["segments"]:
            played[s["delivery_id"]] = max(played.get(s["delivery_id"], 0), s["segment_end_ms"])
        parts.append("PLAYED FOOTAGE LENGTH (engine; last recorded segment end per delivery): " + ", ".join(
            f"{d} ({dad.get(d)}) {v / 1000:.1f}s" for d, v in sorted(played.items())))
    if ev["peers"]:
        pids = [p["delivery_id"] for p in ev["peers"]]
        prow = q(f"SELECT * FROM outcome_reports WHERE delivery_id IN ({','.join('?' * len(pids))}) AND reported_on<=?", pids + [req["as_of"]])
        parts.append("PEER (competitor) DELIVERIES - benchmark only, never fundable (delivery | brand | region | audience | channel | date | spend | impressions | clicks):\n"
                     + _fmt_rows(ev["peers"], ["delivery_id", "brand", "region", "audience", "channel", "delivery_date", "spend_usd", "impressions", "clicks"])
                     + "\nPeer reports:\n" + _fmt_rows(prow, ["report_id", "delivery_id", "event", "stage", "count", "reported_on", "measurement_definition"]))
    parts.append("ENGINE BASELINE (per eligible ad/scope; gate = reasons it cannot be funded):\n" + "\n".join(
        f"{p.ad_id}@{p.scope_id}: spend={money(p.spend)} outcomes={p.outcomes} {req['objective']}={p.primary_value} ({p.primary_status}) "
        f"secondary={p.sec_value} ({p.sec_status}, meets={p.meets}) limit={p.limit_row['limit_id'] + ' $' + str(p.limit_row['max_spend_usd']) if p.limit_row else '-'} "
        f"gate={p.gate_reasons or 'PASS'} allocation={p.allocation}" for p in sol["pairs"])
        + f"\nUNALLOCATED={sol['unallocated']}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- directives
def _corpus(req, sol) -> str:
    return _norm(req["question"] + " " + " ".join(l["reason"] for l in sol["ev"]["limits_all"] if l["reported_on"] <= req["as_of"]))


def _quote_ok(quote: str, value, corpus: str) -> bool:
    qn = _norm(quote)
    if not qn:
        return False
    nums_c = set(re.findall(r"\d+(?:\.\d+)?", corpus.replace(",", "")))
    v = f"{float(value):g}"
    in_text = qn in corpus or all(n in nums_c for n in re.findall(r"\d+(?:\.\d+)?", qn.replace(",", "")))
    return in_text and (v in nums_c or f"{float(value):.2f}" in nums_c)


def clean_directives(raw: dict, req: dict, sol, intent_data: dict) -> tuple[dict, list[str]]:
    """Keep only directives that reference real case objects and quote real numbers."""
    pairs = {p.key for p in sol["pairs"]}
    ads = {p.ad_id for p in sol["pairs"]}
    dids = {d["delivery_id"] for d in sol["ev"]["deliveries"]}
    corpus = _corpus(req, sol)
    out, dropped = {}, []
    ep = []
    pmap = {p.key: p for p in sol["pairs"]}
    for x in raw.get("exclude_pairs") or []:
        p = pmap.get((x["ad_id"], x.get("scope_id")))
        if p is not None and p.meets and re.search(r"floor|threshold|operator|exactly (at|on)|at the limit|secondary|\d+(\.\d+)?\s*%", x.get("reason", ""), re.I) \
                and not re.search(r"creative|label|language|copy|image|video|footage|cut|condition|approval|compliance|contaminat|ineligible", x.get("reason", ""), re.I):
            dropped.append(f"exclude_pairs {x} (the engine applies the secondary operator exactly; equality passes)")
            continue
        if (x["ad_id"], x.get("scope_id")) in pairs or (x.get("scope_id") is None and x["ad_id"] in ads):
            ep.append(x)
        else:
            dropped.append(f"exclude_pairs {x}")
    if ep:
        out["exclude_pairs"] = ep
    # Report versioning (superseded snapshots, signed replacements) is the engine's job: it already reads the latest
    # qualifying row per delivery. Excluding a whole delivery for that reason throws away its signed figure (v2
    # case_604), so such exclusions are dropped unless the reason is about assignment / contamination (D20).
    def _versioning_only(x):
        r = x.get("reason", "")
        return bool(re.search(r"supersed|snapshot|replac|signed review|cumulative|earlier report|later report", r, re.I)) and \
            not re.search(r"cohort|refill|randomi|outside|pool|contamin|assign|expansion|never", r, re.I)
    ed = [x for x in raw.get("exclude_deliveries") or [] if x["delivery_id"] in dids and not _versioning_only(x)]
    dropped += [f"exclude_deliveries {x}" for x in raw.get("exclude_deliveries") or [] if x["delivery_id"] not in dids or _versioning_only(x)]
    if ed:
        out["exclude_deliveries"] = ed
    for key, valf in (("shared_caps", "cap_usd"), ("value_per_outcome", "usd"), ("fixed_blocks", "amount_usd")):
        keep = []
        for x in raw.get(key) or []:
            if _quote_ok(x.get("quote", ""), x[valf], corpus):
                keep.append(x)
            else:
                dropped.append(f"{key} {x} (quote/number not found in request or limit text)")
        if keep:
            out[key] = keep
    if "value_per_outcome" in out:
        out["value_per_outcome"] = {x["ad_id"]: x["usd"] for x in out["value_per_outcome"]}
    for k in ("min_outcomes", "max_pairs"):
        v = raw.get(k)
        if v is not None:
            if str(v) in corpus or k == "max_pairs":
                out[k] = int(v)
            else:
                dropped.append(f"{k}={v} not in request text")
    return out, dropped


# ---------------------------------------------------------------- test economics
def _d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def normalize_prose(prose: dict, sol, tr) -> dict:
    """Deterministic fixes instead of repair calls: segment references take the recorded window bounds;
    evidence refs the case cannot cite (unknown id or reported after as_of) are dropped and logged."""
    from .validator import known_sources
    segs = {s["segment_report_id"]: s for s in sol["ev"]["segments"]}
    for c in prose["creative_recommendations"]:
        sid = c.get("source_id")
        if sid in segs:
            s = segs[sid]
            want = f"{writer.fmt_ts(s['segment_start_ms'])}–{writer.fmt_ts(s['segment_end_ms'])}"
            if c.get("reference") != want:
                tr.step("auto_fix", field="creative.reference", was=c.get("reference"), now=want)
                c["reference"] = want
    src, as_of = known_sources(sol), sol["req"]["as_of"]
    keep, drop = [], []
    for r in prose.get("evidence_refs") or []:
        sid = r.get("source_id")
        (keep if sid in src and not (src[sid] and src[sid] > as_of) else drop).append(r)
    if drop:
        tr.step("auto_fix", field="evidence_refs", dropped=[r.get("source_id") for r in drop])
    # citation-match: a report cited with another ad's / scope's label gets the record's own description (D16)
    from .validator import citation_mismatches, record_index
    bad = citation_mismatches(keep, sol)
    if bad:
        idx = record_index(sol)
        for i, why in bad:
            tr.step("auto_fix", field="evidence_refs.detail", source_id=keep[i]["source_id"], was=keep[i].get("detail"), why=why)
            keep[i] = {"source_id": keep[i]["source_id"], "detail": idx[keep[i]["source_id"]]["describe"]}
    prose["evidence_refs"] = keep
    return prose


def finish_comparisons(comps: list[dict], sol, req) -> list[dict]:
    allocated = sum(p.allocation for p in sol["pairs"])
    out = []
    for c in comps:
        c = dict(c)
        tp = c.pop("test_plan", None) or {}
        c.setdefault("comparison_id", None)
        pooled = c.pop("pooled_deliveries", None)
        if c["status"] == "analyzed":
            c.pop("decision_rule", None) if not c.get("decision_rule") else None
            if pooled:
                c["pooled_deliveries"] = pooled
        else:
            c.pop("finding", None) if not c.get("finding") else None
            c["comparison_id"] = None
        if tp.get("per_arm_usd") is not None:
            est = 2 * float(tp["per_arm_usd"]) + float(tp.get("one_time_fees_usd") or 0)
            avail = float(req["budget_usd"]) - allocated
            c["estimated_cost_usd"] = money(est)
            c["available_for_test_usd"] = money(avail)
            c["fits_budget"] = est <= avail + 1e-9
        rb = _d(tp.get("result_by"))
        if rb:
            st, need, per_day, rev = _d(tp.get("start_date")), tp.get("needed_per_arm"), tp.get("per_day_capacity"), tp.get("review_days")
            if st and need and per_day and rev is not None:
                days = math.ceil(need / per_day)
                result = st + timedelta(days=days + rev)
                c["result_date"] = result.isoformat()
                c["fits_deadline"] = result <= rb
            elif tp.get("fits_deadline_judgment") in ("yes", "no"):
                c["fits_deadline"] = tp["fits_deadline_judgment"] == "yes"
            if tp.get("timing_note"):
                c["timing_note"] = tp["timing_note"]
        out.append({k: v for k, v in c.items() if v is not None or k == "comparison_id"})
    return out


# ---------------------------------------------------------------- prose validation
TEST_ASK = re.compile(r"\b(propos\w*|design|recommend|suggest|plan|specify|set up|what (should|would) we test|test next|follow-up)\b[^.?]*\b(test|experiment|comparison|a/b)\b"
                      r"|\b(test|experiment|comparison)\b[^.?]*\b(propos\w*|next|follow-up|per arm)\b", re.I)


def asks_for_test(req) -> bool:
    return bool(TEST_ASK.search(req["question"]))


def check_prose(prose: dict, sol, req, intent_data) -> list[str]:
    errs = []
    funded = {p.ad_id for p in sol["pairs"] if p.allocation}
    segs = {s["segment_report_id"]: s for s in sol["ev"]["segments"]}
    d = intent_data.get("deliverables", {})
    kinds = {c["status"] for c in prose["comparisons"]}
    if d.get("test_proposal") and asks_for_test(req) and "proposed" not in kinds:
        errs.append("request asks for a proposed test but comparisons has none")
    if sol["ev"]["ab"] and d.get("analyze_completed_test") and "analyzed" not in kinds:
        errs.append("a completed A/B test is visible and requested but not analyzed")
    vis = {a["comparison_id"] for a in sol["ev"]["ab"]}
    for c in prose["comparisons"]:
        if c["status"] == "analyzed" and c.get("comparison_id") not in vis:
            errs.append(f"analyzed comparison_id {c.get('comparison_id')} is not a test visible at the cutoff")
    if (d.get("timestamp_reference")) and not any(c.get("reference") for c in prose["creative_recommendations"]):
        errs.append("request asks for a timestamp but no creative reference given")
    rat = prose.get("rationale", "")
    mentioned = set(re.findall(r"\bad_\d+\b", rat))
    for a in mentioned - funded:
        if re.search(rf"\b(fund|book|use|put|keep|move)\b[^.]*\b{a}\b", rat, re.I) and not re.search(rf"\b(not|instead of|rather than|hold|skip|drop)\b[^.]*\b{a}\b", rat, re.I):
            errs.append(f"rationale appears to fund {a}, which has no allocation")
    if funded and not (mentioned & funded) and not any(writer.place(p.scope).lower() in rat.lower() for p in sol["pairs"] if p.allocation):
        errs.append("rationale does not mention any funded ad or market")
    return errs


# ---------------------------------------------------------------- self-consistency
def _decision_of(raw_dir: dict, req, base_sol, it):
    d = dict(raw_dir or {})
    d["min_outcomes"] = d.get("min_outcomes") or None
    d["max_pairs"] = d.get("max_pairs") or None
    cleaned, _ = clean_directives(d, req, base_sol, it)
    sol = solve(req, cleaned, ev=base_sol["ev"])
    return cleaned, sorted((p.ad_id, p.scope_id, p.allocation) for p in sol["pairs"] if p.allocation)


def self_consistency(req, base_sol, it, msgs, data1, tr):
    """Second independent Sonnet draw; compare the key judgments (cleaned directives' effect on the plan)."""
    data2, meta = get_llm().call(purpose="self_consistency", model=SONNET, system=SYSTEM, messages=msgs, schema=MAIN_SCHEMA,
                                 max_tokens=8000, effort="medium", case_id=req["case_id"], sample=1)
    data2 = denull(data2)
    d1, a1 = _decision_of(data1.get("directives"), req, base_sol, it)
    d2, a2 = _decision_of(data2.get("directives"), req, base_sol, it)
    excl = lambda d: sorted((x["ad_id"], x.get("scope_id")) for x in d.get("exclude_pairs", []))  # noqa: E731
    agree = a1 == a2
    tr.step("self_consistency", agree=agree, same_exclusions=excl(d1) == excl(d2), allocation_1=a1, allocation_2=a2,
            directives_2=d2, judgments_2=data2.get("judgments"), cost_usd=meta["cost_usd"], tokens=_tok(meta))
    return agree


# ---------------------------------------------------------------- main entry
def plan_with_llm(req: dict, base_sol, tr):
    """Return (row, mode) or (None, reason) for code-only fallback."""
    llm = get_llm()
    try:
        it = intent(req, tr)
        # Route on evidence-backed signals: data flags + concrete test terms the parser extracted.
        # The parser's own hard_flags are logged but not trusted for routing (it over-tags; D12).
        flags = set(code_flags(base_sol))
        cons = it.get("constraints") or {}
        if cons.get("test_pricing") or cons.get("result_by_date"):
            flags.add("test_feasibility")
        flags = sorted(flags)
        model = route(flags)
        if os.environ.get("FORCE_MODEL"):
            model = os.environ["FORCE_MODEL"]
        tr.step("route", model=model, flags=flags, intent_flags=it.get("hard_flags", []), code_flags=code_flags(base_sol))
        need_creative = bool({"creative_inspection", "conditional_limits", "ab_validity"} & (set(flags) | set(it.get("hard_flags", [])))) or \
            any(it["deliverables"].get(k) for k in ("creative_recommendation", "timestamp_reference", "new_creative_brief"))
        creative = {}
        if need_creative:
            seen = set()
            for d in base_sol["ev"]["deliveries"]:
                if d["ad_source"] == "campaign" and d["ad_id"] not in seen:
                    seen.add(d["ad_id"])
                    v = vision(d, req["case_id"], tr)
                    if v:
                        creative[d["ad_id"]] = v
        ctx = build_context(req, base_sol, it, creative)
        # Only the shared system prompt is cached; a per-case context is read once (revise/repair are rare),
        # so caching it would pay the 1.25x cache-write premium for nothing.
        # Exception: hard (Sonnet) cases draw a second self-consistency sample over the same prefix, so their
        # context is cached (1.25x write once, 0.1x read on the second draw).
        sc = model == SONNET and os.environ.get("SELF_CONSISTENCY", "1") == "1"
        user = [{"type": "text", "text": ctx, **({"cache_control": {"type": "ephemeral"}} if sc else {})}]
        msgs = [{"role": "user", "content": user + [{"type": "text", "text": "Return the JSON plan parts."}]}]
        data, meta = llm.call(purpose="main", model=model, system=SYSTEM, messages=msgs, schema=MAIN_SCHEMA,
                              max_tokens=8000, effort="low" if model == HAIKU else "medium", case_id=req["case_id"])
        tr.step("llm_call", purpose="main", model=model, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta),
                judgments=data.get("judgments"), raw_directives=data.get("directives"), escalate=data.get("escalate"))
        if data.get("escalate") and model == HAIKU:
            model = SONNET
            data, meta = llm.call(purpose="main_escalated", model=model, system=SYSTEM, messages=msgs, schema=MAIN_SCHEMA,
                                  max_tokens=8000, effort="medium", case_id=req["case_id"])
            tr.step("llm_call", purpose="main_escalated", model=model, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta),
                    judgments=data.get("judgments"), raw_directives=data.get("directives"))
        data = denull(data)
        if sc and model == SONNET:
            self_consistency(req, base_sol, it, msgs, data, tr)
        data["directives"]["min_outcomes"] = data["directives"].get("min_outcomes") or None
        data["directives"]["max_pairs"] = data["directives"].get("max_pairs") or None
        directives, dropped = clean_directives(data["directives"], req, base_sol, it)
        sol = solve(req, directives, ev=base_sol["ev"])
        base_alloc = sorted((p.ad_id, p.scope_id, p.allocation) for p in base_sol["pairs"] if p.allocation)
        new_alloc = sorted((p.ad_id, p.scope_id, p.allocation) for p in sol["pairs"] if p.allocation)
        tr.step("directives_applied", directives=directives, dropped=dropped, changed_decision=base_alloc != new_alloc,
                baseline_allocations=base_alloc, final_allocations=new_alloc, unallocated=sol["unallocated"])
        def parse_or_repair(d, mdl):
            try:
                return parse_prose(d)
            except ValueError as e:
                tr.step("parse_error", error=str(e)[:300])
                fixm = msgs + [{"role": "assistant", "content": json.dumps(d, ensure_ascii=False)},
                               {"role": "user", "content": f"Your comparisons_json / creative_recommendations_json strings are not valid JSON ({e}). "
                                                           "Return the same parts with each of those fields as a valid JSON array string (double quotes, escaped quotes, no backslashes other than \\\" and \\n)."}]
                fixed, m = llm.call(purpose="repair_json", model=mdl, system=SYSTEM, messages=fixm, schema=PROSE_SCHEMA,
                                    max_tokens=5000, effort="low", case_id=req["case_id"])
                tr.step("llm_call", purpose="repair_json", model=mdl, cache_hit=m["cache_hit"], cost_usd=m["cost_usd"], tokens=_tok(m))
                return parse_prose(denull(fixed))

        prose = parse_or_repair(data, model)
        if base_alloc != new_alloc:
            final_txt = "\n".join(f"{p.ad_id}@{p.scope_id}: allocation={p.allocation} gate={p.gate_reasons or 'PASS'}" for p in sol["pairs"])
            msgs2 = msgs + [{"role": "assistant", "content": json.dumps(data, ensure_ascii=False)},
                            {"role": "user", "content": f"The engine applied your directives. FINAL PLAN:\n{final_txt}\nUNALLOCATED={sol['unallocated']}\n"
                                                        "Rewrite comparisons, creative_recommendations, evidence_refs and rationale so they match this final plan."}]
            prose, meta = llm.call(purpose="revise", model=model, system=SYSTEM, messages=msgs2, schema=PROSE_SCHEMA,
                                   max_tokens=5000, effort="low", case_id=req["case_id"])
            tr.step("llm_call", purpose="revise", model=model, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta))
            prose = parse_or_repair(denull(prose), model)
        for attempt in range(3):
            perr = check_prose(prose, sol, req, it)
            prose = normalize_prose(prose, sol, tr)
            out_prose = dict(prose)
            out_prose["comparisons"] = finish_comparisons(prose["comparisons"], sol, req)
            out_prose["creative_recommendations"] = [{k: v for k, v in c.items() if v is not None or k == "ad_variant_id"}
                                                     for c in prose["creative_recommendations"]]
            row = writer.row(sol, out_prose)
            errs = validate(row, sol) + perr
            tr.step("validate", attempt=attempt, errors=errs)
            if not errs:
                return row, f"llm:{model}"
            if attempt == 2:
                break
            if attempt == 1:
                model = SONNET
            fix = msgs + [{"role": "assistant", "content": json.dumps({**data, **prose}, ensure_ascii=False)},
                          {"role": "user", "content": "The validator rejected the written parts:\n- " + "\n- ".join(errs)
                                                      + f"\nFinal allocations: {new_alloc}, unallocated={sol['unallocated']}. Return corrected parts."}]
            prose, meta = llm.call(purpose="repair", model=model, system=SYSTEM, messages=fix, schema=PROSE_SCHEMA,
                                   max_tokens=5000, effort="low", case_id=req["case_id"])
            tr.step("llm_call", purpose="repair", model=model, cache_hit=meta["cache_hit"], cost_usd=meta["cost_usd"], tokens=_tok(meta))
            prose = parse_or_repair(denull(prose), model)
        # prose still invalid: keep the LLM-steered decision, fall back to templated prose
        row = writer.row(sol)
        if not validate(row, sol):
            tr.step("fallback", reason="prose failed validation twice; templated prose with LLM directives")
            return row, "fallback_code_prose"
        return None, "fallback_code_only"
    except (BudgetExceeded, AuthFailure):
        raise
    except Exception as e:  # noqa: BLE001 - any model/parse error -> deterministic plan
        tr.step("fallback", reason=f"{type(e).__name__}: {e}")
        return None, "fallback_code_only"
