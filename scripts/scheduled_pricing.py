"""Validate announced price changes and keep them on locally overridden rows."""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any


# Mirrors `PRICE_KEY` in src/core/pricing/scheduled.rs.
PRICE_KEY = re.compile(
    r"(input_cost_per_((audio_|image_|video_)?token|character|image|pixel|query|request|second"
    r"|text_message|audio_per_second|video_per_second(_above_\d+s_interval)?)"
    r"|output_cost_per_((audio_|image_|video_|reasoning_)?token|character|image(_\d+(\.\d+)?K?)?"
    r"|pixel|second(_\d+[pk])?|video|video_per_second|billable_unit)"
    r"|cache_read_input_(audio_|image_|video_)?token_cost"
    r"|explicit_cache_read_input_token_cost"
    r"|cache_creation_input_(audio_|image_|video_)?token_cost(_above_1hr|_above_12hr)?"
    r"|annotation_cost_per_page|citation_cost_per_token|code_interpreter_cost_per_session"
    r"|google_maps_grounding_cost_per_query|ocr_cost_per_credit|ocr_cost_per_page|cost_per_second"
    r"|browser_open_cost_per_request|cost_per_additional_result"
    r")(_above_\d+k?_tokens)?(_(priority|flex|ultrafast|balanced|batches|decisions))?",
    re.ASCII,
)
EFFECTIVE_AT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)",
    re.ASCII,
)
SEARCH_BLOCKS = ("search_context_cost_per_query", "web_search_tool_cost_per_query")
SEARCH_SIZES = frozenset(f"search_context_size_{size}" for size in ("low", "medium", "high"))
PEAK_RATE_FIELDS = frozenset(
    ("input_cost_per_token", "output_cost_per_token", "cache_read_input_token_cost")
)


def _is_rate(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _is_instant(value: Any) -> bool:
    if not isinstance(value, str) or not EFFECTIVE_AT.fullmatch(value):
        return False
    try:
        # The regex checks fractions and offsets. Older Python versions
        # only accept specific fractional lengths, so parse the calendar part.
        datetime.fromisoformat(value[:19])
    except ValueError:
        return False
    return True


def validate_scheduled_pricing(model: str, row: dict[str, Any]) -> None:
    """Reject a schedule the runtime could not apply exactly."""
    if "scheduled_pricing" not in row:
        return
    steps = row["scheduled_pricing"]
    if not isinstance(steps, list):
        raise SystemExit(f"{model!r}.scheduled_pricing must be an array")
    for index, step in enumerate(steps):
        name = f"{model!r}.scheduled_pricing[{index}]"
        if not isinstance(step, dict):
            raise SystemExit(f"{name} must be an object")
        if not _is_instant(step.get("effective_at")):
            raise SystemExit(f"{name}.effective_at must be a timestamp with Z or a UTC offset")
        if "source" in step and not isinstance(step["source"], str):
            raise SystemExit(f"{name}.source must be a string")
        prices = {key: step[key] for key in step.keys() - {"effective_at", "source"}}
        if not prices:
            raise SystemExit(f"{name} must change at least one price")
        for key, price in prices.items():
            if key in SEARCH_BLOCKS:
                valid = (
                    isinstance(price, dict)
                    and bool(price)
                    and price.keys() <= SEARCH_SIZES
                    and all(map(_is_rate, price.values()))
                )
            elif PRICE_KEY.fullmatch(key):
                valid = _is_rate(price)
            else:
                raise SystemExit(f"{name} has unsupported field {key}")
            if not valid and price is not None:
                raise SystemExit(f"{name}.{key} must be a non-negative price or null")
        if "time_of_use_pricing" in row and prices.keys() & PEAK_RATE_FIELDS:
            raise SystemExit(f"{name} cannot change a rate covered by time_of_use_pricing")


def keep_upstream_schedules(
    overlay: dict[str, dict[str, Any]], source: dict[str, dict[str, Any]]
) -> None:
    """Carry upstream's announced price changes onto rows a local override shadows."""
    for model, row in overlay.items():
        upstream = source.get(model, {})
        if "scheduled_pricing" in upstream:
            overlay[model] = {**row, "scheduled_pricing": upstream["scheduled_pricing"]}
