"""Stage 4 genome file, canonical hashing, and cell identity fields.

Offline. No model calls, no GCP, no Docker.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from obench.run import append_row
from obench.stage4 import GENOME_ROW_FIELDS, Stage4RowRejected, consider_stage4_write
from obench.stage4_validity import classify_candidate
from obench.suite_run import SuiteRunError, _results_jsonl
from thesis.slot_contract.genome import (
    GENOME_SCHEMA,
    GenomeError,
    canonicalize_genome,
    cell_identity_fields,
    defaults_genome,
    genome_hash,
    genome_json,
    harness_independent_hash,
    load_schema,
    variable_slot_ids,
)
from thesis.slot_contract.registry import HARNESS_IDS, load_registry
from thesis.slot_contract.validate import GenomeRejected, validate_genome

PINS = {
    "image_digest": "sha256:" + "ab" * 32,
    "proxy_commit": "c" * 40,
    "runner_commit": "d" * 40,
}
FRAMEWORK_SHA = "e" * 40


def _scored(**overrides):
    identity = cell_identity_fields(
        defaults_genome("pi"), framework_sha=FRAMEWORK_SHA, patch_hashes=[],
    )
    row = {
        "stage": 4,
        "vm_name": "vm-1",
        "instance_id": "1001",
        "anthropic_pin": "2.0.25",
        "loaded_anthropic": "2.0.25",
        "load_proof_basis": "user_agent",
        "load_proof": "pass",
        "image_digest": PINS["image_digest"],
        "proxy_commit": PINS["proxy_commit"],
        "runner_commit": PINS["runner_commit"],
        "run_id": "s4-genome",
        "task": "dna-insert",
        "success": True,
        **identity,
    }
    row.update(overrides)
    return row


class SchemaTests(unittest.TestCase):
    def test_schema_document_separates_model_and_env_from_slots(self):
        schema = load_schema()
        self.assertEqual(schema["$id"], GENOME_SCHEMA)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), {"harness", "slots"})
        props = schema["properties"]
        self.assertIn("model", props)
        self.assertIn("environment", props)
        self.assertIn("run", props)
        slot_names = set(props["slots"]["propertyNames"]["enum"])
        self.assertEqual(slot_names, set(variable_slot_ids()))
        self.assertNotIn("sampling", slot_names)
        self.assertNotIn("temperature", slot_names)

    def test_model_settings_cannot_hide_in_a_harness_slot(self):
        registry = load_registry()
        with self.assertRaises(GenomeRejected) as caught:
            validate_genome(
                {"harness": "pi", "slots": {"shell_timeout": {"temperature": 0}}},
                registry,
            )
        self.assertIn("invalid_genome", caught.exception.codes())
        with self.assertRaises(GenomeRejected):
            canonicalize_genome(
                {"harness": "pi", "slots": {"temperature": "0"}},
                registry,
            )

    def test_sibling_model_section_is_allowed(self):
        genome = {
            "harness": "pi",
            "slots": {},
            "model": {"id": "claude-sonnet-5-5"},
            "environment": {},
            "run": {},
        }
        valid = validate_genome(genome, load_registry())
        self.assertEqual(valid.harness_id, "pi")
        canonical = canonicalize_genome(genome)
        self.assertEqual(canonical["model"], {"id": "claude-sonnet-5-5"})
        self.assertNotIn("id", canonical["slots"])


class HashTests(unittest.TestCase):
    def test_hash_does_not_change_with_key_order(self):
        left = {
            "slots": {"shell_timeout": "default", "read_caps": "opencode"},
            "harness": "pi",
            "model": {"b": 2, "a": 1},
        }
        right = {
            "model": {"a": 1, "b": 2},
            "harness": "pi",
            "slots": {"read_caps": "opencode", "shell_timeout": "default"},
        }
        self.assertEqual(genome_hash(left), genome_hash(right))
        self.assertEqual(genome_json(left), genome_json(right))
        self.assertEqual(len(genome_hash(left)), 64)
        self.assertEqual(
            genome_hash(left),
            hashlib.sha256(genome_json(left).encode("utf-8")).hexdigest(),
        )
        self.assertNotIn(" ", genome_json(left))

    def test_omitted_defaults_match_explicit_defaults(self):
        omitted = {"harness": "opencode", "slots": {}}
        explicit = {
            "harness": "opencode",
            "slots": {slot_id: "default" for slot_id in variable_slot_ids()},
        }
        own = {"harness": "opencode", "slots": {"sys_prompt": "opencode"}}
        self.assertEqual(genome_hash(omitted), genome_hash(explicit))
        self.assertEqual(genome_hash(omitted), genome_hash(own))
        self.assertEqual(
            canonicalize_genome(omitted)["slots"],
            canonicalize_genome(explicit)["slots"],
        )

    def test_defaults_genome_hashes_the_same_across_harnesses_modulo_id(self):
        hashes = []
        payloads = []
        for harness in HARNESS_IDS:
            genome = defaults_genome(harness)
            hashes.append(harness_independent_hash(genome))
            payload = canonicalize_genome(genome)
            payload["harness"] = ""
            payloads.append(json.dumps(payload, sort_keys=True, separators=(",", ":")))
            swapped = dict(canonicalize_genome(genome))
            swapped["harness"] = "pi"
            self.assertEqual(
                harness_independent_hash(genome),
                harness_independent_hash(swapped),
            )
        self.assertEqual(len(set(hashes)), 1)
        self.assertEqual(len(set(payloads)), 1)
        raw = {genome_hash(defaults_genome(harness)) for harness in HARNESS_IDS}
        self.assertEqual(len(raw), 5)

    def test_empty_pinned_sections_match_omitted_sections(self):
        omitted = {"harness": "codex", "slots": {}}
        empty = {
            "schema": GENOME_SCHEMA,
            "harness": "codex",
            "slots": {},
            "model": {},
            "environment": {},
            "run": {},
        }
        self.assertEqual(genome_hash(omitted), genome_hash(empty))


class RowFieldTests(unittest.TestCase):
    def _accept(self, row, **kwargs):
        kwargs.setdefault("host", "gcp")
        kwargs.setdefault("pins", PINS)
        kwargs.setdefault("environ", {})
        kwargs.setdefault("platform_name", "linux")
        return consider_stage4_write(row, **kwargs)

    def test_complete_row_keeps_every_genome_field(self):
        decision = self._accept(_scored())
        self.assertTrue(decision.scored)
        for field in GENOME_ROW_FIELDS:
            self.assertIn(field, decision.row)
            self.assertTrue(decision.row[field] or decision.row[field] == [])
        self.assertEqual(decision.row["genome_hash"], genome_hash(defaults_genome("pi")))
        parsed = json.loads(decision.row["genome_json"])
        self.assertEqual(parsed["harness"], "pi")
        self.assertEqual(decision.row["harness"], "pi")
        self.assertEqual(decision.row["patch_hashes"], [])

    def test_append_writes_every_genome_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.jsonl"
            self.assertTrue(append_row(str(path), _scored(), stage4_pins=PINS, host_class="gcp"))
            written = json.loads(path.read_text(encoding="utf-8"))
        for field in GENOME_ROW_FIELDS:
            self.assertIn(field, written)
        self.assertEqual(written["genome_hash"], _scored()["genome_hash"])
        self.assertIsInstance(written["patch_hashes"], list)

    def test_missing_any_genome_field_fails_closed(self):
        for field in GENOME_ROW_FIELDS:
            with self.subTest(field=field):
                row = _scored()
                row.pop(field)
                with self.assertRaises(Stage4RowRejected) as caught:
                    self._accept(row)
                self.assertIn(f"missing {field}", str(caught.exception))

    def test_mismatched_genome_hash_fails_closed(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept(_scored(genome_hash="0" * 64))
        self.assertIn("genome_hash does not match genome_json", str(caught.exception))

    def test_append_and_suite_seal_fail_closed_without_genome_fields(self):
        row = _scored()
        row.pop("genome_hash")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.jsonl"
            with self.assertRaises(Stage4RowRejected):
                append_row(str(path), row, stage4_pins=PINS, host_class="gcp")
            self.assertFalse(path.exists())
        with self.assertRaises(SuiteRunError) as caught:
            _results_jsonl([row])
        self.assertIn("missing genome_hash", str(caught.exception))

    def test_non_stage4_row_does_not_need_genome_fields(self):
        decision = consider_stage4_write(
            {"task": "dna-insert", "success": True, "harness": "pi"},
            host="mac-mini",
            environ={},
            platform_name="linux",
        )
        self.assertIsNone(decision)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.jsonl"
            self.assertTrue(append_row(str(path), {"run_id": "plain", "task": "dna-insert"}))
            written = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("genome_hash", written)
        self.assertNotIn("stage", written)

    def test_unsorted_genome_json_is_canonicalized_before_the_hash_check(self):
        canonical = defaults_genome("pi")
        shuffled = json.dumps(
            {"slots": canonical["slots"], "harness": "pi", "schema": canonical["schema"],
             "run": {}, "model": {}, "environment": {}},
            separators=(", ", ": "),
        )
        digest = hashlib.sha256(genome_json(canonical).encode("utf-8")).hexdigest()
        decision = self._accept(_scored(genome_json=shuffled, genome_hash=digest))
        self.assertEqual(decision.row["genome_json"], genome_json(canonical))
        self.assertEqual(decision.row["genome_hash"], digest)


class SmokeRetryNoteTests(unittest.TestCase):
    def test_smoke_failure_fails_closed_and_is_not_retried(self):
        verdict = classify_candidate({
            "genome_hash": "a" * 64,
            "smoke": {
                "cell_id": "smoke-1",
                "smoke_pass": False,
                "proxy_records": [{
                    "record_type": "request",
                    "status": 200,
                    "requested_model": "claude-sonnet-5-5",
                    "upstream_model": "claude-sonnet-5-5",
                }],
                "requests_cost_usd": "0.10",
            },
            "cells": [{
                "cell_id": "eval-1",
                "proxy_records": [{
                    "record_type": "request",
                    "status": 200,
                    "requested_model": "claude-sonnet-5-5",
                    "upstream_model": "claude-sonnet-5-5",
                }],
                "requests_cost_usd": "0.25",
            }],
        })
        self.assertEqual(verdict.invalid_reason, "smoke_fail")
        self.assertEqual(verdict.first_bad_cell, "smoke-1")
        self.assertFalse(verdict.poolable)
        self.assertEqual(verdict.scored_cells, ())
        self.assertEqual(verdict.smoke_cells, ())
        self.assertEqual(verdict.spend, "0.35")
        self.assertTrue(all(not cell["pooled"] for cell in verdict.invalid_cells))

    def test_passing_smoke_stays_unpooled_and_counts_in_spend(self):
        verdict = classify_candidate({
            "genome_hash": "b" * 64,
            "smoke": {
                "cell_id": "smoke-1",
                "smoke_pass": True,
                "proxy_records": [{
                    "record_type": "request",
                    "status": 200,
                    "requested_model": "claude-sonnet-5-5",
                    "upstream_model": "claude-sonnet-5-5",
                }],
                "requests_cost_usd": "0.10",
            },
            "cells": [{
                "cell_id": "eval-1",
                "proxy_records": [{
                    "record_type": "request",
                    "status": 200,
                    "requested_model": "claude-sonnet-5-5",
                    "upstream_model": "claude-sonnet-5-5",
                }],
                "requests_cost_usd": "0.25",
            }],
        })
        self.assertIsNone(verdict.invalid_reason)
        self.assertEqual([row["cell_id"] for row in verdict.smoke_cells], ["smoke-1"])
        self.assertFalse(verdict.smoke_cells[0]["pooled"])
        self.assertEqual([row["cell_id"] for row in verdict.scored_cells], ["eval-1"])
        self.assertEqual(verdict.spend, "0.35")

    def test_validity_module_records_the_smoke_retry_note(self):
        text = Path(classify_candidate.__code__.co_filename).read_text(encoding="utf-8")
        self.assertIn("no retry under a different config", text)
        self.assertIn("unpooled", text)
        self.assertIn("spend", text)


class GenomeErrorTests(unittest.TestCase):
    def test_non_object_genome_is_rejected(self):
        with self.assertRaises(GenomeError):
            canonicalize_genome(["not", "a", "genome"])


if __name__ == "__main__":
    unittest.main()
