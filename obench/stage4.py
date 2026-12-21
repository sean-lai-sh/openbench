"""Stage 4 scored-row guards and the frozen hard-suite task split.

Pre-registration: ``briefs/stage4-search-prereg.md`` §5.1 (task split),
§6 (pins, machines, rows), and §9 items 6 and 7.

A write is Stage 4 when the row or the cell spec has ``stage`` 4 (or
``study`` ``stage4`` / ``stage4-search``), or the process has
``OBENCH_STAGE=4``. Anything else, including an A/B cell with that env
unset, is written as it always was. An infra row, a gate cell, or a row
with ``scored`` false is not a scored row. A scored Stage 4 row is rejected
unless it has a GCP ``vm_name`` and ``instance_id``, a passing load-proof,
and ``image_digest`` / ``proxy_commit`` / ``runner_commit`` equal to the
pins in ``data/stage4/row-pins.json``. A scored row also needs the genome
identity fields from the slot contract (§3.4): ``genome_hash``,
``genome_json``, ``framework_sha``, ``harness``, ``harness_pin``, and
``patch_hashes``. ``genome_hash`` must equal the SHA-256 of the canonical
JSON of ``genome_json``. A Mac mini host cannot write a scored row. The
same check runs when a suite result is sealed, and a rejection leaves no
results file and no run manifest. An unscored Stage 4 row keeps ``stage``,
``scored``, and its gate or trace marker. Those pins are unset until a
dated amendment fills them, so no scored row matches yet. A write that is
not Stage 4 is unchanged.

The task split draws 4 held-out tasks with
``random.Random(20261103).sample(sorted(tasks), 4)`` from the nine
hard-suite tasks. The other five are the search split, in sorted order.
``data/stage4/task-split.json`` is that list. Its sha256 is the hash of
the canonical list payload (seed, tasks, search, held-out), not of the
pretty file, and is repeated in ``task-split.sha256``.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACK_TOML = REPO_ROOT / "data" / "packs" / "openbench-tb-hard" / "pack.toml"
SPLIT_JSON = REPO_ROOT / "data" / "stage4" / "task-split.json"
SPLIT_SHA = REPO_ROOT / "data" / "stage4" / "task-split.sha256"
PINS_JSON = REPO_ROOT / "data" / "stage4" / "row-pins.json"

SEED = 20261103
DRAW = "random.Random(20261103).sample(sorted(tasks), 4)"
SOURCE = "data/packs/openbench-tb-hard/pack.toml"
SPLIT_SCHEMA = "openbench.stage4.task-split/v1"
PINS_SCHEMA = "openbench.stage4.row-pins/v1"
HELD_OUT_N = 4
SEARCH_N = 5

PIN_FIELDS = ("image_digest", "proxy_commit", "runner_commit")
# Slot contract §3.4 identity. ``harness`` is already a legacy result column.
GENOME_ROW_FIELDS = (
    "genome_hash",
    "genome_json",
    "framework_sha",
    "harness",
    "harness_pin",
    "patch_hashes",
)
# Written on every Stage 4 row in addition to the legacy result columns.
# image_digest, runner_commit, failure_class, and the load-proof columns are
# already in that legacy list. gate_cell and strace_on are not, and dropping
# them would make an exempt row look scored the next time it is read.
SCORED_ROW_FIELDS = (
    "stage",
    "scored",
    "vm_name",
    "instance_id",
    "proxy_commit",
    "anthropic_pin",
)
EXCLUSION_FIELDS = ("gate_cell", "strace_on")
STAGE4_PERSISTED_FIELDS = SCORED_ROW_FIELDS + EXCLUSION_FIELDS + (
    "genome_hash",
    "genome_json",
    "framework_sha",
    "harness_pin",
    "patch_hashes",
)

_STAGE_VALUES = {"4", "stage4", "stage-4"}
_STUDY_VALUES = {"stage4", "stage4-search"}
_UNSCORED_FAILURE = frozenset({"infra", "rate_limited"})
_CHECKER_TIMEOUT = "checker_timeout"
_LOAD_BASES = frozenset({"user_agent", "module_hook"})


class Stage4RowRejected(ValueError):
    """A scored Stage 4 row failed a row guard and was not written."""


class Stage4SplitError(ValueError):
    """The frozen task split does not match the pre-registered draw."""


class Stage4Write:
    """A Stage 4 row after the guard. ``scored`` false means it may be written."""

    __slots__ = ("row", "scored")

    def __init__(self, row: dict, scored: bool):
        self.row = row
        self.scored = scored


def _nonempty(value) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def _stage_marker(value) -> bool:
    if isinstance(value, bool):
        return False
    if value == 4:
        return True
    return isinstance(value, str) and value.strip().lower() in _STAGE_VALUES


def _study_marker(value) -> bool:
    return isinstance(value, str) and value.strip().lower() in _STUDY_VALUES


def env_is_stage4(environ=None) -> bool:
    """True when this process was started as a Stage 4 runner (``OBENCH_STAGE``)."""
    env = os.environ if environ is None else environ
    return str(env.get("OBENCH_STAGE") or "").strip().lower() in _STAGE_VALUES | {"4"}


def in_stage4(row, spec=None, environ=None) -> bool:
    """True when this write is a Stage 4 cell. Other studies are false."""
    if isinstance(row, dict) and (_stage_marker(row.get("stage")) or _study_marker(row.get("study"))):
        return True
    if isinstance(spec, dict) and (_stage_marker(spec.get("stage")) or _study_marker(spec.get("study"))):
        return True
    return env_is_stage4(environ)


def is_scored_row(row) -> bool:
    """Whether a Stage 4 row counts as scored.

    Explicit ``scored`` true/false wins. Otherwise infra, rate-limit, a
    traced gate cell, and a checker-timeout env failure are not scored.
    A hang, a timeout, a wrong answer, and a pass are scored.
    """
    if not isinstance(row, dict):
        return False
    if row.get("scored") is False:
        return False
    if row.get("scored") is True:
        return True
    if row.get("gate_cell") is True or row.get("strace_on") is True:
        return False
    if row.get("failure_class") in _UNSCORED_FAILURE:
        return False
    if row.get("env_failure") is True and row.get("env_cause") == _CHECKER_TIMEOUT:
        return False
    return True


def host_class(environ=None, platform_name=None) -> str:
    """``mac-mini``, ``gcp``, or ``other``.

    Darwin is a Mac mini host even if ``OBENCH_HOST_CLASS`` says otherwise:
    a mini cannot relabel itself. The class is a role, not a hostname.
    """
    env = os.environ if environ is None else environ
    explicit = str(env.get("OBENCH_HOST_CLASS") or "").strip().lower().replace("_", "-")
    plat = sys.platform if platform_name is None else platform_name
    if plat == "darwin" or explicit in {"mac-mini", "mini"}:
        return "mac-mini"
    if explicit in {"gcp", "gce"}:
        return "gcp"
    return "other"


def _effective_host(host, environ, platform_name) -> str:
    """A passed-in class can only make the host stricter, never a mini into GCP."""
    detected = host_class(environ=environ, platform_name=platform_name)
    if detected == "mac-mini" or host == "mac-mini":
        return "mac-mini"
    if host in {"gcp", "other"}:
        return host
    return detected


def normalize_pins(data) -> dict:
    if not isinstance(data, dict):
        return {key: "" for key in PIN_FIELDS}
    return {key: _nonempty(data.get(key)) for key in PIN_FIELDS}


def load_pins(path=None) -> dict:
    """Image digest, proxy commit, and runner commit. Missing or blank is unset."""
    file = Path(path) if path is not None else PINS_JSON
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {key: "" for key in PIN_FIELDS}
    return normalize_pins(data)


def pins_ready(pins) -> bool:
    return all(pins.get(key) for key in PIN_FIELDS)


def _load_proof_reasons(row) -> list[str]:
    reasons = []
    basis = _nonempty(row.get("load_proof_basis"))
    verdict = _nonempty(row.get("load_proof"))
    pin = _nonempty(row.get("anthropic_pin"))
    loaded = _nonempty(row.get("loaded_anthropic"))
    if not pin:
        reasons.append("missing anthropic pin")
    if basis not in _LOAD_BASES:
        reasons.append("missing load-proof basis")
    if verdict != "pass":
        reasons.append("load-proof is not pass")
    if basis == "user_agent":
        if (not loaded) or loaded.startswith("mixed:") or (pin and loaded != pin):
            reasons.append("loaded_anthropic does not equal the pin")
    elif basis == "module_hook" and loaded and (loaded.startswith("mixed:") or (pin and loaded != pin)):
        reasons.append("loaded_anthropic does not equal the pin")
    return reasons


def _pin_reasons(row, pins) -> list[str]:
    missing = [name for name in PIN_FIELDS if not pins.get(name)]
    if missing:
        return ["stage 4 pins are unset (" + ", ".join(missing) + ")"]
    reasons = []
    for name in PIN_FIELDS:
        if _nonempty(row.get(name)) != pins[name]:
            reasons.append(f"{name} does not match the pin")
    return reasons


def _parse_genome_json(value):
    """Return a genome object, or None when the field cannot be read."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def canonical_genome_json(value) -> str | None:
    """Canonical JSON of a stored genome, or None when it cannot be read."""
    parsed = _parse_genome_json(value)
    if parsed is None:
        return None
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def genome_hash_of(value) -> str | None:
    text = canonical_genome_json(value)
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _genome_reasons(row) -> list[str]:
    """Missing or mismatched genome identity on a scored Stage 4 row."""
    reasons = []
    for name in ("genome_hash", "genome_json", "framework_sha", "harness", "harness_pin"):
        if name == "genome_json":
            if _parse_genome_json(row.get(name)) is None:
                reasons.append("missing genome_json")
            continue
        if not _nonempty(row.get(name)):
            reasons.append(f"missing {name}")
    hashes = row.get("patch_hashes")
    if not isinstance(hashes, list) or not all(isinstance(item, str) for item in hashes):
        reasons.append("missing patch_hashes")
    digest = _nonempty(row.get("genome_hash"))
    computed = genome_hash_of(row.get("genome_json"))
    if digest and computed and digest != computed:
        reasons.append("genome_hash does not match genome_json")
    elif digest and computed is None and "missing genome_json" not in reasons:
        reasons.append("genome_hash does not match genome_json")
    parsed = _parse_genome_json(row.get("genome_json"))
    harness = _nonempty(row.get("harness"))
    if parsed is not None and harness and _nonempty(parsed.get("harness")) and parsed.get("harness") != harness:
        reasons.append("harness does not match genome_json")
    if digest and (len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest)):
        reasons.append("genome_hash is not a sha256 hex digest")
    return reasons


def rejection_reasons(row, *, host=None, pins=None, environ=None, platform_name=None) -> list[str]:
    """Why a scored Stage 4 row cannot be written. Empty means it can."""
    reasons = []
    if _effective_host(host, environ, platform_name) == "mac-mini":
        reasons.append("mac-mini host cannot write a scored row")
    if not _nonempty(row.get("vm_name")):
        reasons.append("missing GCP vm_name")
    if not _nonempty(row.get("instance_id")):
        reasons.append("missing GCP instance_id")
    reasons.extend(_load_proof_reasons(row))
    resolved = load_pins() if pins is None else normalize_pins(pins)
    reasons.extend(_pin_reasons(row, resolved))
    reasons.extend(_genome_reasons(row))
    return reasons


def consider_stage4_write(row, *, spec=None, host=None, pins=None, environ=None,
                          platform_name=None) -> Stage4Write | None:
    """None when this write is not Stage 4.

    A scored Stage 4 row is checked and returned, or ``Stage4RowRejected``
    is raised and nothing is written. An unscored Stage 4 row is returned
    with ``scored`` false and is not checked.
    """
    if not isinstance(row, dict) or not in_stage4(row, spec, environ):
        return None
    prepared = dict(row)
    prepared["stage"] = 4
    if not is_scored_row(prepared):
        prepared["scored"] = False
        return Stage4Write(prepared, scored=False)
    prepared["scored"] = True
    for key in ("vm_name", "instance_id", *PIN_FIELDS, "anthropic_pin",
                "loaded_anthropic", "load_proof", "load_proof_basis",
                "genome_hash", "framework_sha", "harness", "harness_pin"):
        text = _nonempty(prepared.get(key))
        if text:
            prepared[key] = text
    canonical = canonical_genome_json(prepared.get("genome_json"))
    if canonical is not None:
        prepared["genome_json"] = canonical
    hashes = prepared.get("patch_hashes")
    if isinstance(hashes, list) and all(isinstance(item, str) for item in hashes):
        prepared["patch_hashes"] = list(hashes)
    if host is None and isinstance(spec, dict):
        host = spec.get("host_class")
    if pins is None and isinstance(spec, dict) and "stage4_pins" in spec:
        pins = spec.get("stage4_pins")
    reasons = rejection_reasons(
        prepared, host=host, pins=pins, environ=environ, platform_name=platform_name,
    )
    if reasons:
        raise Stage4RowRejected("scored stage 4 row rejected: " + "; ".join(reasons))
    return Stage4Write(prepared, scored=True)


def ordered_results_row(row, row_fields, *, spec=None, host=None, pins=None,
                        environ=None, platform_name=None) -> dict:
    """One results object. Non-Stage-4 rows stay on ``row_fields`` alone.

    A Stage 4 row, scored or not, also keeps ``STAGE4_PERSISTED_FIELDS`` so
    the exclusion decision and the genome identity are still visible after
    the line is read back. A scored row that fails the guards raises
    ``Stage4RowRejected``.
    """
    decision = consider_stage4_write(
        row, spec=spec, host=host, pins=pins, environ=environ,
        platform_name=platform_name,
    )
    source = row if decision is None else decision.row
    ordered = {key: source.get(key) for key in row_fields}
    if decision is not None:
        for key in STAGE4_PERSISTED_FIELDS:
            ordered[key] = source.get(key)
    return ordered


def load_hard_suite(path=None) -> dict:
    """The nine hard-suite task names from the task pack."""
    file = Path(path) if path is not None else PACK_TOML
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Stage4SplitError(f"hard suite pack is unreadable: {file}") from exc
    tasks = data.get("tasks") if isinstance(data, dict) else None
    if not isinstance(tasks, list) or len(tasks) != SEARCH_N + HELD_OUT_N:
        raise Stage4SplitError("hard suite pack does not list 9 tasks")
    names = []
    for task in tasks:
        if not isinstance(task, str) or not task.strip():
            raise Stage4SplitError("hard suite pack has a blank task name")
        names.append(task.strip())
    if len(set(names)) != len(names):
        raise Stage4SplitError("hard suite pack repeats a task name")
    org = str(data.get("org") or "")
    name = str(data.get("name") or "")
    version = str(data.get("version") or "")
    return {"tasks": names, "org": org, "name": name, "version": version,
            "pack": f"{org}/{name}@{version}" if org and name and version else ""}


def draw_split(tasks) -> dict:
    """Held-out is the pre-registered sample. Search is the sorted complement."""
    ordered = sorted(tasks)
    if len(ordered) != SEARCH_N + HELD_OUT_N or len(set(ordered)) != len(ordered):
        raise Stage4SplitError("task split needs 9 distinct task names")
    held_out = random.Random(SEED).sample(ordered, HELD_OUT_N)
    held = set(held_out)
    search = [task for task in ordered if task not in held]
    return {"tasks": ordered, "search": search, "held_out": held_out}


def list_payload(split) -> dict:
    """The bytes that the sha256 covers: seed, population, search, held-out."""
    return {
        "held_out": list(split["held_out"]),
        "search": list(split["search"]),
        "seed": SEED,
        "tasks": list(split["tasks"]),
    }


def canonical_bytes(payload) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def split_sha256(split) -> str:
    return hashlib.sha256(canonical_bytes(list_payload(split))).hexdigest()


def frozen_document(split, *, pack: str) -> dict:
    return {
        "schema": SPLIT_SCHEMA,
        "seed": SEED,
        "draw": DRAW,
        "source": SOURCE,
        "pack": pack,
        "tasks": list(split["tasks"]),
        "search": list(split["search"]),
        "held_out": list(split["held_out"]),
        "sha256": split_sha256(split),
        "note": (
            "Held-out is random.Random(20261103).sample(sorted(tasks), 4) "
            "from the hard-suite pack. Search is the other five tasks in "
            "sorted order. No task is dropped."
        ),
    }


def _check_cover(split) -> None:
    search = list(split["search"])
    held = list(split["held_out"])
    tasks = list(split["tasks"])
    if len(search) != SEARCH_N or len(held) != HELD_OUT_N:
        raise Stage4SplitError("task split is not 5 search and 4 held-out")
    if set(search) & set(held):
        raise Stage4SplitError("a task is in both the search and held-out splits")
    if set(search) | set(held) != set(tasks):
        raise Stage4SplitError("the split dropped or added a hard-suite task")


def verify_task_split(json_path=None, sha_path=None, pack_path=None) -> dict:
    """Reload the committed list, redraw, and check the sha256."""
    file = Path(json_path) if json_path is not None else SPLIT_JSON
    digest_file = Path(sha_path) if sha_path is not None else SPLIT_SHA
    try:
        document = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Stage4SplitError(f"frozen task split is unreadable: {file}") from exc
    if not isinstance(document, dict):
        raise Stage4SplitError("frozen task split is not a JSON object")
    recorded = {
        "tasks": document.get("tasks"),
        "search": document.get("search"),
        "held_out": document.get("held_out"),
    }
    if any(not isinstance(recorded[key], list) for key in recorded):
        raise Stage4SplitError("frozen task split is missing search, held-out, or tasks")
    _check_cover(recorded)
    suite = load_hard_suite(pack_path)
    drawn = draw_split(suite["tasks"])
    if recorded["tasks"] != drawn["tasks"] or recorded["search"] != drawn["search"] or recorded["held_out"] != drawn["held_out"]:
        raise Stage4SplitError(
            "frozen task split does not match random.Random(20261103).sample(sorted(tasks), 4)"
        )
    if suite["pack"] and document.get("pack") != suite["pack"]:
        raise Stage4SplitError("frozen task split pack id does not match the hard-suite pack")
    digest = split_sha256(recorded)
    if document.get("sha256") != digest:
        raise Stage4SplitError("frozen task split sha256 does not match the list")
    try:
        sidecar = digest_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise Stage4SplitError(f"frozen task split sha256 file is unreadable: {digest_file}") from exc
    if sidecar != digest:
        raise Stage4SplitError("task-split.sha256 does not match the list")
    return document


def write_frozen_split(directory=None, pack_path=None) -> dict:
    """Write the list and its sha256. Used to freeze the committed files."""
    suite = load_hard_suite(pack_path)
    drawn = draw_split(suite["tasks"])
    document = frozen_document(drawn, pack=suite["pack"])
    dest = Path(directory) if directory is not None else SPLIT_JSON.parent
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "task-split.json"
    sha_path = dest / "task-split.sha256"
    json_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    sha_path.write_text(document["sha256"] + "\n", encoding="utf-8")
    return document


def main(argv=None) -> int:
    """Check the frozen split and print search, held-out, and the sha256."""
    del argv
    document = verify_task_split()
    print(json.dumps({
        "search": document["search"],
        "held_out": document["held_out"],
        "sha256": document["sha256"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Stage4SplitError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
