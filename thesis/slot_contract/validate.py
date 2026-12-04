"""Fail-closed genome checks for the slot-contract registry.

PR1 checks the vocabulary and the combination rules. It does not hash the
genome, diff a proxy body, or decide whether a slot "showed an effect".
Those are later gates. A needs-check cell is closed only in the registry
data. Naming that slot on a parent whose cell is open is rejected, and so
is a non-default transplant whose donor cell is still open.
"""
from __future__ import annotations

from dataclasses import dataclass

from thesis.slot_contract.registry import Registry, Slot, Variant


@dataclass(frozen=True)
class Rejection:
    code: str
    slot_id: str | None
    detail: str


class GenomeRejected(Exception):
    def __init__(self, rejections):
        items = tuple(rejections)
        if not items:
            raise ValueError("GenomeRejected needs at least one rejection")
        self.rejections = items
        parts = []
        for item in items:
            parts.append(f"{item.code}:{item.slot_id}" if item.slot_id else item.code)
        super().__init__("; ".join(parts))

    def codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.rejections)


@dataclass(frozen=True)
class Assignment:
    slot: Slot
    variant: Variant
    nondefault: bool


@dataclass(frozen=True)
class ValidGenome:
    harness_id: str
    pin: str
    adapter_fixes: tuple[str, ...]
    assignments: tuple[Assignment, ...]

    @property
    def nondefault(self) -> tuple[Assignment, ...]:
        return tuple(item for item in self.assignments if item.nondefault)


def is_nondefault(variant: Variant, harness: str) -> bool:
    """Stock is ``default``. A donor id equal to the parent harness is stock too."""
    if variant.id == "default":
        return False
    if variant.id == harness and variant.source_harness == harness:
        return False
    return True


def validate_genome(genome, registry: Registry) -> ValidGenome:
    """Raise ``GenomeRejected`` when the genome breaks the slot contract."""
    rejections = []
    if not isinstance(genome, dict):
        raise GenomeRejected([Rejection("invalid_genome", None, "genome must be a mapping")])
    for key in sorted(set(genome) - {"harness", "slots"}):
        rejections.append(Rejection("unknown_field", None, key))
    harness_id = genome.get("harness")
    info = registry.harness(harness_id) if isinstance(harness_id, str) else None
    if info is None:
        rejections.append(Rejection(
            "unknown_harness", None, f"{harness_id!r} is not one of the five pinned harnesses",
        ))
    slots = genome.get("slots", None)
    if not isinstance(slots, dict):
        rejections.append(Rejection("invalid_genome", None, "slots must be a mapping"))
        raise GenomeRejected(rejections)

    resolved = []
    for slot_id, variant_id in slots.items():
        slot = registry.slot(slot_id) if isinstance(slot_id, str) else None
        if slot is None:
            rejections.append(Rejection("unknown_slot", str(slot_id), "not in the registry"))
            continue
        if not isinstance(variant_id, str) or not variant_id:
            rejections.append(Rejection("unknown_variant", slot.id, "variant id must be a non-empty string"))
            continue
        legal = True
        if slot.classification == "pinned-excluded":
            rejections.append(Rejection("pinned_slot", slot.id, "pinned slots are held identical and never varied"))
            legal = False
        if info is not None and harness_id in slot.needs_check_harnesses:
            rejections.append(Rejection(
                "needs_check", slot.id, f"still open for {harness_id}",
            ))
            legal = False
        if info is None:
            if not any(item.id == variant_id for item in slot.variants):
                rejections.append(Rejection("unknown_variant", slot.id, variant_id))
            continue
        variant = slot.variant_for(variant_id, harness_id)
        if variant is None:
            if any(item.id == variant_id for item in slot.variants):
                rejections.append(Rejection(
                    "harness_not_implementing",
                    slot.id,
                    f"{variant_id} does not list {harness_id} in harnesses_implementing",
                ))
            else:
                rejections.append(Rejection("unknown_variant", slot.id, variant_id))
            legal = False
        elif (
            is_nondefault(variant, harness_id)
            and variant.source_harness != harness_id
            and variant.source_harness in slot.needs_check_harnesses
        ):
            rejections.append(Rejection(
                "needs_check",
                slot.id,
                f"still open for donor {variant.source_harness}",
            ))
            legal = False
        if legal and variant is not None:
            resolved.append(Assignment(slot, variant, is_nondefault(variant, harness_id)))

    nondefault = [item for item in resolved if item.nondefault]
    if len(nondefault) > registry.rules.max_nondefault_slots:
        ids = ", ".join(item.slot.id for item in nondefault)
        rejections.append(Rejection(
            "too_many_nondefault",
            None,
            f"{len(nondefault)} non-default slots ({ids}) exceeds {registry.rules.max_nondefault_slots}",
        ))
    blocked = [item.slot.id for item in nondefault if item.slot.single_slot_only]
    if blocked and len(nondefault) > 1:
        others = ", ".join(item.slot.id for item in nondefault)
        rejections.append(Rejection(
            "noncombinable",
            blocked[0],
            f"{', '.join(blocked)} are combinable_phase2=no and stay single-slot; genome sets {others}",
        ))
    if rejections:
        raise GenomeRejected(rejections)
    return ValidGenome(
        harness_id=info.id,
        pin=info.pin,
        adapter_fixes=info.adapter_fixes,
        assignments=tuple(resolved),
    )
