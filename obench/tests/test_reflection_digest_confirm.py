"""Digest exclusion still lets confirm=top finish the cell. A selection cap does not.

A selection pair refused for image_digest_mismatch is a finished selection row.
Under confirm=top it goes through _confirm_top, so earlier candidates are
confirmed when the cell is complete. The excluded row stays candidate null.
confirm=all only records it. A selection that hits the cell cap still returns
before confirmation; the report counts the earlier candidates as unresolved,
reason stopped_by_cap.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch as mock_patch

from obench.hardsuite import config as hs_config
from obench.reflection import credit_baseline as base
from obench.reflection import ideation as idn
from obench.reflection import patches as pt
from obench.reflection import report
from obench.reflection import runner as rn
from obench.tests.test_reflection_credit_baseline import ELF, OPUS
from obench.tests.test_reflection_frozen_images import OLD, OTHER, REF, _image_executor, _pilot
from obench.tests.test_reflection_spend_cap import Priced, _ideation_run, _install_baseline, _passes


def _alt(index, text, parent="parent-1"):
    patch = {"schema": pt.PATCH_SCHEMA, "ops": [{"op": "system_append", "text": text}]}
    return {"schema": idn.PROPOSAL_SCHEMA, "status": "accepted", "uncited": False, "index": index,
            "proposal_id": pt.patch_id(patch), "patch": patch, "parent_trial_id": parent,
            "task": ELF, "model": OPUS, "credit_method": "A", "citations": []}


def _write(run, proposals):
    (run / "ideation.jsonl").write_text("".join(json.dumps(row) + "\n" for row in proposals), encoding="utf-8")


def _draw(run, parent="parent-1"):
    (run / "credit_draw.json").write_text(json.dumps({
        f"{OPUS}/{ELF}": {"status": "IN", "picks": [
            {"draw_order": 1, "slot": 0, "trial_id": parent},
        ]},
    }), encoding="utf-8")


def _results(run):
    return rn.read_rows(run / "ideation_results.jsonl")


class _Selective(rn.FixtureExecutor):
    """Matching image id. The bad proposal's selection digest is flipped by the test."""

    def __init__(self, bad_id, image):
        super().__init__({})
        self.bad_id = bad_id
        self.image = image
        self.mismatch = False

    def run_trial(self, spec, run_dir):
        self.mismatch = "--select--" in spec.run_id and spec.patch_id == self.bad_id
        self.passes = {(spec.task, spec.model): 0 if "baseline" in spec.run_id else 1}
        result = super().run_trial(spec, run_dir)
        result.image = dict(self.image)
        return result


class DigestExclusion(unittest.TestCase):
    def _prepare(self):
        run = _pilot()
        image = {"ref": REF, "id": OLD, "matches_pin": True}
        base.run_baselines(run, [f"{OPUS}/{ELF}"], _image_executor(image, 0), n_trials=1)
        named = {"low": _alt(0, "low-pass"), "high": _alt(1, "high-pass"), "bad": _alt(2, "bad-digest")}
        _write(run, [named["low"], named["high"], named["bad"]])
        _draw(run)
        return run, named, _Selective(named["bad"]["proposal_id"], image)

    def _digest(self, executor):
        def digest(image_id):
            if executor.mismatch and image_id == OLD:
                return OTHER
            if isinstance(image_id, str) and image_id:
                return image_id
            return None
        return digest

    def _evaluate(self, run, named, executor, order, confirm="top"):
        kwargs = {"n_trials": 1, "confirm": confirm}
        if confirm == "top":
            kwargs["confirm_k"] = 2
        with mock_patch.object(rn, "local_image_digest", side_effect=self._digest(executor)), \
                mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            returned = [idn.evaluate(run, named[name], executor, **kwargs) for name in order]
        return decide, returned

    def _assert_once(self, rows, named):
        self.assertEqual(len(rows), 3)
        self.assertEqual(sorted(row["proposal_id"] for row in rows),
                         sorted(proposal["proposal_id"] for proposal in named.values()))

    def _assert_winners(self, run, rows, named):
        """Both real candidates are confirmed. The excluded row is not among them."""
        self._assert_once(rows, named)
        bad_id = named["bad"]["proposal_id"]
        winners = {row["proposal_id"] for row in rows if row.get("confirmed") is True}
        self.assertEqual(winners, {named["low"]["proposal_id"], named["high"]["proposal_id"]})
        ranked = [row["proposal_id"] for row in idn.top_candidates(rows, 5)]
        self.assertEqual(ranked, [named["low"]["proposal_id"], named["high"]["proposal_id"]])
        self.assertNotIn(bad_id, ranked)
        excluded = next(row for row in rows if row["proposal_id"] == bad_id)
        self.assertEqual(excluded["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertEqual(excluded["exclude_stage"], "selection")
        self.assertIsNone(excluded["candidate"])
        self.assertIsNone(excluded["confirmed"])
        self.assertIsNone(excluded["success"])
        self.assertIsNone(excluded["confirm_skipped"])
        self.assertIsNone(excluded["selection_beats_baseline"])
        self.assertIsNone(excluded["confirmation_run_dirs"])
        self.assertFalse((run / "ideation" / bad_id / "confirm").exists())
        pairs = [pair for pair in report.assemble(run)["excluded_pairs"] if pair["proposal_id"] == bad_id]
        self.assertEqual(pairs, [{
            "cell": f"{OPUS}/{ELF}", "proposal_id": bad_id, "stage": "selection",
            "reason": idn.IMAGE_DIGEST_MISMATCH,
        }])

    def test_last_exclusion_confirms_both_earlier_candidates(self):
        run, named, executor = self._prepare()
        decide, returned = self._evaluate(run, named, executor, ("low", "high", "bad"))
        self.assertEqual(decide.call_count, 4)  # two selections and two confirmations; the exclusion is not decided
        self.assertEqual(returned[-1]["proposal_id"], named["bad"]["proposal_id"])
        self.assertTrue(returned[-1]["excluded"])
        self._assert_winners(run, _results(run), named)
        self.assertEqual(len(executor.calls), 7)  # three selections, two confirmation pairs

    def test_an_exclusion_that_is_not_last_does_not_confirm_early(self):
        run, named, executor = self._prepare()
        with mock_patch.object(rn, "local_image_digest", side_effect=self._digest(executor)), \
                mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            idn.evaluate(run, named["bad"], executor, n_trials=1, confirm="top", confirm_k=2)
        self.assertEqual(decide.call_count, 0)
        self.assertEqual(len(executor.calls), 1)
        self.assertNotIn("--confirm", executor.calls[0].run_id)
        pending = _results(run)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertIsNone(pending[0]["candidate"])
        self.assertIsNone(pending[0]["confirmation_run_dirs"])

    def test_exclusion_first_or_middle_has_the_same_winners(self):
        winners = {}
        for name, order in (
            ("last", ("low", "high", "bad")),
            ("first", ("bad", "low", "high")),
            ("middle", ("low", "bad", "high")),
        ):
            with self.subTest(position=name):
                run, named, executor = self._prepare()
                decide, _returned = self._evaluate(run, named, executor, order)
                self.assertEqual(decide.call_count, 4)
                rows = _results(run)
                self._assert_winners(run, rows, named)
                winners[name] = [row["proposal_id"] for row in idn.top_candidates(rows, 5)]
                self.assertEqual(len(executor.calls), 7)
        self.assertEqual(winners["first"], winners["last"])
        self.assertEqual(winners["middle"], winners["last"])

    def test_confirm_all_records_the_exclusion_and_leaves_earlier_rows(self):
        run, named, executor = self._prepare()
        decide, _returned = self._evaluate(run, named, executor, ("low", "high"), confirm="all")
        self.assertEqual(decide.call_count, 4)
        before = {row["proposal_id"]: json.dumps(row, sort_keys=True) for row in _results(run)}
        self.assertEqual(set(before), {named["low"]["proposal_id"], named["high"]["proposal_id"]})
        calls = len(executor.calls)
        with mock_patch.object(rn, "local_image_digest", side_effect=self._digest(executor)), \
                mock_patch.object(idn, "decide", wraps=idn.decide) as excluded_decide:
            excluded = idn.evaluate(run, named["bad"], executor, n_trials=1, confirm="all")
        self.assertEqual(excluded_decide.call_count, 0)
        self.assertEqual(len(executor.calls) - calls, 1)
        self.assertNotIn("--confirm", executor.calls[-1].run_id)
        self.assertEqual(excluded["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertIsNone(excluded["candidate"])
        self.assertIsNone(excluded["success"])
        rows = _results(run)
        self._assert_once(rows, named)
        after = {row["proposal_id"]: json.dumps(row, sort_keys=True) for row in rows}
        self.assertEqual(after[named["low"]["proposal_id"]], before[named["low"]["proposal_id"]])
        self.assertEqual(after[named["high"]["proposal_id"]], before[named["high"]["proposal_id"]])
        bad = after[named["bad"]["proposal_id"]]
        self.assertEqual(sum(1 for row in rows if row["proposal_id"] == named["bad"]["proposal_id"]), 1)
        self.assertIn(idn.IMAGE_DIGEST_MISMATCH, bad)
        doc = report.assemble(run)
        confirmed = {row["proposal_id"]: row["confirmed"] for row in doc["table1"]}
        self.assertEqual(confirmed, {named["low"]["proposal_id"]: "yes", named["high"]["proposal_id"]: "yes"})
        self.assertEqual(doc["unresolved"], 0)
        self.assertNotIn(named["bad"]["proposal_id"], confirmed)


class SelectionCapReport(unittest.TestCase):
    def setUp(self):
        patcher = mock_patch.dict(os.environ, {hs_config.CUTOFF_ENV: ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _cell(self):
        run = _ideation_run()
        _install_baseline(run, completed=1)
        named = {"low": _alt(0, "low-cap"), "high": _alt(1, "high-cap"), "last": _alt(2, "cap-stop")}
        _write(run, [named["low"], named["high"], named["last"]])
        _draw(run)
        return run, named

    def test_a_waiting_cell_is_not_reported_as_unresolved(self):
        run, named = self._cell()
        stub = Priced(passes=_passes(ELF, 1), cost=1.0)
        idn.evaluate(run, named["low"], stub, n_trials=1, confirm="top", confirm_k=2)
        doc = report.assemble(run)
        self.assertEqual(doc["table1"], [])
        self.assertEqual(doc["unresolved"], 0)
        self.assertEqual(doc["confirmation_candidates"], 0)

    def test_last_selection_cap_counts_earlier_candidates_unresolved(self):
        run, named = self._cell()
        ledger = rn.SpendLedger(max_usd_per_cell=2.0)
        stub = Priced(passes=_passes(ELF, 1), cost=1.0)
        for name in ("low", "high"):
            idn.evaluate(run, named[name], stub, n_trials=1, spend_cap_usd=2.0, confirm="top",
                         confirm_k=2, ledger=ledger)
        self.assertEqual(len(stub.calls), 2)
        idn.evaluate(run, named["last"], stub, n_trials=1, spend_cap_usd=2.0, confirm="top",
                     confirm_k=2, ledger=ledger)
        self.assertEqual(len(stub.calls), 2)
        self.assertFalse(any("--confirm" in spec.run_id for spec in stub.calls))
        rows = _results(run)
        self.assertEqual(len(rows), 3)
        by_id = {row["proposal_id"]: row for row in rows}
        for name in ("low", "high"):
            row = by_id[named[name]["proposal_id"]]
            self.assertIs(row["candidate"], True)
            self.assertIsNone(row["confirmed"])
            self.assertIsNone(row["confirmation_run_dirs"])
            self.assertIsNone(row["confirm_skipped"])
            self.assertFalse(row.get("stopped_by_cap"))
        capped = by_id[named["last"]["proposal_id"]]
        self.assertTrue(capped["stopped_by_cap"])
        self.assertEqual(capped["stop_reason"], "max_usd_per_cell")
        self.assertIsNone(capped["candidate"])
        self.assertEqual(sum(1 for row in rows if row["proposal_id"] == named["last"]["proposal_id"]), 1)
        doc = report.assemble(run)
        self.assertEqual(doc["confirmed"], 0)
        self.assertEqual(doc["unresolved"], 2)
        self.assertEqual(doc["confirmation_candidates"], 2)
        self.assertEqual(doc["wilson_n"], 0)
        self.assertEqual(doc["confirm_skipped_not_top"], 0)
        self.assertEqual({row["proposal_id"] for row in doc["table1"]},
                         {named["low"]["proposal_id"], named["high"]["proposal_id"]})
        self.assertTrue(all(row["confirmed"] == "unresolved" and row["unresolved_reason"] == "stopped_by_cap"
                            and row["candidate"] == "yes" for row in doc["table1"]))
        text = report.render(doc)
        self.assertIn("0 confirmed out of 2, unresolved 2", text)
        self.assertIn("unresolved (stopped_by_cap)", text)
        self.assertIn("provisional because the cell never finished selection", text)
        self.assertNotIn(named["last"]["proposal_id"], text)

    def test_a_capped_cell_keeps_only_the_top_confirm_k(self):
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text("{}", encoding="utf-8")
        # Passes decide the rank. 4, 3, 2 are the top three; 1 is left out.
        candidates = []
        for index, passes in enumerate((1, 4, 3, 2)):
            candidates.append({
                "model": OPUS, "task": ELF, "parent_trial_id": f"parent-{index}",
                "proposal_id": f"patch-{passes}", "alternative_index": index,
                "draw_order": 1, "n_trials": 1, "candidate": True, "confirm": "top",
                "confirm_k": 3, "confirm_skipped": None, "confirmed": None,
                "selection_alt_passes": passes, "selection_baseline_passes": 0,
            })
        cap = {
            "model": OPUS, "task": ELF, "parent_trial_id": "parent-cap",
            "proposal_id": "patch-cap", "alternative_index": 9, "draw_order": 1,
            "n_trials": 1, "candidate": None, "confirm": "top", "confirm_k": 3,
            "confirm_skipped": None, "confirmed": None, "stopped_by_cap": True,
            "stop_reason": "max_usd_per_cell",
        }
        (run / "ideation_results.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in [*candidates, cap]), encoding="utf-8")
        doc = report.assemble(run)
        top = [row["proposal_id"] for row in idn.top_candidates(candidates, 3)]
        ranked = [row["proposal_id"] for row in sorted(candidates, key=idn._candidate_rank)[:3]]
        self.assertEqual(top, ranked)
        self.assertEqual(top, ["patch-4", "patch-3", "patch-2"])
        self.assertEqual(doc["unresolved"], 3)
        self.assertEqual(doc["confirmation_candidates"], 3)
        self.assertEqual(doc["confirmed"], 0)
        self.assertEqual([row["proposal_id"] for row in doc["table1"]], top)
        self.assertTrue(all(row["confirmed"] == "unresolved" and row["unresolved_reason"] == "stopped_by_cap"
                            for row in doc["table1"]))
        self.assertNotIn("patch-1", {row["proposal_id"] for row in doc["table1"]})
        stored = {row["proposal_id"]: row for row in rn.read_rows(run / "ideation_results.jsonl")}
        self.assertIs(stored["patch-1"]["candidate"], True)
        self.assertIsNone(stored["patch-1"]["confirm_skipped"])
        self.assertNotIn("stopped_by_cap", stored["patch-1"])
        text = report.render(doc)
        self.assertIn("0 confirmed out of 3, unresolved 3", text)
        self.assertIn("provisional because the cell never finished selection", text)
        self.assertNotIn("patch-1", text)


if __name__ == "__main__":
    unittest.main()
