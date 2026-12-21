"""Stage 4 scored-row guards and the frozen 5/4 hard-suite split.

Offline. No model calls, no GCP. A/B and reflection writes are not guarded.
"""

from __future__ import annotations

import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from obench.run import ROW_FIELDS, append_row
from obench.stage4 import (
    GENOME_ROW_FIELDS,
    PIN_FIELDS,
    SPLIT_JSON,
    SPLIT_SHA,
    Stage4RowRejected,
    Stage4SplitError,
    consider_stage4_write,
    draw_split,
    host_class,
    in_stage4,
    is_scored_row,
    list_payload,
    load_hard_suite,
    split_sha256,
    verify_task_split,
)
from thesis.slot_contract.genome import cell_identity_fields, defaults_genome
from obench.suite_run import SuiteRunError, _results_jsonl, _seal_suite_run
from thesis.ab import run_ab

PINS = {
    "image_digest": "sha256:" + "ab" * 32,
    "proxy_commit": "c" * 40,
    "runner_commit": "d" * 40,
}
_ENV_KEYS = ("OBENCH_STAGE", "OBENCH_HOST_CLASS")


FRAMEWORK_SHA = "e" * 40
GENOME_IDENTITY = cell_identity_fields(
    defaults_genome("pi"),
    framework_sha=FRAMEWORK_SHA,
    patch_hashes=[],
)


def scored_row(**overrides):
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
        "run_id": "s4-1",
        "task": "dna-insert",
        "success": True,
        **GENOME_IDENTITY,
    }
    row.update(overrides)
    return row


class EnvGuard(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in _ENV_KEYS}
        for key in _ENV_KEYS:
            os.environ.pop(key, None)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TaskSplitTests(EnvGuard):
    def test_frozen_list_matches_the_prereg_draw(self):
        suite = load_hard_suite()
        self.assertEqual(len(suite["tasks"]), 9)
        held = random.Random(20261103).sample(sorted(suite["tasks"]), 4)
        search = [task for task in sorted(suite["tasks"]) if task not in set(held)]
        drawn = draw_split(suite["tasks"])
        self.assertEqual(drawn["held_out"], held)
        self.assertEqual(drawn["search"], search)
        document = verify_task_split()
        self.assertEqual(document["search"], search)
        self.assertEqual(document["held_out"], held)
        self.assertEqual(document["tasks"], sorted(suite["tasks"]))
        self.assertEqual(len(document["search"]), 5)
        self.assertEqual(len(document["held_out"]), 4)
        self.assertFalse(set(document["search"]) & set(document["held_out"]))
        self.assertEqual(set(document["search"]) | set(document["held_out"]), set(document["tasks"]))
        # Sample order is part of the freeze. This seed does not come out sorted.
        self.assertNotEqual(document["held_out"], sorted(document["held_out"]))

    def test_sha256_covers_the_list_only(self):
        document = verify_task_split()
        payload = list_payload(document)
        self.assertEqual(set(payload), {"held_out", "search", "seed", "tasks"})
        self.assertEqual(document["sha256"], split_sha256(document))
        self.assertEqual(document["seed"], 20261103)
        self.assertEqual(SPLIT_SHA.read_text(encoding="utf-8").strip(), document["sha256"])
        self.assertEqual(len(document["sha256"]), 64)
        self.assertTrue(all(ch in "0123456789abcdef" for ch in document["sha256"]))

    def test_a_changed_list_fails_closed(self):
        document = json.loads(SPLIT_JSON.read_text(encoding="utf-8"))
        document["held_out"] = list(reversed(document["held_out"]))
        document["sha256"] = split_sha256(document)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "task-split.json").write_text(json.dumps(document), encoding="utf-8")
            (root / "task-split.sha256").write_text(document["sha256"] + "\n", encoding="utf-8")
            with self.assertRaises(Stage4SplitError):
                verify_task_split(root / "task-split.json", root / "task-split.sha256")


class HostClassTests(EnvGuard):
    def test_darwin_is_a_mac_mini_even_if_relabelled(self):
        self.assertEqual(
            host_class(environ={"OBENCH_HOST_CLASS": "gcp"}, platform_name="darwin"),
            "mac-mini",
        )
        self.assertEqual(host_class(environ={}, platform_name="linux"), "other")
        self.assertEqual(
            host_class(environ={"OBENCH_HOST_CLASS": "mac-mini"}, platform_name="linux"),
            "mac-mini",
        )
        self.assertEqual(
            host_class(environ={"OBENCH_HOST_CLASS": "gcp"}, platform_name="linux"),
            "gcp",
        )


class RowGuardTests(EnvGuard):
    def _accept(self, row, **kwargs):
        kwargs.setdefault("host", "gcp")
        kwargs.setdefault("pins", PINS)
        kwargs.setdefault("environ", {})
        kwargs.setdefault("platform_name", "linux")
        return consider_stage4_write(row, **kwargs)

    def test_complete_gcp_row_is_accepted(self):
        decision = self._accept(scored_row(instance_id=1001))
        self.assertTrue(decision.scored)
        self.assertEqual(decision.row["stage"], 4)
        self.assertIs(decision.row["scored"], True)
        self.assertEqual(decision.row["instance_id"], "1001")

    def test_module_hook_proof_does_not_need_a_user_agent(self):
        row = scored_row(load_proof_basis="module_hook", loaded_anthropic=None)
        decision = self._accept(row)
        self.assertTrue(decision.scored)
        self.assertFalse(decision.row.get("loaded_anthropic"))

    def test_each_missing_guard_is_named(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept({"stage": 4})
        message = str(caught.exception)
        self.assertIn("missing GCP vm_name", message)
        self.assertIn("missing GCP instance_id", message)
        self.assertIn("missing load-proof basis", message)
        self.assertIn("load-proof is not pass", message)
        for field in PIN_FIELDS:
            self.assertIn(f"{field} does not match the pin", message)

    def test_user_agent_must_equal_the_pin(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept(scored_row(loaded_anthropic="9.9.9"))
        self.assertIn("loaded_anthropic does not equal the pin", str(caught.exception))

    def test_module_hook_contradicted_by_user_agent_is_rejected(self):
        row = scored_row(load_proof_basis="module_hook", loaded_anthropic="9.9.9")
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept(row)
        self.assertIn("loaded_anthropic does not equal the pin", str(caught.exception))

    def test_unproven_load_proof_is_rejected(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept(scored_row(load_proof="unproven"))
        self.assertIn("load-proof is not pass", str(caught.exception))

    def test_pin_mismatch_is_rejected(self):
        for field in PIN_FIELDS:
            with self.subTest(field=field):
                row = scored_row(**{field: "not-the-pin"})
                with self.assertRaises(Stage4RowRejected) as caught:
                    self._accept(row)
                self.assertIn(f"{field} does not match the pin", str(caught.exception))

    def test_unset_committed_pins_match_nothing(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            consider_stage4_write(
                scored_row(), host="gcp", pins=None, environ={}, platform_name="linux",
            )
        self.assertIn("stage 4 pins are unset", str(caught.exception))

    def test_mac_mini_cannot_write_a_complete_scored_row(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            self._accept(scored_row(), host="mac-mini")
        self.assertIn("mac-mini host cannot write a scored row", str(caught.exception))

    def test_darwin_cannot_relabel_itself_as_gcp(self):
        with self.assertRaises(Stage4RowRejected) as caught:
            consider_stage4_write(
                scored_row(),
                host="gcp",
                pins=PINS,
                environ={"OBENCH_HOST_CLASS": "gcp"},
                platform_name="darwin",
            )
        self.assertIn("mac-mini host cannot write a scored row", str(caught.exception))

    def test_non_stage4_row_is_not_guarded_on_a_mac_mini(self):
        decision = consider_stage4_write(
            {"task": "dna-insert", "success": True},
            host="mac-mini",
            environ={"OBENCH_HOST_CLASS": "mac-mini"},
            platform_name="darwin",
        )
        self.assertIsNone(decision)

    def test_unscored_stage4_rows_skip_the_guard(self):
        for row in (
            scored_row(scored=False, vm_name=None, instance_id=None),
            scored_row(failure_class="infra", vm_name=None, load_proof=None),
            scored_row(gate_cell=True, vm_name=None),
            scored_row(strace_on=True, vm_name=None),
            scored_row(env_failure=True, env_cause="checker_timeout", vm_name=None),
        ):
            with self.subTest(row=row.get("failure_class") or row.get("scored") or row.get("gate_cell")):
                decision = self._accept(row, host="mac-mini")
                self.assertFalse(decision.scored)

    def test_explicit_scored_true_is_guarded_even_when_infra(self):
        with self.assertRaises(Stage4RowRejected):
            self._accept(scored_row(scored=True, failure_class="infra", vm_name=None))

    def test_study_marker_is_stage4(self):
        row = scored_row()
        row.pop("stage")
        row["study"] = "stage4-search"
        decision = self._accept(row)
        self.assertEqual(decision.row["stage"], 4)

    def test_process_env_marks_a_row_as_stage4(self):
        with self.assertRaises(Stage4RowRejected):
            consider_stage4_write(
                {"task": "dna-insert"},
                environ={"OBENCH_STAGE": "4"},
                host="gcp",
                pins=PINS,
                platform_name="linux",
            )


class RunnerWriteTests(EnvGuard):
    def test_plain_append_keeps_legacy_fields(self):
        row = {field: None for field in ROW_FIELDS}
        row["run_id"] = "plain"
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "results.jsonl")
            self.assertTrue(append_row(path, row))
            written = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(list(written), list(ROW_FIELDS))
        self.assertNotIn("stage", written)
        self.assertNotIn("vm_name", written)

    def test_append_rejects_a_scored_stage4_row_without_gcp_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.jsonl"
            with self.assertRaises(Stage4RowRejected) as caught:
                append_row(str(path), {"stage": 4, "run_id": "s4"}, stage4_pins=PINS, host_class="gcp")
            self.assertIn("missing GCP vm_name", str(caught.exception))
            self.assertFalse(path.exists())

    def test_append_writes_a_guarded_stage4_row(self):
        with mock.patch("obench.stage4.host_class", return_value="other"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "results.jsonl"
                self.assertTrue(append_row(str(path), scored_row(), stage4_pins=PINS, host_class="gcp"))
                written = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(written["vm_name"], "vm-1")
        self.assertEqual(written["instance_id"], "1001")
        self.assertEqual(written["proxy_commit"], PINS["proxy_commit"])
        self.assertEqual(written["image_digest"], PINS["image_digest"])
        self.assertEqual(written["runner_commit"], PINS["runner_commit"])
        self.assertEqual(written["stage"], 4)
        self.assertIs(written["scored"], True)
        self.assertEqual(written["load_proof"], "pass")
        for field in GENOME_ROW_FIELDS:
            self.assertIn(field, written)
            self.assertEqual(written[field], GENOME_IDENTITY[field])

    def test_append_allows_a_stage4_infra_row_from_a_mac_mini(self):
        row = {"stage": 4, "failure_class": "infra", "run_id": "infra-1"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.jsonl"
            self.assertTrue(append_row(str(path), row, host_class="mac-mini"))
            written = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(written["failure_class"], "infra")
        self.assertEqual(written["run_id"], "infra-1")
        self.assertEqual(written["stage"], 4)
        self.assertIs(written["scored"], False)
        self.assertFalse(is_scored_row(written))
        self.assertTrue(in_stage4(written, environ={}))

    def test_append_keeps_gate_and_trace_exemptions(self):
        cases = (
            {"gate_cell": True},
            {"strace_on": True},
            {"scored": False},
        )
        for extra in cases:
            with self.subTest(extra=extra):
                row = {"stage": 4, "run_id": "exempt", **extra}
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "results.jsonl"
                    self.assertTrue(append_row(str(path), row, host_class="mac-mini"))
                    written = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(written["stage"], 4)
                self.assertIs(written["scored"], False)
                for key, value in extra.items():
                    self.assertEqual(written[key], value)
                self.assertFalse(is_scored_row(written))
                self.assertTrue(in_stage4(written, environ={}))

    def test_stage_env_makes_append_guard_an_otherwise_plain_row(self):
        row = {field: None for field in ROW_FIELDS}
        row["run_id"] = "env"
        with mock.patch.dict(os.environ, {"OBENCH_STAGE": "4"}):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "results.jsonl"
                with self.assertRaises(Stage4RowRejected):
                    append_row(str(path), row, stage4_pins=PINS, host_class="gcp")
                self.assertFalse(path.exists())

    def test_ab_publish_does_not_gain_stage_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cell.json"
            row = {"run_id": "ab-1", "task": "dna-insert", "success": True}
            run_ab._publish_cell(row, {"cell_path": str(path)})
            written = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(written["run_id"], "ab-1")
        self.assertNotIn("stage", written)
        self.assertNotIn("scored", written)
        self.assertNotIn("vm_name", written)

    def test_ab_publish_rejects_a_stage4_scored_cell_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cell.json"
            with self.assertRaises(Stage4RowRejected) as caught:
                run_ab._publish_cell(
                    {"task": "dna-insert", "success": True},
                    {"cell_path": str(path), "stage": 4, "stage4_pins": PINS, "host_class": "gcp"},
                )
            self.assertIn("missing GCP vm_name", str(caught.exception))
            self.assertFalse(path.exists())

    def test_ab_publish_writes_a_complete_stage4_cell(self):
        with mock.patch("obench.stage4.host_class", return_value="other"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "cell.json"
                run_ab._publish_cell(
                    scored_row(),
                    {"cell_path": str(path), "stage": 4, "stage4_pins": PINS, "host_class": "gcp"},
                )
                written = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(written["vm_name"], "vm-1")
        self.assertEqual(written["proxy_commit"], PINS["proxy_commit"])
        self.assertEqual(written["stage"], 4)
        self.assertIs(written["scored"], True)
        for field in GENOME_ROW_FIELDS:
            self.assertEqual(written[field], GENOME_IDENTITY[field])

    def test_ab_publish_allows_a_stage4_infra_cell_from_a_mac_mini(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cell.json"
            run_ab._publish_cell(
                {"task": "dna-insert", "failure_class": "infra"},
                {"cell_path": str(path), "stage": 4, "host_class": "mac-mini"},
            )
            written = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(written["failure_class"], "infra")
        self.assertEqual(written["stage"], 4)
        self.assertIs(written["scored"], False)
        self.assertIsNone(written.get("vm_name"))

    def test_suite_jsonl_matches_the_legacy_line_without_stage4(self):
        row = {field: None for field in ROW_FIELDS}
        row["run_id"] = "suite-plain"
        payload = _results_jsonl([row])
        expected = json.dumps(
            {key: row.get(key) for key in ROW_FIELDS},
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ) + "\n"
        self.assertEqual(payload.decode("utf-8"), expected)

    def test_suite_seal_rejects_a_scored_stage4_row_before_any_file(self):
        row = {field: None for field in ROW_FIELDS}
        row["stage"] = 4
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(SuiteRunError) as caught:
                _seal_suite_run(None, (), [row], root / "manifest.json")
            self.assertIn("missing GCP vm_name", str(caught.exception))
            self.assertEqual(list(root.iterdir()), [])

    def test_suite_jsonl_obeys_the_stage_env_and_keeps_an_exemption(self):
        plain = {field: None for field in ROW_FIELDS}
        plain["run_id"] = "env-scored"
        exempt = {field: None for field in ROW_FIELDS}
        exempt["run_id"] = "env-gate"
        exempt["gate_cell"] = True
        with mock.patch.dict(os.environ, {"OBENCH_STAGE": "4"}):
            with self.assertRaises(SuiteRunError) as caught:
                _results_jsonl([plain])
            self.assertIn("missing GCP vm_name", str(caught.exception))
            payload = _results_jsonl([exempt])
        written = json.loads(payload.decode("utf-8"))
        self.assertEqual(written["stage"], 4)
        self.assertIs(written["scored"], False)
        self.assertIs(written["gate_cell"], True)
        self.assertFalse(is_scored_row(written))
        self.assertTrue(in_stage4(written, environ={}))


class ScopeTests(unittest.TestCase):
    def test_guard_module_does_not_name_reflection_opencode_or_the_registry(self):
        text = Path(consider_stage4_write.__code__.co_filename).read_text(encoding="utf-8")
        for word in ("reflection", "opencode", "slots.yaml", "registry"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
