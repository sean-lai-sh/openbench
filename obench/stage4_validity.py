"""Per-candidate validity gate for Stage 4 search.

Reads proxy-ledger records and the slot-contract fail-closed flags, then
decides whether a genome may be scored.

Spec
----
``briefs/stage4-search-prereg.md`` §3.2 and §9 item 4, and the fail-closed
list in ``briefs/stage4-slot-contract-2026-10-26.md`` §3.5.

A protocol error caused by the request the genome built invalidates the
whole candidate. The candidate is discarded and logged. It is not a loss.
Every cell it ran moves to ``invalid_cells``, which are kept and never
pooled. The archive row carries ``genome_hash``, ``invalid_reason``,
``first_bad_cell``, and ``spend``.

Upstream 5xx, a broken response stream, and a checker timeout are infra.
An infra cell is not a loss and does not by itself invalidate the candidate.
A task timeout (the wall-clock kill) stays scorable.

This module does not load the slot registry, run a search, or call a model.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Highest priority first. The prereg lists one invalid_reason. On one cell,
# and among candidate-level fail-closed flags, the earlier entry here is
# the one recorded. Across cells, the earliest bad cell in gate order
# supplies the archive reason; later reasons stay on invalid_reasons.
# Slot-contract fail-closed conditions come before request-content 4xx, and
# a named 4xx (thinking-signature, schema, message order) comes before a
# generic protocol 4xx and before model match. Smoke is one of the
# fail-closed conditions.
INVALID_PRIORITY = (
    "unknown_slot",
    "unknown_variant",
    "pinned_slot",
    "needs_check_slot",
    "harness_not_implementing",
    "patch_failed",
    "provider_version_mismatch",
    "first_request_sha_mismatch",
    "proxy_bypassed",
    "proxy_no_traffic",
    "smoke_fail",
    "thinking_signature",
    "schema_reject",
    "message_ordering",
    "protocol_4xx",
    "model_mismatch",
    "model_unrecorded",
)

# Infra does not set invalid_reason. The first three are the prereg's infra
# list. The rest are upstream statuses that are not request content, so they
# also stay out of the scored pool and out of the invalid archive.
INFRA_PRIORITY = (
    "checker_timeout",
    "upstream_5xx",
    "stream_break",
    "rate_limited",
    "upstream_auth",
    "upstream_timeout",
    "upstream_billing",
)

ARCHIVE_FIELDS = ("genome_hash", "invalid_reason", "first_bad_cell", "spend")

_INVALID_RANK = {name: index for index, name in enumerate(INVALID_PRIORITY)}
_INFRA_RANK = {name: index for index, name in enumerate(INFRA_PRIORITY)}

_SIGNATURE_RE = re.compile(
    r"invalid\s*`?signature`?\s+in\s+`?thinking`?\s+block",
    re.IGNORECASE,
)
_SCHEMA_RE = re.compile(
    r"("
    r"input_schema"
    r"|json schema"
    r"|tool schema"
    r"|malformed schema"
    r"|schema is invalid"
    r"|invalid schema"
    r"|does not match (?:the )?schema"
    r"|additionalProperties"
    r"|tools\.\d+\.(?:input_schema|custom)"
    r")",
    re.IGNORECASE,
)
_ORDER_RE = re.compile(
    r"("
    r"roles must alternate"
    r"|must alternate between"
    r"|tool_result blocks? immediately"
    r"|tool_use ids were found"
    r"|message ordering"
    r"|invalid message order"
    r"|first message must"
    r"|messages must start"
    r"|unexpected role"
    r"|conversation must start with a user"
    r")",
    re.IGNORECASE,
)
_STREAM_TEXT_RE = re.compile(
    r"incompleteread|upstream stream error|stream broken|broken stream",
    re.IGNORECASE,
)

# 4xx statuses whose cause is the provider or the account, not the body
# the genome built. 429 is rate limiting. 401/403 are credentials. 408 is
# a timeout. 402 is billing.
_INFRA_4XX = {
    401: "upstream_auth",
    402: "upstream_billing",
    403: "upstream_auth",
    408: "upstream_timeout",
    429: "rate_limited",
}


class ValidityError(ValueError):
    """The gate cannot classify this input, or the archive line is unusable."""


@dataclass
class CellVerdict:
    """One cell after the gate. ``pooled`` is false for invalid and infra."""

    cell_id: str
    kind: str
    invalid_reasons: tuple[str, ...] = ()
    infra_reasons: tuple[str, ...] = ()
    spend: str = "0"
    pooled: bool = False
    scored_as_loss: bool = False
    task: str | None = None
    trial: int | None = None
    role: str = "eval"

    @property
    def invalid_reason(self) -> str | None:
        return self.invalid_reasons[0] if self.invalid_reasons else None

    @property
    def infra_reason(self) -> str | None:
        return self.infra_reasons[0] if self.infra_reasons else None

    def kept(self) -> dict:
        return {
            "cell_id": self.cell_id,
            "task": self.task,
            "trial": self.trial,
            "role": self.role,
            "kind": self.kind,
            "invalid_reason": self.invalid_reason,
            "infra_reason": self.infra_reason,
            "spend": self.spend,
            "pooled": self.pooled,
            "scored_as_loss": False,
        }


@dataclass
class CandidateVerdict:
    """One genome after the gate.

    ``score`` stays None. Fitness belongs to the search loop. An invalid
    candidate is not a zero.
    """

    genome_hash: str
    invalid_reason: str | None
    invalid_reasons: tuple[str, ...]
    first_bad_cell: str | None
    spend: str
    invalid_cells: tuple[dict, ...] = ()
    infra_cells: tuple[dict, ...] = ()
    scored_cells: tuple[dict, ...] = ()
    smoke_cells: tuple[dict, ...] = ()
    slots: tuple[dict, ...] = ()
    scored_as_loss: bool = False
    poolable: bool = False
    score: None = None

    def archive_record(self) -> dict:
        """The append-only row. The four named fields are always present."""
        return {
            "genome_hash": self.genome_hash,
            "invalid_reason": self.invalid_reason,
            "first_bad_cell": self.first_bad_cell,
            "spend": self.spend,
            "invalid_reasons": list(self.invalid_reasons),
            "invalid_cells": list(self.invalid_cells),
            "smoke_cells": list(self.smoke_cells),
            "slots": list(self.slots),
            "scored_as_loss": False,
            "poolable": self.poolable,
        }


def canonical_genome_hash(genome: dict) -> str:
    """sha256 of canonical JSON: sorted keys, no whitespace.

    The slot contract (§3.4) defines ``genome_hash`` this way. The genome
    file itself belongs to the registry PR. This helper only fills the
    archive key when the caller passes a genome dict.
    """
    if not isinstance(genome, dict):
        raise ValidityError("genome must be a JSON object")
    payload = json.dumps(genome, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_proxy_log(path: str | os.PathLike) -> list[dict]:
    """Read one proxy ledger. A corrupt line fails the read.

    Blank lines are ignored. A non-object JSON value fails the read.
    """
    source = Path(path)
    rows: list[dict] = []
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidityError(f"cannot read proxy log {source}: {exc}") from exc
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValidityError(
                f"{source}:{line_no}: corrupt proxy-log line"
            ) from exc
        if not isinstance(row, dict):
            raise ValidityError(f"{source}:{line_no}: proxy-log line is not an object")
        rows.append(row)
    return rows


def classify_cell(cell: dict) -> CellVerdict:
    """Classify one cell from its proxy records and fail-closed flags."""
    if not isinstance(cell, dict):
        raise ValidityError("cell must be an object")
    records = _cell_records(cell)
    reasons = _cell_invalid_reasons(cell, records)
    infra = () if reasons else _cell_infra_reasons(cell, records)
    if reasons:
        kind = "invalid"
        pooled = False
    elif infra:
        kind = "infra"
        pooled = False
    else:
        kind = "ok"
        pooled = True
    task = cell.get("task") if isinstance(cell.get("task"), str) else cell.get("task_id")
    if not isinstance(task, str):
        task = None
    trial = cell.get("trial")
    if isinstance(trial, bool) or not isinstance(trial, int):
        trial = None
    role = cell.get("role") if cell.get("role") in ("smoke", "eval") else "eval"
    return CellVerdict(
        cell_id=_cell_id(cell),
        kind=kind,
        invalid_reasons=reasons,
        infra_reasons=infra,
        spend=str(_cell_spend(cell, records)),
        pooled=pooled,
        scored_as_loss=False,
        task=task,
        trial=trial,
        role=role,
    )


def classify_candidate(candidate: dict) -> CandidateVerdict:
    """Apply the gate to one genome.

    A fail-closed condition on the candidate (illegal slot, patch, pin,
    proxy bypass, defaults-genome hash) is decided before any cell. The
    archive reason is that condition, and ``first_bad_cell`` is null unless
    a cell carries the same reason.

    Otherwise gate order is the smoke cell, then the evaluation batch.
    ``first_bad_cell`` is the earliest cell in that order with an invalid
    reason, and ``invalid_reason`` is that cell's highest-priority reason.
    Later cells are still discarded with it.

    A passing smoke cell is evidence, not a scored observation. It stays
    on ``smoke_cells`` with ``pooled`` false. Only ``role == "eval"``
    cells enter ``scored_cells``. Smoke cost is still part of ``spend``.

    Smoke is fail-closed (slot contract §3.5): a failed smoke assertion
    invalidates the candidate, discards the later evaluation batch, and
    gets no retry under a different config. This gate classifies the
    cells it is given; it does not re-run smoke or swap the genome.
    """
    if not isinstance(candidate, dict):
        raise ValidityError("candidate must be an object")
    genome_hash = _resolve_genome_hash(candidate)
    slots = _slot_rows(candidate.get("slots"))
    ordered = _ordered_cells(candidate)
    verdicts = [classify_cell(cell) for cell in ordered]
    structural = set(_candidate_structural_reasons(candidate))
    seen = set(structural)
    for verdict in verdicts:
        seen.update(verdict.invalid_reasons)
    spend = _sum_spend(verdict.spend for verdict in verdicts)
    if candidate.get("spend") is not None and not ordered:
        spend = _decimal(candidate.get("spend"), "candidate spend")
    if structural or any(verdict.invalid_reasons for verdict in verdicts):
        # Candidate-level fail-closed wins over a later cell. Otherwise the
        # earliest bad cell in gate order (smoke, then the batch) supplies
        # the reason and first_bad_cell.
        if structural:
            winning = _sorted_invalid(structural)[0]
            first = None
            for verdict in verdicts:
                if winning in verdict.invalid_reasons:
                    first = verdict.cell_id
                    break
        else:
            first_verdict = next(verdict for verdict in verdicts if verdict.invalid_reasons)
            winning = first_verdict.invalid_reason
            first = first_verdict.cell_id
        ordered_reasons = (winning,) + tuple(
            name for name in _sorted_invalid(seen) if name != winning
        )
        kept = tuple(
            {**verdict.kept(), "pooled": False, "scored_as_loss": False}
            for verdict in verdicts
        )
        return CandidateVerdict(
            genome_hash=genome_hash,
            invalid_reason=winning,
            invalid_reasons=ordered_reasons,
            first_bad_cell=first,
            spend=str(spend),
            invalid_cells=kept,
            infra_cells=(),
            scored_cells=(),
            smoke_cells=(),
            slots=slots,
            scored_as_loss=False,
            poolable=False,
            score=None,
        )
    # Smoke is a fixed check, not an evaluation observation. Passing smoke
    # cells stay on ``smoke_cells``, unpooled, and out of the eval infra
    # pool. Their cost is already in ``spend``. A smoke failure never
    # reaches this branch: it is ``smoke_fail``, fail-closed, with no
    # retry under a different config (slot contract §3.5).
    smoke_cells = tuple(
        {**verdict.kept(), "pooled": False, "scored_as_loss": False}
        for verdict in verdicts
        if verdict.role == "smoke"
    )
    infra_cells = tuple(
        verdict.kept() for verdict in verdicts
        if verdict.kind == "infra" and verdict.role == "eval"
    )
    scored_cells = tuple(
        verdict.kept() for verdict in verdicts
        if verdict.kind == "ok" and verdict.role == "eval"
    )
    return CandidateVerdict(
        genome_hash=genome_hash,
        invalid_reason=None,
        invalid_reasons=(),
        first_bad_cell=None,
        spend=str(spend),
        invalid_cells=(),
        infra_cells=infra_cells,
        scored_cells=scored_cells,
        smoke_cells=smoke_cells,
        slots=slots,
        scored_as_loss=False,
        poolable=True,
        score=None,
    )


def apply_gate(candidate: dict, archive_path: str | os.PathLike | None = None) -> CandidateVerdict:
    """Classify ``candidate``. An invalid result is appended to ``archive_path``."""
    verdict = classify_candidate(candidate)
    if verdict.invalid_reason is not None and archive_path is not None:
        append_archive(archive_path, verdict.archive_record())
    return verdict


def append_archive(path: str | os.PathLike, record: dict) -> None:
    """Append one archive row and fsync it.

    The write holds an exclusive lock on the file so two writers cannot
    interleave lines. A row missing one of the four archive fields is refused.
    """
    if not isinstance(record, dict):
        raise ValidityError("archive record must be an object")
    missing = [key for key in ARCHIVE_FIELDS if key not in record]
    if missing:
        raise ValidityError(f"archive record missing {', '.join(missing)}")
    _check_hash(record.get("genome_hash"))
    reason = record.get("invalid_reason")
    if reason is not None and reason not in _INVALID_RANK:
        raise ValidityError(f"unknown invalid_reason {reason!r}")
    if record.get("first_bad_cell") is not None and not isinstance(record.get("first_bad_cell"), str):
        raise ValidityError("first_bad_cell must be a string or null")
    _decimal(record.get("spend"), "spend")
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_archive(path: str | os.PathLike) -> list[dict]:
    """Read an archive. A corrupt or incomplete line fails the read."""
    source = Path(path)
    rows: list[dict] = []
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidityError(f"cannot read archive {source}: {exc}") from exc
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValidityError(f"{source}:{line_no}: corrupt archive line") from exc
        if not isinstance(row, dict):
            raise ValidityError(f"{source}:{line_no}: archive line is not an object")
        missing = [key for key in ARCHIVE_FIELDS if key not in row]
        if missing:
            raise ValidityError(f"{source}:{line_no}: missing {', '.join(missing)}")
        rows.append(row)
    return rows


def invalid_rates(records) -> dict:
    """Invalid rate per slot and per donor.

    A candidate counts once for each distinct slot id and once for each
    distinct donor on its ``slots``. The rate is invalid candidates over
    candidates that used that slot or donor. ``rate`` is null when the
    denominator is zero.
    """
    by_slot: dict[str, dict] = {}
    by_donor: dict[str, dict] = {}
    for record in records or []:
        slots = _record_slots(record)
        invalid = _record_invalid(record)
        reason = _record_reason(record)
        seen_slots: set[str] = set()
        seen_donors: set[str] = set()
        for slot in slots:
            slot_id = slot.get("slot_id")
            donor = slot.get("donor")
            if isinstance(slot_id, str) and slot_id and slot_id not in seen_slots:
                seen_slots.add(slot_id)
                _bump(by_slot, slot_id, invalid, reason)
            if isinstance(donor, str) and donor and donor not in seen_donors:
                seen_donors.add(donor)
                _bump(by_donor, donor, invalid, reason)
    return {"by_slot": by_slot, "by_donor": by_donor}


def _bump(bucket: dict, key: str, invalid: bool, reason: str | None) -> None:
    row = bucket.setdefault(key, {"candidates": 0, "invalid": 0, "rate": None, "reasons": {}})
    row["candidates"] += 1
    if invalid:
        row["invalid"] += 1
        if reason:
            row["reasons"][reason] = row["reasons"].get(reason, 0) + 1
    row["rate"] = str(Decimal(row["invalid"]) / Decimal(row["candidates"]))


def _record_slots(record) -> list:
    if isinstance(record, CandidateVerdict):
        return list(record.slots)
    if isinstance(record, dict):
        slots = record.get("slots") or []
        return list(slots) if isinstance(slots, list) else []
    raise ValidityError("invalid-rate record must be a verdict or an archive row")


def _record_invalid(record) -> bool:
    if isinstance(record, CandidateVerdict):
        return record.invalid_reason is not None
    return record.get("invalid_reason") is not None


def _record_reason(record) -> str | None:
    if isinstance(record, CandidateVerdict):
        return record.invalid_reason
    reason = record.get("invalid_reason")
    return reason if isinstance(reason, str) else None


def _sorted_invalid(reasons: set[str]) -> tuple[str, ...]:
    return tuple(sorted(reasons, key=lambda name: _INVALID_RANK[name]))


def _sorted_infra(reasons: set[str]) -> tuple[str, ...]:
    return tuple(sorted(reasons, key=lambda name: _INFRA_RANK[name]))


def _resolve_genome_hash(candidate: dict) -> str:
    supplied = candidate.get("genome_hash")
    genome = candidate.get("genome")
    if genome is not None:
        computed = canonical_genome_hash(genome)
        if supplied is not None and supplied != computed:
            raise ValidityError("genome_hash does not match the genome")
        return computed
    if not isinstance(supplied, str):
        raise ValidityError("candidate requires genome_hash or genome")
    _check_hash(supplied)
    return supplied


def _check_hash(value) -> None:
    if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise ValidityError("genome_hash must be a 64-character sha256 hex digest")


def _slot_rows(slots) -> tuple[dict, ...]:
    if slots is None:
        return ()
    if not isinstance(slots, list):
        raise ValidityError("slots must be a list")
    rows = []
    for slot in slots:
        if not isinstance(slot, dict):
            raise ValidityError("slot must be an object")
        rows.append({
            "slot_id": slot.get("slot_id") if isinstance(slot.get("slot_id"), str) else None,
            "donor": slot.get("donor") if isinstance(slot.get("donor"), str) else None,
        })
    return tuple(rows)


def _ordered_cells(candidate: dict) -> list[dict]:
    ordered = []
    smoke = candidate.get("smoke")
    if smoke is not None:
        if not isinstance(smoke, dict):
            raise ValidityError("smoke cell must be an object")
        ordered.append({**smoke, "role": "smoke"})
    cells = candidate.get("cells") or []
    if not isinstance(cells, list):
        raise ValidityError("cells must be a list")
    for cell in cells:
        if not isinstance(cell, dict):
            raise ValidityError("cell must be an object")
        role = cell.get("role") if cell.get("role") in ("smoke", "eval") else "eval"
        ordered.append({**cell, "role": role})
    return ordered


def _candidate_structural_reasons(candidate: dict) -> list[str]:
    """Fail-closed flags that describe the genome, not one proxy call."""
    reasons = []
    raw_slots = candidate.get("slots") or []
    if isinstance(raw_slots, list):
        for slot in raw_slots:
            if isinstance(slot, dict):
                reasons.extend(_slot_reasons(slot))
    reasons.extend(_shared_fail_closed(candidate))
    return reasons


def _slot_reasons(slot: dict) -> list[str]:
    reasons = []
    if slot.get("known") is False or slot.get("slot_known") is False or slot.get("slot_class") == "unknown":
        reasons.append("unknown_slot")
    if slot.get("variant_known") is False:
        reasons.append("unknown_variant")
    slot_class = str(slot.get("slot_class") or "")
    if slot.get("pinned") is True or slot_class in ("pinned", "pinned-excluded"):
        reasons.append("pinned_slot")
    needs_check = slot.get("needs_check") is True or slot_class in ("needs_check", "needs-check")
    closed = slot.get("needs_check_closed")
    if needs_check and closed is not True:
        reasons.append("needs_check_slot")
    implementing = slot.get("harnesses_implementing")
    harness = slot.get("harness")
    transferable = slot_class.startswith("transferable") or slot.get("transferable") is True
    if (
        transferable
        and isinstance(implementing, (list, tuple))
        and isinstance(harness, str)
        and harness not in implementing
    ):
        reasons.append("harness_not_implementing")
    return reasons


def _shared_fail_closed(source: dict) -> list[str]:
    reasons = []
    if source.get("patch_applied") is False or source.get("patch_failed") is True:
        reasons.append("patch_failed")
    loaded = source.get("provider_version_loaded")
    pin = source.get("provider_version_pin")
    if isinstance(loaded, str) and isinstance(pin, str) and loaded.strip() and pin.strip():
        if loaded.strip() != pin.strip():
            reasons.append("provider_version_mismatch")
    if source.get("proxy_bypassed") is True or source.get("traffic_bypassed_proxy") is True:
        reasons.append("proxy_bypassed")
    check_sha = source.get("defaults_genome") is True or source.get("check_first_request_sha") is True
    if check_sha:
        expected = source.get("expected_first_request_sha")
        actual = source.get("first_request_sha")
        if isinstance(expected, str) and expected and actual != expected:
            reasons.append("first_request_sha_mismatch")
    return reasons


def _cell_invalid_reasons(cell: dict, records: list[dict]) -> tuple[str, ...]:
    reasons: set[str] = set()
    reasons.update(_shared_fail_closed(cell))
    for slot in cell.get("slots") or []:
        if isinstance(slot, dict):
            reasons.update(_slot_reasons(slot))
    if cell.get("slot_known") is False:
        reasons.add("unknown_slot")
    if cell.get("variant_known") is False:
        reasons.add("unknown_variant")
    if _smoke_failed(cell):
        reasons.add("smoke_fail")
    if _proxy_saw_no_traffic(cell, records):
        reasons.add("proxy_no_traffic")
    require_match = cell.get("require_model_match", True)
    for record in records:
        if not _is_request(record):
            continue
        protocol = _protocol_reason(record)
        if protocol:
            reasons.add(protocol)
        # A 5xx, a stream break, or an account/limit status is infra. It is
        # not also a model-match failure. A protocol 4xx is still checked:
        # a missing requested id is model_unrecorded, and the priority list
        # decides which reason is recorded.
        if _infra_reason(record) is not None:
            continue
        if require_match:
            match = _model_reason(record)
            if match:
                reasons.add(match)
    explicit = cell.get("model_match_reason")
    if require_match and isinstance(explicit, str):
        for part in explicit.split("+"):
            if part in ("model_mismatch", "model_unrecorded"):
                reasons.add(part)
    return _sorted_invalid(reasons)


def _smoke_failed(cell: dict) -> bool:
    if cell.get("smoke_pass") is False or cell.get("smoke_assertion_pass") is False:
        return True
    return False


def _proxy_saw_no_traffic(cell: dict, records: list[dict]) -> bool:
    if cell.get("proxy_traffic") is False or cell.get("proxy_saw_traffic") is False:
        return True
    supplied = (
        cell.get("ledger_present") is True
        or "proxy_records" in cell
        or "proxy_log" in cell
        or "ledger_statuses" in cell
    )
    requests = [record for record in records if _is_request(record)]
    if supplied and not requests:
        return True
    return False


def _cell_infra_reasons(cell: dict, records: list[dict]) -> tuple[str, ...]:
    reasons: set[str] = set()
    if _checker_timeout(cell):
        reasons.add("checker_timeout")
    if cell.get("failure_class") == "rate_limited":
        reasons.add("rate_limited")
    for record in records:
        if not _is_request(record):
            continue
        infra = _infra_reason(record)
        if infra:
            reasons.add(infra)
    return _sorted_infra(reasons)


def _checker_timeout(cell: dict) -> bool:
    if cell.get("env_cause") == "checker_timeout":
        return True
    if cell.get("failure_class") == "checker_timeout":
        return True
    if cell.get("status") == "checker_timeout":
        return True
    return False


def _protocol_reason(record: dict) -> str | None:
    status = _status(record)
    # A 5xx or an account/limit status is infra even if the body mentions a schema.
    if status is not None and (status >= 500 or status in _INFRA_4XX):
        return None
    text = _error_text(record)
    if _SIGNATURE_RE.search(text) or record.get("thinking_signature_reject") is True:
        named = "thinking_signature"
    elif _SCHEMA_RE.search(text):
        named = "schema_reject"
    elif _ORDER_RE.search(text):
        named = "message_ordering"
    else:
        named = None
    if named is not None and (status is None or 400 <= status < 500):
        return named
    if status is not None and 400 <= status < 500:
        return "protocol_4xx"
    return None


def _infra_reason(record: dict) -> str | None:
    status = _status(record)
    if status is not None and status in _INFRA_4XX:
        return _INFRA_4XX[status]
    if status is not None and status >= 500:
        return "upstream_5xx"
    if _stream_broke(record) and (status is None or status < 400 or status >= 500):
        return "stream_break"
    return None


def _stream_broke(record: dict) -> bool:
    stream = record.get("stream")
    if isinstance(stream, dict):
        if stream.get("upstream_error"):
            return True
        if stream.get("closed_before_stop") is True:
            return True
    if isinstance(record.get("stream_error"), str) and record.get("stream_error").strip():
        return True
    if _STREAM_TEXT_RE.search(_error_text(record)):
        return True
    return False


def _model_reason(record: dict) -> str | None:
    """Model-match check for one proxy request.

    Same rule as ``thesis.ab.run_ab.model_match_reasons``. A missing
    requested id or a missing upstream id is ``model_unrecorded``. An
    absent ``requested_model`` key is the same as a blank value. Both ids
    must be present before a difference is ``model_mismatch``.
    """
    requested = _model_id(record.get("requested_model"))
    upstream = _model_id(record.get("upstream_model"))
    if requested is None or upstream is None:
        return "model_unrecorded"
    if requested != upstream:
        return "model_mismatch"
    return None


def _model_id(value) -> str | None:
    """Drop a provider prefix and an ``@`` suffix. ``anthropic/claude-sonnet-5-5@default`` matches ``claude-sonnet-5-5``."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    text = text.split("@", 1)[0].strip()
    return text or None


def _is_request(record: dict) -> bool:
    kind = record.get("record_type")
    if kind is None:
        return True
    return kind == "request"


def _status(record: dict) -> int | None:
    status = record.get("status")
    if isinstance(status, bool) or not isinstance(status, int):
        if isinstance(status, str) and status.strip().lstrip("-").isdigit():
            return int(status.strip())
        return None
    return status


def _error_text(record: dict) -> str:
    chunks: list[str] = []
    _collect_text(record.get("error"), chunks)
    _collect_text(record.get("provider_error"), chunks)
    stream = record.get("stream")
    if isinstance(stream, dict):
        _collect_text(stream.get("upstream_error"), chunks)
    if isinstance(record.get("stream_error"), str):
        chunks.append(record["stream_error"])
    return "\n".join(chunks)


def _collect_text(value, chunks: list[str]) -> None:
    if isinstance(value, str):
        chunks.append(value)
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return
        if parsed is not value:
            _collect_text(parsed, chunks)
        return
    if isinstance(value, dict):
        for key in ("message", "error", "msg", "type"):
            if key in value:
                _collect_text(value[key], chunks)
        return
    if isinstance(value, list):
        for item in value:
            _collect_text(item, chunks)


def _cell_records(cell: dict) -> list[dict]:
    if "proxy_records" in cell and cell.get("proxy_records") is not None:
        records = cell.get("proxy_records")
    elif isinstance(cell.get("proxy_log"), list):
        records = cell.get("proxy_log")
    elif isinstance(cell.get("proxy_log"), (str, Path)):
        records = load_proxy_log(cell["proxy_log"])
    else:
        return _records_from_cell_fields(cell)
    if not isinstance(records, list):
        raise ValidityError("proxy log must be a list of records")
    out = []
    for record in records:
        if not isinstance(record, dict):
            raise ValidityError("proxy record must be an object")
        out.append(record)
    return out


def _records_from_cell_fields(cell: dict) -> list[dict]:
    """Rebuild request rows from the status list a ledger already left on a cell.

    ``model`` on the cell is the runner's column. The H2 3052 export puts
    ``claude-opus-5-5`` there while the ledger's ``upstream_model`` is
    Sonnet, including on solved rows, so that column is not a requested id.
    """
    statuses = cell.get("ledger_statuses")
    if not isinstance(statuses, list) or not statuses:
        return []
    error = cell.get("provider_error")
    if not isinstance(error, str):
        error = cell.get("failure_reason") if isinstance(cell.get("failure_reason"), str) else None
    upstream = cell.get("upstream_model") if isinstance(cell.get("upstream_model"), str) else None
    rows = []
    for status in statuses:
        row = {"record_type": "request", "status": status, "error": error}
        if upstream is not None:
            row["upstream_model"] = upstream
        rows.append(row)
    return rows


def _cell_id(cell: dict) -> str:
    for key in ("cell_id", "run_id"):
        value = cell.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    task = cell.get("task") if isinstance(cell.get("task"), str) else cell.get("task_id")
    trial = cell.get("trial")
    if isinstance(task, str) and task and trial is not None and not isinstance(trial, bool):
        return f"{task}:{trial}"
    raise ValidityError("cell is missing cell_id, run_id, and task/trial")


def _cell_spend(cell: dict, records: list[dict]) -> Decimal:
    for key in ("spend", "requests_cost_usd", "proxy_cost_usd", "cost_usd"):
        if cell.get(key) is not None:
            return _decimal(cell.get(key), key)
    total = Decimal("0")
    for record in records:
        if not _is_request(record):
            continue
        for key in ("cost_usd", "proxy_cost_usd", "spend"):
            if record.get(key) is not None:
                total += _decimal(record.get(key), key)
                break
    return total


def _sum_spend(values) -> Decimal:
    total = Decimal("0")
    for value in values:
        total += _decimal(value, "spend")
    return total


def _decimal(value, label: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValidityError(f"{label} must be a number")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidityError(f"{label} must be a number") from exc
