"""Stage 4 slot-contract registry (PR1).

Slots live inside each pinned harness. This vocabulary is the cross-harness
search contract, separate from the earlier base-agent module table.

The 34-row vocabulary lives in ``slots.yaml``, generated from the slot-contract
CSV. ``validate_genome`` rejects pinned, unknown, and still-open needs-check
slots, genomes with more than three non-default slots, and combinations that
include a ``combinable_phase2`` value of no. Harness appliers are stubs.
"""
from thesis.slot_contract.apply import (
    ApplyPlan,
    CodexApplier,
    HermesApplier,
    OpenCodeApplier,
    PiApplier,
    ZCodeApplier,
    applier_for,
)
from thesis.slot_contract.registry import Registry, load_registry
from thesis.slot_contract.validate import GenomeRejected, validate_genome

__all__ = [
    "ApplyPlan",
    "CodexApplier",
    "GenomeRejected",
    "HermesApplier",
    "OpenCodeApplier",
    "PiApplier",
    "Registry",
    "ZCodeApplier",
    "applier_for",
    "load_registry",
    "validate_genome",
]
