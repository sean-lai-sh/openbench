"""Stage 4 genome file, canonical JSON, and ``genome_hash``.

Slot contract §3.4 and §5 PR2. A genome names one of the five pinned
harnesses and the variable slot assignments from ``slots.yaml``. Model,
environment, and run settings sit in sibling sections so they cannot hide
inside a harness slot. Pinned slots stay out of the file.

``genome_hash`` is the SHA-256 hex digest of canonical JSON: sorted keys
at every object, compact separators ``(",", ":")``, UTF-8, no extra
whitespace. Key order on the input does not change the hash.

Canonicalization fills every omitted variable slot with ``default`` and
rewrites a parent-harness donor id to ``default``, so an all-defaults
genome is the same payload on every harness except the ``harness`` id.
Hashing that payload with ``harness`` normalized is therefore identical
across the five harnesses.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from thesis.slot_contract.registry import VARIABLE, Registry, load_registry
from thesis.slot_contract.validate import GenomeRejected, Rejection, validate_genome

GENOME_SCHEMA = "openbench.stage4.genome/v1"
SCHEMA_PATH = Path(__file__).with_name("genome.schema.json")
GENOME_SECTIONS = ("schema", "harness", "slots", "model", "environment", "run")
PINNED_SECTIONS = ("model", "environment", "run")
HARNESS_PLACEHOLDER = ""


class GenomeError(ValueError):
    """The genome file is not a usable Stage 4 genome."""


def load_schema(path=None) -> dict:
    """The committed JSON schema document."""
    file = Path(path) if path is not None else SCHEMA_PATH
    data = json.loads(file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise GenomeError("genome schema is not a JSON object")
    return data


def variable_slot_ids(registry: Registry | None = None) -> tuple[str, ...]:
    loaded = load_registry() if registry is None else registry
    return tuple(slot.id for slot in loaded.slots if slot.classification in VARIABLE)


def canonical_json(value) -> str:
    """Sorted keys, compact separators, no extra whitespace."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_bytes(value) -> bytes:
    return canonical_json(value).encode("utf-8")


def sha256_hex(value) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def parse_genome(source) -> dict:
    """A genome mapping from a dict, a JSON string, or a filesystem path."""
    if isinstance(source, dict):
        return dict(source)
    if isinstance(source, (str, Path)):
        text = Path(source).read_text(encoding="utf-8") if _looks_like_path(source) else str(source)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GenomeError("genome is not valid JSON") from exc
        if not isinstance(data, dict):
            raise GenomeError("genome must be a JSON object")
        return data
    raise GenomeError("genome must be a mapping, a JSON string, or a path")


def _looks_like_path(source) -> bool:
    if isinstance(source, Path):
        return True
    if not isinstance(source, str):
        return False
    stripped = source.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        return False
    return Path(source).exists()


def _section(genome: dict, name: str) -> dict:
    if name not in genome or genome.get(name) is None:
        return {}
    value = genome.get(name)
    if not isinstance(value, dict):
        raise GenomeRejected([Rejection("invalid_genome", None, f"{name} must be a mapping")])
    return dict(value)


def canonicalize_genome(genome, registry: Registry | None = None) -> dict:
    """Fill defaults and emit the identity payload that ``genome_hash`` covers.

    The result always has ``schema``, ``harness``, every variable slot,
    and the three pinned sections. Slot values are variant ids. A donor
    id equal to the parent harness is stock and becomes ``default``.
    """
    loaded = load_registry() if registry is None else registry
    document = parse_genome(genome)
    extra = []
    for key in sorted(set(document) - set(GENOME_SECTIONS)):
        extra.append(Rejection("unknown_field", None, key))
    schema = document.get("schema")
    if schema is not None and schema != GENOME_SCHEMA:
        extra.append(Rejection("invalid_genome", None, f"schema {schema!r}"))
    sections = {name: _section(document, name) for name in PINNED_SECTIONS}
    if extra:
        raise GenomeRejected(extra)
    slots = document.get("slots", {})
    harness_id = document.get("harness")
    # Stock assignments are omitted for validation so a filled defaults
    # genome stays legal on a harness that still has an open needs-check
    # cell. Non-default names still go through the slot-contract rules.
    named = {}
    if isinstance(slots, dict):
        for slot_id, variant_id in slots.items():
            slot = loaded.slot(slot_id) if isinstance(slot_id, str) else None
            stock = variant_id == "default" or variant_id == harness_id
            if slot is not None and slot.classification in VARIABLE and stock:
                continue
            named[slot_id] = variant_id
    core = {"harness": harness_id, "slots": named if isinstance(slots, dict) else slots}
    valid = validate_genome(core, loaded)
    assigned = {}
    if isinstance(slots, dict):
        for slot_id, variant_id in slots.items():
            assigned[slot_id] = variant_id
    filled = {}
    for slot_id in variable_slot_ids(loaded):
        variant_id = assigned.get(slot_id, "default")
        if variant_id == valid.harness_id:
            variant_id = "default"
        filled[slot_id] = variant_id
    return {
        "schema": GENOME_SCHEMA,
        "harness": valid.harness_id,
        "slots": filled,
        "model": sections["model"],
        "environment": sections["environment"],
        "run": sections["run"],
    }


def genome_json(genome, registry: Registry | None = None) -> str:
    """Canonical JSON text of the genome."""
    return canonical_json(canonicalize_genome(genome, registry))


def genome_hash(genome, registry: Registry | None = None) -> str:
    """SHA-256 hex digest of the canonical genome JSON."""
    return hashlib.sha256(genome_json(genome, registry).encode("utf-8")).hexdigest()


def harness_independent_payload(genome, registry: Registry | None = None) -> dict:
    """Canonical genome with ``harness`` replaced by a fixed placeholder."""
    payload = canonicalize_genome(genome, registry)
    payload["harness"] = HARNESS_PLACEHOLDER
    return payload


def harness_independent_hash(genome, registry: Registry | None = None) -> str:
    """Hash of the genome after normalizing ``harness``.

    All-defaults genomes of the five harnesses share this digest.
    """
    return sha256_hex(harness_independent_payload(genome, registry))


def defaults_genome(harness: str, registry: Registry | None = None) -> dict:
    """All-defaults genome for one harness, already canonical."""
    return canonicalize_genome({"harness": harness, "slots": {}}, registry)


def cell_identity_fields(
    genome,
    *,
    framework_sha: str,
    patch_hashes=None,
    registry: Registry | None = None,
) -> dict:
    """The §3.4 identity fields written on a Stage 4 cell row."""
    loaded = load_registry() if registry is None else registry
    canonical = canonicalize_genome(genome, loaded)
    info = loaded.harness(canonical["harness"])
    hashes = [] if patch_hashes is None else list(patch_hashes)
    if not all(isinstance(item, str) for item in hashes):
        raise GenomeError("patch_hashes must be a list of strings")
    text = genome_json(canonical, loaded)
    return {
        "genome_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "genome_json": text,
        "framework_sha": framework_sha,
        "harness": canonical["harness"],
        "harness_pin": info.pin if info is not None else "",
        "patch_hashes": hashes,
    }
