"""Per-cell spend cap map for baseline, selection, and confirmation.

Offline stubs only. No network. The map is ``{"<model>/<task>": usd}``.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch as mock_patch

from obench.hardsuite import config as hs_config
from obench.reflection import credit_baseline as base
from obench.reflection import ideation as idn
from obench.reflection import patches as pt
from obench.reflection import runner as rn
from obench.tests.test_reflection_credit_baseline import ELF, OPUS, QUERY
from obench.tests.test_reflection_spend_cap import (
    Priced, _ideation_run, _install_baseline, _passes, _proposal, _two_cells,
)


def _cell(task: str) -> str:
    return f"{OPUS}/{task}"


def _write_arm(run: Path, *parts: str, trial_id: str, cost: float) -> None:
    path = run.joinpath(*parts, "trials.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "trial_id": trial_id, "model": OPUS, "task": ELF, "cost_usd": cost,
    }) + "\n", encoding="utf-8")


class CellCapMap(unittest.TestCase):
    def setUp(self):
        patcher = mock_patch.dict(os.environ, {hs_config.CUTOFF_ENV: ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cell_cap_lookup_order(self):
        elf, query = _cell(ELF), _cell(QUERY)
        mapped = rn.SpendLedger(max_usd_per_cell=4.0, max_usd_per_cell_map={elf: 2.0})
        self.assertEqual(mapped.cell_cap(elf, 9.0), 2.0)
        self.assertEqual(mapped.cell_cap(query, 9.0), 4.0)
        scalar = rn.SpendLedger(max_usd_per_cell=4.0)
        self.assertEqual(scalar.cell_cap(elf, 9.0), 4.0)
        bare = rn.SpendLedger()
        self.assertEqual(bare.cell_cap(elf, 9.0), 9.0)
        self.assertIsNone(bare.cell_cap(elf))

    def test_map_values_use_the_positive_usd_check(self):
        elf = _cell(ELF)
        for bad in (0, -1, True, "1", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    rn.SpendLedger(max_usd_per_cell_map={elf: bad})
        with self.assertRaises(ValueError):
            rn.normalize_cell_cap_map({elf: 1.0, "not-a-cell": 1.0})

    def test_parse_inline_json_and_a_file(self):
        elf, query = _cell(ELF), _cell(QUERY)
        self.assertEqual(rn.parse_cell_cap_map(json.dumps({elf: 1.5})), {elf: 1.5})
        path = Path(tempfile.mkdtemp()) / "caps.json"
        path.write_text(json.dumps({elf: 2, query: 4.5}), encoding="utf-8")
        parsed = rn.parse_cell_cap_map(str(path))
        self.assertEqual(parsed, {elf: 2.0, query: 4.5})
        with self.assertRaises(argparse.ArgumentTypeError):
            rn.parse_cell_cap_map("{")
        with self.assertRaises(argparse.ArgumentTypeError):
            rn.parse_cell_cap_map(json.dumps({elf: 0}))
        with self.assertRaises(argparse.ArgumentTypeError):
            rn.parse_cell_cap_map(json.dumps([elf]))

    def test_map_stops_one_cell_and_the_higher_cap_continues(self):
        run = _two_cells()
        elf, query = _cell(ELF), _cell(QUERY)
        stub = Priced(cost=1.0)
        manifests = base.run_baselines(
            run, [elf, query], stub, n_trials=4,
            max_usd_per_cell_map={elf: 2.0, query: 5.0})
        stopped = manifests[elf]
        self.assertTrue(stopped["stopped_by_cap"])
        self.assertEqual(stopped["stop_reason"], "max_usd_per_cell")
        self.assertEqual(stopped["stop_cell"], elf)
        self.assertEqual(stopped["trials_completed"], 2)
        kept = manifests[query]
        self.assertFalse(kept.get("stopped_by_cap"))
        self.assertEqual(len(rn.read_rows(run / kept["run_dir"] / "trials.jsonl")), 4)
        self.assertEqual(len(stub.calls), 6)
        for name, cap in ((elf, 2.0), (query, 5.0)):
            plan = json.loads((run / manifests[name]["run_dir"] / "plan.json").read_text(encoding="utf-8"))
            status = json.loads((run / manifests[name]["run_dir"] / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["max_usd_per_cell_map"], {elf: 2.0, query: 5.0})
            self.assertEqual(plan["cell_cap_scope"], rn.CELL_CAP_SCOPE)
            self.assertIsNone(plan["max_usd_per_cell"])
            self.assertEqual(status["max_usd_per_cell_map"][name], cap)
            self.assertEqual(status["cell_cap_scope"], "cumulative_select_and_confirm")

    def test_unmapped_cell_uses_the_scalar_cap(self):
        run = _two_cells()
        elf, query = _cell(ELF), _cell(QUERY)
        stub = Priced(cost=1.0)
        manifests = base.run_baselines(
            run, [elf, query], stub, n_trials=6,
            max_usd_per_cell=4.0, max_usd_per_cell_map={elf: 2.0})
        self.assertEqual(manifests[elf]["trials_completed"], 2)
        self.assertEqual(manifests[elf]["stop_reason"], "max_usd_per_cell")
        self.assertEqual(manifests[query]["trials_completed"], 4)
        self.assertEqual(manifests[query]["stop_reason"], "max_usd_per_cell")
        self.assertTrue(manifests[query]["stopped_by_cap"])
        plan = json.loads((run / manifests[query]["run_dir"] / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell"], 4.0)
        self.assertEqual(plan["max_usd_per_cell_map"], {elf: 2.0, query: 4.0})
        self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")
        self.assertEqual(len(stub.calls), 6)

    def test_missing_cell_and_unknown_key_refuse_before_spend(self):
        run = _two_cells()
        elf, query = _cell(ELF), _cell(QUERY)
        missing = Priced(cost=1.0)
        with self.assertRaises(ValueError) as caught:
            base.run_baselines(run, [elf, query], missing, n_trials=2,
                               max_usd_per_cell_map={elf: 2.0})
        self.assertIn(query, str(caught.exception))
        self.assertEqual(missing.calls, [])
        unknown = Priced(cost=1.0)
        with self.assertRaises(ValueError) as caught:
            base.run_baselines(run, [elf, query], unknown, n_trials=2,
                               max_usd_per_cell_map={elf: 2.0, query: 5.0, "no-such/cell": 9.0})
        self.assertIn("no-such/cell", str(caught.exception))
        self.assertEqual(unknown.calls, [])
        both = Priced(cost=1.0)
        with self.assertRaises(ValueError) as caught:
            base.run_baselines(run, [elf, query], both, n_trials=2,
                               max_usd_per_cell_map={elf: 2.0, "no-such/cell": 9.0})
        text = str(caught.exception)
        self.assertIn(query, text)
        self.assertIn("no-such/cell", text)
        self.assertEqual(both.calls, [])

    def test_unknown_key_refuses_even_with_a_scalar_fallback(self):
        run = _two_cells()
        elf = _cell(ELF)
        stub = Priced(cost=1.0)
        with self.assertRaises(ValueError) as caught:
            base.run_baselines(run, [elf], stub, n_trials=2, max_usd_per_cell=4.0,
                               max_usd_per_cell_map={elf: 2.0, "no-such/cell": 9.0})
        self.assertIn("no-such/cell", str(caught.exception))
        self.assertNotIn("missing per-cell cap", str(caught.exception))
        self.assertEqual(stub.calls, [])

    def test_absent_map_does_not_record_a_map(self):
        run = _two_cells()
        elf = _cell(ELF)
        manifests = base.run_baselines(run, [elf], Priced(cost=0.01), n_trials=1, max_usd_per_cell=10.0)
        plan = json.loads((run / manifests[elf]["run_dir"] / "plan.json").read_text(encoding="utf-8"))
        status = json.loads((run / manifests[elf]["run_dir"] / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell"], 10.0)
        self.assertNotIn("max_usd_per_cell_map", plan)
        self.assertNotIn("cell_cap_scope", plan)
        self.assertNotIn("max_usd_per_cell_map", status)
        self.assertEqual(manifests[elf]["passes"], 0)

    def test_cli_inline_and_file_enforce_the_map(self):
        elf, query = _cell(ELF), _cell(QUERY)
        run = _two_cells()
        cells = run / "cells.txt"
        cells.write_text(f"{elf}\n{query}\n", encoding="utf-8")
        fixture = run / "passes.json"
        fixture.write_text(json.dumps({f"{ELF}|{OPUS}": 0, f"{QUERY}|{OPUS}": 0}), encoding="utf-8")
        inline = json.dumps({elf: 0.02, query: 1.0})
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = base.main([
                "--run", str(run), "--cells", str(cells), "--fixture", str(fixture),
                "--n-trials", "4", "--max-usd-per-cell-map", inline,
            ])
        self.assertEqual(code, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["max_usd_per_cell_map"][elf], 0.02)
        self.assertEqual(summary["stopped_cells"][elf]["stop_reason"], "max_usd_per_cell")
        self.assertEqual(summary["stopped_cells"][elf]["trials_completed"], 2)
        self.assertNotIn(query, summary["stopped_cells"])
        elf_trials = rn.read_rows(run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "trials.jsonl")
        query_trials = rn.read_rows(run / "credit_baseline" / "runs" / f"{OPUS}__{QUERY}" / "trials.jsonl")
        self.assertEqual(len(elf_trials), 2)
        self.assertEqual(len(query_trials), 4)

        other = _two_cells()
        (other / "cells.txt").write_text(cells.read_text(encoding="utf-8"), encoding="utf-8")
        (other / "passes.json").write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
        caps = other / "caps.json"
        caps.write_text(json.dumps({elf: 0.02, query: 1.0}), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = base.main([
                "--run", str(other), "--cells", str(other / "cells.txt"),
                "--fixture", str(other / "passes.json"), "--n-trials", "4",
                "--max-usd-per-cell-map", str(caps),
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["stopped_cells"][elf]["trials_completed"], 2)
        plan = json.loads((other / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell_map"][elf], 0.02)
        self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")

        bad = _two_cells()
        (bad / "cells.txt").write_text(f"{elf}\n", encoding="utf-8")
        (bad / "passes.json").write_text(json.dumps({f"{ELF}|{OPUS}": 0}), encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            base.main([
                "--run", str(bad), "--cells", str(bad / "cells.txt"),
                "--fixture", str(bad / "passes.json"), "--n-trials", "2",
                "--max-usd-per-cell-map", json.dumps({elf: 1.0, "no-such/cell": 2.0}),
            ])
        self.assertIn("no-such/cell", str(caught.exception))
        self.assertEqual(list((bad / "credit_baseline").rglob("trials.jsonl")), [])

    def test_resume_with_a_different_map_errors_before_spend(self):
        run = _ideation_run()
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        cell = _cell(ELF)
        first = Priced(cost=1.0)
        row = idn.evaluate(run, proposal, first, n_trials=4, max_usd_per_cell_map={cell: 2.0})
        self.assertEqual(len(first.calls), 2)
        self.assertEqual(row["stop_reason"], "max_usd_per_cell")
        plan = json.loads((run / row["selection_run_dir"] / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell_map"], {cell: 2.0})
        self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")
        self.assertIsNone(plan["max_usd_per_cell"])
        changed = Priced(cost=1.0)
        with self.assertRaises(rn.RunnerError) as caught:
            idn.evaluate(run, proposal, changed, n_trials=4, max_usd_per_cell_map={cell: 3.0})
        self.assertIn("max_usd_per_cell_map", str(caught.exception))
        self.assertEqual(changed.calls, [])
        self.assertEqual(len(rn.read_rows(run / row["selection_run_dir"] / "trials.jsonl")), 2)

    def test_same_map_resume_is_allowed(self):
        run = _ideation_run()
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        cell = _cell(ELF)
        first = Priced(cost=1.0)
        idn.evaluate(run, proposal, first, n_trials=4, max_usd_per_cell_map={cell: 2.0})
        self.assertEqual(len(first.calls), 2)
        again = Priced(cost=1.0)
        resumed = idn.evaluate(run, proposal, again, n_trials=4, max_usd_per_cell_map={cell: 2.0})
        self.assertEqual(again.calls, [])
        self.assertTrue(resumed["stopped_by_cap"])
        self.assertEqual(resumed["stop_reason"], "max_usd_per_cell")

    def test_resume_map_presence_must_match_the_plan(self):
        run = _ideation_run()
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        cell = _cell(ELF)
        mapped = Priced(cost=1.0)
        idn.evaluate(run, proposal, mapped, n_trials=4, max_usd_per_cell_map={cell: 2.0})
        dropped = Priced(cost=1.0)
        with self.assertRaises(rn.RunnerError) as caught:
            idn.evaluate(run, proposal, dropped, n_trials=4, spend_cap_usd=2.0)
        self.assertIn("max_usd_per_cell_map", str(caught.exception))
        self.assertEqual(dropped.calls, [])

        fresh = _ideation_run()
        (fresh / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        scalar = Priced(cost=1.0)
        idn.evaluate(fresh, proposal, scalar, n_trials=4, spend_cap_usd=2.0)
        added = Priced(cost=1.0)
        with self.assertRaises(rn.RunnerError) as caught:
            idn.evaluate(fresh, proposal, added, n_trials=4, max_usd_per_cell_map={cell: 2.0})
        self.assertIn("max_usd_per_cell_map", str(caught.exception))
        self.assertEqual(added.calls, [])

    def test_ideation_cells_honor_their_own_caps(self):
        run = _two_cells()
        _install_baseline(run, ELF, completed=4)
        _install_baseline(run, QUERY, completed=4)
        first = _proposal(ELF)
        other = {"schema": pt.PATCH_SCHEMA, "ops": [{"op": "system_append", "text": "query-cap"}]}
        second = dict(first, task=QUERY, index=1, parent_trial_id="parent-2",
                      proposal_id=pt.patch_id(other), patch=other)
        (run / "ideation.jsonl").write_text(
            json.dumps(first) + "\n" + json.dumps(second) + "\n", encoding="utf-8")
        elf, query = _cell(ELF), _cell(QUERY)
        ledger = rn.SpendLedger(max_usd_per_cell_map={elf: 2.0, query: 5.0})
        ledger.bind_cell_caps([elf, query])
        stub = Priced(cost=1.0)
        elf_row = idn.evaluate(run, first, stub, n_trials=4, ledger=ledger)
        query_row = idn.evaluate(run, second, stub, n_trials=4, ledger=ledger)
        self.assertTrue(elf_row["stopped_by_cap"])
        self.assertEqual(elf_row["stop_reason"], "max_usd_per_cell")
        self.assertEqual(elf_row["trials_completed"], 2)
        self.assertFalse(query_row.get("stopped_by_cap"))
        self.assertEqual(query_row["selection_run_state"], "done")
        self.assertEqual(len(rn.read_rows(run / query_row["selection_run_dir"] / "trials.jsonl")), 4)
        self.assertEqual(len(stub.calls), 6)
        plan = json.loads((run / elf_row["selection_run_dir"] / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell_map"], {elf: 2.0, query: 5.0})
        self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")

    def test_selection_and_confirmation_share_the_mapped_cap(self):
        run = _ideation_run()
        _install_baseline(run, completed=2)
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        cell = _cell(ELF)
        caps = {cell: 3.0}
        stub = Priced(passes=_passes(ELF, 2), cost=1.0)
        with mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            row = idn.evaluate(run, proposal, stub, n_trials=2, max_usd_per_cell_map=caps)
        self.assertEqual(decide.call_count, 1)
        self.assertTrue(row["candidate"])
        self.assertIsNone(row["confirmed"])
        self.assertTrue(row["stopped_by_cap"])
        self.assertEqual(row["stop_reason"], "max_usd_per_cell")
        self.assertEqual(row["trials_completed"], 1)
        select_rows = rn.read_rows(run / row["selection_run_dir"] / "trials.jsonl")
        confirm_dir = run / "ideation" / proposal["proposal_id"] / "confirm"
        confirm_rows = rn.read_rows(confirm_dir / "trials.jsonl")
        self.assertEqual((len(select_rows), sum(item["cost_usd"] for item in select_rows)), (2, 2.0))
        self.assertEqual((len(confirm_rows), sum(item["cost_usd"] for item in confirm_rows)), (1, 1.0))
        self.assertFalse((run / "ideation" / proposal["proposal_id"] / "confirm-baseline").exists())
        for label in ("select", "confirm"):
            plan = json.loads((run / "ideation" / proposal["proposal_id"] / label / "plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["max_usd_per_cell_map"], caps)
            self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")
        # A later process seeds both arms. The cap does not reset.
        again = Priced(passes=_passes(ELF, 2), cost=1.0)
        resumed = idn.evaluate(run, proposal, again, n_trials=2, max_usd_per_cell_map=dict(caps))
        self.assertEqual(again.calls, [])
        self.assertTrue(resumed["stopped_by_cap"])
        self.assertEqual(resumed["stop_reason"], "max_usd_per_cell")
        self.assertEqual(len(rn.read_rows(confirm_dir / "trials.jsonl")), 1)
        ledger = rn.SpendLedger(max_usd_per_cell_map=dict(caps))
        ledger.seed_run(run)
        self.assertEqual(ledger.spent_cell(OPUS, ELF), 3.0)

    def test_a_second_selection_arm_keeps_the_cell_total(self):
        run = _ideation_run()
        first = _proposal()
        other = {"schema": pt.PATCH_SCHEMA, "ops": [{"op": "system_append", "text": "second-arm"}]}
        second = dict(first, index=1, parent_trial_id="parent-2",
                      proposal_id=pt.patch_id(other), patch=other)
        cell = _cell(ELF)
        ledger = rn.SpendLedger(max_usd_per_cell_map={cell: 2.0})
        ledger.bind_cell_caps([cell])
        stub = Priced(cost=1.0)
        idn.evaluate(run, first, stub, n_trials=4, ledger=ledger)
        self.assertEqual(len(stub.calls), 2)
        row = idn.evaluate(run, second, stub, n_trials=4, ledger=ledger)
        self.assertEqual(len(stub.calls), 2)
        self.assertTrue(row["stopped_by_cap"])
        self.assertEqual(row["stop_reason"], "max_usd_per_cell")
        self.assertEqual(row["trials_completed"], 0)

    def test_seed_counts_select_and_confirm_arms(self):
        run = _ideation_run()
        pid = "pid"
        _write_arm(run, "ideation", pid, "select", trial_id="s1", cost=1.0)
        _write_arm(run, "ideation", pid, "confirm", trial_id="c1", cost=2.0)
        _write_arm(run, "ideation", pid, "confirm-baseline", trial_id="b1", cost=4.0)
        _write_arm(run, "ideation", pid, "parent-2", "confirm", trial_id="c2", cost=8.0)
        ledger = rn.SpendLedger(max_usd_per_cell_map={_cell(ELF): 100.0})
        ledger.seed_run(run)
        ledger.seed_run(run)
        self.assertEqual(ledger.spent_cell(OPUS, ELF), 15.0)
        self.assertEqual(ledger.spent_total(), 15.0)

    def test_ideation_cli_file_honors_the_map(self):
        run = _ideation_run()
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        fixture = run / "passes.json"
        fixture.write_text(json.dumps({f"{ELF}|{OPUS}": 0}), encoding="utf-8")
        caps = run / "caps.json"
        cell = _cell(ELF)
        caps.write_text(json.dumps({cell: 0.02}), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = idn.main([
                "--run", str(run), "--fixture", str(fixture), "--n-trials", "4",
                "--max-usd-per-cell-map", str(caps),
            ])
        self.assertEqual(code, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["stop_reason"], "max_usd_per_cell")
        self.assertEqual(summary["max_usd_per_cell_map"], {cell: 0.02})
        row = rn.read_rows(run / "ideation_results.jsonl")[0]
        self.assertTrue(row["stopped_by_cap"])
        self.assertEqual(row["stop_reason"], "max_usd_per_cell")
        self.assertEqual(row["trials_completed"], 2)
        plan = json.loads((run / row["selection_run_dir"] / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell_map"], {cell: 0.02})
        self.assertEqual(plan["cell_cap_scope"], "cumulative_select_and_confirm")


if __name__ == "__main__":
    unittest.main()
