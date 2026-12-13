"""Anthropic client wrapper: structured JSON output, prompt caching, on-disk response cache,
usage ledger and a hard cost cap that aborts the run.

Credentials: the SDK resolves ANTHROPIC_API_KEY (optionally from a repo-root .env loaded with
python-dotenv) or the `ant auth login` profile, and refreshes profile tokens itself. This module
never reads, prints or stores credentials.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from .data import REPO

CODE = REPO / "code"
CACHE = CODE / ".cache"
RESP_CACHE = CACHE / "responses"
LEDGER = CACHE / "ledger.jsonl"
PRICES = json.loads((CODE / "config/prices.json").read_text())
BUDGET = json.loads((CODE / "config/budget.json").read_text())

_lock = threading.Lock()
_client = None


class BudgetExceeded(RuntimeError):
    pass


class AuthFailure(RuntimeError):
    pass


def _get_client():
    global _client
    if _client is None:
        try:
            from dotenv import load_dotenv
            load_dotenv(REPO / ".env", override=False)
        except ImportError:
            pass
        import anthropic
        _client = anthropic.Anthropic(max_retries=4)
    return _client


def price(model: str, u: dict) -> float:
    p = PRICES[model]
    inp = u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
    long_ = "long_context_threshold" in p and inp > p["long_context_threshold"]
    pi, po = (p["long_input"], p["long_output"]) if long_ else (p["input"], p["output"])
    return (u.get("input_tokens", 0) * pi + u.get("cache_read_input_tokens", 0) * p["cache_read"]
            + u.get("cache_creation_input_tokens", 0) * p["cache_write"] + u.get("output_tokens", 0) * po) / 1e6


def ledger_totals() -> dict:
    tot = {}
    if LEDGER.exists():
        for l in LEDGER.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                tot[r["label"]] = tot.get(r["label"], 0) + r.get("cost_usd", 0)
    return tot


def _note_progress(msg: str):
    p = REPO / "PROGRESS.md"
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(f"\n- **{datetime.now().isoformat(timespec='seconds')} {msg}**\n")


def _strip_images_for_key(obj):
    """Cache key: hash image payloads instead of embedding them."""
    if isinstance(obj, dict):
        if obj.get("type") == "base64" and "data" in obj:
            return {"type": "base64", "sha": hashlib.sha256(obj["data"].encode()).hexdigest()}
        return {k: _strip_images_for_key(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_images_for_key(x) for x in obj]
    return obj


class LLM:
    """One instance per run. `label` selects the budget cap (dev | full_run | evaluator)."""

    def __init__(self, label: str, run_id: str, usage_path: Path | None = None):
        self.label, self.run_id = label, run_id
        self.cap = float(BUDGET[label])
        self.usage_path = usage_path
        RESP_CACHE.mkdir(parents=True, exist_ok=True)

    def spent(self) -> tuple[float, float]:
        t = ledger_totals()
        return t.get(self.label, 0.0), sum(t.values())

    def _record(self, rec: dict):
        rec.update(label=self.label, run_id=self.run_id, ts=time.time())
        line = json.dumps(rec) + "\n"
        with _lock:
            with open(LEDGER, "a", encoding="utf-8") as fh:
                fh.write(line)
            if self.usage_path:
                with open(self.usage_path, "a", encoding="utf-8") as fh:
                    fh.write(line)

    def call(self, *, purpose: str, model: str, system: str, messages: list, schema: dict,
             max_tokens: int = 4000, effort: str = "low", case_id: str = "", sample: int = 0) -> tuple[dict, dict]:
        body = {"model": model, "system": system, "messages": messages, "schema": schema,
                "max_tokens": max_tokens, "effort": effort}
        if sample:
            body["sample"] = sample  # independent draw for self-consistency (cache key only; not sent)
        key = hashlib.sha256(json.dumps(_strip_images_for_key(body), sort_keys=True).encode()).hexdigest()
        cpath = RESP_CACHE / f"{key}.json"
        # NO_DISK_CACHE=1: every call goes to the API (clean from-scratch run); responses are still written so the
        # run can be replayed later at $0. API-side prompt caching of the system prompt stays on (cost design).
        if cpath.exists() and os.environ.get("NO_DISK_CACHE") != "1":
            cached = json.loads(cpath.read_text(encoding="utf-8"))
            meta = {**cached["usage"], "model": model, "purpose": purpose, "cache_hit": 1, "cost_usd": 0.0,
                    "orig_cost_usd": cached.get("cost_usd", 0), "case_id": case_id}
            self._record(meta)
            return cached["data"], meta
        # hard budget guard (pessimistic estimate: input chars/3 tokens + half of max_tokens)
        est_in = len(json.dumps(_strip_images_for_key(body))) / 3 + 1600 * sum(
            1 for m in messages for b in (m["content"] if isinstance(m["content"], list) else []) if b.get("type") == "image")
        est = price(model, {"input_tokens": est_in, "output_tokens": max_tokens * 0.5})
        lab, tot = self.spent()
        grp = sum(v for k, v in ledger_totals().items() if k in BUDGET.get("overnight_labels", []))
        if self.label in BUDGET.get("overnight_labels", []) and grp + est > BUDGET.get("overnight_total", 1e9):
            raise BudgetExceeded(f"overnight group (dev+full_run) spent ${grp:.4f} (+est ${est:.4f}) cap ${BUDGET['overnight_total']}")
        if lab + est > self.cap or tot + est > BUDGET["total_ceiling"]:
            raise BudgetExceeded(f"{self.label} spent ${lab:.4f} (+est ${est:.4f}) cap ${self.cap}; total ${tot:.4f}")
        import anthropic
        client = _get_client()
        kwargs = dict(
            model=model, max_tokens=max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            output_config={"format": {"type": "json_schema", "schema": schema}, "effort": effort},
        )
        try:
            resp = client.messages.create(**kwargs)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            _note_progress(f"AUTH FAILURE ({type(e).__name__}) during {purpose} {case_id}: run aborted; re-run `ant auth login`")
            raise AuthFailure(str(type(e).__name__)) from None
        u = resp.usage
        usage = {"input_tokens": u.input_tokens or 0, "output_tokens": u.output_tokens or 0,
                 "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
                 "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0}
        cost = price(model, usage)
        meta = {**usage, "model": model, "purpose": purpose, "cache_hit": 0, "cost_usd": cost,
                "stop_reason": resp.stop_reason, "case_id": case_id}
        self._record(meta)
        if resp.stop_reason == "refusal":
            raise RuntimeError("model refusal")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise RuntimeError(f"no text block (stop_reason={resp.stop_reason})")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"invalid JSON from model (stop_reason={resp.stop_reason}): {e}") from None
        cpath.write_text(json.dumps({"data": data, "usage": usage, "cost_usd": cost}, ensure_ascii=False), encoding="utf-8")
        return data, meta
