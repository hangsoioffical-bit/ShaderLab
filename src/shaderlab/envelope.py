"""Compact, size-bounded response envelope shared by the CLI, MCP and Python API.

Keys (stable, short on purpose):
  v        schema version            tool     tool name
  op       persisted operation id    status   "ok" (tool ran) | "error" (tool could not run)
  verdict  tool-specific outcome, e.g. pass / mismatch / compile_error
  summary  one sentence             obs      measured facts (decision-relevant)
  heur     heuristic interpretations, explicitly NOT proven facts
  conf     confidence / uncertainty basis where meaningful
  ev       evidence ids (runs, hypotheses)   art   artifact ids
  lim      known limitations of this result  next  suggested next tool calls
  detail   (standard, full) diagnosis + essential evidence
  raw      (full) raw structured record or references
  trunc    present when the response was shortened to fit its byte budget

The byte budget is a hard guarantee: ``fit`` always returns an envelope whose
compact JSON encoding is at most ``budget`` bytes (for any budget >= MIN_BUDGET).
"""

from __future__ import annotations

import json
from typing import Any

SCHEMA = "shaderlab/1"
MODES = ("compact", "standard", "full")
MIN_BUDGET = 512

SUMMARY_CHARS = 400
TEXT_ITEM_CHARS = 400
MAX_TEXT_ITEMS = 8
MAX_EVIDENCE = 32


def dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=str)


def size(obj: Any) -> int:
    return len(dumps(obj).encode())


def _clip(text: Any, n: int) -> str:
    s = str(text)
    return s if len(s) <= n else s[: max(0, n - 12)] + f"...[+{len(s) - max(0, n - 12)}]"


def _clip_list(items: list | None, n_items: int, n_chars: int) -> list | None:
    if not items:
        return None
    out = [_clip(x, n_chars) for x in items[:n_items]]
    if len(items) > n_items:
        out.append(f"...[+{len(items) - n_items} items]")
    return out


def build(
    tool: str,
    *,
    mode: str,
    budget: int,
    status: str = "ok",
    summary: str,
    op_id: str | None = None,
    verdict: str | None = None,
    obs: dict | None = None,
    heuristics: list[str] | None = None,
    confidence: dict | None = None,
    evidence: list[str] | None = None,
    artifacts: dict | None = None,
    limitations: list[str] | None = None,
    next_actions: list[str] | None = None,
    detail: dict | None = None,
    raw: Any = None,
    error: dict | None = None,
) -> dict:
    env: dict[str, Any] = {"v": SCHEMA, "tool": tool}
    if op_id:
        env["op"] = _clip(op_id, 80)
    env["status"] = status
    if verdict:
        env["verdict"] = _clip(verdict, 40)
    env["summary"] = _clip(summary, SUMMARY_CHARS)
    if error:
        env["error"] = {k: (_clip(v, TEXT_ITEM_CHARS) if isinstance(v, str) else v) for k, v in list(error.items())[:6]}
    if obs:
        env["obs"] = obs
    if heuristics:
        env["heur"] = _clip_list(heuristics, MAX_TEXT_ITEMS, TEXT_ITEM_CHARS)
    if confidence:
        env["conf"] = confidence
    if evidence:
        env["ev"] = _clip_list(evidence, MAX_EVIDENCE, 80)
    if artifacts:
        env["art"] = artifacts
    if limitations:
        env["lim"] = _clip_list(limitations, MAX_TEXT_ITEMS, TEXT_ITEM_CHARS)
    if next_actions:
        env["next"] = _clip_list(next_actions, MAX_TEXT_ITEMS, 120)
    if mode in ("standard", "full") and detail:
        env["detail"] = detail
    if mode == "full" and raw is not None:
        env["raw"] = raw
    return fit(env, budget)


_STAGES = ((32, 2000), (16, 600), (8, 240), (4, 120), (2, 80), (1, 60))


def fit(env: dict, budget: int) -> dict:
    """Shrink ``env`` until its JSON encoding is at most ``budget`` bytes."""
    budget = max(budget, MIN_BUDGET)
    if size(env) <= budget:
        return env
    env["trunc"] = True
    # 1. Large payloads first: raw and detail are dropped if shrinking is not enough; obs is kept as long as possible.
    for key in ("raw", "detail", "obs"):
        if key not in env:
            continue
        for max_items, max_chars in _STAGES:
            env[key] = _shrink(env[key], max_items, max_chars)
            if size(env) <= budget:
                return env
        if key != "obs":
            env.pop(key)
            if size(env) <= budget:
                return env
    # 2. Secondary lists and maps.
    for key in ("conf", "art", "heur", "lim", "next", "ev"):
        if key not in env:
            continue
        for max_items, max_chars in _STAGES[2:]:
            env[key] = _shrink(env[key], max_items, max_chars)
            if size(env) <= budget:
                return env
    env["obs"] = {"note": "observations dropped to fit response budget; use get_run / get_artifact"}
    if size(env) <= budget:
        return env
    # 3. Minimal envelope: identity, status, verdict, a clipped summary and error. Always fits.
    minimal: dict[str, Any] = {"v": SCHEMA, "tool": _clip(env.get("tool", ""), 40)}
    if env.get("op"):
        minimal["op"] = _clip(env["op"], 60)
    minimal["status"] = env.get("status", "ok")
    if env.get("verdict"):
        minimal["verdict"] = _clip(env["verdict"], 40)
    minimal["summary"] = ""
    if isinstance(env.get("error"), dict):
        minimal["error"] = {"code": _clip(env["error"].get("code", ""), 40),
                            "message": _clip(env["error"].get("message", ""), 160)}
    minimal["trunc"] = True
    room = budget - size(minimal) - 8
    minimal["summary"] = _clip(env.get("summary", ""), max(0, room // 4))  # <= 4 bytes per char in UTF-8
    if size(minimal) > budget:  # pathological: drop the error message too
        minimal.pop("error", None)
        minimal["summary"] = _clip(minimal["summary"], 60)
    return minimal


def _shrink(value: Any, max_items: int, max_chars: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_chars else value[:max_chars] + f"...[+{len(value) - max_chars} chars]"
    if isinstance(value, list):
        head = [_shrink(v, max_items, max_chars) for v in value[:max_items]]
        if len(value) > max_items:
            head.append(f"...[+{len(value) - max_items} items]")
        return head
    if isinstance(value, dict):
        items = list(value.items())
        keep = max(max_items, 8)
        out = {_shrink(str(k), max_items, min(max_chars, 60)): _shrink(v, max_items, max_chars) for k, v in items[:keep]}
        if len(items) > keep:
            out["..."] = f"+{len(items) - keep} keys"
        return out
    return value
