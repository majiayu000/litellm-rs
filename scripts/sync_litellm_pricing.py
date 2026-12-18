#!/usr/bin/env python3
"""Refresh the embedded LiteLLM pricing catalog.

The gateway default pricing source embeds config/model_prices_extended.json.
This script imports LiteLLM's model_prices_and_context_window.json format
directly, validates the fields this crate relies on, and writes the bundled
catalog used at runtime.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from model_catalog_authority import build_catalog_authority


DEFAULT_SOURCE_COMMIT = "a5fef4b4e68963640c3062d464509129ec8863c6"
DEFAULT_SOURCE_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/"
    f"{DEFAULT_SOURCE_COMMIT}/model_prices_and_context_window.json"
)
DEFAULT_OUTPUT = Path("config/model_prices_extended.json")
DEFAULT_CATALOG_DECISIONS = Path("config/model_catalog_decisions.json")
DEFAULT_CATALOG_AUTHORITY = Path("config/model_catalog_authority.json")
DEFAULT_MIN_MODELS = 2500
TOKEN_LIMIT_FIELDS = ("max_tokens", "max_input_tokens", "max_output_tokens")
SOURCE_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SOURCE_URL_PATTERN = re.compile(
    r"^https://raw\.githubusercontent\.com/BerriAI/litellm/"
    r"(?P<commit>[0-9a-f]{40})/model_prices_and_context_window\.json$"
)
NON_MODEL_KEYS = frozenset(("_metadata", "fallback_generalizations", "sample_spec"))
# Upstream names a moving alias (`claude-opus-latest`) with `{"alias_of": "<model>"}`.
ALIAS_FIELD = "alias_of"

MISTRAL_SOURCE = "https://docs.mistral.ai/inference/pricing"
COHERE_SOURCE = "https://docs.cohere.com/changelog/command-gets-refreshed"
GEMINI_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"
OPENAI_MODEL_SOURCE_BASE = "https://developers.openai.com/api/docs/models"
OPENAI_SOURCE = f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.5-pro"
OPENAI_REALTIME_2_SOURCE = f"{OPENAI_MODEL_SOURCE_BASE}/gpt-realtime-2"
XAI_SOURCE = "https://docs.x.ai/developers/pricing"
OPENAI_GPT56_LIMITS = {"max_input_tokens": 1_050_000, "max_output_tokens": 128_000, "max_tokens": 128_000}
OPENAI_REALTIME2_LIMITS = {"max_input_tokens": 128_000, "max_output_tokens": 32_000, "max_tokens": 32_000}
GPT_PRO_TIER_FIELDS = (
    "input_cost_per_token_above_272k_tokens",
    "output_cost_per_token_above_272k_tokens",
    "cache_read_input_token_cost_above_272k_tokens",
)
GEMINI_BATCH_RATES = {
    "input_cost_per_token_batches": 0.000000375,
    "output_cost_per_token_batches": 0.000001875,
    "cache_read_input_token_cost_batches": 0.0000000375,
}
GEMINI_PROMO_VALID_THROUGH = date(2026, 12, 31)
GEMINI_PROMO_MODELS = frozenset(
    (
        "gemini-3.6-flash",
        "gemini-3.7-flash",
        "gemini-3.8-flash",
        "gemini/gemini-3.6-flash",
        "gemini/gemini-3.7-flash",
        "gemini/gemini-3.8-flash",
    )
)
# Ark model pricing documents paid embeddings; these legacy rows lack a
# verified current USD rate. Missing prices are intentional, not free service.
OFFICIAL_OVERRIDE_REMOVALS = {
    "doubao-embedding": ("input_cost_per_token", "output_cost_per_token"),
    "doubao-embedding-large": ("input_cost_per_token", "output_cost_per_token"),
    "doubao-embedding-large-text-240915": ("input_cost_per_token", "output_cost_per_token"),
    "doubao-embedding-large-text-250515": ("input_cost_per_token", "output_cost_per_token"),
    "doubao-embedding-text-240715": ("input_cost_per_token", "output_cost_per_token"),
    "gpt-5.5-pro": GPT_PRO_TIER_FIELDS,
    "gpt-5.5-pro-2026-04-23": GPT_PRO_TIER_FIELDS,
}
FORBIDDEN_PRICING_FIELDS = OFFICIAL_OVERRIDE_REMOVALS

# These rows intentionally override upstream or compatibility-overlay values
# when an official first-party source is newer or more expressive. Keep this
# mapping narrow: upstream remains authoritative for every unlisted field/row.
OFFICIAL_OVERRIDE_PATCHES: dict[str, dict[str, Any]] = {
    "doubao-embedding": {},
    "doubao-embedding-large": {},
    "doubao-embedding-large-text-240915": {},
    "doubao-embedding-large-text-250515": {},
    "doubao-embedding-text-240715": {},
    "mistral-small-2603": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "cache_read_input_token_cost": 0.000000015,
        "source": MISTRAL_SOURCE,
    },
    "mistral-small-4": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "cache_read_input_token_cost": 0.000000015,
        "source": MISTRAL_SOURCE,
    },
    "mistral-small-latest": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "cache_read_input_token_cost": 0.000000015,
        "source": MISTRAL_SOURCE,
    },
    "mistral/mistral-small-2603": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "cache_read_input_token_cost": 0.000000015,
        "source": MISTRAL_SOURCE,
    },
    "mistral/mistral-small-latest": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "cache_read_input_token_cost": 0.000000015,
        "source": MISTRAL_SOURCE,
    },
    "command-r-08-2024": {
        "input_cost_per_token": 0.00000015,
        "output_cost_per_token": 0.00000060,
        "source": COHERE_SOURCE,
    },
    "command-r-plus-08-2024": {
        "input_cost_per_token": 0.0000025,
        "output_cost_per_token": 0.000010,
        "source": COHERE_SOURCE,
    },
    "gemini-3.6-flash": {
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
        **GEMINI_BATCH_RATES,
        "pricing_valid_through": "2026-12-31",
        "source": GEMINI_SOURCE,
    },
    "gemini-3.7-flash": {
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
        **GEMINI_BATCH_RATES,
        "pricing_valid_through": "2026-12-31",
        "source": GEMINI_SOURCE,
    },
    "gemini/gemini-3.6-flash": {
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
        **GEMINI_BATCH_RATES,
        "pricing_valid_through": "2026-12-31",
        "source": GEMINI_SOURCE,
    },
    "gemini/gemini-3.7-flash": {
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
        **GEMINI_BATCH_RATES,
        "pricing_valid_through": "2026-12-31",
        "source": GEMINI_SOURCE,
    },
    "gpt-5.5-pro": {
        "input_cost_per_token": 0.000030,
        "output_cost_per_token": 0.000180,
        "cache_read_input_token_cost": 0.000030,
        "source": OPENAI_SOURCE,
    },
    "gpt-5.5-pro-2026-04-23": {
        "input_cost_per_token": 0.000030,
        "output_cost_per_token": 0.000180,
        "cache_read_input_token_cost": 0.000030,
        "source": OPENAI_SOURCE,
    },
    "gpt-realtime-2": {
        "cache_read_input_audio_token_cost": 0.0000004,
        "input_cost_per_token": 0.000004,
        "output_cost_per_token": 0.000024,
        **OPENAI_REALTIME2_LIMITS,
        "source": OPENAI_REALTIME_2_SOURCE,
    },
    "gpt-realtime-2.1": {**OPENAI_REALTIME2_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-realtime-2.1"},
    "gpt-realtime-2.1-mini": {**OPENAI_REALTIME2_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-realtime-2.1-mini"},
    "gpt-5.6": {**OPENAI_GPT56_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.6-sol"},
    "gpt-5.6-sol": {**OPENAI_GPT56_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.6-sol"},
    "gpt-5.6-terra": {**OPENAI_GPT56_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.6-terra"},
    "gpt-5.6-luna": {**OPENAI_GPT56_LIMITS,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.6-luna"},
    "gpt-5.6-cyber": {**OPENAI_GPT56_LIMITS, "max_input_tokens": 400_000,
        "supported_endpoints": ["/v1/chat/completions", "/v1/batch", "/v1/responses"],
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/gpt-5.6-cyber"},
    # Both runtime tier consumers use `prompt_tokens > threshold`. The raw
    # 199999 threshold therefore encodes xAI's documented inclusive >=200k
    # boundary; the upstream 200k fields remain for source-schema fidelity.
    "xai/grok-4.5": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000003,
        "input_cost_per_token_above_199999_tokens": 0.000004,
        "output_cost_per_token_above_199999_tokens": 0.000012,
        "cache_read_input_token_cost_above_199999_tokens": 0.0000006,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.0000006,
        "source": XAI_SOURCE,
    },
    "xai/grok-4.5-latest": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000003,
        "input_cost_per_token_above_199999_tokens": 0.000004,
        "output_cost_per_token_above_199999_tokens": 0.000012,
        "cache_read_input_token_cost_above_199999_tokens": 0.0000006,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.0000006,
        "source": XAI_SOURCE,
    },
    "xai/grok-4.6": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000005,
        "input_cost_per_token_above_199999_tokens": 0.000004,
        "output_cost_per_token_above_199999_tokens": 0.000012,
        "cache_read_input_token_cost_above_199999_tokens": 0.000001,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.000001,
        "source": XAI_SOURCE,
    },
}
# Runtime lookup prefers the longest matching key, so a bare `grok-4.6`
# request prices from the `-latest` alias once upstream lists it.
OFFICIAL_OVERRIDE_PATCHES["xai/grok-4.6-latest"] = {
    **OFFICIAL_OVERRIDE_PATCHES["xai/grok-4.6"],
}

# Fail the update if official exact-ID, cache, or tier coverage disappears.
# This prevents a source-format change from silently degrading to scalar rates.
# Official model cards reviewed 2026-10-01. Keep provider-scoped fields intact.
for model in ("gpt-6-astra", "gpt-6-sol", "gpt-6.1-sol", "gpt-6-luna"):
    OFFICIAL_OVERRIDE_PATCHES[model] = {
        "max_input_tokens": 1_050_000,
        "source": f"{OPENAI_MODEL_SOURCE_BASE}/{model}",
    }
OFFICIAL_OVERRIDE_PATCHES["gemini/gemini-3.8-flash"] = {
    **OFFICIAL_OVERRIDE_PATCHES["gemini/gemini-3.7-flash"],
}
OFFICIAL_OVERRIDE_PATCHES["xai/grok-4.7"] = {
    **OFFICIAL_OVERRIDE_PATCHES["xai/grok-4.6"],
    "source": "https://docs.x.ai/developers/models/grok-4.7",
}
# The native DeepSeek Flash IDs now serve V4.1 Flash. Preserve the runtime's
# existing off-peak base / peak-window representation instead of upstream's
# peak base / off_peak_pricing representation, which the runtime does not read.
# deepseek-chat/reasoner retired on 2026-07-24; their historical overlay
# must not receive current Flash fields. https://api-docs.deepseek.com/updates/
for model in ("deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
    for key in (model, f"deepseek/{model}"):
        OFFICIAL_OVERRIDE_PATCHES[key] = {
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.00000060,
            "cache_read_input_token_cost": 0.000000003,
            "input_cost_per_token_cache_hit": 0.000000003,
            "max_input_tokens": 1_048_576,
            "max_output_tokens": 393_216,
            "max_tokens": 1_048_576,
            "pricing_status": "official_off_peak_rate_checked_2026_10_01",
            "supports_vision": True,
            "time_of_use_pricing": {
                "timezone": "UTC",
                "peak_windows": [
                    {"weekdays": [1, 2, 3, 4, 5], "start_hour": 1, "end_hour": 4},
                    {"weekdays": [1, 2, 3, 4, 5], "start_hour": 6, "end_hour": 10},
                ],
                "peak_rates": {
                    "input_cost_per_token": 0.00000030,
                    "output_cost_per_token": 0.00000120,
                    "cache_read_input_token_cost": 0.000000006,
                },
            },
            "source": "https://api-docs.deepseek.com/quick_start/pricing",
        }
        OFFICIAL_OVERRIDE_REMOVALS[key] = ("off_peak_pricing",)

for key in ("deepseek-v4-pro", "deepseek/deepseek-v4-pro"):
    OFFICIAL_OVERRIDE_PATCHES.setdefault(key, {}).update({
        "pricing_status": "official_off_peak_rate_checked_2026_10_01",
        "max_input_tokens": 1_048_576,
        "max_output_tokens": 393_216,
        "max_tokens": 1_048_576,
        "supports_vision": False,
    })

# First-party Claude >=4.6 inference geo pricing. These are pricing identities,
# not additions to the callable model catalog. Preserve independent fast rates.
# https://platform.claude.com/docs/en/manage-claude/data-residency
ANTHROPIC_GEO_PRICING_MODELS = (
    "claude-opus-4-6", "claude-opus-4-6-20260205",
    "claude-opus-4-7", "claude-opus-4-7-20260416", "claude-opus-4-8",
    "claude-sonnet-4-6", "claude-fable-5", "claude-fable-5-1",
    "claude-opus-5", "claude-opus-5-5", "claude-sonnet-5", "claude-sonnet-5-5",
)

# Canonical first-party cache/tool rates, verified against official pricing.
# https://platform.claude.com/docs/en/about-claude/pricing
for model, short_write, long_write in (
    ("claude-haiku-4-5-20251001", 0.00000125, 0.000002),
    ("claude-sonnet-4-6", 0.00000375, 0.000006),
    ("claude-opus-4-6", 0.00000625, 0.000010),
    ("claude-opus-4-7", 0.00000625, 0.000010),
    ("claude-opus-4-8", 0.00000625, 0.000010),
):
    OFFICIAL_OVERRIDE_PATCHES.setdefault(model, {}).update({
        "cache_creation_input_token_cost": short_write,
        "cache_creation_input_token_cost_above_1hr": long_write,
        "search_context_cost_per_query": {
            "search_context_size_low": 0.01,
            "search_context_size_medium": 0.01,
            "search_context_size_high": 0.01,
        },
    })

OFFICIAL_PRICING_CONTRACTS: dict[str, dict[str, Any]] = {
    "claude-fable-5": {
        "input_cost_per_token": 0.000010,
        "output_cost_per_token": 0.000050,
        "cache_read_input_token_cost": 0.000001,
        "cache_creation_input_token_cost": 0.0000125,
        "cache_creation_input_token_cost_above_1hr": 0.000020,
    },
    "claude-opus-5": {
        "input_cost_per_token": 0.000005,
        "output_cost_per_token": 0.000025,
        "cache_read_input_token_cost": 0.0000005,
        "cache_creation_input_token_cost": 0.00000625,
        "cache_creation_input_token_cost_above_1hr": 0.000010,
    },
    "claude-sonnet-5": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000010,
        "cache_read_input_token_cost": 0.0000002,
        "cache_creation_input_token_cost": 0.0000025,
        "cache_creation_input_token_cost_above_1hr": 0.000004,
    },
    "gemini/gemini-3.6-flash": {
        "litellm_provider": "gemini",
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
    },
    "gemini/gemini-3.7-flash": {
        "litellm_provider": "gemini",
        "input_cost_per_token": 0.00000075,
        "output_cost_per_token": 0.00000375,
        "cache_read_input_token_cost": 0.000000075,
    },
    "xai/grok-4.5": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000003,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.0000006,
    },
    "xai/grok-4.5-latest": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000003,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.0000006,
    },
    "xai/grok-4.6": {
        "input_cost_per_token": 0.000002,
        "output_cost_per_token": 0.000006,
        "cache_read_input_token_cost": 0.0000005,
        "input_cost_per_token_above_200k_tokens": 0.000004,
        "output_cost_per_token_above_200k_tokens": 0.000012,
        "cache_read_input_token_cost_above_200k_tokens": 0.000001,
    },
    "deepseek-v4-flash": {
        "input_cost_per_token": 0.00000022,
        "output_cost_per_token": 0.00000066,
        "cache_read_input_token_cost": 0.000000007,
    },
    "deepseek/deepseek-v4-flash": {
        "input_cost_per_token": 0.00000022,
        "output_cost_per_token": 0.00000066,
        "cache_read_input_token_cost": 0.000000007,
    },
}
for model, patch in OFFICIAL_OVERRIDE_PATCHES.items():
    OFFICIAL_PRICING_CONTRACTS.setdefault(model, {}).update(patch)


def is_metadata_key(key: str) -> bool:
    return key in NON_MODEL_KEYS


def validate_control_block(key: str, value: Any) -> None:
    if not isinstance(value, dict):
        raise SystemExit(f"control block {key!r} must be a JSON object")


def is_alias_entry(value: Any) -> bool:
    return isinstance(value, dict) and ALIAS_FIELD in value


def validate_alias_entry(key: str, value: dict[str, Any], data: dict[str, Any]) -> None:
    target = value[ALIAS_FIELD]
    if set(value) != {ALIAS_FIELD} or not isinstance(target, str) or not target:
        raise SystemExit(f"alias entry {key!r} must contain only a string {ALIAS_FIELD}")
    resolved = data.get(target)
    if (
        is_metadata_key(target)
        or not isinstance(resolved, dict)
        or is_alias_entry(resolved)
    ):
        raise SystemExit(
            f"alias entry {key!r} points at {target!r}, which is not a priced model"
        )


def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def parse_json(payload: str, source: str) -> dict[str, Any]:
    try:
        data = json.loads(payload, object_pairs_hook=reject_duplicate_keys)
    except (json.JSONDecodeError, ValueError) as error:
        raise SystemExit(f"failed to parse {source}: {error}") from error
    if not isinstance(data, dict):
        raise SystemExit(f"{source} must be a JSON object")
    return data


def load_json(path: Path) -> dict[str, Any]:
    try:
        payload = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SystemExit(f"failed to read {path}: {error}") from error
    return parse_json(payload, str(path))


def validate_source_identity(source_url: str, source_commit: str) -> None:
    if not SOURCE_COMMIT_PATTERN.fullmatch(source_commit):
        raise SystemExit("source commit must be a full 40-character lowercase Git SHA")
    match = SOURCE_URL_PATTERN.fullmatch(source_url)
    if match is None:
        raise SystemExit("source URL must be an immutable raw GitHub URL")
    if match.group("commit") != source_commit:
        raise SystemExit("source URL commit does not match --source-commit")


def load_catalog_source_identity(path: Path) -> tuple[str, str]:
    """Load and validate the immutable upstream identity recorded by a catalog."""
    catalog = load_json(path)
    metadata = catalog.get("_metadata")
    if not isinstance(metadata, dict):
        raise SystemExit(f"{path} is missing object _metadata")
    source_url = metadata.get("source_url")
    source_commit = metadata.get("source_commit")
    if not isinstance(source_url, str) or not isinstance(source_commit, str):
        raise SystemExit(f"{path} is missing string source_url/source_commit metadata")
    validate_source_identity(source_url, source_commit)
    return source_url, source_commit


def load_url(url: str) -> tuple[dict[str, Any], str]:
    try:
        with urlopen(url, timeout=30) as response:
            payload_bytes = response.read()
    except (OSError, URLError) as error:
        raise SystemExit(f"failed to fetch {url}: {error}") from error
    try:
        payload = payload_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SystemExit(f"failed to decode {url} as UTF-8: {error}") from error
    return parse_json(payload, f"pricing source {url}"), hashlib.sha256(payload_bytes).hexdigest()


def model_entries(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if is_metadata_key(key):
            validate_control_block(key, value)
            continue
        if is_alias_entry(value):
            # Carries no price or provider of its own, and moves with upstream; the
            # catalog lists the dated model it points at.
            validate_alias_entry(key, value, data)
            continue
        if not isinstance(value, dict):
            raise SystemExit(f"pricing entry {key!r} must be a JSON object")
        entries[key] = value
    return entries


def validate_entries(entries: dict[str, dict[str, Any]], min_models: int) -> None:
    if len(entries) < min_models:
        raise SystemExit(
            f"pricing catalog has {len(entries)} model entries; expected at least {min_models}"
        )

    for key, entry in entries.items():
        provider = entry.get("litellm_provider")
        if not isinstance(provider, str) or not provider:
            raise SystemExit(f"pricing entry {key!r} is missing litellm_provider")

        for field in TOKEN_LIMIT_FIELDS:
            value = entry.get(field)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SystemExit(f"{key!r}.{field} must be a JSON number")
            if not math.isfinite(value) or value < 0 or int(value) != value:
                raise SystemExit(f"{key!r}.{field} must be a non-negative integer")
            if value > 2**32 - 1:
                raise SystemExit(f"{key!r}.{field} exceeds u32::MAX")

        for field, value in entry.items():
            is_token_cost = (
                "cost_per_token" in field
                or field.endswith("_token_cost")
                or "_token_cost_" in field
            )
            if not is_token_cost:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise SystemExit(f"{key!r}.{field} must be a finite non-negative number")

        time_of_use = entry.get("time_of_use_pricing")
        if time_of_use is not None:
            validate_time_of_use_pricing(key, entry, time_of_use)


def validate_time_of_use_pricing(
    model: str, entry: dict[str, Any], time_of_use: Any
) -> None:
    if not isinstance(time_of_use, dict):
        raise SystemExit(f"{model!r}.time_of_use_pricing must be a JSON object")
    if time_of_use.get("timezone") != "UTC":
        raise SystemExit(f"{model!r}.time_of_use_pricing.timezone must be 'UTC'")
    windows = time_of_use.get("peak_windows")
    if not isinstance(windows, list) or not windows:
        raise SystemExit(f"{model!r}.time_of_use_pricing.peak_windows must be non-empty")
    for index, window in enumerate(windows):
        if not isinstance(window, dict):
            raise SystemExit(f"{model!r}.time_of_use_pricing.peak_windows[{index}] must be an object")
        weekdays = window.get("weekdays")
        start_hour = window.get("start_hour")
        end_hour = window.get("end_hour")
        if (
            not isinstance(weekdays, list)
            or not weekdays
            or any(isinstance(day, bool) or not isinstance(day, int) or day < 1 or day > 7 for day in weekdays)
        ):
            raise SystemExit(
                f"{model!r}.time_of_use_pricing.peak_windows[{index}].weekdays must use 1..7"
            )
        if (
            isinstance(start_hour, bool)
            or isinstance(end_hour, bool)
            or not isinstance(start_hour, int)
            or not isinstance(end_hour, int)
            or start_hour < 0
            or end_hour > 24
            or start_hour >= end_hour
        ):
            raise SystemExit(
                f"{model!r}.time_of_use_pricing.peak_windows[{index}] has invalid hours"
            )

    peak_rates = time_of_use.get("peak_rates")
    if not isinstance(peak_rates, dict):
        raise SystemExit(f"{model!r}.time_of_use_pricing.peak_rates must be an object")
    required_rates = [
        "input_cost_per_token",
        "output_cost_per_token",
        "cache_read_input_token_cost",
    ]
    for field in required_rates:
        value = peak_rates.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise SystemExit(
                f"{model!r}.time_of_use_pricing.peak_rates.{field} must be a finite non-negative number"
            )


def validate_contract_entry(
    model: str, entry: dict[str, Any], contract: dict[str, Any]
) -> None:
    for field, expected in contract.items():
        if field not in entry:
            raise SystemExit(f"official pricing contract {model!r} is missing {field}")
        if entry[field] != expected:
            raise SystemExit(
                f"official pricing contract {model!r}.{field} expected {expected!r}, "
                f"found {entry[field]!r}"
            )


def validate_official_contracts(
    entries: dict[str, dict[str, Any]], as_of_date: date | None = None
) -> None:
    as_of_date = as_of_date or datetime.now(timezone.utc).date()
    for model, contract in OFFICIAL_PRICING_CONTRACTS.items():
        entry = entries.get(model)
        if entry is None:
            raise SystemExit(f"official pricing contract is missing exact model ID {model!r}")
        if model not in GEMINI_PROMO_MODELS or as_of_date <= GEMINI_PROMO_VALID_THROUGH:
            validate_contract_entry(model, entry, contract)
        validate_forbidden_fields(model, entry)

    for model in ("deepseek-v4-flash", "deepseek/deepseek-v4-flash"):
        if "time_of_use_pricing" not in entries[model]:
            raise SystemExit(f"official pricing contract {model!r} is missing time_of_use_pricing")


def validate_forbidden_fields(model: str, entry: dict[str, Any]) -> None:
    for field in FORBIDDEN_PRICING_FIELDS.get(model, ()):
        if field in entry:
            raise SystemExit(f"official pricing contract {model!r} contains forbidden field {field}")


def load_overlay_entries(paths: list[Path]) -> dict[str, dict[str, Any]]:
    overlay: dict[str, dict[str, Any]] = {}
    for path in paths:
        if not path.exists():
            raise SystemExit(f"declared overlay file {path} does not exist")
        data = load_json(path)
        for key in NON_MODEL_KEYS & data.keys():
            validate_control_block(key, data[key])
        metadata = data.get("_metadata", {})
        if not isinstance(metadata, dict):
            raise SystemExit(f"_metadata in {path} must be a JSON object")
        overlay_keys = metadata.get("compatibility_overlay_keys")
        if overlay_keys is not None:
            if not isinstance(overlay_keys, list) or not all(
                isinstance(key, str) for key in overlay_keys
            ):
                raise SystemExit(
                    f"_metadata.compatibility_overlay_keys in {path} must be a string list"
                )
            key_filter = set(overlay_keys)
            if len(key_filter) != len(overlay_keys):
                raise SystemExit(
                    f"_metadata.compatibility_overlay_keys in {path} contains duplicates"
                )
            missing_keys = sorted(key_filter - set(data))
            if missing_keys:
                raise SystemExit(
                    f"overlay file {path} is missing declared keys: {', '.join(missing_keys)}"
                )
        else:
            key_filter = None
        for key, value in data.items():
            if is_metadata_key(key):
                continue
            if key_filter is not None and key not in key_filter:
                continue
            if not isinstance(value, dict):
                raise SystemExit(f"overlay entry {key!r} in {path} must be a JSON object")
            overlay[key] = value
    return overlay


def apply_official_overrides(
    source_entries: dict[str, dict[str, Any]],
    overlay_entries: dict[str, dict[str, Any]],
    as_of_date: date | None = None,
) -> dict[str, dict[str, Any]]:
    as_of_date = as_of_date or datetime.now(timezone.utc).date()
    patched = {model: dict(entry) for model, entry in overlay_entries.items()}
    for model, patch in OFFICIAL_OVERRIDE_PATCHES.items():
        promo_expired = (
            model in GEMINI_PROMO_MODELS and as_of_date > GEMINI_PROMO_VALID_THROUGH
        )
        overlay = patched.get(model)
        overlay_has_promo_signature = overlay is not None and all(
            overlay.get(field) == expected for field, expected in patch.items()
        )
        # Removal-only overrides must retain fresh non-pricing source metadata.
        original = (
            overlay if overlay is not None and patch else source_entries.get(model, overlay)
        )
        if promo_expired and overlay_has_promo_signature:
            original = source_entries.get(model)
        if original is None:
            raise SystemExit(
                f"official override target {model!r} is missing from source and compatibility overlay"
            )
        entry = dict(original)
        for field in OFFICIAL_OVERRIDE_REMOVALS.get(model, ()):
            entry.pop(field, None)
        if promo_expired and overlay_has_promo_signature:
            entry.pop("pricing_valid_through", None)
        elif not promo_expired:
            entry.update(patch)
        patched[model] = entry
    for model in ANTHROPIC_GEO_PRICING_MODELS:
        original = patched.get(model, source_entries.get(model))
        if original is None:
            continue
        entry = dict(original)
        entry["provider_specific_entry"] = {
            **entry.get("provider_specific_entry", {}), "us": 1.1,
        }
        patched[model] = entry
    return patched


def normalize_off_peak_pricing(model: str, row: dict[str, Any]) -> dict[str, Any]:
    """Convert UTC hours and vendor-calendar weekdays to runtime UTC windows."""
    if "off_peak_pricing" not in row:
        return row
    off_peak = row["off_peak_pricing"]
    if not isinstance(off_peak, dict) or "time_of_use_pricing" in row:
        raise SystemExit(f"{model!r} has invalid or conflicting off_peak_pricing")
    fields = ("input_cost_per_token", "output_cost_per_token", "cache_read_input_token_cost")
    # The runtime stores one static UTC week, so only calendars with a fixed,
    # whole-hour offset can be lowered here. Do not silently accept DST zones.
    weekday_offsets = {"UTC": 0, "Asia/Shanghai": 8}
    weekday_timezone = off_peak.get("weekday_timezone", "UTC")
    if (
        set(off_peak) - {*fields, "hours_utc", "windows", "weekday_timezone"}
        or not isinstance(weekday_timezone, str)
        or weekday_timezone not in weekday_offsets
        or ("hours_utc" in off_peak and "windows" in off_peak)
    ):
        raise SystemExit(f"{model!r}.off_peak_pricing has unsupported rate or schedule fields")
    # Upstream off-peak rates override token tiers; runtime tiers override time-of-use rates.
    if "tiered_pricing" in row or any(
        key.startswith(tuple(f"{field}_above_" for field in fields)) and key.endswith("_tokens")
        for key in row
    ):
        raise SystemExit(f"{model!r}.off_peak_pricing cannot be combined with token tiers")
    for rates in (row, off_peak):
        for field in fields:
            rate = rates.get(field)
            if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0:
                raise SystemExit(f"{model!r}.off_peak_pricing requires a finite non-negative {field} in both rate sets")
    windows = off_peak.get("windows")
    if windows is None:
        windows = [{"hours_utc": off_peak.get("hours_utc"), "weekdays": [
            "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
        ]}]
    if not isinstance(windows, list) or not windows:
        raise SystemExit(f"{model!r}.off_peak_pricing.windows must be a non-empty array")
    day_names = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    off_hours: set[tuple[int, int]] = set()
    for window in windows:
        if not isinstance(window, dict) or set(window) - {"hours_utc", "weekdays"}:
            raise SystemExit(f"{model!r}.off_peak_pricing window has unsupported fields")
        hours = window.get("hours_utc")
        weekdays = window.get("weekdays")
        if not isinstance(weekdays, list) or not weekdays:
            raise SystemExit(f"{model!r}.off_peak_pricing requires supported UTC hour windows and weekday names")
        allowed_days: set[int] = set()
        for day in weekdays:
            if isinstance(day, str) and day in day_names:
                allowed_days.add(day_names.index(day) + 1)
            elif isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 7:
                allowed_days.add(day)
            else:
                raise SystemExit(f"{model!r}.off_peak_pricing weekdays must use names or ISO integers 1..7")
        hour_windows = [hours] if isinstance(hours, str) else hours
        if not isinstance(hour_windows, list) or not hour_windows:
            raise SystemExit(f"{model!r}.off_peak_pricing requires non-empty UTC hour windows")
        for hours in hour_windows:
            match = re.fullmatch(r"([01][0-9]|2[0-3]):00-([01][0-9]|2[0-3]):00", hours) if isinstance(hours, str) else None
            if not match:
                raise SystemExit(f"{model!r}.off_peak_pricing requires supported UTC hour windows")
            start, end = int(match[1]), int(match[2]) or 24
            if start >= end:
                raise SystemExit(f"{model!r}.off_peak_pricing requires split windows for spans across midnight")
            for day in range(1, 8):
                for hour in range(start, end):
                    # hours_utc stays in UTC; only the weekday uses the vendor's
                    # calendar. Friday 16:00 UTC is already Saturday in Shanghai.
                    local_day = (day - 1 + (hour + weekday_offsets[weekday_timezone]) // 24) % 7 + 1
                    if local_day in allowed_days:
                        off_hours.add((day, hour))
    grouped: dict[tuple[int, int], list[int]] = {}
    for day in range(1, 8):
        hour = 0
        while hour < 24:
            if (day, hour) in off_hours:
                hour += 1
                continue
            start = hour
            while hour < 24 and (day, hour) not in off_hours:
                hour += 1
            grouped.setdefault((start, hour), []).append(day)
    converted = dict(row)
    del converted["off_peak_pricing"]
    converted.update({field: off_peak[field] for field in fields})
    if grouped:
        converted["time_of_use_pricing"] = {
            "timezone": "UTC",
            "peak_windows": [
                {"weekdays": days, "start_hour": start, "end_hour": end}
                for (start, end), days in sorted(grouped.items())
            ],
            "peak_rates": {field: row[field] for field in fields},
        }
    return converted


# Runtime tiers are `<field>_above_<N>_tokens`, applied when prompt_tokens > N.
TIERED_THRESHOLD_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_token_cost",
    "cache_creation_input_token_cost",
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


def render_catalog(
    source_data: dict[str, Any],
    source_entries: dict[str, dict[str, Any]],
    overlay_entries: dict[str, dict[str, Any]],
    source_url: str,
    source_commit: str,
    source_sha256: str,
) -> tuple[dict[str, Any], int]:
    overlay_override_count = len(set(source_entries) & set(overlay_entries))
    overlay_add_count = len(set(overlay_entries) - set(source_entries))
    data: dict[str, Any] = {
        "_metadata": {
            "source": "LiteLLM model_prices_and_context_window.json",
            "source_repo": "https://github.com/BerriAI/litellm",
            "source_url": source_url,
            "source_commit": source_commit,
            "source_sha256": source_sha256,
            "generated_by": "scripts/sync_litellm_pricing.py",
            "upstream_model_count": len(source_entries),
            "compatibility_overlay_count": len(overlay_entries),
            "compatibility_overlay_override_count": overlay_override_count,
            "compatibility_overlay_add_count": overlay_add_count,
            "compatibility_overlay_keys": sorted(overlay_entries),
        }
    }

    for key, value in source_data.items():
        if is_metadata_key(key) or is_alias_entry(value):
            continue
        data[key] = value

    for key in sorted(overlay_entries):
        data[key] = overlay_entries[key]

    data["_metadata"]["total_model_count"] = len(source_entries) + overlay_add_count
    return data, len(overlay_entries)


def prune_retired_unreviewed_decisions(
    pricing_entries: dict[str, dict[str, Any]], decisions: dict[str, Any]
) -> dict[str, Any]:
    """Drop absent pending rows while retaining every maintainer-reviewed decision."""
    if not isinstance(decisions, dict) or not isinstance(decisions.get("entries"), list):
        return decisions
    identities = {(row.get("litellm_provider"), key) for key, row in pricing_entries.items()}
    retained = []
    for entry in decisions["entries"]:
        if (
            isinstance(entry, dict)
            and entry.get("decision") == "unreviewed"
            and isinstance(entry.get("provider"), str)
            and isinstance(entry.get("pricing_key"), str)
            and (entry["provider"], entry["pricing_key"]) not in identities
        ):
            continue
        retained.append(entry)
    result = dict(decisions)
    result["entries"] = retained
    return copy.deepcopy(result)


def add_unreviewed_decisions(
    pricing_entries: dict[str, dict[str, Any]],
    decisions: dict[str, Any],
    source_url: str,
    source_commit: str,
    source_sha256: str,
    as_of_date: date,
) -> dict[str, Any]:
    """Record new pricing identities without modifying existing review decisions.

    The authority builder remains responsible for validating the result. Stale
    reviewed decisions still require explicit review rather than silent removal.
    """
    if not isinstance(decisions, dict):
        return decisions
    entries = decisions.get("entries")
    sources = decisions.get("sources")
    if not isinstance(entries, list) or not isinstance(sources, dict):
        return decisions
    if any(not isinstance(entry, dict) for entry in entries):
        return decisions
    # Leave malformed identities to the normal authority validation below.
    if any(
        not isinstance(entry.get("provider"), str)
        or not isinstance(entry.get("pricing_key"), str)
        for entry in entries
    ):
        return decisions
    known = {(entry["provider"], entry["pricing_key"]) for entry in entries}
    missing = [
        (row.get("litellm_provider"), key)
        for key, row in sorted(pricing_entries.items())
        if (row.get("litellm_provider"), key) not in known
    ]
    if not missing:
        return decisions
    result = copy.deepcopy(decisions)
    source_id = f"upstream-pricing-{source_commit}"
    source = {
        "kind": "runtime_pricing_row_pending_provider_review",
        "location": source_url,
        "reviewed_on": as_of_date.isoformat(),
        "revision": source_commit,
        "sha256": source_sha256,
    }
    existing_source = sources.get(source_id)
    if source_id in sources:
        # A prior import of this commit must retain its original observation date.
        source["reviewed_on"] = (
            existing_source.get("reviewed_on")
            if isinstance(existing_source, dict)
            else None
        )
        if existing_source != source:
            raise SystemExit(f"conflicting pricing evidence source {source_id!r}")
    result["sources"][source_id] = source
    result["entries"].extend(
        {
            "provider": provider,
            "pricing_key": key,
            "decision": "unreviewed",
            "evidence_sources": [source_id],
        }
        for provider, key in missing
    )
    return result


def write_catalog(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as temporary:
            temporary_path = temporary.name
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    except OSError as error:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
        raise SystemExit(f"failed to atomically write {path}: {error}") from error


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-url")
    parser.add_argument("--source-commit")
    parser.add_argument(
        "--source-catalog",
        type=Path,
        help="derive the immutable source identity from committed catalog metadata",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--catalog-decisions", type=Path, default=DEFAULT_CATALOG_DECISIONS
    )
    parser.add_argument(
        "--catalog-authority-output", type=Path, default=DEFAULT_CATALOG_AUTHORITY
    )
    parser.add_argument(
        "--overlay-file",
        action="append",
        type=Path,
        default=[],
        help=(
            "existing LiteLLM-format catalog whose local-only rows should be "
            "preserved as compatibility overlay"
        ),
    )
    parser.add_argument("--min-models", type=int, default=DEFAULT_MIN_MODELS)
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate and compare without writing the output file",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    as_of_date = datetime.now(timezone.utc).date()
    if args.source_catalog is not None:
        if not args.check:
            raise SystemExit("--source-catalog requires --check")
        if args.source_url is not None or args.source_commit is not None:
            raise SystemExit(
                "--source-catalog cannot be combined with --source-url/--source-commit"
            )
        source_url, source_commit = load_catalog_source_identity(args.source_catalog)
    elif args.source_url is None and args.source_commit is None:
        if args.check:
            raise SystemExit(
                "--check requires --source-catalog or an explicit source URL/commit"
            )
        source_url, source_commit = DEFAULT_SOURCE_URL, DEFAULT_SOURCE_COMMIT
    elif args.source_url is None or args.source_commit is None:
        raise SystemExit("--source-url and --source-commit must be provided together")
    else:
        source_url, source_commit = args.source_url, args.source_commit

    validate_source_identity(source_url, source_commit)
    source_data, source_sha256 = load_url(source_url)
    source_entries = model_entries(source_data)
    validate_entries(source_entries, args.min_models)
    overlay_paths = args.overlay_file or ([args.output] if args.output.exists() else [])
    overlay_entries = apply_official_overrides(
        source_entries, load_overlay_entries(overlay_paths), as_of_date
    )
    data, overlay_count = render_catalog(
        source_data,
        source_entries,
        overlay_entries,
        source_url,
        source_commit,
        source_sha256,
    )
    for model, row in model_entries(data).items():
        data[model] = normalize_tiered_pricing(model, normalize_off_peak_pricing(model, row))
    merged_entries = model_entries(data)
    validate_entries(merged_entries, args.min_models)
    validate_official_contracts(merged_entries, as_of_date)
    decisions = load_json(args.catalog_decisions)
    if not args.check:
        decisions = prune_retired_unreviewed_decisions(merged_entries, decisions)
        upstream_identities = {
            key: row
            for key, row in merged_entries.items()
            if key in source_entries
            and row["litellm_provider"] == source_entries[key]["litellm_provider"]
        }
        decisions = add_unreviewed_decisions(
            upstream_identities, decisions, source_url, source_commit,
            source_sha256, as_of_date,
        )
    catalog_authority = build_catalog_authority(merged_entries, decisions)
    authority_metadata = catalog_authority["_metadata"]
    data["_metadata"].update(
        {
            "catalog_decision_revision": authority_metadata["revision"],
            "catalog_decision_source_sha256": authority_metadata[
                "decision_source_sha256"
            ],
            "catalog_authority_sha256": authority_metadata["classification_sha256"],
            "catalog_authority_entry_count": authority_metadata["total_entry_count"],
            "catalog_authority_enforced_providers": authority_metadata[
                "enforced_providers"
            ],
            "catalog_authority_provider_coverage": authority_metadata[
                "provider_coverage"
            ],
        }
    )

    if args.check:
        if not args.output.exists():
            print(f"{args.output} does not exist", file=sys.stderr)
            return 1
        current = load_json(args.output)
        if current != data:
            print(
                f"{args.output} is out of sync with {source_url}",
                file=sys.stderr,
            )
            return 1
        if not args.catalog_authority_output.exists():
            print(f"{args.catalog_authority_output} does not exist", file=sys.stderr)
            return 1
        current_authority = load_json(args.catalog_authority_output)
        if current_authority != catalog_authority:
            print(
                f"{args.catalog_authority_output} is out of sync with {args.catalog_decisions}",
                file=sys.stderr,
            )
            return 1
    else:
        write_catalog(args.catalog_decisions, decisions)
        write_catalog(args.catalog_authority_output, catalog_authority)
        write_catalog(args.output, data)

    print(
        (
            f"validated {len(source_entries)} upstream LiteLLM pricing entries "
            f"and {overlay_count} local compatibility entries from {source_url}"
            f"; classified {authority_metadata['total_entry_count']} exact pricing rows"
        ),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
