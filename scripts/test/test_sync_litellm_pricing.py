#!/usr/bin/env python3
"""Regression tests for the deterministic LiteLLM pricing synchronizer."""

from __future__ import annotations

import importlib.util
import json
import math
import pathlib
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_litellm_pricing.py"
CATALOG_PATH = REPO_ROOT / "config" / "model_prices_extended.json"
CATALOG_DECISIONS_PATH = REPO_ROOT / "config" / "model_catalog_decisions.json"
CATALOG_AUTHORITY_PATH = REPO_ROOT / "config" / "model_catalog_authority.json"
CI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
sys.path.insert(0, str(SCRIPT_PATH.parent))

spec = importlib.util.spec_from_file_location("sync_litellm_pricing", SCRIPT_PATH)
assert spec and spec.loader
sync = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = sync
spec.loader.exec_module(sync)


class SyncPricingTests(unittest.TestCase):
    def test_ark_unknown_prices_do_not_reappear_from_upstream_zero_rows(self) -> None:
        catalog = json.loads(CATALOG_PATH.read_text())
        legacy = {key: dict(row) for key, row in catalog.items() if isinstance(row, dict)}
        keys = ('doubao-embedding', 'doubao-embedding-large', 'doubao-embedding-large-text-240915', 'doubao-embedding-large-text-250515', 'doubao-embedding-text-240715')
        for key in keys:
            legacy[key]["input_cost_per_token"] = 0.0
            legacy[key]["output_cost_per_token"] = 0.0
        refreshed = {key: dict(row) for key, row in legacy.items()}
        for key in keys:
            refreshed[key]["max_input_tokens"] = 8192
            refreshed[key]["output_vector_size"] = 2048
            refreshed[key]["description"] = "updated upstream metadata"
        patched = sync.apply_official_overrides(refreshed, legacy)
        for key in keys:
            self.assertEqual(patched[key]["litellm_provider"], "volcengine")
            self.assertEqual(patched[key]["mode"], "embedding")
            for field in ("max_input_tokens", "output_vector_size", "description"):
                self.assertEqual(patched[key][field], refreshed[key][field])
            for field in ("input_cost_per_token", "output_cost_per_token"):
                self.assertNotIn(field, patched[key])
                self.assertNotIn(field, catalog[key])
        self.assertEqual(sync.apply_official_overrides(refreshed, patched), patched)

    def test_deepseek_pro_qualified_and_bare_limits_match_official_contract(self) -> None:
        catalog = json.loads(CATALOG_PATH.read_text())
        for key in ("deepseek-v4-pro", "deepseek/deepseek-v4-pro"):
            row = catalog[key]
            self.assertEqual(row["max_input_tokens"], 1_048_576)
            self.assertEqual(row["max_output_tokens"], 393_216)
            self.assertFalse(row["supports_vision"])
            self.assertEqual(sync.OFFICIAL_OVERRIDE_PATCHES[key]["max_output_tokens"], 393_216)

    def test_rejects_mutable_or_mismatched_source_identity(self) -> None:
        with self.assertRaisesRegex(SystemExit, "immutable raw GitHub URL"):
            sync.validate_source_identity(
                "https://raw.githubusercontent.com/BerriAI/litellm/staging/model_prices_and_context_window.json",
                "a" * 40,
            )

        with self.assertRaisesRegex(SystemExit, "does not match"):
            sync.validate_source_identity(
                "https://raw.githubusercontent.com/BerriAI/litellm/"
                + "b" * 40
                + "/model_prices_and_context_window.json",
                "a" * 40,
            )

    def test_catalog_source_identity_comes_from_committed_metadata(self) -> None:
        refreshed_commit = "b" * 40
        refreshed_url = (
            "https://raw.githubusercontent.com/BerriAI/litellm/"
            f"{refreshed_commit}/model_prices_and_context_window.json"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            catalog_path = pathlib.Path(temp_dir) / "catalog.json"
            catalog_path.write_text(
                json.dumps(
                    {
                        "_metadata": {
                            "source_commit": refreshed_commit,
                            "source_url": refreshed_url,
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                sync.load_catalog_source_identity(catalog_path),
                (refreshed_url, refreshed_commit),
            )

            catalog_path.write_text(
                json.dumps(
                    {
                        "_metadata": {
                            "source_commit": "a" * 40,
                            "source_url": refreshed_url,
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(SystemExit, "does not match"):
                sync.load_catalog_source_identity(catalog_path)

    def test_check_mode_cannot_silently_use_the_default_source_pin(self) -> None:
        arguments = SimpleNamespace(
            source_catalog=None,
            source_url=None,
            source_commit=None,
            check=True,
        )
        with (
            mock.patch.object(sync, "parse_args", return_value=arguments),
            mock.patch.object(
                sync,
                "load_url",
                side_effect=AssertionError("check attempted a default network source"),
            ),
            self.assertRaisesRegex(SystemExit, "check.*source-catalog"),
        ):
            sync.main()

    def test_load_json_rejects_duplicate_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "duplicate.json"
            path.write_text('{"model": {}, "model": {}}', encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "duplicate JSON key"):
                sync.load_json(path)

    def test_overlay_key_validation_is_fail_closed(self) -> None:
        catalogs = (
            {
                "_metadata": {"compatibility_overlay_keys": ["local", "local"]},
                "local": {},
            },
            {
                "_metadata": {"compatibility_overlay_keys": ["missing"]},
                "local": {},
            },
        )
        for catalog in catalogs:
            with self.subTest(catalog=catalog), tempfile.TemporaryDirectory() as temp_dir:
                path = pathlib.Path(temp_dir) / "overlay.json"
                path.write_text(json.dumps(catalog), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    sync.load_overlay_entries([path])

    def test_missing_declared_overlay_is_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            missing = pathlib.Path(temp_dir) / "missing-overlay.json"
            with self.assertRaisesRegex(SystemExit, "does not exist"):
                sync.load_overlay_entries([missing])

    def test_openrouter_rows_survive_upstream_removal(self) -> None:
        # #1483 kept these reservation estimates after LiteLLM removed them.
        # A freshly generated catalog cannot serve as its own retention oracle.
        fixture = REPO_ROOT / "scripts/test/fixtures/openrouter_reservation_keys.txt"
        required = set(fixture.read_text(encoding="utf-8").splitlines())
        self.assertEqual(len(required), 486)
        overlay = sync.load_overlay_entries([CATALOG_PATH])
        preserved = {
            model: row.copy() for model, row in overlay.items()
            if row["litellm_provider"] == "openrouter"
        }
        self.assertEqual(sorted(required - preserved.keys()), [])

        # Additional upstream rows must not become permanent local overrides.
        new_model = "openrouter/example/upstream-only"
        new_row = {
            "litellm_provider": "openrouter",
            "mode": "chat",
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000002,
        }
        source = {new_model: new_row.copy()}
        refreshed, _ = sync.render_catalog(
            source, source, overlay, sync.DEFAULT_SOURCE_URL,
            sync.DEFAULT_SOURCE_COMMIT, "d" * 64,
        )
        self.assertEqual(refreshed[new_model], new_row)
        self.assertNotIn(new_model, refreshed["_metadata"]["compatibility_overlay_keys"])

        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "refreshed.json"
            path.write_text(json.dumps(refreshed), encoding="utf-8")
            next_overlay = sync.load_overlay_entries([path])

        self.assertNotIn(new_model, next_overlay)
        retired, _ = sync.render_catalog(
            {}, {}, next_overlay, sync.DEFAULT_SOURCE_URL,
            sync.DEFAULT_SOURCE_COMMIT, "e" * 64,
        )
        self.assertEqual({model: retired[model] for model in preserved}, preserved)
        self.assertNotIn(new_model, retired)

    def test_new_output_path_is_not_an_implicit_declared_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output = pathlib.Path(temp_dir) / "new-catalog.json"
            args = SimpleNamespace(
                source_catalog=None,
                source_url="https://example.invalid/catalog.json",
                source_commit="a" * 40,
                output=output,
                catalog_decisions=pathlib.Path(temp_dir) / "decisions.json",
                catalog_authority_output=pathlib.Path(temp_dir) / "authority.json",
                overlay_file=[],
                min_models=1,
                check=False,
            )
            source = {
                "model": {
                    "litellm_provider": "test",
                    "input_cost_per_token": 1.0,
                    "output_cost_per_token": 2.0,
                }
            }
            with (
                mock.patch.object(sync, "parse_args", return_value=args),
                mock.patch.object(sync, "validate_source_identity"),
                mock.patch.object(sync, "load_url", return_value=(source, "d" * 64)),
                mock.patch.object(sync, "load_overlay_entries", return_value={}) as load_overlay,
                mock.patch.object(sync, "apply_official_overrides", return_value={}),
                mock.patch.object(sync, "validate_official_contracts"),
                mock.patch.object(sync, "load_json", return_value={}),
                mock.patch.object(
                    sync,
                    "build_catalog_authority",
                    return_value={
                        "_metadata": {
                            "revision": "test",
                            "decision_source_sha256": "d" * 64,
                            "classification_sha256": "c" * 64,
                            "total_entry_count": 1,
                            "enforced_providers": [],
                            "provider_coverage": {},
                        }
                    },
                ),
                mock.patch.object(sync, "write_catalog"),
            ):
                self.assertEqual(sync.main(), 0)

            load_overlay.assert_called_once_with([])

    def test_only_exact_control_blocks_are_filtered(self) -> None:
        source = {
            "_metadata": {"source": "upstream"},
            "fallback_generalizations": {"foo": "bar"},
            "sample_spec": {"litellm_provider": "sample"},
            "example-real-model": {"litellm_provider": "sample"},
            "model-with-example-suffix": {"litellm_provider": "sample"},
            "real-model": {
                "litellm_provider": "openai",
                "input_cost_per_token": 1.0,
                "output_cost_per_token": 2.0,
            },
        }
        rendered, _ = sync.render_catalog(
            source,
            sync.model_entries(source),
            {},
            "https://example.invalid",
            "a" * 40,
            "d" * 64,
        )
        self.assertNotIn("fallback_generalizations", rendered)
        self.assertNotIn("sample_spec", rendered)
        self.assertIn("example-real-model", rendered)
        self.assertIn("model-with-example-suffix", rendered)
        self.assertIn("real-model", rendered)
        self.assertEqual(rendered["_metadata"]["upstream_model_count"], 3)

    def test_upstream_alias_entries_are_left_out_of_the_catalog(self) -> None:
        source = {
            "real-model": {
                "litellm_provider": "openai",
                "input_cost_per_token": 1.0,
                "output_cost_per_token": 2.0,
            },
            "real-latest": {"alias_of": "real-model"},
        }
        entries = sync.model_entries(source)
        self.assertEqual(list(entries), ["real-model"])
        sync.validate_entries(entries, 1)
        rendered, _ = sync.render_catalog(
            source, entries, {}, "https://example.invalid", "a" * 40, "d" * 64
        )
        self.assertNotIn("real-latest", rendered)
        self.assertEqual(rendered["_metadata"]["upstream_model_count"], 1)

    def test_malformed_alias_entry_is_not_silently_dropped(self) -> None:
        priced = {"litellm_provider": "openai"}
        for source, message in (
            ({"a": priced, "b": {"alias_of": "missing"}}, "not a priced model"),
            ({"a": priced, "b": {"alias_of": "c"}, "c": {"alias_of": "a"}}, "not a priced model"),
            ({"a": priced, "b": {"alias_of": "sample_spec"}, "sample_spec": {}}, "not a priced model"),
            ({"a": priced, "b": {"alias_of": "a", "input_cost_per_token": 1.0}}, "only a string"),
            ({"a": priced, "b": {"alias_of": 7}}, "only a string"),
        ):
            with self.subTest(source=source):
                with self.assertRaisesRegex(SystemExit, message):
                    sync.model_entries(source)

    def test_malformed_control_block_is_not_silently_filtered(self) -> None:
        with self.assertRaisesRegex(SystemExit, "control block.*JSON object"):
            sync.model_entries({"sample_spec": []})

        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "overlay.json"
            path.write_text(
                json.dumps(
                    {
                        "_metadata": {"compatibility_overlay_keys": []},
                        "fallback_generalizations": [],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(SystemExit, "control block.*JSON object"):
                sync.load_overlay_entries([path])

    def test_official_overrides_win_and_are_tracked(self) -> None:
        source = {
            "gpt-5.5-pro": {
                "litellm_provider": "openai",
                "input_cost_per_token": 99.0,
                "output_cost_per_token": 99.0,
            }
        }
        overlay = {
            "gpt-5.5-pro": {
                "litellm_provider": "openai",
                "input_cost_per_token": 0.000030,
                "output_cost_per_token": 0.000180,
            }
        }
        rendered, _ = sync.render_catalog(
            source,
            sync.model_entries(source),
            overlay,
            "https://example.invalid",
            "a" * 40,
            "d" * 64,
        )
        self.assertEqual(rendered["gpt-5.5-pro"]["input_cost_per_token"], 0.000030)
        self.assertEqual(rendered["_metadata"]["compatibility_overlay_keys"], ["gpt-5.5-pro"])
        self.assertEqual(rendered["_metadata"]["source_sha256"], "d" * 64)

    def test_gemini_promo_override_expires_without_overwriting_corrections(self) -> None:
        source = {
            model: {"litellm_provider": "test"}
            for model in sync.OFFICIAL_OVERRIDE_PATCHES
        }
        source["gemini-3.6-flash"] = {
            "litellm_provider": "gemini",
            "input_cost_per_token": 0.0000015,
            "output_cost_per_token": 0.0000075,
            "cache_read_input_token_cost": 0.00000015,
            "input_cost_per_token_batches": 0.00000075,
            "output_cost_per_token_batches": 0.00000375,
            "cache_read_input_token_cost_batches": 0.000000075,
        }
        promotional = {
            "gemini-3.6-flash": {
                "litellm_provider": "gemini",
                **sync.OFFICIAL_OVERRIDE_PATCHES["gemini-3.6-flash"],
            }
        }
        corrected = {
            "gemini-3.6-flash": {
                **promotional["gemini-3.6-flash"],
                "input_cost_per_token": 0.00000125,
            }
        }

        active = sync.apply_official_overrides(
            source, promotional, as_of_date=date(2026, 12, 31)
        )
        expired = sync.apply_official_overrides(
            source, promotional, as_of_date=date(2027, 1, 1)
        )
        preserved = sync.apply_official_overrides(
            source, corrected, as_of_date=date(2027, 1, 1)
        )

        self.assertEqual(active["gemini-3.6-flash"], promotional["gemini-3.6-flash"])
        self.assertEqual(expired["gemini-3.6-flash"], source["gemini-3.6-flash"])
        self.assertEqual(preserved["gemini-3.6-flash"], corrected["gemini-3.6-flash"])
        self.assertEqual(
            active["gemini-3.6-flash"]["input_cost_per_token_batches"], 0.000000375
        )
        self.assertEqual(
            expired["gemini-3.6-flash"]["input_cost_per_token_batches"], 0.00000075
        )

    def test_current_openai_model_cards_override_stale_limits_and_price(self) -> None:
        source = {
            model: {"litellm_provider": "test"}
            for model in sync.OFFICIAL_OVERRIDE_PATCHES
        }
        source["gpt-realtime-2"] = {
            "litellm_provider": "openai",
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.000016,
        }

        patched = sync.apply_official_overrides(source, {})

        self.assertEqual(patched["gpt-realtime-2"]["input_cost_per_token"], 0.000004)
        self.assertEqual(patched["gpt-realtime-2"]["output_cost_per_token"], 0.000024)
        self.assertEqual(
            patched["gpt-realtime-2"]["source"], sync.OPENAI_REALTIME_2_SOURCE
        )
        for model in ["gpt-realtime-2", "gpt-realtime-2.1", "gpt-realtime-2.1-mini"]:
            self.assertEqual(patched[model]["max_input_tokens"], 128_000)
            self.assertEqual(patched[model]["max_output_tokens"], 32_000)
            self.assertEqual(patched[model]["max_tokens"], 32_000)
        for model in ["gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"]:
            self.assertEqual(patched[model]["max_input_tokens"], 1_050_000)
            self.assertEqual(patched[model]["max_output_tokens"], 128_000)
        self.assertEqual(patched["gpt-5.6-cyber"]["max_input_tokens"], 400_000)
        self.assertIn("/v1/batch", patched["gpt-5.6-cyber"]["supported_endpoints"])


class PricingSchemaValidationTests(unittest.TestCase):
    def test_rejects_non_finite_or_negative_costs(self) -> None:
        for bad_value in (math.nan, math.inf, -0.1):
            with self.subTest(value=bad_value):
                with self.assertRaisesRegex(SystemExit, "finite non-negative"):
                    sync.validate_entries(
                        {
                            "bad-model": {
                                "litellm_provider": "test",
                                "input_cost_per_token": bad_value,
                            }
                        },
                        min_models=1,
                    )

    def test_rejects_incomplete_time_of_use_pricing(self) -> None:
        row = {
            "litellm_provider": "deepseek",
            "input_cost_per_token": 0.00000022,
            "output_cost_per_token": 0.00000066,
            "time_of_use_pricing": {
                "timezone": "UTC",
                "peak_windows": [{"weekdays": [1, 2, 3, 4, 5], "start_hour": 1, "end_hour": 4}],
                "peak_rates": {"input_cost_per_token": 0.00000044},
            },
        }
        with self.assertRaisesRegex(SystemExit, "peak_rates.*output_cost_per_token"):
            sync.validate_entries({"deepseek-v4-flash": row}, min_models=1)

    def test_peak_rates_require_runtime_cache_rate_even_without_base_cache_rate(self) -> None:
        row = {
            "litellm_provider": "future-provider",
            "input_cost_per_token": 0.00000022,
            "output_cost_per_token": 0.00000066,
            "time_of_use_pricing": {
                "timezone": "UTC",
                "peak_windows": [
                    {"weekdays": [1, 2, 3, 4, 5], "start_hour": 1, "end_hour": 4}
                ],
                "peak_rates": {
                    "input_cost_per_token": 0.00000044,
                    "output_cost_per_token": 0.00000132,
                },
            },
        }

        with self.assertRaisesRegex(SystemExit, "peak_rates.*cache_read_input_token_cost"):
            sync.validate_entries({"future-model": row}, min_models=1)

    def test_rejects_time_of_use_timezone_unsupported_by_runtime(self) -> None:
        row = {
            "litellm_provider": "test",
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000002,
            "time_of_use_pricing": {
                "timezone": "Asia/Shanghai",
                "peak_windows": [
                    {"weekdays": [1], "start_hour": 1, "end_hour": 4}
                ],
                "peak_rates": {
                    "input_cost_per_token": 0.000002,
                    "output_cost_per_token": 0.000004,
                },
            },
        }

        with self.assertRaisesRegex(SystemExit, "timezone must be 'UTC'"):
            sync.validate_entries({"future-model": row}, min_models=1)

    def test_required_tier_contract_rejects_partial_row(self) -> None:
        with self.assertRaisesRegex(SystemExit, "cache_read_input_token_cost_above_200k_tokens"):
            sync.validate_contract_entry(
                "xai/grok-4.5",
                {
                    "litellm_provider": "xai",
                    "input_cost_per_token": 0.000002,
                    "output_cost_per_token": 0.000006,
                    "cache_read_input_token_cost": 0.0000003,
                    "input_cost_per_token_above_200k_tokens": 0.000004,
                    "output_cost_per_token_above_200k_tokens": 0.000012,
                },
                sync.OFFICIAL_PRICING_CONTRACTS["xai/grok-4.5"],
            )

    def test_forbidden_runtime_fields_fail_contract_validation(self) -> None:
        with self.assertRaisesRegex(SystemExit, "forbidden.*above_272k"):
            sync.validate_forbidden_fields(
                "gpt-5.5-pro",
                {"input_cost_per_token_above_272k_tokens": 0.000060},
            )


class CatalogAuthorityTests(unittest.TestCase):
    def source(self) -> dict[str, object]:
        return {
            "review": {
                "kind": "issue_review",
                "location": "https://github.com/majiayu000/litellm-rs/issues/1241",
                "reviewed_on": "2026-08-28",
                "revision": "test-review-1",
            }
        }

    def decision(
        self,
        provider: str,
        key: str,
        decision: str,
        **fields: object,
    ) -> dict[str, object]:
        return {
            "provider": provider,
            "pricing_key": key,
            "decision": decision,
            "evidence_sources": ["review"],
            **fields,
        }

    def document(self, entries: list[dict[str, object]]) -> dict[str, object]:
        return {
            "schema_version": 1,
            "revision": "test-ledger-1",
            "sources": self.source(),
            "enforced_providers": ["openai", "azure", "azure_ai"],
            "provider_aliases": {
                "openai": [],
                "azure": ["azure-openai"],
                "azure_ai": ["azure-ai", "azureai"],
                "together_ai": ["together"],
            },
            "entries": entries,
        }

    def test_refresh_records_new_rows_without_promoting_or_changing_reviews(self) -> None:
        reviewed = self.decision(
            "openai", "known", "callable", catalog_model_id="known",
            endpoints=["responses"], aliases=[],
        )
        original = self.document([reviewed])
        prices = {
            "known": {"litellm_provider": "openai"},
            "new": {"litellm_provider": "openai"},
        }
        refreshed = sync.add_unreviewed_decisions(
            prices, original, "https://example.test/prices", "a" * 40,
            "b" * 64, date(2026, 10, 3),
        )
        self.assertEqual(original, self.document([reviewed]))
        self.assertEqual(refreshed["entries"][0], reviewed)
        self.assertEqual(refreshed["entries"][1]["decision"], "unreviewed")
        authority = sync.build_catalog_authority(prices, refreshed)
        self.assertEqual(len(authority["entries"]), 2)
        self.assertEqual(
            refreshed,
            sync.add_unreviewed_decisions(
                prices, refreshed, "https://example.test/prices", "a" * 40,
                "b" * 64, date(2026, 10, 4),
            ),
        )

    def test_refresh_keeps_provider_scoped_identity_and_rejects_stale_reviews(self) -> None:
        prices = {"known": {"litellm_provider": "new-provider"}}
        original = self.document([self.decision("old-provider", "known", "unreviewed")])
        refreshed = sync.add_unreviewed_decisions(
            prices, original, "https://example.test/prices", "a" * 40,
            "b" * 64, date(2026, 10, 3),
        )
        self.assertEqual(len(refreshed["entries"]), 2)
        with self.assertRaisesRegex(SystemExit, "stale classification.*old-provider"):
            sync.build_catalog_authority(prices, refreshed)

    def test_main_refresh_and_check_preserve_overlay_identity_and_are_repeatable(self) -> None:
        source = sync.model_entries(sync.load_json(CATALOG_PATH))
        overlay_key = "amazon.nova-2-lite-v1:0"
        original_provider = source[overlay_key]["litellm_provider"]
        source[overlay_key]["litellm_provider"] = "upstream-provider-before-override"
        source["new-upstream-test"] = {
            "litellm_provider": "openai", "mode": "chat",
            "input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = pathlib.Path(temp_dir)
            decisions = directory / "decisions.json"
            decisions.write_bytes(CATALOG_DECISIONS_PATH.read_bytes())
            args = SimpleNamespace(
                source_catalog=None, source_url=sync.DEFAULT_SOURCE_URL,
                source_commit=sync.DEFAULT_SOURCE_COMMIT,
                output=directory / "prices.json", catalog_decisions=decisions,
                catalog_authority_output=directory / "authority.json",
                overlay_file=[CATALOG_PATH], min_models=sync.DEFAULT_MIN_MODELS,
                check=False,
            )
            with (
                mock.patch.object(sync, "parse_args", return_value=args),
                mock.patch.object(sync, "load_url", return_value=(source, "f" * 64)),
            ):
                # Use a fresh evidence identity for this synthetic upstream snapshot.
                args.source_commit = "d" * 40
                args.source_url = sync.DEFAULT_SOURCE_URL.replace(sync.DEFAULT_SOURCE_COMMIT, args.source_commit)
                self.assertEqual(sync.main(), 0)
                first = {path: path.read_bytes() for path in directory.iterdir()}
                self.assertEqual(sync.main(), 0)
                args.check = True
                self.assertEqual(sync.main(), 0)
                self.assertEqual(first, {path: path.read_bytes() for path in directory.iterdir()})
                pending = sync.load_json(decisions)
                pending["entries"] = [
                    row for row in pending["entries"]
                    if row["pricing_key"] != "new-upstream-test"
                ]
                decisions.write_text(json.dumps(pending))
                before_check = {path: path.read_bytes() for path in directory.iterdir()}
                with self.assertRaisesRegex(SystemExit, "missing classification"):
                    sync.main()
                self.assertEqual(before_check, {path: path.read_bytes() for path in directory.iterdir()})
                decisions.write_bytes(first[decisions])
            rows = sync.load_json(decisions)["entries"]
            self.assertEqual(
                [row["provider"] for row in rows if row["pricing_key"] == overlay_key],
                [original_provider],
            )
            new = next(row for row in rows if row["pricing_key"] == "new-upstream-test")
            self.assertEqual(new["decision"], "unreviewed")

    def test_main_refresh_rejects_null_source_without_writing_outputs(self) -> None:
        source_commit = "d" * 40
        source = sync.model_entries(sync.load_json(CATALOG_PATH))
        source["new-upstream-test"] = {
            "litellm_provider": "openai", "mode": "chat",
            "input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = pathlib.Path(temp_dir)
            decisions = directory / "decisions.json"
            document = sync.load_json(CATALOG_DECISIONS_PATH)
            document["sources"][f"upstream-pricing-{source_commit}"] = None
            decisions.write_text(json.dumps(document), encoding="utf-8")
            before = decisions.read_bytes()
            args = SimpleNamespace(
                source_catalog=None,
                source_url=sync.DEFAULT_SOURCE_URL.replace(sync.DEFAULT_SOURCE_COMMIT, source_commit),
                source_commit=source_commit,
                output=directory / "prices.json", catalog_decisions=decisions,
                catalog_authority_output=directory / "authority.json",
                overlay_file=[CATALOG_PATH], min_models=sync.DEFAULT_MIN_MODELS,
                check=False,
            )
            with (
                mock.patch.object(sync, "parse_args", return_value=args),
                mock.patch.object(sync, "load_url", return_value=(source, "f" * 64)),
                self.assertRaisesRegex(SystemExit, "conflicting pricing evidence"),
            ):
                sync.main()
            self.assertEqual(decisions.read_bytes(), before)
            self.assertFalse(args.output.exists())
            self.assertFalse(args.catalog_authority_output.exists())

    def test_refresh_does_not_hide_malformed_or_duplicate_decisions(self) -> None:
        prices = {"known": {"litellm_provider": "other"}, "new": {"litellm_provider": "other"}}
        duplicate = self.decision("other", "known", "unreviewed")
        documents = [
            None, {}, self.document([None]), self.document([{}]),
            self.document([duplicate, duplicate]),
        ]
        for document in documents:
            with self.subTest(document=document):
                refreshed = sync.add_unreviewed_decisions(
                    prices, document, "https://example.test/prices", "a" * 40,
                    "b" * 64, date(2026, 10, 3),
                )
                with self.assertRaises(SystemExit):
                    sync.build_catalog_authority(prices, refreshed)

    def test_refresh_reuses_evidence_without_overwriting_a_conflicting_source(self) -> None:
        prices = {"one": {"litellm_provider": "other"}}
        original = self.document([])
        refreshed = sync.add_unreviewed_decisions(
            prices, original, "https://example.test/prices", "a" * 40,
            "b" * 64, date(2026, 10, 3),
        )
        prices["two"] = {"litellm_provider": "other"}
        again = sync.add_unreviewed_decisions(
            prices, refreshed, "https://example.test/prices", "a" * 40,
            "b" * 64, date(2026, 10, 4),
        )
        self.assertEqual(again["sources"], refreshed["sources"])
        sync.build_catalog_authority(prices, again)
        with self.assertRaisesRegex(SystemExit, "conflicting pricing evidence"):
            sync.add_unreviewed_decisions(
                prices, refreshed, "https://example.test/prices", "a" * 40,
                "c" * 64, date(2026, 10, 4),
            )

    def test_missing_and_duplicate_decisions_fail_closed(self) -> None:
        prices = {
            "known": {"litellm_provider": "other"},
            "second": {"litellm_provider": "other"},
        }
        missing = self.document([self.decision("other", "known", "unreviewed")])
        with self.assertRaisesRegex(SystemExit, "missing classification.*other.*second"):
            sync.build_catalog_authority(prices, missing)

        duplicate = self.document(
            [
                self.decision("other", "known", "unreviewed"),
                self.decision("other", "known", "pricing_only", reason="dimension_variant"),
                self.decision("other", "second", "unreviewed"),
            ]
        )
        with self.assertRaisesRegex(SystemExit, "duplicate classification.*other.*known"):
            sync.build_catalog_authority(prices, duplicate)

    def test_enforced_provider_unreviewed_is_explicit_and_reported(self) -> None:
        prices = {"gpt-test": {"litellm_provider": "openai"}}
        document = self.document(
            [self.decision("openai", "gpt-test", "unreviewed")]
        )
        authority = sync.build_catalog_authority(prices, document)
        self.assertEqual(authority["entries"][0]["decision"], "unreviewed")
        self.assertEqual(
            authority["_metadata"]["provider_coverage"]["openai"],
            {"callable": 0, "pricing_only": 0, "unreviewed": 1},
        )

    def test_provider_aliases_cannot_shadow_entry_providers(self) -> None:
        prices = {
            "gpt-test": {"litellm_provider": "openai"},
            "bedrock-model": {"litellm_provider": "bedrock"},
        }
        entries = [
            self.decision("openai", "gpt-test", "unreviewed"),
            self.decision("bedrock", "bedrock-model", "unreviewed"),
        ]
        collision = self.document(entries)
        collision["provider_aliases"]["openai"] = ["bedrock"]

        with self.assertRaisesRegex(
            SystemExit, "provider alias collision.*bedrock.*canonical provider"
        ):
            sync.build_catalog_authority(prices, collision)

        valid = self.document(entries)
        valid["provider_aliases"]["openai"] = ["openai-compatible"]
        authority = sync.build_catalog_authority(prices, valid)
        self.assertEqual(authority["provider_aliases"]["openai"], ["openai-compatible"])

    def test_callable_and_pricing_only_contracts_are_strict(self) -> None:
        prices = {
            "gpt-test": {"litellm_provider": "openai"},
            "openai/container": {"litellm_provider": "openai"},
        }
        malformed_callable = self.document(
            [
                self.decision(
                    "openai",
                    "gpt-test",
                    "callable",
                    catalog_model_id="gpt-test",
                    endpoints=["invented_endpoint"],
                    capabilities=["chat_completion"],
                    supported_parameters=["messages"],
                    aliases=[],
                ),
                self.decision(
                    "openai",
                    "openai/container",
                    "pricing_only",
                    reason="tool_or_session_charge",
                ),
            ]
        )
        with self.assertRaisesRegex(SystemExit, "callable.*endpoints.*unknown"):
            sync.build_catalog_authority(prices, malformed_callable)

        malformed_pricing = self.document(
            [
                self.decision(
                    "openai",
                    "gpt-test",
                    "callable",
                    catalog_model_id="gpt-test",
                    endpoints=["chat_completions"],
                    capabilities=["chat_completion"],
                    supported_parameters=["messages"],
                    aliases=[],
                ),
                self.decision(
                    "openai",
                    "openai/container",
                    "pricing_only",
                    reason="tool_or_session_charge",
                    capabilities=["chat_completion"],
                ),
            ]
        )
        with self.assertRaisesRegex(SystemExit, "pricing_only.*capabilities"):
            sync.build_catalog_authority(prices, malformed_pricing)

    def test_callable_aliases_are_required_by_the_strict_schema(self) -> None:
        prices = {"gpt-test": {"litellm_provider": "openai"}}
        missing_aliases = self.document(
            [
                self.decision(
                    "openai",
                    "gpt-test",
                    "callable",
                    catalog_model_id="gpt-test",
                )
            ]
        )
        with self.assertRaisesRegex(SystemExit, "aliases.*string list"):
            sync.build_catalog_authority(prices, missing_aliases)

    def test_callable_alias_cannot_repeat_its_own_exact_pricing_key(self) -> None:
        prices = {"gpt-test": {"litellm_provider": "openai"}}
        self_alias = self.document(
            [
                self.decision(
                    "openai",
                    "gpt-test",
                    "callable",
                    catalog_model_id="catalog-only",
                    aliases=["gpt-test"],
                )
            ]
        )
        with self.assertRaisesRegex(SystemExit, "alias.*own exact pricing row"):
            sync.build_catalog_authority(prices, self_alias)

    def test_exact_case_and_native_slash_keys_are_preserved_deterministically(self) -> None:
        prices = {
            "together_ai/BAAI/bge-base-en-v1.5": {
                "litellm_provider": "together_ai"
            },
            "together_ai/baai/bge-base-en-v1.5": {
                "litellm_provider": "together_ai"
            },
        }
        entries = [
            self.decision(
                "together_ai",
                key,
                "callable",
                catalog_model_id=key.removeprefix("together_ai/"),
                endpoints=["embeddings"],
                capabilities=["embeddings"],
                supported_parameters=["input"],
                aliases=[],
            )
            for key in reversed(list(prices))
        ]
        first = sync.build_catalog_authority(prices, self.document(entries))
        second = sync.build_catalog_authority(prices, self.document(list(reversed(entries))))
        self.assertEqual(first, second)
        self.assertEqual(
            [entry["catalog_model_id"] for entry in first["entries"]],
            ["BAAI/bge-base-en-v1.5", "baai/bge-base-en-v1.5"],
        )

    def test_unknown_fields_and_control_keys_fail(self) -> None:
        prices = {"known": {"litellm_provider": "other"}}
        unknown = self.decision("other", "known", "unreviewed", future=True)
        with self.assertRaisesRegex(SystemExit, "unknown fields.*future"):
            sync.build_catalog_authority(prices, self.document([unknown]))

        control = self.decision("other", "_metadata", "unreviewed")
        with self.assertRaisesRegex(SystemExit, "control key"):
            sync.build_catalog_authority(prices, self.document([control]))

    def test_alias_and_canonical_identity_collisions_fail_in_either_order(self) -> None:
        prices = {
            "first": {"litellm_provider": "openai"},
            "second": {"litellm_provider": "openai"},
        }
        entries = [
            self.decision(
                "openai",
                "first",
                "callable",
                catalog_model_id="first",
                aliases=["second"],
            ),
            self.decision(
                "openai",
                "second",
                "callable",
                catalog_model_id="second",
                aliases=[],
            ),
        ]
        for ordered in (entries, list(reversed(entries))):
            with self.subTest(ordered=ordered), self.assertRaisesRegex(
                SystemExit, "collid"
            ):
                sync.build_catalog_authority(prices, self.document(ordered))

    def test_callable_identities_cannot_upgrade_non_callable_exact_ledger_keys(self) -> None:
        for field in ("catalog_model_id", "aliases"):
            for target_decision in ("callable", "pricing_only", "unreviewed"):
                for target_key in ("restricted", "BAAI/restricted-model"):
                    with self.subTest(
                        field=field,
                        target_decision=target_decision,
                        target_key=target_key,
                    ):
                        prices = {
                            "callable-price": {"litellm_provider": "openai"},
                            target_key: {"litellm_provider": "openai"},
                        }
                        callable_fields: dict[str, object] = {
                            "catalog_model_id": "callable-model",
                            "aliases": [],
                        }
                        callable_fields[field] = (
                            [target_key] if field == "aliases" else target_key
                        )
                        target_fields = {
                            "callable": {
                                "catalog_model_id": f"target/{target_key}",
                                "aliases": [],
                            },
                            "pricing_only": {"reason": "non_callable_charge"},
                            "unreviewed": {},
                        }[target_decision]
                        document = self.document(
                            [
                                self.decision(
                                    "openai",
                                    "callable-price",
                                    "callable",
                                    **callable_fields,
                                ),
                                self.decision(
                                    "openai",
                                    target_key,
                                    target_decision,
                                    **target_fields,
                                ),
                            ]
                        )
                        with self.assertRaisesRegex(
                            SystemExit, "callable (?:identity|alias).*different pricing row"
                        ):
                            sync.build_catalog_authority(prices, document)

    def test_callable_identity_ledger_checks_are_provider_and_case_sensitive(self) -> None:
        prices = {
            "source-price": {"litellm_provider": "openai"},
            "restricted": {"litellm_provider": "other"},
            "Restricted": {"litellm_provider": "openai"},
            "callable-target": {"litellm_provider": "openai"},
        }
        document = self.document(
            [
                self.decision(
                    "openai",
                    "source-price",
                    "callable",
                    catalog_model_id="source-price",
                    aliases=["friendly-alias"],
                ),
                self.decision("other", "restricted", "unreviewed"),
                self.decision("openai", "Restricted", "unreviewed"),
                self.decision(
                    "openai",
                    "callable-target",
                    "callable",
                    catalog_model_id="target-model",
                    aliases=[],
                ),
            ]
        )

        authority = sync.build_catalog_authority(prices, document)
        self.assertEqual(len(authority["entries"]), 4)
        source = next(
            entry
            for entry in authority["entries"]
            if entry["pricing_key"] == "source-price"
        )
        self.assertEqual(source["aliases"], ["friendly-alias"])

    def test_repository_ledger_has_reviewed_target_counts_without_inferred_capabilities(self) -> None:
        prices = sync.model_entries(sync.load_json(CATALOG_PATH))
        decisions = sync.load_json(CATALOG_DECISIONS_PATH)
        authority = sync.build_catalog_authority(prices, decisions)

        target_counts = {"callable": 0, "pricing_only": 0, "unreviewed": 0}
        target_providers = {"openai", "azure", "azure_ai"}
        callable_with_explicit_contract = []
        for entry in authority["entries"]:
            if entry["provider"] in target_providers:
                target_counts[entry["decision"]] += 1
            if entry["decision"] == "callable" and any(
                field in entry
                for field in ("endpoints", "capabilities", "supported_parameters")
            ):
                callable_with_explicit_contract.append(
                    (entry["provider"], entry["pricing_key"])
                )

        self.assertEqual(authority["_metadata"]["total_entry_count"], len(prices))
        # Scheduled imports may add pending rows, but cannot change reviewed ones.
        # Retirement review #1373 moved 20 entries to historical pricing only.
        # Azure moved one callable alias and five pending rows to pricing-only.
        # Twelve native-only Azure protocols have no executable Azure AI adapter.
        self.assertEqual(target_counts["callable"], 138)
        # LiteLLM cbe361d9 removed 18 retired Azure/Azure AI pricing-only rows.
        self.assertEqual(target_counts["pricing_only"], 429)
        self.assertGreaterEqual(target_counts["unreviewed"], 71)
        # Preserve the reviewed Responses endpoint contracts after the merge.
        expected_contracts = sorted(
            (entry["provider"], entry["pricing_key"])
            for entry in decisions["entries"]
            if entry["decision"] == "callable"
            and any(field in entry for field in ("endpoints", "capabilities", "supported_parameters"))
        )
        self.assertEqual(sorted(callable_with_explicit_contract), expected_contracts)
        self.assertNotIn("chatgpt-4o-latest", prices)
        live = next(entry for entry in authority["entries"]
                    if entry["provider"] == "openai" and entry["pricing_key"] == "gpt-live-1")
        self.assertEqual(live["decision"], "pricing_only")

    def test_repository_authority_matches_pricing_set_and_embedded_digests(self) -> None:
        catalog = sync.load_json(CATALOG_PATH)
        prices = sync.model_entries(catalog)
        decisions = sync.load_json(CATALOG_DECISIONS_PATH)
        generated = sync.build_catalog_authority(prices, decisions)
        embedded = sync.load_json(CATALOG_AUTHORITY_PATH)

        self.assertEqual(generated, embedded)
        self.assertEqual(
            {(entry["provider"], entry["pricing_key"]) for entry in embedded["entries"]},
            {(row["litellm_provider"], key) for key, row in prices.items()},
        )
        metadata = catalog["_metadata"]
        authority_metadata = embedded["_metadata"]
        self.assertEqual(
            metadata["catalog_authority_sha256"],
            authority_metadata["classification_sha256"],
        )
        self.assertEqual(
            metadata["catalog_decision_source_sha256"],
            authority_metadata["decision_source_sha256"],
        )
        self.assertEqual(
            metadata["catalog_authority_entry_count"],
            authority_metadata["total_entry_count"],
        )

    def test_pull_request_ci_runs_catalog_authority_gates(self) -> None:
        workflow = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn(
            "python3 -m unittest discover -s scripts/test -p 'test_sync_litellm_pricing.py'",
            workflow,
        )
        self.assertIn(
            "python3 scripts/sync_litellm_pricing.py \\\n"
            "            --source-catalog config/model_prices_extended.json \\\n"
            "            --check",
            workflow,
        )
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", workflow)
        self.assertIn(
            'test "$(git rev-parse HEAD)" = "${EXPECTED_HEAD}"', workflow
        )


class OfficialPricingRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = sync.load_json(CATALOG_PATH)

    def assert_fields(self, model: str, expected: dict[str, object]) -> None:
        row = self.catalog.get(model)
        self.assertIsInstance(row, dict, f"missing exact model ID: {model}")
        for field, value in expected.items():
            self.assertIn(field, row, f"{model} missing {field}")
            self.assertEqual(row[field], value, f"{model}.{field}")

    def test_issue_1211_claude_current_exact_ids(self) -> None:
        self.assert_fields(
            "claude-fable-5",
            {
                "input_cost_per_token": 0.000010,
                "output_cost_per_token": 0.000050,
                "cache_read_input_token_cost": 0.000001,
                "cache_creation_input_token_cost": 0.0000125,
                "cache_creation_input_token_cost_above_1hr": 0.000020,
            },
        )
        self.assert_fields(
            "claude-opus-5",
            {
                "input_cost_per_token": 0.000005,
                "output_cost_per_token": 0.000025,
                "cache_read_input_token_cost": 0.0000005,
                "cache_creation_input_token_cost": 0.00000625,
                "cache_creation_input_token_cost_above_1hr": 0.000010,
            },
        )
        self.assert_fields(
            "claude-sonnet-5",
            {
                "input_cost_per_token": 0.000002,
                "output_cost_per_token": 0.000010,
                "cache_read_input_token_cost": 0.0000002,
                "cache_creation_input_token_cost": 0.0000025,
                "cache_creation_input_token_cost_above_1hr": 0.000004,
            },
        )

    def test_anthropic_geo_overlay_preserves_fast_prices_and_does_not_add_callable_models(self) -> None:
        patched = sync.apply_official_overrides(self.catalog, self.catalog)
        for model in sync.ANTHROPIC_GEO_PRICING_MODELS:
            self.assertEqual(patched[model]["provider_specific_entry"]["us"], 1.1)
            original = self.catalog[model].get("provider_specific_entry", {})
            for key, rate in original.items():
                if key != "us":
                    self.assertEqual(patched[model]["provider_specific_entry"][key], rate)
        self.assertNotIn("us", patched.get("claude-haiku-4-5-20251001", self.catalog["claude-haiku-4-5-20251001"]).get("provider_specific_entry", {}))

    def test_issue_1212_and_1223_gemini_promo_exact_ids(self) -> None:
        expected = {
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.00000375,
            "cache_read_input_token_cost": 0.000000075,
            "input_cost_per_token_batches": 0.000000375,
            "output_cost_per_token_batches": 0.000001875,
            "cache_read_input_token_cost_batches": 0.0000000375,
            "pricing_valid_through": "2026-12-31",
        }
        self.assert_fields("gemini/gemini-3.6-flash", expected | {"litellm_provider": "gemini"})
        self.assert_fields("gemini/gemini-3.7-flash", expected | {"litellm_provider": "gemini"})
        self.assert_fields("gemini-3.6-flash", expected)
        self.assert_fields("gemini-3.7-flash", expected)
    def test_issue_1213_xai_tiered_exact_ids(self) -> None:
        self.assert_fields(
            "xai/grok-4.5",
            {
                "input_cost_per_token": 0.000002,
                "output_cost_per_token": 0.000006,
                "cache_read_input_token_cost": 0.0000003,
                "input_cost_per_token_above_200k_tokens": 0.000004,
                "output_cost_per_token_above_200k_tokens": 0.000012,
                "cache_read_input_token_cost_above_200k_tokens": 0.0000006,
                "input_cost_per_token_above_199999_tokens": 0.000004,
                "output_cost_per_token_above_199999_tokens": 0.000012,
                "cache_read_input_token_cost_above_199999_tokens": 0.0000006,
            },
        )
        self.assert_fields(
            "xai/grok-4.6",
            {
                "input_cost_per_token": 0.000002,
                "output_cost_per_token": 0.000006,
                "cache_read_input_token_cost": 0.0000005,
                "input_cost_per_token_above_200k_tokens": 0.000004,
                "output_cost_per_token_above_200k_tokens": 0.000012,
                "cache_read_input_token_cost_above_200k_tokens": 0.000001,
                "input_cost_per_token_above_199999_tokens": 0.000004,
                "output_cost_per_token_above_199999_tokens": 0.000012,
                "cache_read_input_token_cost_above_199999_tokens": 0.000001,
            },
        )

    def test_bare_grok_4_6_latest_alias_keeps_inclusive_tiers(self) -> None:
        latest = self.catalog["xai/grok-4.6-latest"]
        for field, value in self.catalog["xai/grok-4.6"].items():
            if "_above_" in field:
                self.assertEqual(latest.get(field), value, f"xai/grok-4.6-latest.{field}")

    def test_issue_1214_mistral_small_4_exact_ids(self) -> None:
        expected = {
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.00000060,
            "cache_read_input_token_cost": 0.000000015,
        }
        self.assert_fields("mistral-small-2603", expected)
        self.assert_fields("mistral-small-4", expected)
        self.assert_fields("mistral-small-latest", expected)
        self.assert_fields(
            "mistral/mistral-small-2603",
            expected,
        )
        self.assert_fields("mistral/mistral-small-latest", expected)

    def test_issue_1215_cohere_exact_ids(self) -> None:
        self.assert_fields(
            "command-r-08-2024",
            {"input_cost_per_token": 0.00000015, "output_cost_per_token": 0.00000060},
        )
        self.assert_fields(
            "command-r-plus-08-2024",
            {"input_cost_per_token": 0.0000025, "output_cost_per_token": 0.000010},
        )

    def test_gpt_5_5_pro_has_no_cache_discount_or_unverified_tier(self) -> None:
        expected = {
            "input_cost_per_token": 0.000030,
            "output_cost_per_token": 0.000180,
            "cache_read_input_token_cost": 0.000030,
        }
        tier_fields = (
            "input_cost_per_token_above_272k_tokens",
            "output_cost_per_token_above_272k_tokens",
            "cache_read_input_token_cost_above_272k_tokens",
        )
        for model in ("gpt-5.5-pro", "gpt-5.5-pro-2026-04-23"):
            self.assert_fields(model, expected)
            for field in tier_fields:
                self.assertNotIn(field, self.catalog[model])

    def test_deepseek_time_of_use_is_preserved(self) -> None:
        for model in ("deepseek-flash", "deepseek/deepseek-flash", "deepseek-v4-flash", "deepseek/deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
            with self.subTest(model=model):
                row = self.catalog[model]
                self.assertEqual(row["input_cost_per_token"], 0.00000015)
                self.assertEqual(row["output_cost_per_token"], 0.00000060)
                self.assertEqual(row["cache_read_input_token_cost"], 0.000000003)
                tou = row["time_of_use_pricing"]
                self.assertEqual(tou["timezone"], "UTC")
                self.assertEqual(tou["peak_rates"]["input_cost_per_token"], 0.00000030)
                self.assertEqual(tou["peak_rates"]["output_cost_per_token"], 0.00000120)
                self.assertEqual(tou["peak_rates"]["cache_read_input_token_cost"], 0.000000006)

    def test_retired_deepseek_overlay_does_not_receive_current_flash_fields(self) -> None:
        historical = {
            key: {
                "input_cost_per_token": 0.00000022,
                "deprecation_status": "deprecated_on_2026_07_24_1559_utc",
            }
            for key in (
                "deepseek-chat", "deepseek-reasoner",
                "deepseek/deepseek-chat", "deepseek/deepseek-reasoner",
            )
        }
        patched = sync.apply_official_overrides(self.catalog, historical, date(2026, 10, 1))
        for key, row in historical.items():
            with self.subTest(model=key):
                self.assertEqual(patched[key], row)
        self.assertEqual(patched["deepseek-flash"]["input_cost_per_token"], 0.00000015)


class OffPeakImportTests(unittest.TestCase):
    def test_only_absent_unreviewed_identities_retire(self):
        prices = {"retained": {"litellm_provider": "other"}, "local": {"litellm_provider": "local"}}
        entries = [
            {"provider": "other", "pricing_key": "removed", "decision": "unreviewed"},
            {"provider": "other", "pricing_key": "retained", "decision": "unreviewed"},
            {"provider": "local", "pricing_key": "local", "decision": "unreviewed"},
            {"provider": "other", "pricing_key": "reviewed", "decision": "callable"},
            {"provider": "other", "pricing_key": "historical", "decision": "pricing_only"},
        ]
        document = {"entries": entries, "sources": {"review": {"revision": "retained"}}}
        result = sync.prune_retired_unreviewed_decisions(prices, document)
        self.assertEqual(result["entries"], entries[1:])
        self.assertEqual(result["sources"], document["sources"])
        self.assertEqual(len(document["entries"]), 5)
        self.assertEqual(sync.prune_retired_unreviewed_decisions(prices, result), result)

    def test_malformed_decisions_remain_for_authority_validation(self):
        for entry in (None, {}, {"decision": "unreviewed", "provider": [], "pricing_key": "x"}):
            with self.subTest(entry=entry):
                document = {"entries": [entry]}
                self.assertEqual(sync.prune_retired_unreviewed_decisions({}, document), document)

    def row(self, **schedule):
        return {
            "input_cost_per_token": 4.0, "output_cost_per_token": 8.0,
            "cache_read_input_token_cost": 1.0,
            "off_peak_pricing": {"input_cost_per_token": 2.0, "output_cost_per_token": 4.0,
                "cache_read_input_token_cost": 0.5, **schedule},
        }

    def test_weekend_and_weekday_windows_preserve_peak_and_low_rates(self):
        row = self.row(windows=[
            {"weekdays": ["saturday", "sunday"], "hours_utc": "00:00-00:00"},
            *[{"weekdays": ["monday", "tuesday", "wednesday", "thursday", "friday"], "hours_utc": hours}
              for hours in ("00:00-01:00", "04:00-06:00", "10:00-00:00")],
        ])
        result = sync.normalize_off_peak_pricing("test", row)
        self.assertEqual(result["input_cost_per_token"], 2.0)
        self.assertEqual(row["input_cost_per_token"], 4.0)
        self.assertNotIn("off_peak_pricing", result)
        self.assertEqual(result["time_of_use_pricing"]["peak_rates"]["input_cost_per_token"], 4.0)
        self.assertEqual(result["time_of_use_pricing"]["peak_windows"], [
            {"weekdays": [1, 2, 3, 4, 5], "start_hour": 1, "end_hour": 4},
            {"weekdays": [1, 2, 3, 4, 5], "start_hour": 6, "end_hour": 10},
        ])
        self.assertEqual(sync.normalize_off_peak_pricing("test", result), result)

    def test_daily_window_ending_at_midnight(self):
        result = sync.normalize_off_peak_pricing("test", self.row(hours_utc="16:00-00:00"))
        self.assertEqual(result["time_of_use_pricing"]["peak_windows"], [
            {"weekdays": [1, 2, 3, 4, 5, 6, 7], "start_hour": 0, "end_hour": 16},
        ])

    def test_failed_run_tencent_row_preserves_rates_for_every_hour_of_the_week(self):
        # Exact row from BerriAI/litellm de5dc5b238b6e972869d7dedc6ba3c4fb8d931fe,
        # the source used by failed scheduled run 40155157466 on 2026-10-25.
        fixture = REPO_ROOT / "scripts/test/fixtures/tencent_off_peak.json"
        row = json.loads(fixture.read_text(encoding="utf-8"))
        original = json.loads(json.dumps(row))
        result = sync.normalize_off_peak_pricing("tencent/deepseek-v4-pro-0813", row)
        sync.validate_entries({"tencent/deepseek-v4-pro-0813": result}, min_models=1)
        self.assertEqual(row, original)
        self.assertNotIn("off_peak_pricing", result)
        self.assertEqual(sync.normalize_off_peak_pricing("tencent/deepseek-v4-pro-0813", result), result)

        monday = datetime(2026, 10, 26, tzinfo=timezone.utc)
        shanghai = timezone(timedelta(hours=8))
        for hour in range(7 * 24):
            for minute in (0, 59):
                at = monday + timedelta(hours=hour, minutes=minute)
                local_weekend = at.astimezone(shanghai).isoweekday() >= 6
                low_hours = at.hour < 1 or 4 <= at.hour < 6 or at.hour >= 10
                expected = row["off_peak_pricing"] if local_weekend or low_hours else row
                schedule = result["time_of_use_pricing"]
                peak = any(
                    at.isoweekday() in window["weekdays"]
                    and window["start_hour"] <= at.hour < window["end_hour"]
                    for window in schedule["peak_windows"]
                )
                actual = schedule["peak_rates"] if peak else result
                with self.subTest(at=at.isoformat()):
                    for field in ("input_cost_per_token", "output_cost_per_token", "cache_read_input_token_cost"):
                        self.assertEqual(actual[field], expected[field])

    def test_shanghai_weekend_rolls_over_on_friday_and_sunday_at_16_utc(self):
        result = sync.normalize_off_peak_pricing("test", self.row(
            weekday_timezone="Asia/Shanghai",
            windows=[{"weekdays": [6, 7], "hours_utc": "00:00-00:00"}],
        ))
        self.assertEqual(result["time_of_use_pricing"]["peak_windows"], [
            {"weekdays": [5], "start_hour": 0, "end_hour": 16},
            {"weekdays": [1, 2, 3, 4], "start_hour": 0, "end_hour": 24},
            {"weekdays": [7], "start_hour": 16, "end_hour": 24},
        ])

    def test_numeric_weekdays_and_hour_arrays_match_named_single_windows(self):
        named = self.row(windows=[
            {"weekdays": ["monday"], "hours_utc": hours}
            for hours in ("01:00-04:00", "06:00-10:00")
        ])
        numeric = self.row(windows=[
            {"weekdays": [1], "hours_utc": ["01:00-04:00", "06:00-10:00"]},
        ])
        self.assertEqual(sync.normalize_off_peak_pricing("test", named),
                         sync.normalize_off_peak_pricing("test", numeric))

    def test_malformed_new_schedule_forms_fail_closed(self):
        for days in ([True], [False], [0], [8], [1.0], [{}], [], None):
            with self.subTest(days=days), self.assertRaises(SystemExit):
                sync.normalize_off_peak_pricing("test", self.row(windows=[
                    {"weekdays": days, "hours_utc": "01:00-04:00"},
                ]))
        for hours in ([], [None], ["01:30-04:00"], ["01:00-04:00", "invalid"]):
            with self.subTest(hours=hours), self.assertRaises(SystemExit):
                sync.normalize_off_peak_pricing("test", self.row(windows=[
                    {"weekdays": [1], "hours_utc": hours},
                ]))
        for calendar in ([], None, "America/New_York", "unknown"):
            with self.subTest(calendar=calendar), self.assertRaises(SystemExit):
                sync.normalize_off_peak_pricing("test", self.row(
                    hours_utc="01:00-04:00", weekday_timezone=calendar,
                ))

    def test_unrepresentable_schedule_and_invalid_rates_fail_closed(self):
        for schedule in ({"hours_utc": "16:30-00:00"}, {"windows": []},
                         {"windows": [{"weekdays": ["noday"], "hours_utc": "16:00-00:00"}]},
                         {"hours_utc": "22:00-02:00"}, {"hours_utc": "16:00-24:00"},
                         {"hours_utc": "invalid"},
                         {"hours_utc": "16:00-00:00", "weekday_timezone": "America/New_York"},
                         {"hours_utc": "16:00-00:00", "cache_creation_input_token_cost": 0.1},
                         {"hours_utc": "16:00-00:00", "output_cost_per_reasoning_token": 0.1},
                         {"hours_utc": "16:00-00:00", "windows": [
                             {"weekdays": ["monday"], "hours_utc": "01:00-02:00"}]},
                         {"windows": [{"weekdays": ["monday"], "hours_utc": "16:00-00:00",
                                       "weekday_timezone": "Asia/Shanghai"}]}):
            with self.subTest(schedule=schedule), self.assertRaises(SystemExit):
                sync.normalize_off_peak_pricing("test", self.row(**schedule))
        row = self.row(hours_utc="16:00-00:00")
        row["off_peak_pricing"]["input_cost_per_token"] = None
        with self.assertRaises(SystemExit):
            sync.normalize_off_peak_pricing("test", row)

    def test_off_peak_and_token_tiers_fail_closed(self):
        for field in ("input_cost_per_token_above_128k_tokens",
                      "output_cost_per_token_above_128k_tokens",
                      "cache_read_input_token_cost_above_128k_tokens",
                      "tiered_pricing"):
            with self.subTest(field=field):
                row = self.row(hours_utc="16:00-00:00")
                row[field] = [{"input_cost_per_token": 30.0}] if field == "tiered_pricing" else 30.0
                with self.assertRaisesRegex(SystemExit, "off_peak_pricing.*tier"):
                    sync.normalize_off_peak_pricing("test", row)

    def test_main_rejects_unsupported_off_peak_without_writing_outputs(self):
        for update in ({"weekday_timezone": "America/New_York"}, {"hours_utc": "16:30-00:00"},
                       {"cache_creation_input_token_cost": 0.1}, {"token_tier": 30.0}):
            with self.subTest(update=update), tempfile.TemporaryDirectory() as temp_dir:
                directory = pathlib.Path(temp_dir)
                source = sync.model_entries(sync.load_json(CATALOG_PATH))
                row = self.row(hours_utc="16:00-00:00")
                row.update({"litellm_provider": "openrouter", "mode": "chat"})
                if "token_tier" in update:
                    row["input_cost_per_token_above_128k_tokens"] = update["token_tier"]
                else:
                    row["off_peak_pricing"].update(update)
                source["unsupported-off-peak-test"] = row
                outputs = [directory / name for name in ("prices.json", "authority.json", "decisions.json")]
                for path, original in zip(outputs, (CATALOG_PATH, CATALOG_AUTHORITY_PATH, CATALOG_DECISIONS_PATH)):
                    path.write_bytes(original.read_bytes())
                before = {path: path.read_bytes() for path in outputs}
                args = SimpleNamespace(
                    source_catalog=None, source_url=sync.DEFAULT_SOURCE_URL,
                    source_commit=sync.DEFAULT_SOURCE_COMMIT,
                    output=outputs[0], catalog_authority_output=outputs[1], catalog_decisions=outputs[2],
                    overlay_file=[CATALOG_PATH], min_models=sync.DEFAULT_MIN_MODELS, check=False,
                )
                with mock.patch.object(sync, "parse_args", return_value=args), \
                     mock.patch.object(sync, "load_url", return_value=(source, "f" * 64)), \
                     self.assertRaisesRegex(SystemExit, "off_peak_pricing"):
                    sync.main()
                self.assertEqual(before, {path: path.read_bytes() for path in outputs})


class TieredPricingImportTests(unittest.TestCase):
    def tier(self, low: float, high: float, scale: float) -> dict[str, object]:
        return {"range": [low, high], "input_cost_per_token": 1.0 * scale,
                "output_cost_per_token": 2.0 * scale, "cache_read_input_token_cost": 0.5 * scale,
                "output_cost_per_reasoning_token": 3.0 * scale}

    def test_token_tiers_become_runtime_base_rates_and_thresholds(self) -> None:
        row = {"litellm_provider": "dashscope", "mode": "chat",
               "tiered_pricing": [self.tier(256000.0, 1000000.0, 3), self.tier(0, 256000.0, 1)]}
        result = sync.normalize_tiered_pricing("test", row)
        self.assertNotIn("input_cost_per_token", row)
        self.assertEqual(result["tiered_pricing"], row["tiered_pricing"])
        self.assertEqual(result["input_cost_per_token"], 1.0)
        self.assertEqual(result["output_cost_per_reasoning_token"], 3.0)
        self.assertEqual(result["input_cost_per_token_above_256k_tokens"], 3.0)
        self.assertEqual(result["output_cost_per_token_above_256k_tokens"], 6.0)
        self.assertEqual(result["cache_read_input_token_cost_above_256k_tokens"], 1.5)
        self.assertEqual(result["output_cost_per_reasoning_token_above_256k_tokens"], 9.0)
        self.assertEqual(sync.normalize_tiered_pricing("test", result), result)

    def test_explicit_rates_win_and_non_token_tiers_are_untouched(self) -> None:
        row = {"input_cost_per_token": 9.0, "input_cost_per_token_above_32k_tokens": 8.0,
               "tiered_pricing": [self.tier(0, 32000, 1), self.tier(32000, 128000, 2)]}
        result = sync.normalize_tiered_pricing("test", row)
        self.assertEqual(result["input_cost_per_token"], 9.0)
        self.assertEqual(result["input_cost_per_token_above_32k_tokens"], 8.0)
        self.assertEqual(result["output_cost_per_token_above_32k_tokens"], 4.0)
        search = {"tiered_pricing": [{"input_cost_per_query": 0.005, "max_results_range": [0, 25]}]}
        self.assertIs(sync.normalize_tiered_pricing("search", search), search)

    def test_malformed_token_ranges_fail_closed(self) -> None:
        for tiers in (
            [self.tier(1, 32000, 1)],
            [self.tier(0, 32000, 1), self.tier(64000, 128000, 2)],
            [self.tier(0, 32000, 1), {"max_results_range": [0, 25]}],
            [{"range": [0, True], "input_cost_per_token": 1.0}],
            [{"range": [0, math.inf], "input_cost_per_token": 1.0}],
        ):
            with self.subTest(tiers=tiers), self.assertRaisesRegex(SystemExit, "tiered_pricing"):
                sync.normalize_tiered_pricing("test", {"tiered_pricing": tiers})

    def test_catalog_rows_with_token_tiers_have_runtime_rates(self) -> None:
        catalog = sync.model_entries(sync.load_json(CATALOG_PATH))
        for model in ("dashscope/qwen-plus", "qwencloud/qwen-plus",
                      "qwen_ai_platform/qwen-plus", "qwen_ai_platform/glm-5.1"):
            row = catalog[model]
            self.assertIn("input_cost_per_token", row, model)
            self.assertIn("output_cost_per_token", row, model)
        for model, row in catalog.items():
            if any(isinstance(tier, dict) and "range" in tier for tier in row.get("tiered_pricing", [])):
                self.assertEqual(sync.normalize_tiered_pricing(model, row), row, model)


if __name__ == "__main__":
    unittest.main()
