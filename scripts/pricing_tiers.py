"""Translate upstream token ranges into the runtime pricing fields."""

from __future__ import annotations

import math
from typing import Any


# Runtime tiers are `<field>_above_<N>_tokens`, applied when prompt_tokens > N.
TIERED_THRESHOLD_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
    "output_cost_per_reasoning_token",
)


def normalize_tiered_pricing(model: str, row: dict[str, Any]) -> dict[str, Any]:
    """Lower input-length `tiered_pricing` arrays to runtime-readable fields.

    The runtime ignores the array, so a row that only ships its rates there
    would bill as unpriced. The tier starting at 0 fills absent base rates;
    later tiers fill absent thresholds at their lower bound. Explicit scalar
    rates and thresholds win, and non-token tiers (no `range`) are left alone.
    """
    tiers = row.get("tiered_pricing")
    if not isinstance(tiers, list) or not any(
        isinstance(tier, dict) and "range" in tier for tier in tiers
    ):
        return row
    bounds: list[tuple[int, float]] = []
    for tier in tiers:
        token_range = tier.get("range") if isinstance(tier, dict) else None
        if (
            not isinstance(token_range, list)
            or len(token_range) != 2
            or any(
                isinstance(bound, bool)
                or not isinstance(bound, (int, float))
                or not math.isfinite(bound)
                for bound in token_range
            )
            or token_range[0] < 0
            or token_range[1] <= token_range[0]
            or int(token_range[0]) != token_range[0]
        ):
            raise SystemExit(f"{model!r}.tiered_pricing has an invalid token range")
        bounds.append((int(token_range[0]), token_range[1]))
    order = sorted(range(len(tiers)), key=lambda index: bounds[index][0])
    if bounds[order[0]][0] != 0 or any(
        bounds[current][1] != bounds[following][0]
        for current, following in zip(order, order[1:])
    ):
        raise SystemExit(
            f"{model!r}.tiered_pricing token ranges must start at 0 and be contiguous"
        )
    converted = dict(row)
    for field, value in tiers[order[0]].items():
        if field != "range":
            converted.setdefault(field, value)
    for index in order[1:]:
        lower = bounds[index][0]
        threshold = f"{lower // 1000}k" if lower % 1000 == 0 else str(lower)
        for field in TIERED_THRESHOLD_FIELDS:
            if field in tiers[index]:
                converted.setdefault(f"{field}_above_{threshold}_tokens", tiers[index][field])
    return converted
