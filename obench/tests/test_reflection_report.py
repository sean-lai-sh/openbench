"""Read-only reflection report. Offline; no model calls.

The 8-cell fixture matches the dry-run shape: 24 confirmation-stage rows,
96 confirm_skipped not_top, fresh baseline 10/30, Method B empty_window,
and no credit_agreement.jsonl.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from obench.reflection import ideation as idn
from obench.reflection import report
from obench.reflection import runner as rn
from obench.stats import wilson_ci


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _result(cell: str, draw: int, index: int, *, top: bool) -> dict:
    model, task = cell.split("/", 1)
    row = {
        "model": model, "task": task, "parent_trial_id": f"{cell}-d{draw}",
        "proposal_id": f"p-{cell}-{draw}-{index}", "alternative_index": index, "draw_order": draw,
        "n_trials": 30, "selection_baseline_passes": 10, "selection_baseline_completed": 30,
        "selection_alt_passes": 11, "selection_alt_completed": 30, "candidate": True,
        "confirm": "top", "confirm_k": 3, "alpha": 1.0, "baseline_commit": "a5c97168059d",
        "selection_fisher_p": 0.5,
    }
    if top:
        row.update(confirm_skipped=None, confirmed=False, success=False,
                   confirmation_baseline_passes=11, confirmation_baseline_completed=30,
                   confirmation_alt_passes=11, confirmation_alt_completed=30,
                   confirmation_beats_baseline=False, confirmation_complete=True,
                   confirmation_fisher_p=0.605415)
    else:
        row.update(confirm_skipped="not_top", confirmed=None, success=False)
    return row


def _eight_cells(run: Path) -> None:
    cells = [f"model-{i}/task-{i}" for i in range(8)]
    results = []
    credit_b = []
    baselines = {}
    proposals = []
    for cell in cells:
        baselines[cell] = {
            "passes": 10, "completed": 30, "n_trials": 30, "set_aside": 0, "workers": 1,
            "baseline_commit": "a5c97168059d", "stopped_by_cap": False,
            "image": {"id": "sha256:abc", "ref": "image:pinned"}, "image_matches_pin": False,
        }
        for draw in (1, 2, 3):
            credit_b.append({"trial_id": f"{cell}-d{draw}", "status": "empty_window"})
            for index in range(5):
                top = draw == 1 and index < 3
                row = _result(cell, draw, index, top=top)
                results.append(row)
                proposals.append({"status": "accepted", "proposal_id": row["proposal_id"],
                                  "parent_trial_id": row["parent_trial_id"]})
    (run / "credit_baseline.json").write_text(json.dumps(baselines), encoding="utf-8")
    _write_jsonl(run / "ideation_results.jsonl", results)
    _write_jsonl(run / "credit_b.jsonl", credit_b)
    _write_jsonl(run / "ideation.jsonl", proposals)


class HolmAndNull(unittest.TestCase):
    def test_holm_matches_the_step_down_rule(self):
        self.assertEqual(report.holm([0.01, 0.04, 0.03]), [0.03, 0.06, 0.06])
        self.assertEqual(report.holm([None, 0.5]), [None, 0.5])
        self.assertTrue(all(value == 1.0 for value in report.holm([0.605415, 0.605415, 0.605415])))

    def test_null_confirm_probability_is_half_the_non_ties(self):
        self.assertEqual(report.null_confirm_probability(1, 0.5), 0.25)
        self.assertEqual(report.null_confirm_probability(2, 0.5), 0.3125)
        self.assertEqual(report.null_confirm_probability(30, 0.0), 0.0)
        self.assertEqual(report.null_confirm_probability(30, 1.0), 0.0)


class DryRunShape(unittest.TestCase):
    def test_zero_confirmed_of_24_and_96_not_top_and_null_rate(self):
        run = Path(tempfile.mkdtemp())
        _eight_cells(run)
        before = sorted(p.relative_to(run).as_posix() for p in run.rglob("*"))
        doc = report.assemble(run)
        text = report.render(doc)
        after = sorted(p.relative_to(run).as_posix() for p in run.rglob("*"))
        self.assertEqual(after, before)
        self.assertEqual(doc["confirmed"], 0)
        self.assertEqual(doc["confirmation_candidates"], 24)
        self.assertEqual(doc["confirm_skipped_not_top"], 96)
        self.assertIn("0 confirmed out of 24", text)
        self.assertIn("confirm_skipped: not_top: 96", text)
        self.assertEqual(doc["agreement"]["status"], "not available")
        self.assertIn("empty_window", doc["agreement"]["reason"])
        self.assertNotIn("same_step", text)
        self.assertEqual(doc["corewars"]["status"], "not available")
        self.assertEqual(len(doc["cells"]), 8)
        for cell in doc["cells"]:
            self.assertIsInstance(cell["null_rate"], float)
            self.assertGreater(cell["null_rate"], 0.0)
            self.assertLess(cell["null_rate"], 1.0)
            self.assertIsInstance(cell["expected_null_count"], float)
            self.assertEqual(cell["number_confirmed"], 0)
            self.assertEqual(cell["any_confirmed"], "no")
            self.assertEqual(cell["unique_patches"], 3)
        self.assertIsInstance(doc["cell_null_rate"], float)
        self.assertIn("Null rate:", text)
        self.assertNotIn("Null rate: not available", text)
        ranks = {}
        for row in doc["table1"]:
            ranks.setdefault(row["cell"], []).append((row["rank"], row["draw_order"], row["confirmed"]))
            self.assertEqual(row["duplicate_patch"], "no")
            self.assertEqual(row["selection"], "11/30")
            self.assertEqual(row["fresh_baseline"], "10/30")
            self.assertEqual(row["confirmation"], "11/30")
            self.assertEqual(row["confirmation_baseline"], "11/30")
            self.assertEqual(row["candidate"], "yes")
            self.assertEqual(row["selection_gain"], "+1")
            self.assertEqual(row["confirmation_gain"], "+0")
            self.assertEqual(row["holm_across"], "1.000000")
        for cell_ranks in ranks.values():
            self.assertEqual(sorted(rank for rank, _, _ in cell_ranks), [1, 2, 3])
            self.assertTrue(all(draw == 1 and confirmed == "no" for _, draw, confirmed in cell_ranks))

    def test_empty_window_agreement_file_is_not_quoted(self):
        run = Path(tempfile.mkdtemp())
        _eight_cells(run)
        _write_jsonl(run / "credit_agreement.jsonl", [
            {"same_step": True, "probe_error": False, "earliest_near_error_step": None, "method_b_status": "empty_window"},
        ])
        doc = report.assemble(run)
        self.assertEqual(doc["agreement"]["status"], "not available")
        self.assertNotIn("same_step", report.render(doc))

    def test_recorded_agreement_is_read_when_method_b_has_a_window(self):
        run = Path(tempfile.mkdtemp())
        _write_jsonl(run / "credit_b.jsonl", [{"trial_id": "t", "status": "ok"}])
        _write_jsonl(run / "credit_agreement.jsonl", [
            {"same_step": True, "probe_error": True, "earliest_near_error_step": 2},
            {"same_step": False, "probe_error": False, "earliest_near_error_step": None},
        ])
        doc = report.assemble(run)
        self.assertEqual(doc["agreement"]["status"], "present")
        self.assertEqual(doc["agreement"]["rows"], 2)
        self.assertEqual(doc["agreement"]["same_step"], 1)
        self.assertEqual(doc["agreement"]["probe_errors"], 1)
        self.assertEqual(doc["agreement"]["earliest_near_error"], 1)

    def test_missing_credit_b_file_makes_agreement_not_available(self):
        """An agreement file is not Method B evidence when credit_b.jsonl is absent.

        REPORT.md: a missing Method B file is ``not available``, including
        when credit_agreement.jsonl is present and same_step is filled in.
        """
        run = Path(tempfile.mkdtemp())
        _write_jsonl(run / "credit_agreement.jsonl", [
            {"same_step": True, "probe_error": False, "earliest_near_error_step": None,
             "method_b_status": "empty_window"},
        ])
        doc = report.assemble(run)
        self.assertEqual(doc["agreement"]["status"], "not available")
        self.assertNotIn("rows", doc["agreement"])
        self.assertIn("credit_b.jsonl", doc["agreement"]["reason"])
        self.assertNotIn("same_step", report.render(doc))
        self.assertFalse((run / "credit_b.jsonl").exists())

    def test_confirm_all_ranks_recovered_draw_order_before_index(self):
        """confirm=all leaves draw_order null. Rank from credit_draw.json first.

        Highest selection passes still win. Among ties, an earlier draw
        outranks a later draw that has a lower alternative index and an
        earlier proposal id. Remaining ties use lower index, then proposal id.
        """
        run = Path(tempfile.mkdtemp())
        (run / "credit_draw.json").write_text(json.dumps({
            "m/task": {"status": "IN", "picks": [
                {"draw_order": 1, "slot": 0, "trial_id": "early"},
                {"draw_order": 2, "slot": 1, "trial_id": "late"},
                {"draw_order": 3, "slot": 2, "trial_id": "most"},
            ]},
        }), encoding="utf-8")

        def row(parent, proposal, index, passes):
            return {
                "model": "m", "task": "task", "parent_trial_id": parent,
                "proposal_id": proposal, "alternative_index": index, "draw_order": None,
                "confirm": "all", "confirm_k": 1, "confirm_skipped": None,
                "n_trials": 30, "candidate": True, "confirmed": False,
                "selection_baseline_passes": 10, "selection_alt_passes": passes,
                "confirmation_complete": True,
                "confirmation_alt_passes": passes, "confirmation_alt_completed": 30,
                "confirmation_baseline_passes": 10, "confirmation_baseline_completed": 30,
                "confirmation_beats_baseline": passes > 10,
            }

        # Written in the order a null draw_order would rank: lower index first.
        _write_jsonl(run / "ideation_results.jsonl", [
            row("late", "a-late", 0, 12),
            row("early", "z-early", 1, 12),
            row("early", "m-early", 5, 12),
            row("early", "a-tie", 1, 12),
            row("most", "zzz", 9, 20),
        ])
        doc = report.assemble(run)
        ranked = [(item["rank"], item["proposal_id"], item["draw_order"]) for item in doc["table1"]]
        self.assertEqual(ranked, [
            (1, "zzz", 3),
            (2, "a-tie", 1),
            (3, "z-early", 1),
            (4, "m-early", 1),
            (5, "a-late", 2),
        ])


class SpendAndLimits(unittest.TestCase):
    def test_history_counts_once_and_root_is_excluded(self):
        run = Path(tempfile.mkdtemp())
        _write_jsonl(run / "trials.jsonl", [
            {"trial_id": "root-only", "cost_usd": 1000.0, "status": "timeout", "model": "m", "task": "t"},
            {"trial_id": "shared", "cost_usd": 1000.0, "status": "completed"},
        ])
        _write_jsonl(run / "credit_baseline" / "history" / "old" / "trials.jsonl", [
            {"trial_id": "shared", "cost_usd": 4.0, "status": "provider_blocked", "model": "m", "task": "t"},
            {"trial_id": "history-only", "cost_usd": 1.5, "status": "error", "model": "m", "task": "t"},
        ])
        _write_jsonl(run / "credit_baseline" / "runs" / "m__t" / "trials.jsonl", [
            {"trial_id": "shared", "cost_usd": 9.0, "status": "completed", "model": "m", "task": "t"},
            {"trial_id": "base", "cost_usd": 0.25, "status": "completed", "model": "m", "task": "t"},
        ])
        _write_jsonl(run / "ideation" / "p1" / "select" / "trials.jsonl", [
            {"trial_id": "sel", "cost_usd": 0.5, "status": "completed", "model": "m", "task": "t"},
        ])
        doc = report.assemble(run)
        ledger = rn.SpendLedger()
        ledger.seed_run(run)
        self.assertEqual(doc["spend"]["total_usd"], ledger.spent_total())
        self.assertEqual(doc["spend"]["total_usd"], 6.25)  # 4 + 1.5 + 0.25 + 0.5; shared once, root ignored
        self.assertEqual(doc["spend"]["history_usd"], 5.5)
        self.assertEqual(doc["spend"]["root_rows"], 2)
        self.assertEqual(doc["spend"]["set_aside"], 1)
        self.assertEqual(doc["spend"]["infra"], 1)
        arms = {row["arm"]: row for row in doc["spend"]["arms"]}
        self.assertEqual(arms["credit_baseline/runs/m__t"]["cost_usd"], 0.25)
        self.assertEqual(arms["credit_baseline/runs/m__t"]["trials"], 1)
        self.assertNotIn("credit_baseline/history/old", arms)
        self.assertIn("history", report.render(doc))

    def test_cap_stop_is_unresolved_and_near_zero_baseline_notes_absolute_passes(self):
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text(json.dumps({
            "m/tiny": {"passes": 0, "completed": 30, "n_trials": 30, "set_aside": 0, "workers": 1,
                       "baseline_commit": "abc", "image": {"id": "sha256:z"}, "image_matches_pin": None},
        }), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [
            {"model": "m", "task": "tiny", "parent_trial_id": "t", "proposal_id": "patch-a",
             "alternative_index": 0, "draw_order": 1, "n_trials": 30, "candidate": True,
             "selection_baseline_passes": 0, "selection_alt_passes": 2,
             "confirm_skipped": None, "confirmed": None, "stopped_by_cap": True,
             "confirmation_alt_passes": 2, "confirmation_fisher_p": None},
            {"model": "m", "task": "tiny", "parent_trial_id": "t2", "proposal_id": "patch-a",
             "alternative_index": 0, "draw_order": 2, "n_trials": 30, "candidate": True,
             "confirm_skipped": "not_top", "confirmed": None},
        ])
        _write_jsonl(run / "ideation.jsonl", [
            {"status": "accepted", "proposal_id": "patch-a", "parent_trial_id": "t"},
            {"status": "accepted", "proposal_id": "patch-a", "parent_trial_id": "t2"},
        ])
        _write_jsonl(run / "ideation" / "patch-a" / "select" / "trials.jsonl", [
            {"trial_id": "a", "task": "query-optimize", "runtime_ratio": 1.5, "cost_usd": 0.01,
             "status": "completed", "host_load": {"cpus": 4, "start": [0.1], "end": [0.2]}},
            {"trial_id": "b", "task": "query-optimize", "runtime_ratio": 2.5, "cost_usd": 0.01,
             "status": "completed", "host_load": {"cpus": 4, "start": [0.3], "end": [0.4]}},
        ])
        doc = report.assemble(run)
        self.assertEqual(doc["table1"][0]["confirmed"], "unresolved")
        self.assertEqual(doc["table1"][0]["duplicate_patch"], "yes")
        self.assertEqual(doc["cells"][0]["extreme"], "near-0")
        self.assertIsNone(doc["cells"][0]["null_rate"])
        self.assertEqual(doc["wilson_n"], 0)
        text = report.render(doc)
        self.assertIn("unresolved", text)
        self.assertIn("confirmation passes: 2", text)
        self.assertIn("not available", text)  # null estimate, fisher p, agreement, corewars
        self.assertIn("near-0", text)

    def test_capped_confirmation_baseline_is_unresolved_even_if_the_alternative_beat(self):
        """Alt 18/30 finished; confirmation baseline stopped at 8 of 12.

        Either arm short of N is unresolved. ``confirmation_beats_baseline``
        does not override that. A row that did finish both arms is still yes.
        """
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text(json.dumps({
            "m/task": {"passes": 10, "completed": 30, "n_trials": 30, "set_aside": 0, "workers": 1,
                       "baseline_commit": "abc", "image": {"id": "sha256:z"}, "image_matches_pin": True},
        }), encoding="utf-8")
        capped = {
            "model": "m", "task": "task", "parent_trial_id": "beat", "proposal_id": "patch-beat",
            "alternative_index": 0, "draw_order": 1, "n_trials": 30, "candidate": True,
            "confirm_skipped": None, "stopped_by_cap": True, "confirmed": None,
            "selection_baseline_passes": 10, "selection_alt_passes": 18,
            "confirmation_alt_passes": 18, "confirmation_alt_completed": 30,
            "confirmation_baseline_passes": 8, "confirmation_baseline_completed": 12,
            "confirmation_beats_baseline": True, "confirmation_complete": False,
            "confirmation_fisher_p": None,
        }
        both = {
            "model": "m", "task": "task", "parent_trial_id": "done", "proposal_id": "patch-done",
            "alternative_index": 0, "draw_order": 2, "n_trials": 30, "candidate": True,
            "confirm_skipped": None, "stopped_by_cap": True, "confirmed": True,
            "confirmation_alt_passes": 20, "confirmation_alt_completed": 30,
            "confirmation_baseline_passes": 10, "confirmation_baseline_completed": 30,
            "confirmation_beats_baseline": True, "confirmation_complete": True,
        }
        _write_jsonl(run / "ideation_results.jsonl", [capped, both])
        doc = report.assemble(run)
        by_parent = {row["parent_trial_id"]: row["confirmed"] for row in doc["table1"]}
        self.assertEqual(by_parent["beat"], "unresolved")
        self.assertEqual(by_parent["done"], "yes")
        self.assertEqual(report._confirmed_text(capped), "unresolved")
        self.assertEqual(doc["confirmed"], 1)
        self.assertEqual(doc["unresolved"], 1)
        self.assertEqual(doc["confirmation_candidates"], 2)
        self.assertEqual(doc["wilson_n"], 1)
        text = report.render(doc)
        self.assertIn("1 confirmed out of 2, unresolved 1", text)
        self.assertIn("computed over resolved rows only, n=1", text)
        self.assertEqual(doc["wilson"], wilson_ci(1, 1))

    def test_near_30_baseline_skips_the_null_estimate(self):
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text(json.dumps({
            "m/high": {"passes": 29, "completed": 30, "n_trials": 30, "set_aside": 0, "workers": 1,
                       "baseline_commit": "abc", "image": {"id": "sha256:z"}, "image_matches_pin": False},
            "m/full": {"passes": 30, "completed": 30, "n_trials": 30, "set_aside": 0, "workers": 1,
                       "baseline_commit": "abc", "image": {"id": "sha256:z"}, "image_matches_pin": False},
        }), encoding="utf-8")
        rows = []
        for task, parent, passes in (("high", "h", 29), ("full", "f", 30)):
            rows.append({
                "model": "m", "task": task, "parent_trial_id": parent, "proposal_id": f"patch-{task}",
                "alternative_index": 0, "draw_order": 1, "n_trials": 30, "candidate": True,
                "confirm_skipped": None, "confirmed": False,
                "confirmation_alt_passes": passes, "confirmation_alt_completed": 30,
                "confirmation_baseline_passes": passes, "confirmation_baseline_completed": 30,
                "confirmation_complete": True, "confirmation_beats_baseline": False,
                "selection_baseline_passes": passes, "selection_alt_passes": passes,
            })
        # Two Table 1 rows, one patch: the cell flag must say yes.
        rows.append(dict(rows[0], parent_trial_id="h2", proposal_id="patch-high", alternative_index=1))
        _write_jsonl(run / "ideation_results.jsonl", rows)
        doc = report.assemble(run)
        by_cell = {cell["cell"]: cell for cell in doc["cells"]}
        self.assertEqual(by_cell["m/high"]["extreme"], "near-30")
        self.assertEqual(by_cell["m/full"]["extreme"], "near-30")
        self.assertIsNone(by_cell["m/high"]["null_rate"])
        self.assertIsNone(by_cell["m/full"]["expected_null_count"])
        self.assertEqual(by_cell["m/high"]["duplicate_patches"], "yes")
        self.assertEqual(by_cell["m/high"]["unique_patches"], 1)
        self.assertIsNone(doc["expected_null_count"])
        text = report.render(doc)
        self.assertIn("near-30", text)
        self.assertIn("confirmation passes: 29, 29", text)
        self.assertIn("confirmation passes: 30", text)
        self.assertIn("Provisional thresholds", text)

    def test_cli_refuses_to_write_inside_the_run_and_writes_outside_it(self):
        run = Path(tempfile.mkdtemp())
        _eight_cells(run)
        with self.assertRaises(SystemExit):
            report.main(["--run", str(run), "--out", str(run / "report.md")])
        self.assertFalse((run / "report.md").exists())
        out = Path(tempfile.mkdtemp()) / "report.md"
        self.assertEqual(report.main(["--run", str(run), "--out", str(out)]), 0)
        text = out.read_text(encoding="utf-8")
        self.assertIn("0 confirmed out of 24", text)
        self.assertIn("confirm_skipped: not_top: 96", text)
        self.assertFalse((run / "credit_agreement.jsonl").exists())


def _baseline_row(passes: int, n: int = 30, **extra) -> dict:
    row = {
        "passes": passes, "completed": n, "n_trials": n, "set_aside": 0, "workers": 1,
        "baseline_commit": "abc", "stopped_by_cap": False,
        "image": {"id": "sha256:abc", "ref": "image:pinned"}, "image_matches_pin": False,
    }
    row.update(extra)
    return row


def _confirmation_row(cell: str, index: int, *, confirm_k: int = 3) -> dict:
    """A finished confirmation that does not beat the fresh baseline."""
    model, task = cell.split("/", 1)
    return {
        "model": model, "task": task, "parent_trial_id": f"{cell}-{index}",
        "proposal_id": f"p-{cell}-{index}", "alternative_index": index, "draw_order": 1,
        "n_trials": 30, "selection_baseline_passes": 10, "selection_baseline_completed": 30,
        "selection_alt_passes": 12, "selection_alt_completed": 30, "candidate": True,
        "confirm": "top", "confirm_k": confirm_k, "alpha": 1.0, "baseline_commit": "abc",
        "confirm_skipped": None, "confirmed": False, "success": False,
        "confirmation_baseline_passes": 10, "confirmation_baseline_completed": 30,
        "confirmation_alt_passes": 10, "confirmation_alt_completed": 30,
        "confirmation_beats_baseline": False, "confirmation_complete": True,
        "confirmation_fisher_p": 0.2,
    }


def _normalized_report(run: Path) -> str:
    """Render with the temp run path replaced, so a hash can be compared."""
    return report.render(report.assemble(run)).replace(str(run), "RUN")


# Renders from main 553e42fe87db196247204ff09555f266a4fc2fe1, path-normalized.
# A zero no-headroom count must leave these byte-identical.
_EIGHT_CELL_SHA256 = "dc7694f420581d41945635fb486fb2ab6d11186e7fe3f0a02dc16bfbc19060e5"
_EIGHT_CELL_NO_BASELINE_SHA256 = "1e97232b1b20e8e79bb6281edffd9bc72c52dafdb6d221c14dbd84a642272610"
_NO_HEADROOM_REASON = "no headroom: fresh baseline 30/30, pilot-3 failure did not reproduce"


class NoHeadroomCells(unittest.TestCase):
    def test_full_baseline_without_rows_counts_as_not_confirmed(self):
        """One 30/30 cell with no rows, one cell with three confirmation rows.

        Slots are the run's recorded confirm_k (3). The headline denominator
        is Table 1 plus those slots. Wilson includes them. Holm does not.
        """
        run = Path(tempfile.mkdtemp())
        saturated, open_cell = "opus/saturated", "opus/open"
        (run / "credit_baseline.json").write_text(json.dumps({
            saturated: _baseline_row(30),
            open_cell: _baseline_row(10),
        }), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [
            _confirmation_row(open_cell, index) for index in range(3)
        ])
        doc = report.assemble(run)
        text = report.render(doc)
        by_cell = {cell["cell"]: cell for cell in doc["cells"]}
        q = report.null_confirm_probability(30, 10 / 30)
        self.assertEqual(doc["confirmed"], 0)
        self.assertEqual(doc["unresolved"], 0)
        self.assertEqual(doc["confirmation_candidates"], 3)
        self.assertEqual(doc["no_headroom"], 3)
        self.assertEqual(doc["no_headroom_cells"], [{
            "cell": saturated,
            "baseline_passes": 30,
            "n_trials": 30,
            "slots": 3,
            "reason": _NO_HEADROOM_REASON,
        }])
        self.assertEqual(doc["wilson_n"], 6)
        self.assertEqual(doc["wilson"], wilson_ci(0, 6))
        self.assertEqual(doc["holm_family"], 3)
        self.assertEqual(doc["cell_count"], 2)
        self.assertEqual(doc["cells_with_confirmation"], 0)
        self.assertAlmostEqual(doc["expected_null_count"], 3 * q)
        self.assertAlmostEqual(doc["cell_null_rate"], by_cell[open_cell]["null_rate"])
        self.assertAlmostEqual(doc["cell_null_expected"], by_cell[open_cell]["null_rate"])
        self.assertIsNone(by_cell[saturated]["q"])
        self.assertIsNone(by_cell[saturated]["null_rate"])
        self.assertIsNone(by_cell[saturated]["expected_null_count"])
        self.assertEqual(by_cell[saturated]["m"], 0)
        self.assertEqual(by_cell[saturated]["any_confirmed"], "no (no headroom)")
        self.assertEqual(by_cell[saturated]["number_confirmed"], 0)
        self.assertEqual(by_cell[open_cell]["any_confirmed"], "no")
        self.assertNotIn(saturated, {row["cell"] for row in doc["table1"]})
        self.assertEqual(len(doc["table1"]), 3)
        self.assertIn(
            "Confirmed candidates: 0 confirmed out of 6, unresolved 0, no headroom 3. ",
            text,
        )
        self.assertIn("computed over resolved confirmation rows and no-headroom slots, n=6", text)
        self.assertIn(f"{saturated}: {_NO_HEADROOM_REASON}", text.splitlines())
        self.assertIn("no (no headroom)", text)
        self.assertIn("Holm family size: 3.", text)
        self.assertIn("Cells with >=1 confirmation: 0 out of 2.", text)
        self.assertIn("no Fisher p and no q", text)

    def test_29_of_30_with_no_rows_is_not_no_headroom(self):
        """29/30 is near the edge for the null estimate, and it still has a miss to beat."""
        run = Path(tempfile.mkdtemp())
        high, open_cell = "opus/high", "opus/open"
        (run / "credit_baseline.json").write_text(json.dumps({
            high: _baseline_row(29),
            open_cell: _baseline_row(10),
        }), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [
            _confirmation_row(open_cell, index) for index in range(3)
        ])
        doc = report.assemble(run)
        text = report.render(doc)
        by_cell = {cell["cell"]: cell for cell in doc["cells"]}
        self.assertEqual(doc["no_headroom"], 0)
        self.assertEqual(doc["no_headroom_cells"], [])
        self.assertEqual(doc["confirmation_candidates"], 3)
        self.assertEqual(doc["wilson_n"], 3)
        self.assertEqual(doc["holm_family"], 3)
        self.assertEqual(by_cell[high]["any_confirmed"], "no")
        self.assertEqual(by_cell[high]["extreme"], "near-30")
        self.assertEqual(by_cell[high]["baseline_passes"], 29)
        self.assertIn("Confirmed candidates: 0 confirmed out of 3, unresolved 0. ", text)
        self.assertNotIn("no headroom", text)
        self.assertNotIn("no (no headroom)", text)

    def test_full_baseline_with_confirmation_rows_is_a_normal_cell(self):
        run = Path(tempfile.mkdtemp())
        cell = "opus/saturated"
        (run / "credit_baseline.json").write_text(json.dumps({
            cell: _baseline_row(30),
        }), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [
            _confirmation_row(cell, index) for index in range(3)
        ])
        doc = report.assemble(run)
        text = report.render(doc)
        self.assertEqual(doc["no_headroom"], 0)
        self.assertEqual(doc["no_headroom_cells"], [])
        self.assertEqual(doc["confirmation_candidates"], 3)
        self.assertEqual(doc["wilson_n"], 3)
        self.assertEqual(doc["holm_family"], 3)
        self.assertEqual(doc["cells"][0]["any_confirmed"], "no")
        self.assertEqual(doc["cells"][0]["extreme"], "near-30")
        self.assertEqual(len(doc["table1"]), 3)
        self.assertTrue(all(row["confirmed"] == "no" for row in doc["table1"]))
        self.assertIsNone(doc["expected_null_count"])
        self.assertIn("Confirmed candidates: 0 confirmed out of 3, unresolved 0. ", text)
        self.assertIn("computed over resolved rows only, n=3", text)
        self.assertNotIn("no headroom", text)

    def test_full_baseline_with_only_not_top_rows_is_not_skipped(self):
        """Any ideation result row, including not_top, means the cell was not skipped."""
        run = Path(tempfile.mkdtemp())
        cell = "opus/saturated"
        model, task = cell.split("/", 1)
        (run / "credit_baseline.json").write_text(json.dumps({cell: _baseline_row(30)}), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [{
            "model": model, "task": task, "parent_trial_id": f"{cell}-0",
            "proposal_id": "p-not-top", "alternative_index": 0, "draw_order": 1,
            "n_trials": 30, "candidate": True, "confirm": "top", "confirm_k": 3,
            "confirm_skipped": "not_top", "confirmed": None,
            "selection_baseline_passes": 30, "selection_alt_passes": 30,
        }])
        doc = report.assemble(run)
        text = report.render(doc)
        self.assertEqual(doc["no_headroom"], 0)
        self.assertEqual(doc["no_candidate"], 2)
        self.assertEqual(doc["no_candidate_cells"], [{
            "cell": cell,
            "candidates": 1,
            "confirm_k": 3,
            "slots": 2,
            "reason": "no candidate: fewer than 3 arms beat the fresh baseline",
        }])
        self.assertEqual(doc["confirmation_candidates"], 0)
        self.assertEqual(doc["wilson_n"], 2)
        self.assertEqual(doc["holm_family"], 0)
        self.assertEqual(doc["table1"], [])
        self.assertEqual(doc["cells"][0]["any_confirmed"], "no (no candidate)")
        self.assertIn("Confirmed candidates: 0 confirmed out of 2, unresolved 0, no candidate 2. ", text)
        self.assertNotIn("no headroom", text)

    def test_cap_stop_at_30_of_30_is_not_no_headroom(self):
        """``_baseline_rate`` returns no rate for a cap stop, so the cell is not full."""
        run = Path(tempfile.mkdtemp())
        cell = "opus/saturated"
        (run / "credit_baseline.json").write_text(json.dumps({
            cell: _baseline_row(30, stopped_by_cap=True),
        }), encoding="utf-8")
        doc = report.assemble(run)
        self.assertEqual(doc["no_headroom"], 0)
        self.assertEqual(doc["no_headroom_cells"], [])
        self.assertEqual(doc["cells"][0]["any_confirmed"], "no")
        self.assertIsNone(doc["cells"][0]["baseline_passes"])
        self.assertNotIn("no headroom", report.render(doc))

    def test_no_result_rows_fall_back_to_the_default_confirm_k(self):
        run = Path(tempfile.mkdtemp())
        cell = "opus/saturated"
        (run / "credit_baseline.json").write_text(json.dumps({cell: _baseline_row(30)}), encoding="utf-8")
        self.assertFalse((run / "ideation_results.jsonl").exists())
        doc = report.assemble(run)
        text = report.render(doc)
        self.assertEqual(doc["no_headroom"], idn.DEFAULT_CONFIRM_K)
        self.assertEqual(doc["no_headroom_cells"][0]["slots"], idn.DEFAULT_CONFIRM_K)
        self.assertEqual(doc["wilson_n"], idn.DEFAULT_CONFIRM_K)
        self.assertEqual(doc["holm_family"], 0)
        self.assertIsNone(doc["expected_null_count"])
        self.assertEqual(doc["cell_count"], 1)
        self.assertEqual(doc["cells_with_confirmation"], 0)
        self.assertEqual(doc["cells"][0]["any_confirmed"], "no (no headroom)")
        self.assertIn(
            f"Confirmed candidates: 0 confirmed out of {idn.DEFAULT_CONFIRM_K}, unresolved 0, "
            f"no headroom {idn.DEFAULT_CONFIRM_K}. ",
            text,
        )
        self.assertIn(f"{cell}: {_NO_HEADROOM_REASON}", text.splitlines())

    def test_renders_without_a_full_baseline_stay_byte_identical(self):
        """No credit_baseline.json, or no 30/30 cell, keeps the previous markdown."""
        run = Path(tempfile.mkdtemp())
        _eight_cells(run)
        text = _normalized_report(run)
        self.assertIn(
            "Confirmed candidates: 0 confirmed out of 24, unresolved 0. "
            "Wilson 95% CI [0.0000, 0.1380] (computed over resolved rows only, n=24). "
            "Expected null count: 10.6930.",
            text,
        )
        self.assertNotIn("no headroom", text)
        self.assertNotIn("no candidate", text)
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), _EIGHT_CELL_SHA256)
        doc = report.assemble(run)
        self.assertEqual(doc["no_headroom"], 0)
        self.assertEqual(doc["no_headroom_cells"], [])
        self.assertEqual(doc["no_candidate"], 0)
        self.assertEqual(doc["no_candidate_cells"], [])
        self.assertIsNone(doc["drawn_cells"])
        self.assertIsNone(doc["denominator_warning"])
        self.assertEqual(doc["wilson_n"], 24)
        self.assertEqual(doc["holm_family"], 24)
        (run / "credit_baseline.json").unlink()
        bare = _normalized_report(run)
        self.assertNotIn("no headroom", bare)
        self.assertIn("Confirmed candidates: 0 confirmed out of 24, unresolved 0. ", bare)
        self.assertEqual(hashlib.sha256(bare.encode()).hexdigest(), _EIGHT_CELL_NO_BASELINE_SHA256)
        bare_doc = report.assemble(run)
        self.assertEqual(bare_doc["no_headroom"], 0)
        self.assertEqual(bare_doc["no_candidate"], 0)


def _lost_row(cell: str, index: int, *, confirm_k: int = 3) -> dict:
    """A finished selection arm that did not beat the fresh baseline."""
    model, task = cell.split("/", 1)
    return {
        "model": model, "task": task, "parent_trial_id": f"{cell}-{index}",
        "proposal_id": f"p-{cell}-{index}", "alternative_index": index, "draw_order": 1,
        "n_trials": 30, "candidate": False, "confirm": "top", "confirm_k": confirm_k,
        "confirm_skipped": None, "confirmed": None,
        "selection_baseline_passes": 10, "selection_baseline_completed": 30,
        "selection_alt_passes": 10, "selection_alt_completed": 30,
    }


def _in_draw(run: Path, cells: list[str]) -> None:
    doc = {
        cell: {"status": "IN", "picks": [{"draw_order": 1, "slot": 0, "trial_id": f"{cell}-d"}]}
        for cell in cells
    }
    (run / "credit_draw.json").write_text(json.dumps(doc), encoding="utf-8")


_NO_CANDIDATE_REASON = "no candidate: fewer than 3 arms beat the fresh baseline"


class NoCandidateCells(unittest.TestCase):
    def _run(self, extra_drawn: list[str] | None = None) -> Path:
        run = Path(tempfile.mkdtemp())
        saturated, one, none = "opus/saturated", "opus/one", "opus/none"
        (run / "credit_baseline.json").write_text(json.dumps({
            saturated: _baseline_row(30),
            one: _baseline_row(10),
            none: _baseline_row(10),
        }), encoding="utf-8")
        _write_jsonl(run / "ideation_results.jsonl", [
            _confirmation_row(one, 0),
            _lost_row(none, 0),
            _lost_row(none, 1),
        ])
        drawn = [saturated, one, none]
        if extra_drawn:
            drawn.extend(extra_drawn)
        _in_draw(run, drawn)
        return run

    def test_shortfalls_fill_the_drawn_cell_plan(self):
        """One candidate, zero candidates, and a 30/30 cell with no rows.

        1 Table 1 row + 2 no-candidate slots + 3 no-candidate slots + 3
        no-headroom slots is 9, which is confirm_k 3 times 3 drawn cells.
        """
        run = self._run()
        doc = report.assemble(run)
        text = report.render(doc)
        by_cell = {cell["cell"]: cell for cell in doc["cells"]}
        q = report.null_confirm_probability(30, 10 / 30)
        self.assertEqual(doc["confirmation_candidates"], 1)
        self.assertEqual(doc["no_headroom"], 3)
        self.assertEqual(doc["no_candidate"], 5)
        self.assertEqual(doc["no_candidate_cells"], [
            {
                "cell": "opus/none", "candidates": 0, "confirm_k": 3, "slots": 3,
                "reason": _NO_CANDIDATE_REASON,
            },
            {
                "cell": "opus/one", "candidates": 1, "confirm_k": 3, "slots": 2,
                "reason": _NO_CANDIDATE_REASON,
            },
        ])
        self.assertEqual(doc["confirmed"], 0)
        self.assertEqual(doc["unresolved"], 0)
        self.assertEqual(doc["wilson_n"], 9)
        self.assertEqual(doc["wilson"], wilson_ci(0, 9))
        self.assertEqual(doc["holm_family"], 1)
        self.assertEqual(sorted(doc["drawn_cells"]), ["opus/none", "opus/one", "opus/saturated"])
        self.assertIsNone(doc["denominator_warning"])
        self.assertEqual(doc["cell_count"], 3)
        self.assertEqual(doc["cells_with_confirmation"], 0)
        self.assertEqual(by_cell["opus/saturated"]["any_confirmed"], "no (no headroom)")
        self.assertEqual(by_cell["opus/one"]["any_confirmed"], "no (no candidate)")
        self.assertEqual(by_cell["opus/none"]["any_confirmed"], "no (no candidate)")
        self.assertEqual(by_cell["opus/one"]["number_confirmed"], 0)
        self.assertIsNone(by_cell["opus/none"]["expected_null_count"])
        self.assertIsNone(by_cell["opus/none"]["null_rate"])
        self.assertIsNone(by_cell["opus/none"]["q"])
        self.assertAlmostEqual(doc["expected_null_count"], q)
        self.assertAlmostEqual(doc["cell_null_rate"], by_cell["opus/one"]["null_rate"])
        self.assertIn(
            "Confirmed candidates: 0 confirmed out of 9, unresolved 0, no headroom 3, no candidate 5. ",
            text,
        )
        self.assertIn(
            "computed over resolved confirmation rows, no-headroom slots, and no-candidate slots, n=9",
            text,
        )
        self.assertIn(f"opus/saturated: {_NO_HEADROOM_REASON}", text.splitlines())
        self.assertIn(f"opus/one: {_NO_CANDIDATE_REASON}", text.splitlines())
        self.assertIn(f"opus/none: {_NO_CANDIDATE_REASON}", text.splitlines())
        self.assertIn("no (no candidate)", text)
        self.assertIn("Holm family size: 1.", text)
        self.assertIn("Cells with >=1 confirmation: 0 out of 3.", text)
        self.assertNotIn("Denominator check:", text)

    def test_a_drawn_cell_count_mismatch_is_a_warning(self):
        """An extra IN cell does not invent slots. The report names the gap."""
        run = self._run(["opus/extra"])
        doc = report.assemble(run)
        text = report.render(doc)
        self.assertEqual(doc["confirmation_candidates"] + doc["no_headroom"] + doc["no_candidate"], 9)
        self.assertIn("opus/extra", doc["drawn_cells"])
        self.assertEqual(
            doc["denominator_warning"],
            "Denominator check: 9 slots, confirm_k 3 times 4 drawn cells is 12.",
        )
        self.assertIn(doc["denominator_warning"], text.splitlines())
        self.assertIn("0 confirmed out of 9, unresolved 0, no headroom 3, no candidate 5.", text)

    def test_an_unfinished_selection_is_not_a_no_candidate_shortfall(self):
        """An accepted proposal with no result row means the cell is still open."""
        run = Path(tempfile.mkdtemp())
        cell = "opus/open"
        (run / "credit_baseline.json").write_text(json.dumps({cell: _baseline_row(10)}), encoding="utf-8")
        row = _confirmation_row(cell, 0)
        _write_jsonl(run / "ideation_results.jsonl", [row])
        model, task = cell.split("/", 1)
        _write_jsonl(run / "ideation.jsonl", [
            {"status": "accepted", "proposal_id": row["proposal_id"], "parent_trial_id": row["parent_trial_id"],
             "model": model, "task": task},
            {"status": "accepted", "proposal_id": "still-open", "parent_trial_id": f"{cell}-later",
             "model": model, "task": task},
        ])
        _in_draw(run, [cell])
        doc = report.assemble(run)
        text = report.render(doc)
        self.assertEqual(doc["no_candidate"], 0)
        self.assertEqual(doc["no_candidate_cells"], [])
        self.assertEqual(doc["confirmation_candidates"], 1)
        self.assertEqual(doc["wilson_n"], 1)
        self.assertIn("Confirmed candidates: 0 confirmed out of 1, unresolved 0. ", text)
        self.assertNotIn("no candidate", text)
        self.assertIn("Denominator check: 1 slot, confirm_k 3 times 1 drawn cell is 3.", text)


if __name__ == "__main__":
    unittest.main()
