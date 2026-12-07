"""Running totals of Gemini usage, printed at the end of each run.

The Gemini API is paid from prepaid credits, so the run log reports how many
calls, tokens and Google searches each run used; together with the AI Studio
billing page that shows what a run costs.
"""

from __future__ import annotations

from collections import Counter

_TOKEN_FIELDS = (
    ("input", "prompt_token_count"),
    ("output", "candidates_token_count"),
    ("thinking", "thoughts_token_count"),
    ("tool input", "tool_use_prompt_token_count"),
)

_totals: Counter = Counter()


def record(response) -> None:
    """Add one Gemini response's token counts and Google searches to the totals."""
    _totals["calls"] += 1
    meta = getattr(response, "usage_metadata", None)
    for label, attr in _TOKEN_FIELDS:
        _totals[label] += (getattr(meta, attr, None) or 0) if meta is not None else 0
    try:
        grounding = response.candidates[0].grounding_metadata
        _totals["google searches"] += len(getattr(grounding, "web_search_queries", None) or [])
    except (AttributeError, IndexError, TypeError):
        pass


def summary() -> str:
    tokens = ", ".join(f"{_totals[label]:,} {label}" for label, _ in _TOKEN_FIELDS)
    return (f"Gemini usage: {_totals['calls']} call(s), {_totals['google searches']} "
            f"Google search(es); tokens: {tokens}.")


def reset() -> None:
    _totals.clear()
