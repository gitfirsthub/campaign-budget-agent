"""Independent LLM judge (Haiku 5.5, `evaluator` budget label).

Runs only on cases the deterministic evaluator flags (WARN/FAIL), all fallbacks, self-consistency
disagreements and an optional random sample. It uses its own prompt (not the agent's) and sees the same
code-prepared evidence table plus the submitted plan, and grades evidence / reasoning / decision.
"""
from __future__ import annotations

import json
import os
import random
from pathlib import Path

from agent.data import REPO
from agent.engine import solve
from agent.llm import LLM
from agent.llm_layer import HAIKU, O, S, A, build_context

JUDGE_SYS = """You audit a marketing budget plan produced by another analyst. You get the request, the evidence
visible at the cutoff (as prepared by a deterministic engine: per ad/scope metrics, eligibility, caps, limits,
A/B tests, video segments) and the submitted plan. Grade three things strictly and briefly:
- evidence: does the plan rely only on this case's records visible at the cutoff, citing the right ones?
- reasoning: are comparisons, creative claims and any proposed test (cost, timing, decision rule) supported by the
  evidence and do they answer what the request asked? Credit an element only if the test isolated it.
- decision: is the allocation consistent with the objective, eligibility, caps/limits, budget and the secondary
  limit, and does the rationale match the allocation?
verdict: PASS (sound), WARN (minor gap or unanswered sub-question), FAIL (wrong decision, unsupported claim,
or uses unavailable evidence). Keep each reason under 40 words."""

GRADE = O(verdict={"type": "string", "enum": ["PASS", "WARN", "FAIL"]}, reason=S)
JUDGE_SCHEMA = O(evidence=GRADE, reasoning=GRADE, decision=GRADE, verdict={"type": "string", "enum": ["PASS", "WARN", "FAIL"]},
                 reason=S, unanswered=A(S))


JUDGE_SYS_V2 = JUDGE_SYS + """

You also get VERIFIED FACTS computed by deterministic code (eligibility, caps, ad limits, statuses, secondary-limit
results, gate reasons, budget arithmetic). Treat them as true: never contradict them, and never fault a plan for
following them (e.g. money left unallocated when the facts show caps bind; a pair not funded because it is gated).
CREATIVE DESCRIPTIONS come from frame-by-frame inspection of the actual media: claims about what an ad shows,
says or when (timestamps) are supported if they agree with them. CITED RECORDS give the verified content of every
record the plan cites -- check figures against these before calling anything wrong, and remember complements
(a 1/14 no-show rate is 13 of 14 attended).
Return findings, each typed:
- decision: allocations_json or unallocated_budget_usd is wrong (wrong ad/scope funded, a gated pair funded, money
  that could legally be placed left unplaced, a cap or limit exceeded). Nothing else is a decision finding.
- evidence: a cited record does not exist in this case, is dated after the cutoff, or its cited figure contradicts
  CITED RECORDS / VERIFIED FACTS. A record marked NOT A RECORD OF THIS CASE or AFTER THE CUTOFF is always a
  MAJOR evidence finding.
- wording: everything else -- an unanswered or partially answered sub-question, missing calculation, imprecise
  phrasing, a creative claim you cannot confirm from CREATIVE DESCRIPTIONS, style.
severity major = would change what the client does or rests on false evidence; minor = otherwise.
verdict: FAIL only if there is at least one MAJOR decision or evidence finding; WARN if there is a major wording
finding or a minor decision/evidence finding; PASS otherwise (minor wording notes alone do not lower the verdict)."""

FINDING = O(type={"type": "string", "enum": ["decision", "evidence", "wording"]},
            severity={"type": "string", "enum": ["major", "minor"]}, text=S)
JUDGE_SCHEMA_V2 = O(findings=A(FINDING), verdict={"type": "string", "enum": ["PASS", "WARN", "FAIL"]}, reason=S)


def verified_facts(sol) -> str:
    req = sol["req"]
    lines = [f"budget ${req['budget_usd']}; objective {req['objective']}; secondary {req['secondary_metric']} "
             f"{req['secondary_operator']} {req['secondary_limit_pct']}%"]
    for p in sol["pairs"]:
        cap = p.scope["max_spend_usd"]
        lim = p.limit_row["max_spend_usd"] if p.limit_row else None
        lines.append(f"{p.ad_id}@{p.scope_id}: eligible; scope cap {'none' if cap is None else cap}; ad limit "
                     f"{'none' if lim is None else lim}; primary {p.primary_status} {p.primary_value}; secondary "
                     f"{p.sec_status} {p.sec_value} meets={p.meets}; gate={'; '.join(p.gate_reasons) or 'PASS'}; "
                     f"engine allocation ${p.allocation}")
    inel = [s["scope_id"] for s in sol["ev"]["scopes"] if s["eligible"] == 0]
    if inel:
        lines.append("ineligible scopes (cannot be funded): " + ", ".join(inel))
    placed = sum(p.allocation for p in sol["pairs"])
    lines.append(f"engine plan places ${placed}; unallocated ${sol['unallocated']}"
                 + (" — remaining money cannot be placed: every ungated pair is at its cap/limit or no further pair passes the gates"
                    if sol["unallocated"] else ""))
    return "\n".join(lines)


def _trace_bits(trace_dir: Path, cid: str):
    intent, directives = {}, {}
    p = trace_dir / f"{cid}.jsonl"
    if p.exists():
        for l in p.read_text(encoding="utf-8").splitlines():
            d = json.loads(l)
            if d.get("purpose") == "intent":
                intent = d.get("intent") or {}
            if d["step"] == "directives_applied":
                directives = d.get("directives") or {}
    return intent, directives


def judge_case(llm: LLM, req, row, trace_dir: Path, version: int = 2) -> dict:
    intent, directives = _trace_bits(trace_dir, req["case_id"])
    sol = solve(req, directives)
    ctx = build_context(req, sol, intent, {})
    plan = {k: (json.loads(v) if k.endswith("_json") else v) for k, v in row.items()}
    if version == 1:
        msg = [{"role": "user", "content": f"{ctx}\n\nSUBMITTED PLAN:\n{json.dumps(plan, ensure_ascii=False)}"}]
        data, _ = llm.call(purpose="judge", model=HAIKU, system=JUDGE_SYS, messages=msg, schema=JUDGE_SCHEMA,
                           max_tokens=2500, effort="low", case_id=req["case_id"])
        return data
    from agent.llm_layer import vision
    from agent.validator import record_index

    class _NoTrace:
        def step(self, *a, **k):
            pass
    creative, seen = {}, set()
    for d in sol["ev"]["deliveries"]:   # cached per-ad inspections from the agent run (disk-cache hits, $0)
        if d["ad_source"] == "campaign" and d["ad_id"] not in seen:
            seen.add(d["ad_id"])
            try:
                v = vision(d, req["case_id"], _NoTrace())
                if v:
                    creative[d["ad_id"]] = {k: v.get(k) for k in ("summary", "frames", "notable_details") if v.get(k)}
            except Exception:  # noqa: BLE001
                pass
    idx = record_index(sol)
    from agent.validator import known_sources
    src = known_sources(sol)
    cited = []
    for r in plan.get("evidence_refs_json", []):
        sid = r.get("source_id")
        if sid not in src:
            cited.append(f"{sid}: NOT A RECORD OF THIS CASE (does not exist in the case evidence)")
        elif src[sid] and src[sid] > req["as_of"]:
            cited.append(f"{sid}: PUBLISHED {src[sid]}, AFTER THE CUTOFF {req['as_of']} (unavailable evidence)")
        elif sid in idx:
            cited.append(f"{sid}: {idx[sid]['describe']}")
    msg = [{"role": "user", "content": f"{ctx}\n\nVERIFIED FACTS:\n{verified_facts(sol)}\n\nCITED RECORDS:\n" + "\n".join(cited)
                                       + f"\n\nCREATIVE DESCRIPTIONS:\n{json.dumps(creative, ensure_ascii=False)[:12000]}\n\n"
                                       f"SUBMITTED PLAN:\n{json.dumps(plan, ensure_ascii=False)}"}]
    data, _ = llm.call(purpose="judge_v2", model=HAIKU, system=JUDGE_SYS_V2, messages=msg, schema=JUDGE_SCHEMA_V2,
                       max_tokens=3000, effort="low", case_id=req["case_id"])
    # enforce the verdict rule deterministically (the model's own verdict is advisory)
    f = data.get("findings") or []
    major = [x for x in f if x.get("severity") == "major"]
    warn = major or any(x["type"] in ("decision", "evidence") for x in f)
    data["verdict"] = "FAIL" if any(x["type"] in ("decision", "evidence") for x in major) else ("WARN" if warn else "PASS")
    data["reason"] = "; ".join(f"[{x['type']}/{x['severity']}] {x['text']}" for x in f)[:400] or data.get("reason", "")
    return data


def run_judge(reqs, rows, results, trace_dir: Path, extra_random: int = 0) -> dict:
    llm = LLM("evaluator", os.environ.get("RUN_ID", "eval"), usage_path=REPO / "code/.cache/usage_evaluator.jsonl")
    pick = []
    for r in reqs:
        v, iss, steps, info = results[r["case_id"]]
        if v != "PASS" or str(info.get("mode", "")).startswith("fallback") or any("self-consistency" in i for i in iss):
            pick.append(r["case_id"])
    rest = [r["case_id"] for r in reqs if r["case_id"] not in pick and r["case_id"] in rows]
    random.Random(7).shuffle(rest)
    pick += rest[:extra_random]
    by = {r["case_id"]: r for r in reqs}
    out = {}
    for cid in pick:
        if cid not in rows:
            continue
        try:
            out[cid] = judge_case(llm, by[cid], rows[cid], trace_dir)
        except Exception as e:  # noqa: BLE001
            if type(e).__name__ in ("BudgetExceeded", "AuthFailure"):
                print(f"judge stopped: {e}")
                break
            out[cid] = {"verdict": "WARN", "reason": f"judge error {type(e).__name__}"}
    return out
