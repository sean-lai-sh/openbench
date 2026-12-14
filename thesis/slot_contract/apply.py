"""Per-harness applier stubs.

Each stub validates a genome and returns the assignment it would make.
``materialized`` is always false: this PR does not patch a harness tree,
write env, or call a CLI. Default assignments are no-ops. AD-1 fixes are
reported as stock, not as slot diffs.

OpenCode's stock adapter is not imported.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from thesis.slot_contract.registry import Registry, load_registry
from thesis.slot_contract.validate import GenomeRejected, Rejection, ValidGenome, validate_genome


@dataclass(frozen=True)
class AppliedSlot:
    slot_id: str
    variant_id: str
    classification: str
    kind: str
    applies_via: str
    source_harness: str
    smoke_assertion: str | None
    noop: bool
    materialized: bool
    payload_sha256: str


@dataclass(frozen=True)
class ApplyPlan:
    harness: str
    harness_pin: str
    adapter_fixes: tuple[str, ...]
    slots: tuple[AppliedSlot, ...]
    stub: bool = True
    omitted_slots_are_stock: bool = True

    @property
    def nondefault_slot_ids(self) -> tuple[str, ...]:
        return tuple(item.slot_id for item in self.slots if not item.noop)


class HarnessApplier:
    harness_id = ""

    def __init__(self, registry: Registry):
        if not self.harness_id:
            raise TypeError("use a harness subclass")
        self.registry = registry

    def apply(self, genome) -> ApplyPlan:
        rejections = []
        valid = None
        try:
            valid = validate_genome(genome, self.registry)
        except GenomeRejected as exc:
            rejections.extend(exc.rejections)
        harness = genome.get("harness") if isinstance(genome, dict) else None
        if harness != self.harness_id:
            rejections.append(Rejection(
                "harness_mismatch", None, f"this applier is {self.harness_id}",
            ))
        if rejections:
            raise GenomeRejected(rejections)
        return _plan(valid)


class OpenCodeApplier(HarnessApplier):
    """OpenCode at the slot-contract pin. Does not touch the stock adapter."""

    harness_id = "opencode"


class PiApplier(HarnessApplier):
    harness_id = "pi"


class HermesApplier(HarnessApplier):
    harness_id = "hermes"


class ZCodeApplier(HarnessApplier):
    harness_id = "zcode"


class CodexApplier(HarnessApplier):
    harness_id = "codex"


APPLIERS = {
    "opencode": OpenCodeApplier,
    "pi": PiApplier,
    "hermes": HermesApplier,
    "zcode": ZCodeApplier,
    "codex": CodexApplier,
}


def applier_for(harness_id: str, registry: Registry | None = None) -> HarnessApplier:
    cls = APPLIERS.get(harness_id)
    if cls is None:
        raise KeyError(harness_id)
    return cls(load_registry() if registry is None else registry)


def _plan(valid: ValidGenome) -> ApplyPlan:
    applied = []
    for assignment in valid.assignments:
        variant = assignment.variant
        slot = assignment.slot
        digest = hashlib.sha256(variant.payload.encode()).hexdigest()
        applied.append(AppliedSlot(
            slot_id=slot.id,
            variant_id=variant.id,
            classification=slot.classification,
            kind=variant.kind,
            applies_via=variant.applies_via,
            source_harness=variant.source_harness,
            smoke_assertion=slot.smoke_assertion,
            noop=not assignment.nondefault,
            materialized=False,
            payload_sha256=digest,
        ))
    return ApplyPlan(
        harness=valid.harness_id,
        harness_pin=valid.pin,
        adapter_fixes=valid.adapter_fixes,
        slots=tuple(applied),
    )
