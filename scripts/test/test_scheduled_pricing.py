#!/usr/bin/env python3
"""Tests for announced price changes in the pricing synchronizer."""

from __future__ import annotations

import pathlib
import sys
import unittest
from datetime import date


SCRIPTS = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import sync_litellm_pricing as sync  # noqa: E402

CATALOG = sync.load_json(SCRIPTS.parent / "config" / "model_prices_extended.json")
EFFECTIVE_AT = "2027-01-01T08:00:00Z"


def priced_row(*steps: object, **fields: object) -> dict:
    return {"litellm_provider": "test", "scheduled_pricing": list(steps), **fields}


class ScheduledPricingTests(unittest.TestCase):
    def test_accepts_prices_removals_and_offsets(self) -> None:
        row = priced_row(
            {"effective_at": EFFECTIVE_AT, "source": "https://example.com", "output_cost_per_second_4k": 0.4},
            {"effective_at": "2027-02-01T00:00:00-08:00", "input_cost_per_token": None},
            {
                "effective_at": EFFECTIVE_AT,
                "search_context_cost_per_query": {"search_context_size_low": 0.01},
            },
        )
        sync.validate_entries({"model": row}, 1)
        sync.validate_entries({"model": {"litellm_provider": "test"}}, 1)

    def test_fractional_instants_and_offset_ranges(self) -> None:
        for timestamp, valid in (
            ("2027-01-01T08:00:00Z", True),
            ("2027-01-01T08:00:00.125Z", True),
            ("2027-01-01T08:00:00.123456789-05:30", True),
            ("2027-01-01T08:00:00+23:59", True),
            ("2027-01-01T08:00:00+01:60", False),
            ("2027-01-01T08:00:00-00:99", False),
            ("2027-01-01T08:00:00+24:00", False),
            ("2027-01-01T08:00:00.Z", False),
        ):
            with self.subTest(timestamp=timestamp):
                row = priced_row({"effective_at": timestamp, "input_cost_per_token": 1.0})
                if valid:
                    sync.validate_entries({"model": row}, 1)
                    self.assertEqual(row["scheduled_pricing"][0]["effective_at"], timestamp)
                else:
                    with self.assertRaisesRegex(SystemExit, "effective_at"):
                        sync.validate_entries({"model": row}, 1)

    def test_rejects_malformed_schedules(self) -> None:
        def step(**fields: object) -> dict:
            return {"effective_at": EFFECTIVE_AT, "input_cost_per_token": 1.0, **fields}

        for row, message in (
            ({"litellm_provider": "test", "scheduled_pricing": {}}, "must be an array"),
            ({"litellm_provider": "test", "scheduled_pricing": None}, "must be an array"),
            (priced_row("2027"), "must be an object"),
            (priced_row({"input_cost_per_token": 1.0}), "effective_at"),
            (priced_row(step(effective_at="2027-01-01")), "effective_at"),
            (priced_row(step(effective_at="2027-01-01T00:00:00")), "effective_at"),
            (priced_row(step(effective_at="2027-02-30T00:00:00Z")), "effective_at"),
            (priced_row(step(source=1)), "source"),
            (priced_row({"effective_at": EFFECTIVE_AT, "source": "x"}), "at least one price"),
            (priced_row(step(input_cost_per_token=-1.0)), "non-negative"),
            (priced_row(step(input_cost_per_token=True)), "non-negative"),
            (priced_row(step(input_cost_per_tokne=1.0)), "unsupported"),
            (priced_row(step(tiered_pricing=[])), "unsupported"),
            (priced_row(step(search_context_cost_per_query={"huge": 1.0})), "non-negative"),
        ):
            with self.subTest(row=row), self.assertRaisesRegex(SystemExit, message):
                sync.validate_entries({"model": row}, 1)

    def test_rejects_a_step_that_peak_windows_would_override(self) -> None:
        row = priced_row(
            {"effective_at": EFFECTIVE_AT, "input_cost_per_token": 1.0},
            time_of_use_pricing=CATALOG["deepseek-v4-flash"]["time_of_use_pricing"],
        )
        with self.assertRaisesRegex(SystemExit, "time_of_use_pricing"):
            sync.validate_entries({"model": row}, 1)

    def test_local_overrides_keep_the_upstream_schedule(self) -> None:
        model = "gemini/gemini-3.7-flash"
        source = {key: {"litellm_provider": "test"} for key in sync.OFFICIAL_OVERRIDE_PATCHES}
        schedule = CATALOG[model]["scheduled_pricing"]
        source[model]["scheduled_pricing"] = schedule
        overlay = {model: {"litellm_provider": "gemini"}}

        for as_of_date in (date(2026, 12, 31), date(2027, 1, 2)):
            row = sync.apply_official_overrides(source, overlay, as_of_date)[model]
            self.assertEqual(row["scheduled_pricing"], schedule)
            self.assertEqual(row["input_cost_per_token"], 0.00000075)
        self.assertNotIn("scheduled_pricing", overlay[model])

    def test_every_direct_gemini_flash_row_schedules_the_standard_rates(self) -> None:
        for version in ("3.6", "3.7", "3.8"):
            for prefix in ("", "gemini/", "vertex_ai/"):
                model = f"{prefix}gemini-{version}-flash"
                with self.subTest(model=model):
                    (step,) = CATALOG[model]["scheduled_pricing"]
                    self.assertEqual(step["effective_at"], EFFECTIVE_AT)
                    self.assertEqual(step["input_cost_per_token"], 0.0000015)
                    self.assertEqual(step["output_cost_per_token"], 0.0000075)
                    self.assertEqual(step["cache_read_input_token_cost"], 0.00000015)


if __name__ == "__main__":
    unittest.main()
