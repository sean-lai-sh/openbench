"""Frozen image ids for the reflection loop.

``--frozen-images`` is a JSON object of image ref to local ``sha256:`` id.
Without it, a trial that is not the pilot-3 id still refuses to re-pin.
Pilot-3 ids are a report input only.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch as mock_patch

from obench.reflection import cell_executor as ce
from obench.reflection import credit_baseline as base
from obench.reflection import ideation as idn
from obench.reflection import patches as pt
from obench.reflection import report
from obench.reflection import runner as rn
from obench.tests.test_reflection_credit_baseline import ELF, OPUS, _parent, _stamp

OLD = "sha256:" + "ab" * 32
NEW = "sha256:" + "cd" * 32
OTHER = "sha256:" + "ef" * 32
REF = "openbench-tb2-extract-elf:pinned"
PILOT = {"ref": REF, "id": OLD, "matches_pin": True}


def _manifest(directory: Path, ids: dict[str, str]) -> Path:
    path = directory / "frozen-images.json"
    path.write_text(json.dumps(ids) + "\n", encoding="utf-8")
    return path


def _image_executor(image: dict, passes: int):
    class Reporting(rn.FixtureExecutor):
        def __init__(self):
            super().__init__({})
            self.image = image

        def run_trial(self, spec, run_dir):
            self.passes = {(spec.task, spec.model): passes}
            result = super().run_trial(spec, run_dir)
            result.image = dict(self.image)
            return result

    return Reporting()


def _proposal():
    patch = {"schema": pt.PATCH_SCHEMA, "ops": [{"op": "system_append", "text": "frozen"}]}
    return {"schema": idn.PROPOSAL_SCHEMA, "status": "accepted", "uncited": False, "index": 0,
            "proposal_id": pt.patch_id(patch), "patch": patch, "parent_trial_id": "parent-1",
            "task": ELF, "model": OPUS, "credit_method": "A", "citations": []}


def _pilot(image=PILOT):
    run = _parent((ELF,))
    _stamp(run, {ELF: image})
    return run


class Manifest(unittest.TestCase):
    def test_a_bad_id_is_refused(self):
        directory = Path(tempfile.mkdtemp())
        path = _manifest(directory, {REF: "sha256:abc"})
        with self.assertRaisesRegex(rn.RunnerError, "sha256"):
            rn.load_frozen_images(path)

    def test_rows_carry_both_digests_and_plan_records_the_frozen_set(self):
        run = _pilot()
        path = _manifest(run, {REF: NEW})
        loaded = rn.load_frozen_images(path)
        manifests = base.run_baselines(run, [f"{OPUS}/{ELF}"], _image_executor({"ref": REF, "id": NEW, "matches_pin": True}, 0),
                                       n_trials=1, frozen_images=loaded)
        fresh = manifests[f"{OPUS}/{ELF}"]
        self.assertEqual(fresh["image"], {"ref": REF, "id": NEW})
        self.assertNotEqual(fresh["image"]["id"], OLD)
        rows = rn.read_rows(run / fresh["run_dir"] / "trials.jsonl")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["image_ref"], REF)
            self.assertEqual(row["image_id"], NEW)
            self.assertEqual(row["image_digest"], NEW)
            self.assertEqual(row["agent_image_digest"], NEW)
        plan = json.loads((run / fresh["run_dir"] / "plan.json").read_text(encoding="utf-8"))
        frozen = plan["frozen_images"]
        self.assertEqual(set(frozen), {"path", "sha256", "images"})
        self.assertEqual(frozen["sha256"], loaded["sha256"])
        self.assertEqual(frozen["path"], loaded["path"])
        self.assertNotIn("host", frozen)
        self.assertEqual(frozen["images"][REF], {"ref": REF, "id": NEW, "digest": NEW})
        self.assertEqual(plan["code"]["commit"], fresh["baseline_commit"])

    def test_a_cell_whose_id_differs_from_its_frozen_id_refuses(self):
        run = _pilot()
        loaded = rn.load_frozen_images(_manifest(run, {REF: NEW}))
        stub = _image_executor({"ref": REF, "id": OLD, "matches_pin": True}, 0)
        with self.assertRaisesRegex(rn.RunnerError, "plan.json frozen id"):
            base.run_baselines(run, [f"{OPUS}/{ELF}"], stub, n_trials=1, frozen_images=loaded)
        self.assertFalse((run / "credit_baseline.json").exists())

    def test_an_image_missing_from_the_manifest_refuses_before_a_trial(self):
        run = _pilot()
        loaded = rn.load_frozen_images(_manifest(run, {"other:image": NEW}))
        stub = _image_executor({"ref": REF, "id": NEW, "matches_pin": True}, 0)
        with self.assertRaisesRegex(base.BaselineError, "not in the frozen image manifest"):
            base.run_baselines(run, [f"{OPUS}/{ELF}"], stub, n_trials=1, frozen_images=loaded)
        self.assertEqual(stub.calls, [])

    def test_without_the_flag_the_pilot_id_still_refuses_a_re_pin(self):
        run = _pilot()
        stub = _image_executor({"ref": REF, "id": NEW, "matches_pin": True}, 0)
        with self.assertRaisesRegex(base.BaselineError, "refusing to re-pin"):
            base.run_baselines(run, [f"{OPUS}/{ELF}"], stub, n_trials=1)
        self.assertFalse((run / "credit_baseline.json").exists())
        self.assertEqual(len(stub.calls), 1)

    def test_resume_refuses_a_changed_manifest_hash(self):
        directory = Path(tempfile.mkdtemp())
        path = _manifest(directory, {REF: NEW})
        loaded = rn.load_frozen_images(path)
        cfg = rn.RunConfig.from_dict({
            "run_id": "frozen", "suite": "pilot", "models": [OPUS], "n_trials": 1,
            "tasks": [ELF], "max_rounds": 1, "fixed_tasks": True,
            "recorded_image": {"ref": REF, "id": NEW, "matches_pin": True},
        })
        out = directory / "run"
        rn.Runner(cfg, out, _image_executor({"ref": REF, "id": NEW, "matches_pin": True}, 0),
                  frozen_images=loaded).run()
        path.write_text(json.dumps({REF: OTHER}) + "\n", encoding="utf-8")
        edited = rn.load_frozen_images(path)
        with self.assertRaisesRegex(rn.RunnerError, "sha256"):
            rn.Runner(cfg, out, rn.FixtureExecutor({}), frozen_images=edited).run()
        with self.assertRaisesRegex(rn.RunnerError, "sha256"):
            rn.Runner(cfg, out, rn.FixtureExecutor({})).run()


class LocalPin(unittest.TestCase):
    def test_prepare_task_accepts_the_frozen_id_and_refuses_a_different_local_id(self):
        spec = rn.TrialSpec(run_id="r", trial_id="t", task=ELF, tasks_dir=tempfile.mkdtemp(),
                            model=OPUS, trial_index=0, patch_id=None, patch=None, trial_dir="t",
                            recorded_image={"ref": REF, "id": NEW, "matches_pin": True})

        class Docker:
            def __init__(self, image_id):
                self.image_id_value = image_id

            def has_image(self, ref):
                return ref == REF

            def image_id(self, ref):
                return self.image_id_value

        executor = ce.CellExecutor(Path("opencode"), "proj", lambda: "t", docker=Docker(OLD), check_pin=False)
        with self.assertRaisesRegex(ce.CellError, "refusing to re-pin"):
            executor.prepare_task(spec)
        executor.docker = Docker(NEW)
        task = executor.prepare_task(spec)
        self.assertEqual(task["image"], REF)
        self.assertEqual(task["image_id"], NEW)


class DecideGate(unittest.TestCase):
    def _baseline(self, image_id=NEW):
        run = _pilot({"ref": REF, "id": image_id, "matches_pin": True})
        image = {"ref": REF, "id": image_id, "matches_pin": True}
        manifests = base.run_baselines(run, [f"{OPUS}/{ELF}"], _image_executor(image, 0), n_trials=1)
        return run, manifests[f"{OPUS}/{ELF}"], image

    def test_matching_digests_reach_decide(self):
        run, _fresh, image = self._baseline()

        class Beat(rn.FixtureExecutor):
            def run_trial(self, spec, run_dir):
                # confirm-baseline contains "baseline"; select and confirm do not.
                self.passes = {(spec.task, spec.model): 0 if "baseline" in spec.run_id else 1}
                result = super().run_trial(spec, run_dir)
                result.image = dict(image)
                return result

        with mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            row = idn.evaluate(run, _proposal(), Beat({}), n_trials=1)
        self.assertEqual(decide.call_count, 2)  # selection and confirmation
        self.assertTrue(row["candidate"] and row["success"])
        self.assertNotIn("exclude_reason", row)

    def test_a_mismatched_digest_is_excluded_at_selection_and_unresolved_at_confirmation(self):
        run, fresh, image = self._baseline(OLD)
        trials = run / fresh["run_dir"] / "trials.jsonl"
        rows = rn.read_rows(trials)
        for row in rows:
            row["image_digest"] = OTHER
            row["agent_image_digest"] = OTHER
        trials.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        with mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            excluded = idn.evaluate(run, _proposal(), _image_executor(image, 1), n_trials=1)
        self.assertEqual(decide.call_count, 0)
        self.assertEqual(excluded["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertEqual(excluded["exclude_stage"], "selection")
        self.assertIsNone(excluded["candidate"])
        self.assertIsNone(excluded["success"])
        self.assertIsNone(excluded["selection_beats_baseline"])

        run, _fresh, image = self._baseline(OLD)

        class ConfirmFlip(rn.FixtureExecutor):
            """Selection keeps the recorded id. The confirmation arm's digest does not."""

            def __init__(self):
                super().__init__({})
                self.flip = False

            def run_trial(self, spec, run_dir):
                select = "--select--" in spec.run_id
                self.passes = {(spec.task, spec.model): 1 if select else 0}
                result = super().run_trial(spec, run_dir)
                result.image = dict(image)
                if "--confirm--" in spec.run_id:
                    self.flip = True
                return result

        flip = ConfirmFlip()

        def digest(image_id):
            # The confirmation arm keeps the recorded image id (the pin) and reports another digest.
            if isinstance(image_id, str) and image_id and flip.flip and image_id == OLD:
                return OTHER
            if isinstance(image_id, str) and image_id:
                return image_id
            return None

        with mock_patch.object(rn, "local_image_digest", side_effect=digest), \
                mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            unresolved = idn.evaluate(run, _proposal(), flip, n_trials=1)
        self.assertEqual(decide.call_count, 1)  # selection only
        self.assertTrue(unresolved["candidate"])
        self.assertIsNone(unresolved["confirmed"])
        self.assertEqual(unresolved["exclude_stage"], "confirmation")
        self.assertEqual(unresolved["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertIsNone(unresolved["confirmation_beats_baseline"])
        text = report.render(report.assemble(run))
        self.assertIn("0 confirmed out of 1, unresolved 1", text)
        self.assertIn("image_digest_mismatch", text)

    def test_a_row_with_no_digest_is_refused(self):
        run, _fresh, image = self._baseline()

        class Bare(rn.FixtureExecutor):
            def run_trial(self, spec, run_dir):
                self.passes = {(spec.task, spec.model): 1}
                return super().run_trial(spec, run_dir)

        with mock_patch.object(idn, "decide", wraps=idn.decide) as decide:
            row = idn.evaluate(run, _proposal(), Bare({}), n_trials=1)
        self.assertEqual(decide.call_count, 0)
        self.assertEqual(row["exclude_reason"], idn.IMAGE_DIGEST_MISMATCH)
        self.assertIsNone(row["selection_alt_passes"])
        for trial in rn.read_rows(run / row["selection_run_dir"] / "trials.jsonl"):
            self.assertIsNone(trial["image_digest"])
            self.assertIsNone(trial["agent_image_digest"])

    def test_digest_refusal_matches_nulls_and_mismatches(self):
        same = {"image_digest": NEW, "agent_image_digest": NEW, "image_id": NEW, "image_ref": REF}
        other = {"image_digest": OTHER, "agent_image_digest": OTHER, "image_id": OTHER, "image_ref": REF}
        missing = {"image_digest": None, "agent_image_digest": None}
        self.assertIsNone(idn.digest_refusal([same], [dict(same)], NEW))
        self.assertEqual(idn.digest_refusal([same], [other], NEW), idn.IMAGE_DIGEST_MISMATCH)
        self.assertEqual(idn.digest_refusal([same], [missing], NEW), idn.IMAGE_DIGEST_MISMATCH)
        self.assertEqual(idn.digest_refusal([missing], [missing], NEW), idn.IMAGE_DIGEST_MISMATCH)
        self.assertIsNone(idn.digest_refusal([missing], [missing], None))

    def test_an_arm_that_differs_from_plan_json_refuses(self):
        run = _pilot()
        loaded = rn.load_frozen_images(_manifest(run, {REF: NEW}))
        image = {"ref": REF, "id": NEW, "matches_pin": True}
        base.run_baselines(run, [f"{OPUS}/{ELF}"], _image_executor(image, 0), n_trials=1, frozen_images=loaded)
        saved = (run / "ideation_results.jsonl").read_text(encoding="utf-8") if (run / "ideation_results.jsonl").is_file() else ""
        with self.assertRaisesRegex(rn.RunnerError, "plan.json"):
            idn.evaluate(run, _proposal(), _image_executor({"ref": REF, "id": OTHER, "matches_pin": True}, 1), n_trials=1)
        current = (run / "ideation_results.jsonl").read_text(encoding="utf-8") if (run / "ideation_results.jsonl").is_file() else ""
        self.assertEqual(current, saved)

    def test_a_manifest_edited_between_baseline_and_confirmation_refuses(self):
        run = _pilot()
        path = _manifest(run, {REF: NEW})
        loaded = rn.load_frozen_images(path)
        image = {"ref": REF, "id": NEW, "matches_pin": True}
        base.run_baselines(run, [f"{OPUS}/{ELF}"], _image_executor(image, 0), n_trials=1, frozen_images=loaded)

        class Editor(rn.FixtureExecutor):
            def run_trial(self, spec, run_dir):
                select = "--select--" in spec.run_id
                self.passes = {(spec.task, spec.model): 1 if select else 0}
                result = super().run_trial(spec, run_dir)
                result.image = dict(image)
                if select:
                    path.write_text(json.dumps({REF: OTHER}) + "\n", encoding="utf-8")
                return result

        editor = Editor({})
        with self.assertRaisesRegex(rn.RunnerError, "sha256"):
            idn.evaluate(run, _proposal(), editor, n_trials=1, frozen_images=loaded)
        self.assertTrue(any("--select--" in spec.run_id for spec in editor.calls))
        self.assertFalse(any("--confirm" in spec.run_id for spec in editor.calls))


class ReportImages(unittest.TestCase):
    def _run(self) -> Path:
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text("{}", encoding="utf-8")
        plan_dir = run / "credit_baseline" / "runs" / "cell"
        plan_dir.mkdir(parents=True)
        (plan_dir / "plan.json").write_text(json.dumps({
            "frozen_images": {"path": "/tmp/frozen-images.json", "sha256": "abc",
                              "images": {REF: {"ref": REF, "id": NEW, "digest": NEW}}},
        }), encoding="utf-8")
        return run

    def test_pilot3_ids_sit_beside_the_new_ids_and_the_disclosure_names_the_record(self):
        run = self._run()
        record = run / "image-packages.json"
        absent = report.render(report.assemble(run))
        self.assertIn("unpinned apt-get/pip", absent)
        self.assertIn("dpkg-query -W", absent)
        self.assertIn("pip freeze", absent)
        self.assertIn("not available", absent)
        self.assertIn(NEW, absent)
        self.assertNotIn(OLD, absent)
        present = report.render(report.assemble(run, pilot3_images={REF: OLD}, image_record=str(record)))
        self.assertIn(OLD, present)
        self.assertIn(NEW, present)
        self.assertIn(str(record), present)
        self.assertNotIn("image digest record: not available", present)

    def test_excluded_pairs_are_listed(self):
        run = self._run()
        row = {"model": OPUS, "task": ELF, "proposal_id": "patch-1", "exclude_reason": "image_digest_mismatch",
               "exclude_stage": "selection", "candidate": None}
        (run / "ideation_results.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
        text = report.render(report.assemble(run))
        self.assertIn("image_digest_mismatch", text)
        self.assertIn("selection", text)
        self.assertIn("patch-1", text)

    def _bare(self) -> Path:
        run = Path(tempfile.mkdtemp())
        (run / "credit_baseline.json").write_text("{}", encoding="utf-8")
        return run

    def test_no_frozen_image_set_names_the_gap_and_omits_the_rebuild_disclosure(self):
        text = report.render(report.assemble(self._bare()))
        self.assertIn("no frozen image set", text)
        self.assertIn("compare rows with each other", text)
        self.assertNotIn("unpinned apt-get/pip", text)
        self.assertNotIn("dpkg-query -W", text)

    def test_null_or_empty_frozen_images_is_no_frozen_image_set(self):
        records = (
            None,
            {},
            {"path": "/tmp/frozen-images.json", "sha256": "abc", "images": {}},
        )
        for record in records:
            run = self._bare()
            plan_dir = run / "credit_baseline" / "runs" / "cell"
            plan_dir.mkdir(parents=True)
            (plan_dir / "plan.json").write_text(
                json.dumps({"frozen_images": record}) + "\n", encoding="utf-8")
            text = report.render(report.assemble(run))
            self.assertIn("no frozen image set", text, record)
            self.assertNotIn("unpinned apt-get/pip", text, record)
            self.assertNotIn("/tmp/frozen-images.json", text, record)

    def test_frozen_images_prints_path_sha256_and_count_with_the_disclosure(self):
        run = self._run()
        other = run / "credit_baseline" / "runs" / "other"
        other.mkdir()
        (other / "plan.json").write_text(
            (run / "credit_baseline" / "runs" / "cell" / "plan.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        text = report.render(report.assemble(run))
        line = "Frozen image set: manifest path `/tmp/frozen-images.json`, sha256 `abc`, 1 image."
        self.assertEqual(text.count(line), 1)
        self.assertIn("unpinned apt-get/pip", text)
        self.assertNotIn("no frozen image set", text)

    def test_image_count_is_the_number_of_frozen_images(self):
        run = self._bare()
        images = {
            REF: {"ref": REF, "id": NEW, "digest": NEW},
            "other:pinned": {"ref": "other:pinned", "id": OLD, "digest": OLD},
        }
        (run / "plan.json").write_text(json.dumps({
            "frozen_images": {"path": "/tmp/frozen-images.json", "sha256": "deadbeef", "images": images},
        }), encoding="utf-8")
        text = report.render(report.assemble(run))
        self.assertIn(
            "Frozen image set: manifest path `/tmp/frozen-images.json`, sha256 `deadbeef`, 2 images.",
            text)
        self.assertIn("unpinned apt-get/pip", text)
        self.assertNotIn("no frozen image set", text)

    def test_image_flags_keep_the_disclosure_when_the_run_has_no_frozen_set(self):
        run = self._bare()
        for kwargs in (
            {"pilot3_images": {REF: OLD}},
            {"image_record": "/tmp/image-packages.json"},
        ):
            text = report.render(report.assemble(run, **kwargs))
            self.assertIn("no frozen image set", text, kwargs)
            self.assertIn("unpinned apt-get/pip", text, kwargs)


if __name__ == "__main__":
    unittest.main()
