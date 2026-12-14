"""Load the generated slot-contract registry."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from thesis.slot_contract.yamlutil import parse_yaml

SLOTS_YAML = Path(__file__).with_name("slots.yaml")
HARNESS_IDS = ("opencode", "pi", "hermes", "zcode", "codex")
CLASSES = ("transferable", "swappable", "pinned-excluded")
KINDS = ("param", "text", "tool", "toggle", "pinned")
APPLIES = ("config", "env", "patch", "flag")
VARIABLE = frozenset({"transferable", "swappable"})
SCHEMA = "slot-contract/1"


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class Rules:
    max_nondefault_slots: int


@dataclass(frozen=True)
class HarnessInfo:
    id: str
    repo: str
    pin: str
    version_label: str | None
    adapter_fixes: tuple[str, ...]


@dataclass(frozen=True)
class Variant:
    id: str
    kind: str
    applies_via: str
    payload: str
    source_harness: str
    harnesses: tuple[str, ...]


@dataclass(frozen=True)
class Slot:
    id: str
    row: int
    layer: str
    feature: str
    classification: str
    combinable_phase2: str
    needs_check: bool
    needs_check_note: str
    needs_check_harnesses: tuple[str, ...]
    harnesses: tuple[str, ...]
    smoke_assertion: str | None
    variants: tuple[Variant, ...]

    @property
    def single_slot_only(self) -> bool:
        return self.combinable_phase2.strip().lower().startswith("no")

    def variant_for(self, variant_id: str, harness: str) -> Variant | None:
        matches = [item for item in self.variants if item.id == variant_id and harness in item.harnesses]
        if len(matches) > 1:
            raise RegistryError(f"{self.id} variant {variant_id} matches twice for {harness}")
        return matches[0] if matches else None


@dataclass(frozen=True)
class Registry:
    schema: str
    rules: Rules
    sources: dict
    harnesses: tuple[HarnessInfo, ...]
    slots: tuple[Slot, ...]

    def harness(self, harness_id: str) -> HarnessInfo | None:
        for item in self.harnesses:
            if item.id == harness_id:
                return item
        return None

    def slot(self, slot_id: str) -> Slot | None:
        for item in self.slots:
            if item.id == slot_id:
                return item
        return None

    def counts_by_class(self) -> dict[str, int]:
        counts = {name: 0 for name in CLASSES}
        for item in self.slots:
            counts[item.classification] = counts.get(item.classification, 0) + 1
        return counts


def load_registry(path: Path | None = None) -> Registry:
    path = SLOTS_YAML if path is None else Path(path)
    return registry_from_document(parse_yaml(path.read_text()))


def registry_from_document(document: dict) -> Registry:
    registry = _build(document)
    check_registry(registry)
    return registry


def _as_tuple(value, label: str) -> tuple:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RegistryError(f"{label} must be a list of strings")
    return tuple(value)


def _build(document: dict) -> Registry:
    if not isinstance(document, dict):
        raise RegistryError("document must be a mapping")
    rules = document.get("rules") or {}
    if not isinstance(rules, dict) or not isinstance(rules.get("max_nondefault_slots"), int):
        raise RegistryError("rules.max_nondefault_slots must be an int")
    harnesses = []
    for raw in document.get("harnesses") or []:
        harnesses.append(HarnessInfo(
            id=raw["id"],
            repo=raw["repo"],
            pin=raw["pin"],
            version_label=raw.get("version_label"),
            adapter_fixes=_as_tuple(raw.get("adapter_fixes", []), f"{raw.get('id')} adapter_fixes"),
        ))
    slots = []
    for raw in document.get("slots") or []:
        variants = tuple(
            Variant(
                id=item["id"],
                kind=item["kind"],
                applies_via=item["applies_via"],
                payload=item["payload"],
                source_harness=item["source_harness"],
                harnesses=_as_tuple(item["harnesses"], f"{raw.get('id')} variant harnesses"),
            )
            for item in raw["variants"]
        )
        slots.append(Slot(
            id=raw["id"],
            row=raw["row"],
            layer=raw["layer"],
            feature=raw["feature"],
            classification=raw["class"],
            combinable_phase2=raw["combinable_phase2"],
            needs_check=raw["needs_check"],
            needs_check_note=raw["needs_check_note"],
            needs_check_harnesses=_as_tuple(raw["needs_check_harnesses"], f"{raw.get('id')} needs_check"),
            harnesses=_as_tuple(raw["harnesses"], f"{raw.get('id')} harnesses"),
            smoke_assertion=raw["smoke_assertion"],
            variants=variants,
        ))
    sources = document.get("sources")
    if not isinstance(sources, dict):
        raise RegistryError("sources must be a mapping")
    return Registry(
        schema=document.get("schema"),
        rules=Rules(rules["max_nondefault_slots"]),
        sources=sources,
        harnesses=tuple(harnesses),
        slots=tuple(slots),
    )


def check_registry(registry: Registry) -> None:
    if registry.schema != SCHEMA:
        raise RegistryError(f"schema {registry.schema!r}")
    if registry.rules.max_nondefault_slots < 1:
        raise RegistryError("max_nondefault_slots must be positive")
    ids = tuple(item.id for item in registry.harnesses)
    if ids != HARNESS_IDS:
        raise RegistryError(f"harnesses {ids}")
    for harness in registry.harnesses:
        if not re.fullmatch(r"[0-9a-f]{40}", harness.pin):
            raise RegistryError(f"{harness.id} pin is not 40 hex chars")
        if not harness.repo:
            raise RegistryError(f"{harness.id} has no repo")
    if len(registry.slots) != 34:
        raise RegistryError(f"expected 34 slots, found {len(registry.slots)}")
    if tuple(slot.row for slot in registry.slots) != tuple(range(1, 35)):
        raise RegistryError("slot rows must be 1..34 in order")
    seen = set()
    for slot in registry.slots:
        if slot.id in seen:
            raise RegistryError(f"duplicate slot {slot.id}")
        seen.add(slot.id)
        if slot.classification not in CLASSES:
            raise RegistryError(f"{slot.id} class {slot.classification}")
        if slot.harnesses != HARNESS_IDS:
            raise RegistryError(f"{slot.id} harness list")
        if not isinstance(slot.needs_check, bool):
            raise RegistryError(f"{slot.id} needs_check is not a bool")
        if slot.needs_check != bool(slot.needs_check_harnesses):
            raise RegistryError(f"{slot.id} needs_check flag does not match its harness list")
        if not set(slot.needs_check_harnesses) <= set(HARNESS_IDS):
            raise RegistryError(f"{slot.id} needs_check harness is unknown")
        if not slot.layer or not slot.feature or not isinstance(slot.combinable_phase2, str):
            raise RegistryError(f"{slot.id} is missing layer, feature, or combinable_phase2")
        _check_smoke(slot)
        _check_variants(slot)


def _check_smoke(slot: Slot) -> None:
    if slot.classification in VARIABLE:
        if not isinstance(slot.smoke_assertion, str) or not slot.smoke_assertion.strip():
            raise RegistryError(f"{slot.id} is {slot.classification} and has no smoke assertion")
        return
    if slot.smoke_assertion not in (None, ""):
        raise RegistryError(f"pinned slot {slot.id} should not carry a swap smoke assertion")


def _check_variants(slot: Slot) -> None:
    if not slot.variants:
        raise RegistryError(f"{slot.id} has no variants")
    for variant in slot.variants:
        if variant.kind not in KINDS:
            raise RegistryError(f"{slot.id} variant {variant.id} kind {variant.kind}")
        if variant.applies_via not in APPLIES:
            raise RegistryError(f"{slot.id} variant {variant.id} applies_via {variant.applies_via}")
        if not isinstance(variant.payload, str):
            raise RegistryError(f"{slot.id} variant {variant.id} payload is not a string")
        if variant.source_harness not in HARNESS_IDS:
            raise RegistryError(f"{slot.id} variant {variant.id} source harness")
        if not variant.harnesses or not set(variant.harnesses) <= set(HARNESS_IDS):
            raise RegistryError(f"{slot.id} variant {variant.id} harnesses")
        if slot.classification == "pinned-excluded" and variant.kind != "pinned":
            raise RegistryError(f"{slot.id} pinned stock kind")
        if slot.classification in VARIABLE and variant.kind == "pinned":
            raise RegistryError(f"{slot.id} variable slot uses pinned kind")
    for harness in HARNESS_IDS:
        default = slot.variant_for("default", harness)
        if default is None or default.source_harness != harness or default.harnesses != (harness,):
            raise RegistryError(f"{slot.id} is missing the {harness} default variant")
        if slot.classification == "swappable":
            toggled = slot.variant_for("toggled", harness)
            if toggled is None or toggled.source_harness != harness:
                raise RegistryError(f"{slot.id} is missing the {harness} toggled variant")
        if slot.classification == "transferable":
            for source in HARNESS_IDS:
                donor = slot.variant_for(source, harness)
                if donor is None or donor.source_harness != source or donor.applies_via != "patch":
                    raise RegistryError(f"{slot.id} donor {source} does not cover {harness}")
                if donor.payload != slot.variant_for("default", source).payload:
                    raise RegistryError(f"{slot.id} donor {source} payload differs from its stock")
        if slot.classification == "pinned-excluded":
            extra = [item.id for item in slot.variants if item.id != "default"]
            if extra:
                raise RegistryError(f"{slot.id} pinned slot has non-default variants {extra}")
    allowed = {"default"}
    if slot.classification == "swappable":
        allowed.add("toggled")
    elif slot.classification == "transferable":
        allowed.update(HARNESS_IDS)
    unexpected = {item.id for item in slot.variants} - allowed
    if unexpected:
        raise RegistryError(f"{slot.id} has unexpected variant ids {sorted(unexpected)}")
