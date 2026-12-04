"""Stage 4 per-candidate validity gate.

The signature-400 fixtures are the three H2 Sonnet #3052 with-side proxy
ledgers named in briefs/findings-by-test-1029.md and
briefs/stage4-search-prereg.md §3.2. Those cells were stored as infra with
score 0. The gate marks them invalid and does not score them as a loss.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from obench.stage4_validity import (
    ValidityError,
    append_archive,
    apply_gate,
    canonical_genome_hash,
    classify_candidate,
    classify_cell,
    invalid_rates,
    load_proxy_log,
    read_archive,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "stage4-validity"
GENOME = {
    "harness": "pi",
    "slots": [{"slot_id": "output_truncation", "variant_id": "opencode"}],
}


def _ok(**extra):
    row = {
        "record_type": "request",
        "status": 200,
        "requested_model": "claude-sonnet-5-5",
        "upstream_model": "claude-sonnet-5-5",
    }
    row.update(extra)
    return row


def _cell(cell_id="cell-a", records=None, **extra):
    cell = {"cell_id": cell_id, "proxy_records": records if records is not None else [_ok()]}
    cell.update(extra)
    return cell


def _candidate(**extra):
    candidate = {"genome": dict(GENOME), "cells": [_cell()]}
    candidate.update(extra)
    return candidate


class Signature400Fixtures(unittest.TestCase):
    """The three real 3052 Sonnet signature-400 ledgers."""

    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))

    def cells(self):
        built = []
        for spec in self.manifest["cells"]:
            path = FIXTURES / spec["ledger"]
            records = load_proxy_log(path)
            built.append({
                "cell_id": spec["cell_id"],
                "task": spec["task"],
                "trial": spec["trial"],
                "proxy_log": str(path),
                "requests_cost_usd": spec["requests_cost_usd"],
                "failure_class": spec["historical_failure_class"],
                "score": spec["historical_score"],
                "success": False,
                "_records": records,
            })
        return built

    def test_three_ledgers_are_the_signature_400_rows(self):
        statuses = []
        for spec in self.manifest["cells"]:
            records = load_proxy_log(FIXTURES / spec["ledger"])
            requests = [row for row in records if row.get("record_type") == "request"]
            self.assertEqual(len(requests), spec["requests_count"])
            bad = [row for row in requests if row.get("status") == 400]
            self.assertEqual(len(bad), 1)
            self.assertIn("Invalid `signature` in `thinking` block", bad[0]["error"])
            self.assertEqual(bad[0]["upstream_model"], "claude-sonnet-5-5")
            self.assertNotIn("requested_model", bad[0])
            statuses.append(bad[0]["status"])
        self.assertEqual(statuses, [400, 400, 400])

    def test_each_row_is_thinking_signature_and_not_a_loss(self):
        for cell in self.cells():
            verdict = classify_cell(cell)
            self.assertEqual(verdict.invalid_reason, "thinking_signature")
            self.assertNotIn("schema_reject", verdict.invalid_reasons)
            self.assertNotIn("model_mismatch", verdict.invalid_reasons)
            self.assertIn("model_unrecorded", verdict.invalid_reasons)
            self.assertEqual(verdict.kind, "invalid")
            self.assertFalse(verdict.pooled)
            self.assertFalse(verdict.scored_as_loss)
            self.assertEqual(verdict.spend, cell["requests_cost_usd"])

    def test_candidate_is_discarded_and_the_cells_are_kept_unpooled(self):
        cells = self.cells()
        verdict = classify_candidate(_candidate(
            slots=[{"slot_id": "output_truncation", "donor": "opencode"}],
            cells=[{key: cell[key] for key in cell if key != "_records"} for cell in cells],
        ))
        self.assertEqual(verdict.invalid_reason, "thinking_signature")
        self.assertIsNone(verdict.score)
        self.assertFalse(verdict.scored_as_loss)
        self.assertFalse(verdict.poolable)
        self.assertEqual(verdict.scored_cells, ())
        self.assertEqual(verdict.infra_cells, ())
        self.assertEqual(
            verdict.first_bad_cell,
            "opencode:sam-cell-seg:claude-opus-5-5:trial8",
        )
        self.assertEqual(
            [row["cell_id"] for row in verdict.invalid_cells],
            [cell["cell_id"] for cell in cells],
        )
        for row in verdict.invalid_cells:
            self.assertFalse(row["pooled"])
            self.assertFalse(row["scored_as_loss"])
        self.assertEqual(verdict.spend, "0.2593002")
        self.assertEqual(
            Decimal(verdict.spend),
            sum(Decimal(cell["requests_cost_usd"]) for cell in cells),
        )
        archive = verdict.archive_record()
        for key in ("genome_hash", "invalid_reason", "first_bad_cell", "spend"):
            self.assertIn(key, archive)
        self.assertEqual(archive["invalid_reason"], "thinking_signature")
        self.assertEqual(len(archive["invalid_cells"]), 3)

    def test_provider_error_field_alone_matches_the_ledger(self):
        """A cell row that already copied the ledger error classifies the same way."""
        spec = self.manifest["cells"][0]
        records = load_proxy_log(FIXTURES / spec["ledger"])
        error = next(row["error"] for row in records if row.get("status") == 400)
        verdict = classify_cell({
            "cell_id": spec["cell_id"],
            "ledger_statuses": [400],
            "provider_error": error,
            "upstream_model": "claude-sonnet-5-5",
            "model": "claude-opus-5-5",
            "failure_class": "infra",
            "score": 0.0,
        })
        self.assertEqual(verdict.invalid_reason, "thinking_signature")
        self.assertNotIn("model_mismatch", verdict.invalid_reasons)


class ProtocolVersusInfra(unittest.TestCase):
    def test_schema_reject_and_message_ordering_are_invalid(self):
        schema = classify_cell(_cell(records=[_ok(status=400, error={
            "type": "invalid_request_error",
            "message": "tools.0.input_schema: schema is invalid: additionalProperties is not allowed",
        })]))
        ordering = classify_cell(_cell(records=[_ok(status=422, error=(
            "messages.1: roles must alternate between user and assistant"
        ))]))
        generic = classify_cell(_cell(records=[_ok(
            status=400, error='{"type":"invalid_request_error","message":"max_tokens is too large"}',
        )]))
        self.assertEqual(schema.invalid_reason, "schema_reject")
        self.assertEqual(ordering.invalid_reason, "message_ordering")
        self.assertEqual(generic.invalid_reason, "protocol_4xx")
        for verdict in (schema, ordering, generic):
            self.assertFalse(verdict.scored_as_loss)
            self.assertFalse(verdict.pooled)

    def test_signature_beats_a_model_mismatch_on_the_same_cell(self):
        verdict = classify_cell(_cell(records=[
            _ok(requested_model="claude-opus-5-5", upstream_model="claude-sonnet-5-5"),
            _ok(status=400, error="Invalid `signature` in `thinking` block"),
        ]))
        self.assertEqual(verdict.invalid_reason, "thinking_signature")
        self.assertIn("model_mismatch", verdict.invalid_reasons)

    def test_5xx_stream_break_and_checker_timeout_stay_infra(self):
        cases = {
            "upstream_5xx": _cell(records=[_ok(status=503, error="upstream unavailable")]),
            "stream_break": _cell(records=[_ok(stream={
                "upstream_error": {"type": "IncompleteRead"},
                "closed_before_stop": True,
            })]),
            "checker_timeout": _cell(env_cause="checker_timeout"),
        }
        for reason, cell in cases.items():
            cell_verdict = classify_cell(cell)
            self.assertEqual(cell_verdict.kind, "infra", reason)
            self.assertEqual(cell_verdict.infra_reason, reason)
            self.assertIsNone(cell_verdict.invalid_reason)
            self.assertFalse(cell_verdict.pooled)
            candidate = classify_candidate(_candidate(cells=[cell, _cell("cell-b")]))
            self.assertIsNone(candidate.invalid_reason)
            self.assertIsNone(candidate.score)
            self.assertTrue(candidate.poolable)
            self.assertEqual([row["cell_id"] for row in candidate.infra_cells], ["cell-a"])
            self.assertEqual([row["cell_id"] for row in candidate.scored_cells], ["cell-b"])
            self.assertFalse(candidate.infra_cells[0]["pooled"])
            self.assertFalse(candidate.infra_cells[0]["scored_as_loss"])
            self.assertEqual(candidate.invalid_cells, ())

    def test_rate_limit_and_auth_do_not_invalidate(self):
        for status, reason in ((429, "rate_limited"), (401, "upstream_auth"), (403, "upstream_auth")):
            verdict = classify_cell(_cell(records=[_ok(status=status, error="nope")]))
            self.assertEqual(verdict.kind, "infra")
            self.assertEqual(verdict.infra_reason, reason)
            self.assertIsNone(verdict.invalid_reason)

    def test_wall_clock_timeout_stays_scorable(self):
        verdict = classify_candidate(_candidate(cells=[_cell(failure_class="timeout", score=0.0)]))
        self.assertIsNone(verdict.invalid_reason)
        self.assertEqual(len(verdict.scored_cells), 1)
        self.assertEqual(verdict.infra_cells, ())
        self.assertIsNone(verdict.score)

    def test_overloaded_529_is_infra(self):
        verdict = classify_cell(_cell(records=[_ok(status=529, error="overloaded_error")]))
        self.assertEqual(verdict.infra_reason, "upstream_5xx")

    def test_ledger_seal_is_not_a_request(self):
        verdict = classify_cell(_cell(records=[
            _ok(),
            {"record_type": "ledger_seal", "status": 400,
             "error": "Invalid `signature` in `thinking` block"},
        ]))
        self.assertEqual(verdict.kind, "ok")


class ModelMatch(unittest.TestCase):
    def test_mismatch_and_blank_requested_id(self):
        mismatch = classify_cell(_cell(records=[_ok(
            requested_model="anthropic/claude-opus-5-5",
            upstream_model="claude-sonnet-5-5",
        )]))
        blank = classify_cell(_cell(records=[_ok(requested_model="", upstream_model="claude-sonnet-5-5")]))
        missing_upstream = classify_cell(_cell(records=[{"record_type": "request", "status": 200}]))
        self.assertEqual(mismatch.invalid_reason, "model_mismatch")
        self.assertEqual(blank.invalid_reason, "model_unrecorded")
        self.assertEqual(missing_upstream.invalid_reason, "model_unrecorded")

    def test_provider_prefix_and_default_suffix_match(self):
        verdict = classify_cell(_cell(records=[_ok(
            requested_model="anthropic/claude-sonnet-5-5@default",
            upstream_model="claude-sonnet-5-5",
        )]))
        self.assertEqual(verdict.kind, "ok")

    def test_absent_requested_model_key_is_unrecorded(self):
        """A missing requested_model key is the same as a blank one."""
        absent = classify_cell(_cell(records=[{
            "record_type": "request",
            "status": 200,
            "upstream_model": "claude-sonnet-5-5",
        }]))
        blank = classify_cell(_cell(records=[_ok(
            requested_model="",
            upstream_model="claude-sonnet-5-5",
        )]))
        self.assertEqual(absent.invalid_reason, "model_unrecorded")
        self.assertEqual(absent.invalid_reasons, ("model_unrecorded",))
        self.assertEqual(blank.invalid_reason, absent.invalid_reason)
        self.assertEqual(blank.invalid_reasons, absent.invalid_reasons)

    def test_require_model_match_can_be_turned_off(self):
        verdict = classify_cell(_cell(
            require_model_match=False,
            records=[_ok(requested_model="claude-opus-5-5", upstream_model="claude-sonnet-5-5")],
        ))
        self.assertEqual(verdict.kind, "ok")

    def test_explicit_model_match_reason_is_fail_closed(self):
        verdict = classify_cell(_cell(model_match_reason="model_mismatch+model_unrecorded"))
        self.assertEqual(verdict.invalid_reasons[0], "model_mismatch")
        self.assertIn("model_unrecorded", verdict.invalid_reasons)


class FailClosed(unittest.TestCase):
    def test_smoke_failure_discards_the_later_batch(self):
        verdict = classify_candidate(_candidate(
            smoke={"cell_id": "smoke-1", "smoke_pass": False, "proxy_records": [_ok()]},
            cells=[
                _cell("eval-1"),
                _cell("eval-2", records=[_ok(status=400, error="Invalid signature in thinking block")]),
            ],
        ))
        self.assertEqual(verdict.invalid_reason, "smoke_fail")
        self.assertEqual(verdict.first_bad_cell, "smoke-1")
        self.assertIn("thinking_signature", verdict.invalid_reasons)
        self.assertEqual(
            [row["cell_id"] for row in verdict.invalid_cells],
            ["smoke-1", "eval-1", "eval-2"],
        )
        self.assertEqual(verdict.scored_cells, ())
        self.assertFalse(verdict.scored_as_loss)

    def test_first_bad_eval_cell_wins_over_a_later_one(self):
        verdict = classify_candidate(_candidate(
            smoke={"cell_id": "smoke-1", "smoke_pass": True, "proxy_records": [_ok()]},
            cells=[
                _cell("eval-ok"),
                _cell("eval-schema", records=[_ok(status=400, error="tools.0.input_schema is invalid")]),
                _cell("eval-sig", records=[_ok(status=400, error="Invalid signature in thinking block")]),
            ],
        ))
        self.assertEqual(verdict.invalid_reason, "schema_reject")
        self.assertEqual(verdict.first_bad_cell, "eval-schema")
        self.assertEqual(len(verdict.invalid_cells), 4)
        self.assertIn("thinking_signature", verdict.invalid_reasons)

    def test_pinned_unknown_and_needs_check_slots(self):
        pinned = classify_candidate(_candidate(
            slots=[{"slot_id": "sandbox", "slot_class": "pinned", "donor": "pi"}],
        ))
        unknown = classify_candidate(_candidate(
            slots=[{"slot_id": "not-a-slot", "known": False, "donor": "pi"}],
        ))
        open_check = classify_candidate(_candidate(
            slots=[{"slot_id": "step_cap", "needs_check": True, "needs_check_closed": False, "donor": "hermes"}],
        ))
        closed = classify_candidate(_candidate(
            slots=[{"slot_id": "step_cap", "needs_check": True, "needs_check_closed": True, "donor": "hermes"}],
        ))
        self.assertEqual(pinned.invalid_reason, "pinned_slot")
        self.assertIsNone(pinned.first_bad_cell)
        self.assertEqual(len(pinned.invalid_cells), 1)
        self.assertFalse(pinned.invalid_cells[0]["pooled"])
        self.assertEqual(unknown.invalid_reason, "unknown_slot")
        self.assertEqual(open_check.invalid_reason, "needs_check_slot")
        self.assertIsNone(closed.invalid_reason)
        self.assertTrue(closed.poolable)

    def test_transferable_harness_must_be_in_the_implementing_list(self):
        blocked = classify_candidate(_candidate(slots=[{
            "slot_id": "sys_prompt",
            "slot_class": "transferable",
            "harness": "pi",
            "harnesses_implementing": ["opencode"],
            "donor": "opencode",
        }]))
        swappable = classify_candidate(_candidate(slots=[{
            "slot_id": "compaction",
            "slot_class": "swappable-within-harness",
            "harness": "pi",
            "harnesses_implementing": ["opencode"],
            "donor": "opencode",
        }]))
        self.assertEqual(blocked.invalid_reason, "harness_not_implementing")
        self.assertIsNone(swappable.invalid_reason)

    def test_patch_version_proxy_and_request_sha(self):
        self.assertEqual(
            classify_candidate(_candidate(patch_applied=False)).invalid_reason,
            "patch_failed",
        )
        self.assertEqual(
            classify_candidate(_candidate(
                provider_version_loaded="2.0.24",
                provider_version_pin="2.0.25",
            )).invalid_reason,
            "provider_version_mismatch",
        )
        self.assertEqual(
            classify_candidate(_candidate(proxy_bypassed=True)).invalid_reason,
            "proxy_bypassed",
        )
        self.assertEqual(
            classify_cell(_cell(proxy_records=[], ledger_present=True)).invalid_reason,
            "proxy_no_traffic",
        )
        self.assertEqual(
            classify_candidate(_candidate(
                defaults_genome=True,
                expected_first_request_sha="abc",
                first_request_sha="def",
            )).invalid_reason,
            "first_request_sha_mismatch",
        )
        self.assertIsNone(classify_candidate(_candidate(
            provider_version_loaded="2.0.25",
            provider_version_pin="2.0.25",
        )).invalid_reason)

    def test_empty_ledger_is_no_traffic_for_both_forms(self):
        from_records = classify_cell({"cell_id": "from-records", "proxy_records": []})
        from_statuses = classify_cell({"cell_id": "from-statuses", "ledger_statuses": []})
        self.assertEqual(from_records.invalid_reason, "proxy_no_traffic")
        self.assertEqual(from_statuses.invalid_reason, "proxy_no_traffic")
        self.assertFalse(from_records.pooled)
        self.assertFalse(from_statuses.pooled)
        self.assertEqual(from_records.kind, from_statuses.kind)

    def test_passing_smoke_stays_out_of_the_scored_pool(self):
        verdict = classify_candidate(_candidate(
            smoke={
                "cell_id": "smoke-1",
                "smoke_pass": True,
                "proxy_records": [_ok()],
                "requests_cost_usd": "0.10",
            },
            cells=[_cell("eval-1", requests_cost_usd="0.25")],
        ))
        self.assertIsNone(verdict.invalid_reason)
        self.assertEqual([row["cell_id"] for row in verdict.scored_cells], ["eval-1"])
        self.assertTrue(all(row["role"] == "eval" for row in verdict.scored_cells))
        self.assertEqual([row["cell_id"] for row in verdict.smoke_cells], ["smoke-1"])
        self.assertEqual(verdict.smoke_cells[0]["role"], "smoke")
        self.assertFalse(verdict.smoke_cells[0]["pooled"])
        self.assertFalse(verdict.smoke_cells[0]["scored_as_loss"])
        self.assertEqual(verdict.spend, "0.35")

    def test_unknown_variant_on_the_cell(self):
        verdict = classify_cell(_cell(variant_known=False))
        self.assertEqual(verdict.invalid_reason, "unknown_variant")


class ArchiveAndRates(unittest.TestCase):
    def test_hash_is_stable_and_a_disagreement_fails(self):
        left = canonical_genome_hash({"b": 1, "a": {"d": 2, "c": 3}})
        right = canonical_genome_hash({"a": {"c": 3, "d": 2}, "b": 1})
        self.assertEqual(left, right)
        self.assertEqual(len(left), 64)
        with self.assertRaises(ValidityError):
            classify_candidate({"genome": GENOME, "genome_hash": "0" * 64, "cells": [_cell()]})

    def test_invalid_candidate_is_logged_and_a_valid_one_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive.jsonl"
            invalid = apply_gate(
                _candidate(cells=[_cell(records=[_ok(status=400, error="Invalid signature in thinking block")])]),
                archive_path=path,
            )
            valid = apply_gate(_candidate(), archive_path=path)
            rows = read_archive(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["genome_hash"], invalid.genome_hash)
            self.assertEqual(rows[0]["invalid_reason"], "thinking_signature")
            self.assertEqual(rows[0]["first_bad_cell"], "cell-a")
            self.assertEqual(rows[0]["spend"], invalid.spend)
            self.assertFalse(rows[0]["scored_as_loss"])
            self.assertFalse(rows[0]["invalid_cells"][0]["pooled"])
            self.assertIsNone(valid.invalid_reason)
            self.assertTrue(valid.poolable)

    def test_corrupt_archive_and_proxy_log_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "archive.jsonl"
            append_archive(archive, _logged_invalid())
            with archive.open("a", encoding="utf-8") as handle:
                handle.write("{not json}\n")
            with self.assertRaises(ValidityError):
                read_archive(archive)
            proxy = Path(tmp) / "proxy.jsonl"
            proxy.write_text('{"record_type": "request", "status": 200}\n{nope}\n', encoding="utf-8")
            with self.assertRaises(ValidityError):
                load_proxy_log(proxy)

    def test_invalid_rate_per_slot_and_donor(self):
        bad = classify_candidate(_candidate(
            slots=[{"slot_id": "output_truncation", "donor": "opencode"}],
            cells=[_cell(records=[_ok(status=400, error="Invalid signature in thinking block")])],
        ))
        good = classify_candidate(_candidate(
            slots=[{"slot_id": "output_truncation", "donor": "pi"}],
            cells=[_cell("cell-b")],
        ))
        other = classify_candidate(_candidate(
            slots=[{"slot_id": "read_caps", "donor": "opencode"}],
            cells=[_cell("cell-c", records=[_ok(status=400, error="input_schema is invalid")])],
        ))
        rates = invalid_rates([bad, good, other])
        truncation = rates["by_slot"]["output_truncation"]
        self.assertEqual((truncation["candidates"], truncation["invalid"], truncation["rate"]), (2, 1, "0.5"))
        self.assertEqual(truncation["reasons"], {"thinking_signature": 1})
        self.assertEqual(rates["by_slot"]["read_caps"]["reasons"], {"schema_reject": 1})
        self.assertEqual(rates["by_donor"]["opencode"]["invalid"], 2)
        self.assertEqual(rates["by_donor"]["pi"]["invalid"], 0)
        self.assertEqual(rates["by_donor"]["pi"]["rate"], "0")


def _logged_invalid():
    verdict = classify_candidate(_candidate(
        cells=[_cell(records=[_ok(status=400, error="Invalid signature in thinking block")])],
    ))
    return verdict.archive_record()


if __name__ == "__main__":
    unittest.main()
