"""Optional LLM plan refinement, constrained to the deterministic plan.

The LLM may reorder or drop specialists that keyword routing already selected;
it can never add a capability the deterministic planner did not grant. That keeps
permissions and auditability independent of model output.
"""
from __future__ import annotations

import json
import logging

from app.agents.registry import AGENTS
from app.core.config import settings

logger = logging.getLogger(__name__)

_MAX_STEPS = 5

SYSTEM_PROMPT = (
    "You plan multi-step work for an enterprise assistant. "
    "Choose which of the allowed specialists to run and in what order. "
    "Reply with a JSON array of agent ids only, at most five. "
    "Never invent an id that is not in the list."
)


def _parse_ids(text: str, allowed: set[str]) -> list[str] | None:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end <= start:
        return None
    try:
        raw = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(raw, list):
        return None
    ids: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        agent_id = item.strip().lower()
        if agent_id in allowed and agent_id not in ids:
            ids.append(agent_id)
    return ids or None


def refine_plan(request: str, baseline: list[dict]) -> list[str] | None:
    """Return an LLM-chosen subset/order of the baseline agents, or None.

    Disabled by default (AGENT_LLM_PLANNING). Any error falls back to the
    deterministic plan instead of failing the execution.
    """
    if not settings.agent_llm_planning or not baseline:
        return None
    try:
        from app.services.llm import ChatMessageData, get_llm_provider, llm_available
    except Exception:  # pragma: no cover - defensive import
        return None
    if not llm_available():
        return None
    allowed = {step["agent_id"] for step in baseline}
    catalog = "\n".join(
        f"- {agent.agent_id}: {agent.description}"
        for agent in AGENTS
        if agent.agent_id in allowed
    )
    try:
        result = get_llm_provider().chat(
            [
                ChatMessageData(role="system", content=SYSTEM_PROMPT),
                ChatMessageData(role="user", content=f"Allowed specialists:\n{catalog}\n\nRequest: {request}"),
            ],
            temperature=0,
            max_tokens=200,
        )
    except Exception as exc:  # noqa: BLE001 - planning is best-effort
        logger.warning("llm plan refinement failed, using deterministic plan: %s", exc)
        return None
    ids = _parse_ids(result.text or "", allowed)
    if not ids:
        return None
    if "verification" in allowed and "verification" not in ids:
        ids.append("verification")
    return ids[:_MAX_STEPS]
