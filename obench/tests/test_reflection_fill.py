"""Infra retry and set-aside top-up for credit baselines and ideation arms.

Offline fixtures only. No network. ``decide`` still requires ``completed == n``
on both sides. Baselines and arms share ``runner.cell_fill``.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from obench.hardsuite import config as hs_config
from obench.reflection import credit_baseline as base
from obench.reflection import ideation as idn
from obench.reflection import report
from obench.reflection import runner as rn
from obench.tests.test_reflection_credit_baseline import ELF, ELF_IMAGE, OPUS, _parent, _stamp
from obench.tests.test_reflection_frozen_images import NEW, REF, _manifest
from obench.tests.test_reflection_spend_cap import Priced, _ideation_run, _install_baseline, _proposal
from unittest.mock import patch as mock_patch


def _cell() -> str:
    return f"{OPUS}/{ELF}"


class Scripted:
    """Outcomes keyed by ``(attempt, trial_index)``. Anything else completes and passes.

    Records the spec. Sets ``image`` from the spec's recorded image when one is set,
    so a frozen pin is what the row reports.
    """

    def __init__(self, outcomes=None, cost=0.01):
        self.outcomes = outcomes or {}
        self.cost = cost
        self.calls = []
        self.smoke_compaction = False

    def estimate_cost_usd(self, model):
        return self.cost

    def run_trial(self, spec, run_dir):
        self.calls.append(spec)
        trace = f"{spec.trial_dir}/trace.jsonl"
        path = Path(run_dir) / trace
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"step": 1}\n', encoding="utf-8")
        image = None
        recorded = spec.recorded_image if isinstance(spec.recorded_image, dict) else None
        if recorded and recorded.get("ref"):
            image = {"ref": recorded["ref"], "id": recorded.get("id"),
                     "matches_pin": recorded.get("matches_pin")}
        kind = self.outcomes.get((spec.attempt, spec.trial_index))
        if kind == "timeout":
            return rn.TrialResult(status="timeout", passed=None, timed_out=True, cost_usd=self.cost, image=image,
                                  timeout_detail={"cap_seconds": 1800, "still_working": False,
                                                   "last_call_ended_before_cap_s": 400},
                                  error="infra timeout", trace=trace)
        if kind == "blocked":
            return rn.TrialResult(status="provider_blocked", passed=None, cost_usd=self.cost, image=image,
                                  provider_blocked={"blockReason": "SAFETY"}, trace=trace)
        if kind == "fail":
            return rn.TrialResult(status="completed", passed=False, checker_exit=1, steps=1,
                                  cost_usd=self.cost, image=image, trace=trace)
        return rn.TrialResult(status="completed", passed=True, checker_exit=0, steps=1,
                              cost_usd=self.cost, image=image, trace=trace)


def _run(tasks=(ELF,)):
    run = _parent(tasks)
    _stamp(run, {ELF: ELF_IMAGE})
    return run


class FillRule(unittest.TestCase):
    def setUp(self):
        patcher = mock_patch.dict(os.environ, {hs_config.CUTOFF_ENV: ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_timeout_slot_is_retried_on_resume_and_settles(self):
        run = _run()
        first = Scripted({(0, 0): "timeout"})
        base.run_baselines(run, [_cell()], first, n_trials=2)
        self.assertEqual(len(first.calls), 2)
        original = next(row for row in rn.read_rows(run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "trials.jsonl")
                        if row["trial_index"] == 0)
        self.assertEqual(original["status"], "timeout")
        self.assertIsNone(original["retry_of"])
        again = Scripted({})  # attempt 1 is not in the timeout table, so it passes
        manifests = base.run_baselines(run, [_cell()], again, n_trials=2, retry_infra=True)
        self.assertEqual([(spec.trial_index, spec.attempt) for spec in again.calls], [(0, 1)])
        rows = rn.read_rows(run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "trials.jsonl")
        self.assertIn(original["trial_id"], {row["trial_id"] for row in rows})
        retry = next(row for row in rows if row["attempt"] == 1)
        self.assertEqual(retry["retry_of"], original["trial_id"])
        self.assertEqual(retry["status"], "completed")
        self.assertTrue(retry["passed"])
        row = manifests[_cell()]
        self.assertEqual(row["completed"], 2)
        self.assertEqual(row["passes"], 2)  # the timeout row is not a pass
        self.assertEqual(row["infra_retries"], 1)
        self.assertEqual(row["top_up_slots"], 0)
        self.assertFalse(row.get("incomplete"))
        self.assertGreater(len(rows), 2)  # raw rows are not the exact-N check

    def test_three_retries_leave_the_cell_incomplete_and_decide_refuses(self):
        run = _run()
        base.run_baselines(run, [_cell()], Scripted({(0, 0): "timeout"}), n_trials=2)
        outcomes = {(attempt, 0): "timeout" for attempt in range(4)}
        again = Scripted(outcomes)
        manifests = base.run_baselines(run, [_cell()], again, n_trials=2, retry_infra=True)
        self.assertEqual([spec.attempt for spec in again.calls], [1, 2, 3])
        row = manifests[_cell()]
        self.assertTrue(row["incomplete"])
        self.assertLess(row["completed"], 2)
        self.assertIn("trial_index 0", row["incomplete_reason"])
        self.assertEqual(row["infra_retries"], 3)
        decided = idn.decide(row, {"passes": 2, "completed": 2}, n=2)
        self.assertFalse(decided["complete"])
        self.assertFalse(decided["success"])
        self.assertIn("completed", decided["reason"])
        # A third resume does not run the slot again, and does not top it up.
        third = Scripted(outcomes)
        base.run_baselines(run, [_cell()], third, n_trials=2, retry_infra=True)
        self.assertEqual(third.calls, [])
        # completed + set_aside is not enough for decide.
        short = {"passes": 1, "completed": 1, "set_aside": 1}
        self.assertFalse(idn.decide(short, {"passes": 1, "completed": 2}, n=2)["complete"])

    def test_provider_blocked_cell_gains_one_top_up_and_keeps_the_blocked_row(self):
        run = _run()
        base.run_baselines(run, [_cell()], Scripted({(0, 0): "blocked"}), n_trials=30)
        child = run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}"
        blocked = next(row for row in rn.read_rows(child / "trials.jsonl") if row["status"] == "provider_blocked")
        again = Scripted({})
        manifests = base.run_baselines(run, [_cell()], again, n_trials=30, retry_infra=True)
        self.assertEqual([(spec.trial_index, spec.attempt) for spec in again.calls], [(30, 0)])
        rows = rn.read_rows(child / "trials.jsonl")
        kept = next(row for row in rows if row["trial_id"] == blocked["trial_id"])
        self.assertEqual(kept["status"], "provider_blocked")
        self.assertEqual(kept["trial_index"], 0)
        top = [row for row in rows if row["trial_index"] >= 30]
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["status"], "completed")
        fresh = manifests[_cell()]
        self.assertEqual(fresh["completed"], 30)
        self.assertEqual(fresh["passes"], 30)  # the blocked row is excluded
        self.assertEqual(fresh["set_aside"], 1)
        self.assertEqual(fresh["provider_blocked"], 1)
        self.assertEqual(fresh["infra_retries"], 0)
        self.assertEqual(fresh["top_up_slots"], 1)
        self.assertFalse(fresh.get("incomplete"))
        self.assertEqual(rn.cell_fill(rows, 30, 3)["filled"], True)
        decided = idn.decide(fresh, {"passes": 30, "completed": 30}, n=30)
        self.assertTrue(decided["complete"])
        doc = report.assemble(run)
        shown = next(cell for cell in doc["cells"] if cell["cell"] == _cell())
        self.assertEqual((shown["infra_retries"], shown["top_up_slots"]), (0, 1))
        text = report.render(doc)
        self.assertIn("infra retries", text)
        self.assertIn("top-up slots", text)
        self.assertIn("Passes count completed rows only", text)

    def test_set_aside_over_the_cap_is_not_topped_up(self):
        run = _run()
        blocked = {(0, index): "blocked" for index in range(4)}
        base.run_baselines(run, [_cell()], Scripted(blocked), n_trials=5)
        again = Scripted(blocked)
        manifests = base.run_baselines(run, [_cell()], again, n_trials=5, retry_infra=True)
        self.assertEqual(again.calls, [])
        row = manifests[_cell()]
        self.assertTrue(row["incomplete"])
        self.assertEqual(row["set_aside"], 4)
        self.assertEqual(row["provider_blocked"], 4)
        self.assertEqual(row["top_up_slots"], 0)
        self.assertEqual(row["completed"], 1)
        self.assertIn("no top-up", row["incomplete_reason"])
        child = run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "trials.jsonl"
        self.assertEqual(sum(1 for item in rn.read_rows(child) if item["status"] == "provider_blocked"), 4)

    def test_top_up_spend_counts_toward_the_per_cell_map_and_stops(self):
        run = _run()
        blocked = {(0, 0): "blocked", (0, 1): "blocked"}
        cell = _cell()
        caps = {cell: 4.0}
        base.run_baselines(run, [cell], Scripted(blocked, cost=1.0), n_trials=3, max_usd_per_cell_map=caps)
        again = Scripted(blocked, cost=1.0)
        manifests = base.run_baselines(run, [cell], again, n_trials=3, retry_infra=True,
                                       max_usd_per_cell_map=dict(caps))
        self.assertEqual([(spec.trial_index, spec.attempt) for spec in again.calls], [(3, 0)])
        row = manifests[cell]
        self.assertTrue(row["stopped_by_cap"])
        self.assertEqual(row["stop_reason"], "max_usd_per_cell")
        self.assertEqual(row["top_up_slots"], 1)
        child = run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}"
        spent = sum(item["cost_usd"] for item in rn.read_rows(child / "trials.jsonl"))
        self.assertEqual(spent, 4.0)
        plan = json.loads((child / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd_per_cell_map"], caps)
        changed = Scripted(blocked, cost=1.0)
        with self.assertRaisesRegex(rn.RunnerError, "max_usd_per_cell_map"):
            base.run_baselines(run, [cell], changed, n_trials=3, retry_infra=True,
                               max_usd_per_cell_map={cell: 9.0})
        self.assertEqual(changed.calls, [])

    def test_resume_with_max_usd_stops_at_the_total(self):
        run = _run()
        base.run_baselines(run, [_cell()], Scripted({(0, 0): "timeout"}, cost=1.0), n_trials=2)
        again = Scripted({}, cost=1.0)
        manifests = base.run_baselines(run, [_cell()], again, n_trials=2, retry_infra=True, max_usd=2.0)
        self.assertEqual(again.calls, [])
        row = manifests[_cell()]
        self.assertTrue(row["stopped_by_cap"])
        self.assertEqual(row["stop_reason"], "max_usd")
        self.assertEqual(row["max_usd"], 2.0)
        child = run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}"
        plan = json.loads((child / "plan.json").read_text(encoding="utf-8"))
        status = json.loads((child / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd"], 2.0)
        self.assertEqual(status["max_usd"], 2.0)
        self.assertEqual(status["stop_reason"], "max_usd")

    def test_frozen_images_are_reused_on_retry(self):
        run = _run()
        path = _manifest(run, {ELF_IMAGE["ref"]: NEW})
        loaded = rn.load_frozen_images(path)
        first = Scripted({(0, 0): "timeout"})
        base.run_baselines(run, [_cell()], first, n_trials=2, frozen_images=loaded)
        child = run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}"
        plan_before = json.loads((child / "plan.json").read_text(encoding="utf-8"))
        sha = plan_before["frozen_images"]["sha256"]
        self.assertEqual(plan_before["frozen_images"]["images"][ELF_IMAGE["ref"]]["id"], NEW)
        again = Scripted({})
        base.run_baselines(run, [_cell()], again, n_trials=2, retry_infra=True, frozen_images=loaded)
        self.assertEqual(len(again.calls), 1)
        self.assertEqual(again.calls[0].recorded_image["id"], NEW)
        retry = next(row for row in rn.read_rows(child / "trials.jsonl") if row["attempt"] == 1)
        self.assertEqual(retry["image_id"], NEW)
        plan_after = json.loads((child / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_after["frozen_images"]["sha256"], sha)
        edited = _manifest(run, {ELF_IMAGE["ref"]: "sha256:" + "ab" * 32})
        other = rn.load_frozen_images(edited)
        refused = Scripted({})
        with self.assertRaisesRegex(rn.RunnerError, "sha256"):
            base.run_baselines(run, [_cell()], refused, n_trials=2, retry_infra=True, frozen_images=other)
        self.assertEqual(refused.calls, [])

    def test_cli_retry_infra_reuses_the_cell(self):
        run = _run()
        base.run_baselines(run, [_cell()], Scripted({(0, 0): "timeout"}), n_trials=2)
        cells = run / "cells.txt"
        cells.write_text(_cell() + "\n", encoding="utf-8")
        fixture = run / "passes.json"
        fixture.write_text(json.dumps({f"{ELF}|{OPUS}": 2}), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = base.main(["--run", str(run), "--cells", str(cells), "--fixture", str(fixture),
                              "--n-trials", "2", "--retry-infra"])
        self.assertEqual(code, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["passes"][_cell()], 2)
        rows = rn.read_rows(run / "credit_baseline" / "runs" / f"{OPUS}__{ELF}" / "trials.jsonl")
        self.assertTrue(any(row["attempt"] == 1 and row["status"] == "completed" for row in rows))


class ArmFill(unittest.TestCase):
    def setUp(self):
        patcher = mock_patch.dict(os.environ, {hs_config.CUTOFF_ENV: ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_confirmation_arm_tops_up_a_provider_blocked_trial(self):
        run = _ideation_run()
        _install_baseline(run, passes=0, completed=2, n_trials=2, set_aside=0, provider_blocked=0)
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")

        class BlockConfirm(Priced):
            def run_trial(self, spec, run_dir):
                self.calls.append(spec)
                trace = f"{spec.trial_dir}/trace.jsonl"
                path = Path(run_dir) / trace
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"step": 1}\n', encoding="utf-8")
                run_id = spec.run_id
                if "--confirm--" in run_id and "--confirm-baseline--" not in run_id and spec.trial_index == 0 and spec.attempt == 0:
                    return rn.TrialResult(status="provider_blocked", passed=None, cost_usd=self.cost,
                                          provider_blocked={"blockReason": "SAFETY"}, trace=trace)
                passed = "--select--" in run_id or (
                    "--confirm--" in run_id and "--confirm-baseline--" not in run_id)
                return rn.TrialResult(status="completed", passed=passed, checker_exit=0 if passed else 1,
                                      steps=1, cost_usd=self.cost, trace=trace)

        stub = BlockConfirm(cost=0.01)
        row = idn.evaluate(run, proposal, stub, n_trials=2)
        self.assertTrue(row["candidate"])
        self.assertEqual(row["confirmation_alt_completed"], 2)
        self.assertTrue(row["confirmation_complete"])
        alt_dir = row["confirmation_run_dirs"][0]
        trials = rn.read_rows(run / alt_dir / "trials.jsonl")
        blocked = [item for item in trials if item["status"] == "provider_blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["trial_index"], 0)
        top = [item for item in trials if item["trial_index"] >= 2]
        self.assertEqual(len(top), 1)
        self.assertEqual(top[0]["status"], "completed")
        self.assertTrue(top[0]["passed"])
        summary = rn.read_rows(run / alt_dir / "summary.jsonl")[0]
        self.assertEqual(summary["top_up_slots"], 1)
        self.assertEqual(summary["passes"], 2)
        self.assertEqual(summary["completed"], 2)
        self.assertEqual(rn.cell_fill(trials, 2, 3), rn.cell_fill(trials, 2, 3) | {"filled": True, "top_up_slots": 1})
        select = [spec for spec in stub.calls if "--select--" in spec.run_id]
        self.assertTrue(all(spec.trial_index < 2 for spec in select))

    def test_ideation_resume_with_max_usd_stops_at_the_total(self):
        run = _ideation_run()
        proposal = _proposal()
        (run / "ideation.jsonl").write_text(json.dumps(proposal) + "\n", encoding="utf-8")
        first = Priced(cost=1.0)
        stopped = idn.evaluate(run, proposal, first, n_trials=4, max_usd=2.0)
        self.assertEqual(stopped["stop_reason"], "max_usd")
        self.assertEqual(len(first.calls), 2)
        again = Priced(cost=1.0)
        resumed = idn.evaluate(run, proposal, again, n_trials=4, max_usd=3.0)
        self.assertEqual(resumed["stop_reason"], "max_usd")
        self.assertEqual(len(again.calls), 1)
        arm = run / stopped["selection_run_dir"]
        plan = json.loads((arm / "plan.json").read_text(encoding="utf-8"))
        status = json.loads((arm / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["max_usd"], 3.0)
        self.assertEqual(status["max_usd"], 3.0)
        self.assertEqual(status["stop_reason"], "max_usd")
        rows = rn.read_rows(arm / "trials.jsonl")
        self.assertEqual(sum(item["cost_usd"] for item in rows), 3.0)
