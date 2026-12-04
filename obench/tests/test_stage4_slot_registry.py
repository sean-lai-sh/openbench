"""Stage 4 slot-contract PR1: registry, validator, and applier stubs.

Offline. No harness, proxy, or model call. The committed slots.yaml must match
the generator, and the validator must reject the bad genomes from the slot
contract and the search prereg.
"""
import csv
import unittest
from pathlib import Path

from thesis.slot_contract.apply import APPLIERS, applier_for
from thesis.slot_contract.generate import (
    AD1_STOCK_SUFFIX,
    CONTRACT_CSV,
    SC1_CSV,
    SMOKE,
    build_document,
    main,
    render,
)
from thesis.slot_contract.registry import (
    HarnessInfo,
    Registry,
    RegistryError,
    Rules,
    Slot,
    Variant,
    load_registry,
    registry_from_document,
)
from thesis.slot_contract.validate import GenomeRejected, validate_genome
from thesis.slot_contract.yamlutil import YamlError, parse_yaml

REPO = Path(__file__).resolve().parents[2]
SLOTS_YAML = REPO / "thesis" / "slot_contract" / "slots.yaml"

# Cells that stay needs-check after SC-1. Locked here so a quieter reading of
# the addendum has to change a test, not just the generator.
OPEN_CELLS = frozenset({
    ("ctx_injection", "hermes"),
    ("ctx_injection", "zcode"),
    ("toolset", "codex"),
    ("sampling", "zcode"),
    ("edit_format", "pi"),
    ("planning_todo", "zcode"),
    ("subagents", "pi"),
    ("subagents", "zcode"),
    ("step_cap", "zcode"),
    ("self_verify", "hermes"),
})

PINS = {
    "opencode": "c10134729dd2ce00beb18604ec91f10319f59a78",
    "pi": "d0aa218cb16c333c008f6aa3dcd670ac8b68383c",
    "hermes": "4dcef215cfe41bd2d02c2d1dad6e257a18101216",
    "zcode": "3c5b227649371507ddc4eb46ac5133afe6db1cab",
    "codex": "6aaac694803004a63c6f393d153c96d22521a6b9",
}

ADAPTER_FIXES = {
    "opencode": (),
    "pi": (),
    "hermes": ("AD1-hermes-side",),
    "zcode": ("AD1-zcode-sandbox",),
    "codex": ("AD1-codex-ctx", "AD1-codex-edit"),
}

STOCK_COLUMN = {
    "opencode": "opencode_stock",
    "pi": "pi_stock",
    "hermes": "hermes_stock",
    "zcode": "zcode_stock",
    "codex": "codex_stock",
}


def genome(harness, **slots):
    return {"harness": harness, "slots": slots}


def contract_rows():
    with CONTRACT_CSV.open(newline="") as handle:
        return list(csv.DictReader(handle))


def sc1_rows():
    with SC1_CSV.open(newline="") as handle:
        return {(row["slot_id"], row["harness"]): row for row in csv.DictReader(handle)}


class YamlSubset(unittest.TestCase):
    def test_round_trip_covers_quotes_colons_and_empty_lists(self):
        document = {
            "schema": "slot-contract/1",
            "empty": [],
            "missing": None,
            "flag": True,
            "row": 4,
            "slots": [{
                "id": "sys_prompt",
                "payload": 'hash: "abc", and a colon: inside',
                "harnesses": ["pi", "codex"],
            }],
        }
        self.assertEqual(parse_yaml(render_body(document)), document)

    def test_duplicate_key_and_tab_fail(self):
        with self.assertRaises(YamlError):
            parse_yaml('id: "a"\nid: "b"\n')
        with self.assertRaises(YamlError):
            parse_yaml("id:\t1\n")


def render_body(document):
    from thesis.slot_contract.yamlutil import emit
    return emit(document)


class RegistryLoad(unittest.TestCase):
    def test_loads_all_34_rows_and_the_class_census(self):
        registry = load_registry()
        self.assertEqual(len(registry.slots), 34)
        self.assertEqual(registry.counts_by_class(), {
            "transferable": 7,
            "swappable": 8,
            "pinned-excluded": 19,
        })
        self.assertEqual(
            [slot.id for slot in registry.slots],
            [row["slot_id"] for row in contract_rows()],
        )

    def test_committed_yaml_matches_the_generator(self):
        self.assertEqual(SLOTS_YAML.read_text(), render())
        self.assertEqual(main(["--check"]), 0)

    def test_parsed_yaml_matches_the_document(self):
        self.assertEqual(parse_yaml(render()), build_document())

    def test_stock_payloads_follow_sc1_then_the_csv(self):
        registry = load_registry()
        sc1 = sc1_rows()
        for slot, row in zip(registry.slots, contract_rows()):
            self.assertEqual(slot.feature, row["feature"])
            self.assertEqual(slot.classification, row["class"])
            self.assertEqual(slot.combinable_phase2, row["combinable_phase2"])
            for harness, column in STOCK_COLUMN.items():
                payload = slot.variant_for("default", harness).payload
                cited = sc1.get((slot.id, harness))
                cited_value = (cited["stock_value"].strip() if cited else "")
                if cited_value and cited_value != "-":
                    self.assertTrue(
                        payload == cited_value or payload.startswith(cited_value + "; "),
                        (slot.id, harness, payload),
                    )
                else:
                    self.assertEqual(payload, row[column], (slot.id, harness))
        for (slot_id, harness), suffix in AD1_STOCK_SUFFIX.items():
            payload = registry.slot(slot_id).variant_for("default", harness).payload
            self.assertTrue(payload.endswith(suffix), payload)

    def test_corrected_donor_payloads_drop_the_superseded_csv_text(self):
        registry = load_registry()
        truncation = registry.slot("output_truncation").variant_for("default", "codex").payload
        self.assertIn("10,000 BYTES", truncation)
        self.assertNotIn("10,000 tokens", truncation)
        edit = registry.slot("edit_format").variant_for("default", "codex").payload
        self.assertIn("edits via shell", edit)
        self.assertNotIn("V4A-style", edit)
        compaction = registry.slot("compaction").variant_for("default", "codex").payload
        self.assertIn("model_context_window=200000", compaction)
        sandbox = registry.slot("sandbox").variant_for("default", "zcode").payload
        self.assertIn("AD1-zcode-sandbox", sandbox)
        self.assertNotIn("not found in this pass", sandbox)

    def test_pins_and_ad1_fixes(self):
        registry = load_registry()
        for harness in registry.harnesses:
            self.assertEqual(harness.pin, PINS[harness.id])
            self.assertEqual(harness.adapter_fixes, ADAPTER_FIXES[harness.id])
        codex = registry.harness("codex")
        zcode = registry.harness("zcode")
        self.assertEqual(codex.version_label, "rust-v0.164.0")
        self.assertEqual(zcode.version_label, "v3.16.2")

    def test_needs_check_cells_match_the_sc1_policy(self):
        registry = load_registry()
        found = set()
        for slot in registry.slots:
            for harness in slot.needs_check_harnesses:
                found.add((slot.id, harness))
            self.assertEqual(slot.needs_check, bool(slot.needs_check_harnesses))
        self.assertEqual(found, OPEN_CELLS)

    def test_every_variable_slot_has_a_smoke_assertion(self):
        registry = load_registry()
        variable = [slot for slot in registry.slots if slot.classification != "pinned-excluded"]
        self.assertEqual(len(variable), 15)
        for slot in variable:
            self.assertEqual(slot.smoke_assertion, SMOKE[slot.id])
            self.assertTrue(slot.smoke_assertion.strip())
        for slot in registry.slots:
            if slot.classification == "pinned-excluded":
                self.assertIsNone(slot.smoke_assertion)

    def test_smoke_text_is_locked(self):
        registry = load_registry()
        expected = {
            "sys_prompt": "hash of the system block equals the hash of the variant text",
            "toolset": "tool names in the request",
            "code_search": "tool names in the request",
            "planning_todo": "tool names in the request",
            "edit_format": "the edit tool's schema, plus at least one call to it",
            "read_caps": "truncation marker at the configured size",
            "output_truncation": "truncation marker at the configured size",
            "shell_timeout": "a sleep task killed at N s",
            "cache_breakpoints": "cache_control positions in the body, or cache_read tokens > 0",
            "side_calls": "count of tagged auxiliary requests",
            "compaction": "a summary request at the threshold",
            "step_cap": "termination at cap on a forced loop",
            "ctx_injection": (
                "instruction-file or dynamic-hint text is present or absent in the "
                "request body according to the variant"
            ),
            "subagents": (
                "the delegate or task tool is present or absent in the request "
                "according to the variant, and no child session starts when the variant is off"
            ),
            "self_verify": (
                "a doom-loop permission or a post-edit verification note is present "
                "or absent in the transcript according to the variant"
            ),
        }
        for slot_id, text in expected.items():
            self.assertEqual(registry.slot(slot_id).smoke_assertion, text)

    def test_noncombinable_slots_are_the_four_named_in_the_contract(self):
        registry = load_registry()
        found = tuple(slot.id for slot in registry.slots if slot.single_slot_only)
        self.assertEqual(found, ("ctx_injection", "cache_breakpoints", "compaction", "subagents"))

    def test_missing_smoke_fails_closed(self):
        document = build_document()
        for slot in document["slots"]:
            if slot["id"] == "sys_prompt":
                slot["smoke_assertion"] = None
        with self.assertRaisesRegex(RegistryError, "sys_prompt"):
            registry_from_document(document)

    def test_cap_is_three_nondefault_slots(self):
        self.assertEqual(load_registry().rules.max_nondefault_slots, 3)


class GenomeValidator(unittest.TestCase):
    def setUp(self):
        self.registry = load_registry()

    def reject(self, document):
        with self.assertRaises(GenomeRejected) as caught:
            validate_genome(document, self.registry)
        return caught.exception

    def test_all_defaults_is_legal(self):
        valid = validate_genome(genome("pi"), self.registry)
        self.assertEqual(valid.harness_id, "pi")
        self.assertEqual(valid.assignments, ())
        self.assertEqual(valid.nondefault, ())

    def test_rejects_a_pinned_slot(self):
        error = self.reject(genome("pi", tool_schema_size="default"))
        self.assertIn("pinned_slot", error.codes())
        self.assertNotIn("needs_check", error.codes())

    def test_rejects_an_unknown_slot(self):
        error = self.reject(genome("pi", not_a_slot="default"))
        self.assertEqual(error.codes(), ("unknown_slot",))

    def test_rejects_an_unknown_variant(self):
        error = self.reject(genome("pi", shell_timeout="nope"))
        self.assertEqual(error.codes(), ("unknown_variant",))

    def test_pinned_and_needs_check_both_fire_when_a_cell_is_both(self):
        error = self.reject(genome("zcode", sampling="default"))
        self.assertEqual(error.codes(), ("pinned_slot", "needs_check"))

    def test_rejects_a_needs_check_slot(self):
        error = self.reject(genome("zcode", subagents="toggled"))
        self.assertEqual(error.codes(), ("needs_check",))
        # The same slot is closed on OpenCode, so a single-slot toggle is legal.
        valid = validate_genome(genome("opencode", subagents="toggled"), self.registry)
        self.assertEqual(tuple(item.slot.id for item in valid.nondefault), ("subagents",))

    def test_rejects_a_transplant_from_an_open_donor_cell(self):
        edit = self.reject(genome("opencode", edit_format="pi"))
        self.assertEqual(edit.codes(), ("needs_check",))
        self.assertIn("pi", edit.rejections[0].detail)
        todo = self.reject(genome("opencode", planning_todo="zcode"))
        self.assertEqual(todo.codes(), ("needs_check",))
        self.assertIn("zcode", todo.rejections[0].detail)

    def test_accepts_a_transplant_from_a_closed_donor_cell(self):
        valid = validate_genome(genome("opencode", edit_format="codex"), self.registry)
        self.assertEqual(tuple(item.slot.id for item in valid.nondefault), ("edit_format",))
        self.assertEqual(valid.assignments[0].variant.source_harness, "codex")

    def test_rejects_more_than_three_nondefault_slots(self):
        four = genome(
            "hermes",
            sys_prompt="pi",
            code_search="pi",
            read_caps="pi",
            shell_timeout="pi",
        )
        error = self.reject(four)
        self.assertEqual(error.codes(), ("too_many_nondefault",))
        three = genome("hermes", sys_prompt="pi", code_search="pi", read_caps="pi")
        valid = validate_genome(three, self.registry)
        self.assertEqual(len(valid.nondefault), 3)

    def test_rejects_a_noncombinable_combo(self):
        both = genome("pi", ctx_injection="toggled", cache_breakpoints="toggled")
        self.assertIn("noncombinable", self.reject(both).codes())
        mixed = genome("pi", ctx_injection="toggled", output_truncation="opencode")
        self.assertIn("noncombinable", self.reject(mixed).codes())
        # One single-slot-only assignment is legal. An explicit default beside
        # a transferable donor does not count as combining.
        validate_genome(genome("pi", ctx_injection="toggled"), self.registry)
        validate_genome(
            genome("pi", ctx_injection="default", output_truncation="opencode"),
            self.registry,
        )

    def test_a_transplant_carries_the_corrected_donor_stock(self):
        valid = validate_genome(genome("pi", output_truncation="codex"), self.registry)
        payload = valid.assignments[0].variant.payload
        self.assertIn("10,000 BYTES", payload)
        self.assertNotIn("10,000 tokens", payload)
        edit = validate_genome(genome("hermes", edit_format="codex"), self.registry)
        edit_payload = edit.assignments[0].variant.payload
        self.assertIn("edits via shell", edit_payload)
        self.assertNotIn("V4A-style", edit_payload)

    def test_swappable_slot_cannot_take_another_harness_allele(self):
        # compaction is not transferable, so "Pi with OpenCode's compaction"
        # is not a variant in the registry.
        error = self.reject(genome("pi", compaction="opencode"))
        self.assertEqual(error.codes(), ("unknown_variant",))

    def test_own_donor_id_counts_as_stock(self):
        valid = validate_genome(genome("hermes", sys_prompt="hermes"), self.registry)
        self.assertEqual(valid.nondefault, ())
        self.assertEqual(len(valid.assignments), 1)

    def test_transfer_rejects_a_harness_outside_the_implementing_list(self):
        donor = Variant("opencode", "param", "patch", "120", "opencode", ("opencode", "pi"))
        default = Variant("default", "param", "config", "10", "hermes", ("hermes",))
        slot = Slot(
            id="shell_timeout",
            row=16,
            layer="acting",
            feature="Shell exec / timeout",
            classification="transferable",
            combinable_phase2="yes",
            needs_check=False,
            needs_check_note="no",
            needs_check_harnesses=(),
            harnesses=("opencode", "pi", "hermes"),
            smoke_assertion="a sleep task killed at N s",
            variants=(donor, default),
        )
        registry = Registry(
            schema="slot-contract/1",
            rules=Rules(3),
            sources={},
            harnesses=(HarnessInfo("hermes", "example/hermes", "a" * 40, None, ()),),
            slots=(slot,),
        )
        error = self.reject_on(registry, genome("hermes", shell_timeout="opencode"))
        self.assertEqual(error.codes(), ("harness_not_implementing",))

    def reject_on(self, registry, document):
        with self.assertRaises(GenomeRejected) as caught:
            validate_genome(document, registry)
        return caught.exception


class Appliers(unittest.TestCase):
    def setUp(self):
        self.registry = load_registry()

    def test_one_stub_per_harness(self):
        self.assertEqual(set(APPLIERS), {"opencode", "pi", "hermes", "zcode", "codex"})
        for harness, fixes in ADAPTER_FIXES.items():
            plan = applier_for(harness, self.registry).apply(genome(harness))
            self.assertTrue(plan.stub)
            self.assertTrue(plan.omitted_slots_are_stock)
            self.assertEqual(plan.harness_pin, PINS[harness])
            self.assertEqual(plan.adapter_fixes, fixes)
            self.assertEqual(plan.slots, ())
            self.assertEqual(plan.nondefault_slot_ids, ())

    def test_legal_transplant_is_recorded_and_not_materialized(self):
        plan = applier_for("pi", self.registry).apply(
            genome("pi", output_truncation="opencode"),
        )
        self.assertEqual(plan.nondefault_slot_ids, ("output_truncation",))
        applied = plan.slots[0]
        self.assertFalse(applied.noop)
        self.assertFalse(applied.materialized)
        self.assertEqual(applied.kind, "param")
        self.assertEqual(applied.applies_via, "patch")
        self.assertEqual(applied.source_harness, "opencode")
        self.assertEqual(applied.smoke_assertion, SMOKE["output_truncation"])
        self.assertEqual(len(applied.payload_sha256), 64)

    def test_explicit_default_is_a_noop(self):
        plan = applier_for("hermes", self.registry).apply(
            genome("hermes", sys_prompt="default"),
        )
        self.assertEqual(plan.nondefault_slot_ids, ())
        self.assertTrue(plan.slots[0].noop)
        self.assertFalse(plan.slots[0].materialized)

    def test_stub_rejects_a_bad_genome_and_a_foreign_harness(self):
        applier = applier_for("opencode", self.registry)
        with self.assertRaises(GenomeRejected) as caught:
            applier.apply(genome("opencode", license="default"))
        self.assertIn("pinned_slot", caught.exception.codes())
        with self.assertRaises(GenomeRejected) as caught:
            applier.apply(genome("pi"))
        self.assertIn("harness_mismatch", caught.exception.codes())

    def test_each_class_is_constructible(self):
        for cls in APPLIERS.values():
            self.assertEqual(cls(self.registry).harness_id, cls.harness_id)


if __name__ == "__main__":
    unittest.main()
