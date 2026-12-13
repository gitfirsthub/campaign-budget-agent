"""Deterministic decision engine.

Owns every number in the plan: evidence selection at the as_of cutoff, per (ad, scope)
metrics, secondary-limit checks, effective caps and the greedy allocation. The LLM layer
can only steer it through a validated `directives` dict (see DIRECTIVE_KEYS), never by
writing numbers itself.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction

from .data import q

# Outcome rows that look like counts but must never drive a decision (RECON T4).
NON_QUALIFYING_DEF = re.compile(
    r"operational dashboard export|dashboard placeholder|provisional browser|planning deck|planning attribution",
    re.I,
)
# A signed review that explicitly replaces a cumulative snapshot tells us that snapshot export (same publication
# date) was gross / pre-exclusion. Other deliveries' rows from that same export with no review of their own are
# unreviewed snapshots: not confirmed (status pending) -- evidence-quality asymmetry must not decide (D15).
REPLACES_SNAPSHOT = re.compile(r"replacing the cumulative snapshot", re.I)
PARTIAL_DEF = re.compile(r"partial export|final day is (a partial|incomplete)|only the first", re.I)

DIRECTIVE_KEYS = {
    "exclude_pairs",        # [{"ad_id","scope_id","reason"}]  e.g. creative fails a compliance gate
    "exclude_deliveries",   # [{"delivery_id","reason"}]       e.g. contaminated A/B refill delivery
    "shared_caps",          # [{"ad_ids":[...], "scope_id": str|None, "cap_usd": float, "source": str}]
    "value_per_outcome",    # {"ad_id": usd}  net_value contribution per qualifying outcome
    "min_outcomes",         # int  settled outcomes required before funding a pair
    "fixed_blocks",         # [{"ad_id","scope_id","amount_usd"}]  indivisible blocks
    "max_pairs",            # int  e.g. "book at most one"
}


def fmt_date(s: str | None) -> str:
    if not s:
        return ""
    d = date.fromisoformat(s[:10])
    return f"{d:%b} {d.day}"


def humanize(metric: str) -> str:
    t = metric.replace("_", " ")
    return t[:1].upper() + t[1:]


def money(x: float | None):
    if x is None:
        return None
    x = round(float(x), 2)
    return int(x) if x.is_integer() else x


def num(x):
    if x is None:
        return None
    x = round(float(x), 2)
    return x


@dataclass
class Pair:
    ad_id: str
    scope_id: str
    scope: dict
    ad: dict
    deliveries: list[dict] = field(default_factory=list)
    spend: float = 0.0
    outcomes: int | None = None
    outcome_status: str = "unavailable"
    outcome_refs: list[str] = field(default_factory=list)
    outcome_settles: str | None = None
    partial: bool = False
    sec_num: int | None = None
    sec_den: int | None = None
    sec_status: str = "unavailable"
    sec_refs: list[str] = field(default_factory=list)
    sec_settles: str | None = None
    sec_window: int | None = None
    limit_row: dict | None = None
    primary_value: float | None = None
    primary_status: str = "unavailable"
    sec_value: float | None = None
    meets: bool | None = None
    gate_reasons: list[str] = field(default_factory=list)
    rank_key: float | None = None
    allocation: int = 0
    unreviewed_snapshot: str | None = None   # outcome row from a snapshot export that has no signed review yet

    @property
    def key(self):
        return (self.ad_id, self.scope_id)


def _latest(rows, as_of, skip=None):
    rows = [r for r in rows if r["reported_on"] <= as_of and not (skip and skip(r))]
    rows.sort(key=lambda r: (r["reported_on"], r["report_id"]))
    return rows[-1] if rows else None


def gather(req: dict) -> dict:
    """Pull every record for the case, filtered to what was visible at as_of."""
    cid, as_of = req["case_id"], req["as_of"]
    scopes = q("SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (cid,))
    sids = [s["scope_id"] for s in scopes]
    ph = ",".join("?" * len(sids)) or "''"
    deliveries = q(
        f"SELECT d.*, a.campaign_id, a.ad_source, a.brand, a.ad_copy, a.cta, a.media_path "
        f"FROM delivery_report d JOIN ads a USING(ad_id) WHERE d.scope_id IN ({ph}) ORDER BY d.delivery_id",
        sids,
    )
    dids = [d["delivery_id"] for d in deliveries]
    dph = ",".join("?" * len(dids)) or "''"
    outcomes = q(f"SELECT * FROM outcome_reports WHERE delivery_id IN ({dph})", dids)
    secondary = q(f"SELECT * FROM secondary_reports WHERE delivery_id IN ({dph})", dids)
    segments = q(
        f"SELECT * FROM video_segment_metrics WHERE delivery_id IN ({dph}) ORDER BY delivery_id, segment_start_ms", dids
    )
    ab = q(f"SELECT * FROM ab_tests WHERE delivery_id IN ({dph}) ORDER BY comparison_id, arm_id, delivery_id", dids)
    limits = q(f"SELECT * FROM ad_limits WHERE scope_id IN ({ph}) ORDER BY limit_id", sids)
    peers = q(
        "SELECT d.*, s.region, s.audience, s.channel, a.brand, a.ad_copy, a.cta, a.media_path FROM delivery_report d "
        "JOIN case_scopes s USING(scope_id) JOIN ads a USING(ad_id) "
        "WHERE s.case_id IS NULL AND a.campaign_id=? AND a.ad_source='peer'",
        (req["campaign_id"],),
    )
    return {
        "scopes": scopes,
        "deliveries": [d for d in deliveries if d["delivery_date"] <= as_of],
        "outcomes_all": outcomes,
        "secondary_all": secondary,
        "outcomes": [o for o in outcomes if o["reported_on"] <= as_of],
        "secondary": [s for s in secondary if s["reported_on"] <= as_of],
        "segments": [s for s in segments if s["reported_on"] <= as_of],
        "ab": [a for a in ab if a["reported_on"] <= as_of],
        "ab_future": [a for a in ab if a["reported_on"] > as_of],
        "limits_all": limits,
        "peers": peers,
    }


def effective_limit(limits: list[dict], scope_id: str, ad_id: str, as_of: str) -> dict | None:
    rows = [
        r for r in limits
        if r["scope_id"] == scope_id and r["ad_id"] == ad_id and r["reported_on"] <= as_of and r["effective_on"] <= as_of
    ]
    rows.sort(key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))
    return rows[-1] if rows else None


def meets_limit(n: int, d: int, op: str, limit) -> bool:
    lhs, rhs = Fraction(n * 100), Fraction(str(limit)) * d
    return {"<=": lhs <= rhs, "<": lhs < rhs, ">=": lhs >= rhs, ">": lhs > rhs}[op]


def build_pairs(req: dict, ev: dict, directives: dict) -> list[Pair]:
    as_of = req["as_of"]
    excluded_d = {x["delivery_id"] for x in directives.get("exclude_deliveries", [])}
    scopes = {s["scope_id"]: s for s in ev["scopes"] if s["eligible"] == 1}
    pairs: dict[tuple, Pair] = {}
    for d in ev["deliveries"]:
        if d["scope_id"] not in scopes or d["ad_source"] != "campaign" or d["delivery_id"] in excluded_d:
            continue
        k = (d["ad_id"], d["scope_id"])
        if k not in pairs:
            pairs[k] = Pair(d["ad_id"], d["scope_id"], scopes[d["scope_id"]], d)
        pairs[k].deliveries.append(d)

    value_terms = {k: float(v) for k, v in (directives.get("value_per_outcome") or {}).items()}
    vis_out = [o for o in ev["outcomes"] if o["event"] == req["success_event"] and o["stage"] == "outcome" and o["reported_on"] <= as_of]
    snapshot_dates = {x["reported_on"] for o in vis_out if REPLACES_SNAPSHOT.search(o["measurement_definition"] or "")
                      for x in vis_out if x["delivery_id"] == o["delivery_id"] and x["reported_on"] < o["reported_on"]}
    for p in pairs.values():
        p.spend = sum(d["spend_usd"] for d in p.deliveries)
        o_tot, o_status = 0, "confirmed"
        s_n, s_d, s_status = 0, 0, "confirmed"
        for d in p.deliveries:
            did = d["delivery_id"]
            orow = _latest(
                [o for o in ev["outcomes"] if o["delivery_id"] == did and o["event"] == req["success_event"]
                 and o["stage"] == "outcome"],
                as_of,
                skip=lambda r: NON_QUALIFYING_DEF.search(r["measurement_definition"] or ""),
            )
            if orow is None:
                o_status = "unavailable" if o_status != "pending" else o_status
            else:
                p.outcome_refs.append(orow["report_id"])
                if orow["count"] is None:
                    o_status = "pending"
                    p.outcome_settles = orow["settles_on"]
                elif orow["reported_on"] in snapshot_dates and not (orow["measurement_definition"] or "").strip():
                    o_status = "pending"
                    p.unreviewed_snapshot = orow["report_id"]
                else:
                    o_tot += orow["count"]
                    if PARTIAL_DEF.search(orow["measurement_definition"] or "") and o_status == "confirmed":
                        o_status = "partial_window"
            srow = _latest(
                [s for s in ev["secondary"] if s["delivery_id"] == did and s["metric"] == req["secondary_metric"]],
                as_of,
            )
            if srow is None:
                s_status = "unavailable" if s_status != "pending" else s_status
            else:
                p.sec_refs.append(srow["report_id"])
                p.sec_window = srow["window_days"]
                if srow["numerator"] is None:
                    s_status = "pending"
                    p.sec_settles = srow["settles_on"]
                else:
                    s_n += srow["numerator"]
                    s_d += srow["denominator"] or 0
        p.outcome_status = o_status
        p.outcomes = o_tot if o_status in ("confirmed", "partial_window") else None
        p.sec_status = s_status
        if s_status == "confirmed":
            if s_d == 0:
                p.sec_status = "unavailable"
            else:
                p.sec_num, p.sec_den = s_n, s_d
                p.sec_value = num(100 * s_n / s_d)
                p.meets = meets_limit(s_n, s_d, req["secondary_operator"], req["secondary_limit_pct"])
        p.limit_row = effective_limit(ev["limits_all"], p.scope_id, p.ad_id, as_of)

        # primary metric
        obj = req["objective"]
        p.primary_status = p.outcome_status
        if p.outcomes is None:
            p.primary_value = None
        elif obj == "cost_per_outcome":
            if p.outcomes > 0:
                p.primary_value = num(p.spend / p.outcomes)
                p.rank_key = p.spend / p.outcomes
            else:
                p.primary_value, p.primary_status = None, "unavailable"
        elif obj == "max_confirmed_outcomes":
            p.primary_value = p.outcomes
            p.rank_key = -(p.outcomes / p.spend) if p.spend else None
        elif obj == "net_value":
            v = value_terms.get(p.ad_id, req.get("outcome_value_usd"))
            if v is None:
                p.primary_value, p.primary_status = None, "unavailable"
            else:
                inc = req.get("incentive_cost_usd") or 0
                net = p.outcomes * (float(v) - float(inc)) - p.spend
                p.primary_value = num(net)
                p.rank_key = -(net / p.spend) if p.spend else None
    return sorted(pairs.values(), key=lambda p: (p.scope_id, p.ad_id))


def gate(req: dict, pairs: list[Pair], directives: dict) -> None:
    excl = {(x["ad_id"], x["scope_id"]): x.get("reason", "excluded by directive") for x in directives.get("exclude_pairs", [])}
    excl_ads = {x["ad_id"]: x.get("reason", "excluded") for x in directives.get("exclude_pairs", []) if not x.get("scope_id")}
    min_n = directives.get("min_outcomes")
    for p in pairs:
        r = p.gate_reasons
        cap = p.scope["max_spend_usd"]
        if cap is not None and cap <= 0:
            r.append("scope spend cap is $0")
        if p.limit_row and p.limit_row["max_spend_usd"] is not None and p.limit_row["max_spend_usd"] <= 0:
            r.append(f"{p.limit_row['limit_id']} sets $0 for this ad")
        if p.unreviewed_snapshot:
            r.append(f"primary result pending: {p.unreviewed_snapshot} is an unreviewed cumulative snapshot "
                     f"(same export as a snapshot another delivery's signed review replaced); no signed review yet")
        elif p.primary_status not in ("confirmed",):
            r.append(f"primary result {p.primary_status}")
        if p.sec_status != "confirmed":
            r.append(f"secondary result {p.sec_status}")
        elif not p.meets:
            r.append("misses the secondary limit")
        if req["objective"] == "net_value" and p.primary_value is not None and p.primary_value <= 0:
            r.append("net value is not positive")
        if min_n is not None and (p.outcomes or 0) < int(min_n):
            r.append(f"fewer than {min_n} settled outcomes")
        if p.key in excl:
            r.append(excl[p.key])
        if p.ad_id in excl_ads:
            r.append(excl_ads[p.ad_id])
        if p.rank_key is None and not r:
            r.append("no rankable primary value")


def allocate(req: dict, pairs: list[Pair], directives: dict) -> float:
    budget_left = float(req["budget_usd"] or 0)
    scope_left: dict[str, float] = {}
    for p in pairs:
        cap = p.scope["max_spend_usd"]
        scope_left[p.scope_id] = math.inf if cap is None else float(cap)
    shared = [dict(s, left=float(s["cap_usd"])) for s in directives.get("shared_caps", [])]
    blocks = {(b["ad_id"], b["scope_id"]): float(b["amount_usd"]) for b in directives.get("fixed_blocks", [])}
    max_pairs = directives.get("max_pairs")
    funded = 0

    def projected(p: Pair):
        """Indivisible block: what the whole block is expected to deliver (request wording: block / historical
        spend x qualifying outcomes, rounded down). Count objectives choose the block with the most outcomes;
        net_value the block with the most projected net value. Cost-per-outcome keeps per-dollar ranking."""
        amt = blocks.get(p.key)
        if amt is None or not p.spend or not p.outcomes or req["objective"] == "cost_per_outcome":
            return None
        n = math.floor(amt / p.spend * p.outcomes + 1e-9)
        if req["objective"] == "net_value":
            unit = (p.primary_value + p.spend) / p.outcomes if p.primary_value is not None else None
            return None if unit is None else n * unit - amt
        return n

    def order(p: Pair):
        pr = projected(p) if max_pairs is not None else None
        return (0 if pr is not None else 1, -(pr or 0), p.rank_key, p.scope_id, p.ad_id)

    for p in sorted([p for p in pairs if not p.gate_reasons], key=order):
        if max_pairs is not None and funded >= int(max_pairs):
            break
        room = min(budget_left, scope_left[p.scope_id])
        if p.limit_row and p.limit_row["max_spend_usd"] is not None:
            room = min(room, float(p.limit_row["max_spend_usd"]))
        my_shared = [s for s in shared if p.ad_id in s["ad_ids"] and s.get("scope_id") in (None, p.scope_id)]
        for s in my_shared:
            room = min(room, s["left"])
        if p.key in blocks:
            amt = blocks[p.key] if room + 1e-9 >= blocks[p.key] else 0
        else:
            amt = math.floor(room + 1e-9) if room != math.inf else 0
        if amt <= 0:
            continue
        p.allocation = int(amt)
        funded += 1
        budget_left -= amt
        scope_left[p.scope_id] -= amt
        for s in my_shared:
            s["left"] -= amt
    return budget_left


def solve(req: dict, directives: dict | None = None, ev: dict | None = None) -> dict:
    directives = directives or {}
    ev = ev or gather(req)
    pairs = build_pairs(req, ev, directives)
    gate(req, pairs, directives)
    left = allocate(req, pairs, directives)
    return {"req": req, "ev": ev, "pairs": pairs, "unallocated": money(left), "directives": directives}
