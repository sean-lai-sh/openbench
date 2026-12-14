"""Build both sides of each pull request and run the same tasks on each binary.

Cells land in their own files. The parent rewrites each side's JSONL from
those files after a cell finishes. The default model route points every
harness at one local Anthropic proxy. ``--model-route vertex`` keeps
OpenCode on the native Vertex provider. A binary that cannot load the
chosen model records ``<side>.incompatible.json`` and does not produce a
score.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from obench.validate_tasks import build_task_roots, discover_tasks

from thesis.ab.build_opencode import binary as build_opencode
from thesis.ab.cell_fixtures import (
    CellFixtures,
    FixtureError,
    apply_context_limit,
    apply_image_modalities,
    bind_local_webfetch,
    parse_options,
)
from thesis.ab.compat import assess
from thesis.ab.durable import exclusive_lock, publish_text
from thesis.ab.errors import BuildError, Incompatible
from thesis.ab.harness import harness_name
from thesis.ab.models_config import thinking_options
from thesis.ab.prs import AA_SIDES, PrListError, Side, parse_prs, select_prs
from thesis.ab.sdk_pin import (
    BUNDLED_PIN_SOURCE,
    PIN_OVERRIDE_ENV,
    ai_version_for_tree,
    anthropic_pin_for_tree,
    bundled_anthropic_pin,
    install_alias_for_tree,
    install_gate_for_tree,
)
from thesis.ab.summarize import billable_tokens, proxy_cost_from_records, row_cost
from thesis.ab.toolchain import bun_requirement
from thesis.ab.proxy_bridge import (
    cell_network,
    proxy_origin_for_network,
    read_proxy_observed,
)
from thesis.ab.vertex_anthropic_proxy import LOCATION, cell_ledger_path, cell_proxy_base

CELL_TIMEOUT_CAP_S = 15 * 60 - 60
# Hard-pack runs (H1/H2) opt in to these; the defaults keep every existing run unchanged.
EXEC_MODE = "local"
# Image for --exec docker when the task does not declare one. OBENCH_CELL_IMAGE.
DOCKER_IMAGE: str | None = None
CELL_META: dict | None = None
_METERED = (
    "tokens_input_uncached",
    "tokens_output",
    "tokens_cache_read",
    "tokens_cache_write",
)
_STREAM_RE = re.compile(
    r"Unhandled chunk type|stream-start|stream error|ProviderInitError|BunInstallFailedError|DecimalError",
    re.IGNORECASE,
)
_GUARD_SKIP = frozenset({"infra", "incompatible"})
_CACHE_VERSION_RE = re.compile(r"""CACHE_VERSION\s*=\s*["'](\d+)["']""")
# Fast provider/toolchain crashes. A clean checker failure can also finish
# in a few seconds; these strings are the deaths that are not a verdict.
_EARLY_DEATH_RE = re.compile(
    r"Unhandled chunk type|ProviderInitError|DecimalError|prepare wasm",
    re.IGNORECASE,
)
EARLY_DEATH_S = 10.0
EARLY_DEATH_CELLS = 3


class RunError(ValueError):
    pass


def core_task_names(tasks_dir: Path | None = None) -> tuple[str, ...]:
    if tasks_dir is None:
        roots = build_task_roots(include_imported=False)
    else:
        roots = [("core", str(tasks_dir))]
    return tuple(name for _tier, name, _path in discover_tasks(roots))


def is_trigger_task(name: str) -> bool:
    """Trigger copies are opt-in. The stock comparison stays the original core set."""
    return name.startswith("trig-")


def resolve_tasks(wanted: list[str] | None, tasks_dir: Path | None = None) -> tuple[str, ...]:
    available = core_task_names(tasks_dir)
    if not available:
        raise RunError("no core tasks found (directories under tasks/ with checker.sh)")
    if not wanted:
        chosen = tuple(name for name in available if not is_trigger_task(name))
        if not chosen:
            raise RunError("no core tasks found (directories under tasks/ with checker.sh)")
        return chosen
    asked: list[str] = []
    for chunk in wanted:
        asked.extend(piece.strip() for piece in chunk.split(",") if piece.strip())
    missing = [name for name in asked if name not in available]
    if missing:
        raise RunError("unknown task(s): " + ", ".join(missing))
    seen: set[str] = set()
    chosen_list: list[str] = []
    for name in asked:
        if name not in seen:
            seen.add(name)
            chosen_list.append(name)
    return tuple(chosen_list)


@dataclass(frozen=True)
class TriggerTasks:
    pr: str
    tasks: tuple[str, ...]
    status: str
    options: CellFixtures = CellFixtures()


def load_task_map(path: Path) -> dict[str, TriggerTasks]:
    """Load ``pr,task,status`` rows, plus an optional ``options`` column.

    ``task`` may list several names separated by commas. ``options`` is a
    semicolon-separated ``key=value`` list (context, fault, mode, permissions,
    global-agents, lsp, disable-tools).
    """
    path = Path(path)
    if not path.is_file():
        raise RunError(f"task map not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RunError(f"task map not readable: {path}: {exc}") from exc
    reader = csv.DictReader(text.splitlines())
    fields = set(reader.fieldnames or [])
    missing = {"pr", "task", "status"} - fields
    if missing:
        raise RunError(f"{path}: missing column(s): {', '.join(sorted(missing))}")
    found: dict[str, TriggerTasks] = {}
    for index, row in enumerate(reader, start=2):
        pr = str(row.get("pr") or "").strip()
        if not pr:
            raise RunError(f"{path}:{index}: missing pr")
        if pr in found:
            raise RunError(f"{path}:{index}: duplicate PR {pr}")
        status = " ".join(str(row.get("status") or "").split())
        if not status:
            raise RunError(f"{path}:{index}: missing status")
        tasks = tuple(
            piece.strip()
            for piece in str(row.get("task") or "").split(",")
            if piece.strip()
        )
        try:
            options = parse_options(str(row.get("options") or ""))
        except FixtureError as exc:
            raise RunError(f"{path}:{index}: {exc}") from exc
        found[pr] = TriggerTasks(pr=pr, tasks=tasks, status=status, options=options)
    if not found:
        raise RunError(f"{path}: no task-map rows")
    return found


def select_task_map(prs, mapping: dict[str, TriggerTasks], path: Path, explicit: bool):
    """Return ``(prs, {pr: tasks})`` for triggerable rows.

    An explicit ``--pr`` that is not triggerable is an error. A full list
    skips those rows and says so.
    """
    chosen = []
    by_pr: dict[str, tuple[str, ...]] = {}
    for pr in prs:
        row = mapping.get(pr.pr)
        if row is None:
            raise RunError(f"{pr.pr} is not listed in {path}")
        if row.status != "triggerable":
            if explicit:
                raise RunError(
                    f"{pr.pr} is {row.status} in {path}; it has no runnable trigger task"
                )
            print(f"skip {pr.pr}: {row.status}", file=sys.stderr)
            continue
        if not row.tasks:
            raise RunError(f"{pr.pr} is triggerable in {path} but names no task")
        by_pr[pr.pr] = row.tasks
        chosen.append(pr)
    if not chosen:
        raise RunError(f"{path}: no triggerable PRs to run")
    return tuple(chosen), by_pr


def restrict_mapped_tasks(prs, tasks: dict[str, tuple[str, ...]], wanted: tuple[str, ...], *, explicit: bool):
    """Keep mapped tasks that the screen named.

    PR 4204 maps to both ``trig-subagent-followup`` and ``trig-subagent-resume``.
    ``--task trig-subagent-followup`` with ``--task-map`` runs only the named
    task. An explicit ``--pr`` whose map has none of the names is an error.
    A full list skips those PRs.
    """
    wanted_set = set(wanted)
    kept_tasks: dict[str, tuple[str, ...]] = {}
    kept_prs = []
    for pr in prs:
        names = tuple(tasks.get(pr.pr) or ())
        chosen = tuple(name for name in names if name in wanted_set)
        if not chosen:
            if explicit:
                listed = ", ".join(names) or "nothing"
                raise RunError(
                    f"{pr.pr} has no mapped task in {', '.join(wanted)}; it maps to {listed}"
                )
            print(
                f"skip {pr.pr}: no mapped task in {', '.join(wanted)}",
                file=sys.stderr,
            )
            continue
        kept_tasks[pr.pr] = chosen
        kept_prs.append(pr)
    if not kept_prs:
        raise RunError("task filter matches no trigger task")
    return tuple(kept_prs), kept_tasks


def tasks_for(tasks, pr: str) -> tuple[str, ...]:
    if isinstance(tasks, dict):
        chosen = tasks.get(pr)
        if not chosen:
            raise RunError(f"no tasks for {pr}")
        return tuple(chosen)
    return tuple(tasks)


def task_component(task: str) -> str:
    return task.replace("/", "__")


def cell_file(out_dir: Path, pr: str, side: str, task: str, trial: int) -> Path:
    return out_dir / pr / "cells" / side / task_component(task) / f"{trial}.json"


def cell_workspace_dir(cell_path: Path | str) -> Path:
    """Final workspace for one Pi/omp cell, under that cell's output directory."""
    path = Path(cell_path)
    return path.parent / path.stem / "workspace"


def keep_cell_workspace(workdir: str, dest: Path) -> None:
    """Copy the cell's final workspace so detectors can read the real files."""
    src = Path(workdir)
    if not src.is_dir():
        return
    dest = Path(dest)
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, symlinks=True)


def _export_no_progress(spec: dict) -> None:
    limit = spec.get("no_progress_s")
    if isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0:
        os.environ["OBENCH_NO_PROGRESS_S"] = str(float(limit))
    else:
        os.environ.pop("OBENCH_NO_PROGRESS_S", None)


def read_cell(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _fixture_suffix(fixtures, pr: str) -> str:
    if not fixtures:
        return ""
    options = fixtures.get(pr)
    if options is None:
        return ""
    text = options.as_text() if isinstance(options, CellFixtures) else ""
    if not text:
        return ""
    return " options " + text


def _cell_arms(*, aa: bool, with_aa: bool) -> tuple[tuple[str, str, bool], ...]:
    """``(side, arm, use_merge_sha)`` in side-major order."""
    if aa and with_aa:
        raise RunError("pass either --aa or --with-aa")
    if with_aa:
        return (
            (Side.WITHOUT.value, "ab", False),
            (Side.WITH.value, "ab", True),
            (AA_SIDES[0], "parent-vs-parent", False),
            (AA_SIDES[1], "parent-vs-parent", False),
        )
    if aa:
        return tuple((label, "parent-vs-parent", False) for label in AA_SIDES)
    return (
        (Side.WITHOUT.value, "ab", False),
        (Side.WITH.value, "ab", True),
    )


def plan_cells(prs, tasks, trials: int, *, aa: bool = False, fixtures=None,
               with_aa: bool = False) -> list[dict]:
    cells = []
    arms = _cell_arms(aa=aa, with_aa=with_aa)
    for pr in prs:
        chosen = tasks_for(tasks, pr.pr)
        payload = {}
        if fixtures and pr.pr in fixtures:
            options = fixtures[pr.pr]
            if isinstance(options, CellFixtures):
                payload = options.payload()
        for label, arm, use_merge in arms:
            sha = pr.with_sha if use_merge else pr.without_sha
            for task in chosen:
                for trial in range(1, trials + 1):
                    cell = {
                        "pr": pr.pr,
                        "repo": pr.repo,
                        "side": label,
                        "sha": sha,
                        "task": task,
                        "trial": trial,
                        "arm": arm,
                    }
                    if payload:
                        cell["fixtures"] = payload
                    cells.append(cell)
    return cells


def _trial_blocks(cells: list[dict]) -> list[list[dict]]:
    """Group cells that share one PR, task, and trial. Trial is the outer key."""
    grouped: dict[tuple, list[dict]] = {}
    pr_order: list[str] = []
    for cell in cells:
        pr = str(cell.get("pr"))
        if pr not in pr_order:
            pr_order.append(pr)
        key = (pr, int(cell.get("trial") or 0), str(cell.get("task")))
        grouped.setdefault(key, []).append(cell)
    pr_index = {pr: index for index, pr in enumerate(pr_order)}
    keys = sorted(grouped, key=lambda key: (pr_index[key[0]], key[1], key[2]))
    return [grouped[key] for key in keys]


def cell_random_seed(run_seed: int, cell: dict) -> int:
    """Stable per-cell seed. It does not depend on launch order."""
    text = "|".join([
        str(int(run_seed)),
        str(cell.get("pr") or ""),
        str(cell.get("side") or ""),
        str(cell.get("task") or ""),
        str(cell.get("trial") or ""),
    ])
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _abba_order(cells: list[dict]) -> list[dict]:
    """Parent, merge, merge, parent. Two equal blocks on each side.

    Each ``(pr, task)`` keeps the order those pairs first appear and runs
    on its own: block A (``without``, the parent) for N/2 trials, then
    block B (``with``, the merge) for N trials as two blocks of N/2, then
    block A for the remaining N/2. The first cell of each block is
    ``warm_up``. Other cells in the block are ``warm_up`` false. The cells
    stay in the result; a summary can drop the warm-up ones later.
    """
    groups: dict[tuple[str, str], dict[str, list[dict]]] = {}
    seen: list[tuple[str, str]] = []
    for cell in cells:
        key = (str(cell.get("pr") or ""), str(cell.get("task") or ""))
        if key not in groups:
            groups[key] = {}
            seen.append(key)
        side = str(cell.get("side") or "")
        if side not in {"without", "with"}:
            raise RunError(
                "--order abba schedules parent (without) then merge (with); "
                f"it does not apply to side {side!r}"
            )
        groups[key].setdefault(side, []).append(cell)
    ordered: list[dict] = []
    for key in seen:
        sides = groups[key]
        if set(sides) != {"without", "with"}:
            raise RunError(
                "--order abba needs both parent and merge cells "
                f"for {key[0]} {key[1]}"
            )
        parent = sorted(sides["without"], key=lambda cell: int(cell.get("trial") or 0))
        merge = sorted(sides["with"], key=lambda cell: int(cell.get("trial") or 0))
        if len(parent) != len(merge):
            raise RunError("--order abba needs the same number of trials on each side")
        count = len(parent)
        if count == 0:
            continue
        if count % 2:
            raise RunError(
                "--order abba needs an even number of trials per side "
                "so each side splits into two equal blocks"
            )
        half = count // 2
        blocks = (
            parent[:half],
            merge[:half],
            merge[half:],
            parent[half:],
        )
        for block in blocks:
            for index, cell in enumerate(block):
                copied = dict(cell)
                copied["warm_up"] = index == 0
                ordered.append(copied)
    return ordered


ORDER_MODES = ("sides", "interleave", "random", "abba", "interleave-seeded")


def first_side_for(seed: int, pr: str, sides: list[str]) -> str:
    """Seeded, per-PR choice of the side launched first in every trial block."""
    digest = hashlib.sha256(f"{int(seed)}|first-side|{pr}".encode("utf-8")).digest()
    return sorted(sides)[digest[0] % len(sides)]


def order_cells(cells: list[dict], *, order: str = "sides", seed: int | None = None) -> list[dict]:
    """Launch order. Each cell gets ``schedule_index`` from 0.

    ``sides`` keeps the historical order: every cell of side A, then side B.
    ``interleave`` keeps both sides of one trial together, A then B. A seed
    does not change that order. ``random`` shuffles inside each trial block
    with ``random.Random(seed)``. A trial block is one PR, one task, and one
    trial number. ``abba`` is an A, B, B, A sequence of two blocks per side
    (see ``_abba_order``). It is meant to run with ``--jobs 1`` so the first
    cell of each block actually warms the next ones. When ``seed`` is set,
    each cell also records ``run_seed`` and a derived ``cell_seed`` for
    per-cell randomness such as the webfetch colour. A seed does not shuffle
    ``abba``.
    """
    if order not in ORDER_MODES:
        raise RunError(f"unknown order {order!r}")
    if order in ("random", "interleave-seeded") and seed is None:
        raise RunError(f"{order} order requires a seed")
    if order == "abba":
        ordered = _abba_order(cells)
    elif order == "sides":
        ordered = [dict(cell) for cell in cells]
    else:
        rng = random.Random(seed) if order == "random" else None
        ordered = []
        first_side: dict[str, str] = {}
        for block in _trial_blocks(cells):
            group = [dict(cell) for cell in block]
            if rng is not None:
                rng.shuffle(group)
            elif order == "interleave-seeded":
                pr = str(group[0].get("pr"))
                if pr not in first_side:
                    sides = sorted({str(c.get("side")) for c in cells if str(c.get("pr")) == pr})
                    first_side[pr] = first_side_for(seed, pr, sides)
                group.sort(key=lambda c: str(c.get("side")) != first_side[pr])
                for c in group:
                    c["first_side"] = first_side[pr]
            ordered.extend(group)
    seen_binaries: set[tuple[str, str]] = set()
    for index, cell in enumerate(ordered):
        cell["schedule_index"] = index
        binary_key = (str(cell.get("pr")), str(cell.get("side")))
        cell["first_after_build"] = binary_key not in seen_binaries
        seen_binaries.add(binary_key)
        if seed is not None:
            cell["run_seed"] = int(seed)
            cell["cell_seed"] = cell_random_seed(seed, cell)
    return ordered


def format_plan(prs, tasks, trials: int, *, aa: bool = False, fixtures=None,
                with_aa: bool = False, order: str = "sides", seed: int | None = None,
                matched_config: bool = False) -> str:
    lines = []
    arms = _cell_arms(aa=aa, with_aa=with_aa)
    for pr in prs:
        chosen = ",".join(tasks_for(tasks, pr.pr))
        suffix = _fixture_suffix(fixtures, pr.pr)
        if with_aa:
            lines.append(
                f"{pr.pr} without {pr.without_sha} with {pr.with_sha} "
                f"parent {pr.without_sha} sides without,with,{','.join(AA_SIDES)} "
                f"tasks {chosen}{suffix}"
            )
        elif aa:
            lines.append(
                f"{pr.pr} parent-vs-parent {pr.without_sha} "
                f"sides {','.join(AA_SIDES)} tasks {chosen}{suffix}"
            )
        elif isinstance(tasks, dict):
            lines.append(
                f"{pr.pr} without {pr.without_sha} with {pr.with_sha} tasks {chosen}{suffix}"
            )
        else:
            lines.append(f"{pr.pr} without {pr.without_sha} with {pr.with_sha}{suffix}")
    if isinstance(tasks, dict):
        lines.append("tasks: per-pr")
    else:
        lines.append("tasks: " + ",".join(tasks))
    lines.append(f"trials: {trials}")
    cell_count = sum(len(arms) * len(tasks_for(tasks, pr.pr)) * trials for pr in prs)
    lines.append(f"cells: {cell_count}")
    if seed is not None:
        lines.append(f"order: {order} seed={seed}")
    else:
        lines.append(f"order: {order}")
    if with_aa:
        lines.append("arm: ab+aa")
    elif aa:
        lines.append("arm: parent-vs-parent")
    if matched_config:
        from thesis.ab.vertex_anthropic_proxy import matched_opus_effort
        lines.append(
            "matched-config: context=200000 sonnet=between_tools "
            f"opus=adaptive effort={matched_opus_effort()}"
        )
    return "\n".join(lines) + "\n"


def cell_proxy_spend(row: dict) -> float | None:
    """USD this cell contributes to ``--max-spend``.

    ``proxy_cost_usd`` is the proxy ledger priced at Vertex list rates. Cells
    written before that field existed fall back to ``row_cost``.
    """
    value = row.get("proxy_cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return row_cost(row)
    return float(value)


def over_budget(out_dir: Path, max_cost_usd: float | None) -> str | None:
    """Return a stop reason once cumulative ``proxy_cost_usd`` passes the cap."""
    if max_cost_usd is None:
        return None
    spent = 0.0
    for path in out_dir.glob("*/cells/*/*/*.json"):
        row = read_cell(path)
        if row is None:
            continue
        if row.get("failure_class") in _GUARD_SKIP:
            # Infra cells are not scored, but tokens the proxy metered before
            # the failure (e.g. partial usage on an upstream stream break)
            # were billed, so they still count toward the cap.
            value = row.get("proxy_cost_usd")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                spent += float(value)
            continue
        cost = cell_proxy_spend(row)
        if cost is None:
            return "unmetered tokens in a finished cell; not launching more cells"
        spent += cost
    if spent >= max_cost_usd:
        return f"proxy cost ${spent:.2f} reached the ${max_cost_usd:.2f} cap"
    return None


def project_side(out_dir: Path, pr: str, side: str) -> None:
    root = out_dir / pr / "cells" / side
    rows = []
    if root.is_dir():
        for path in sorted(root.glob("*/*.json")):
            row = read_cell(path)
            if row is not None and row.get("failure_class") != "incompatible":
                rows.append(row)
    dest = out_dir / pr / f"{side}.jsonl"
    if not rows and not dest.exists():
        return
    payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    publish_text(dest, payload)


def _sidecar(out_dir: Path, pr: str, side: str, kind: str = "incompatible") -> Path:
    return out_dir / pr / f"{side}.{kind}.json"


def _write_verdict(out_dir: Path, pr: str, side: str, sha: str, status: str, reason: str) -> None:
    publish_text(_sidecar(out_dir, pr, side, status), json.dumps({
        "pr": pr,
        "side": side,
        "sha": sha,
        "status": status,
        "reason": reason,
    }, sort_keys=True))


def write_incompatible(out_dir: Path, pr: str, side: str, sha: str, reason: str) -> None:
    _write_verdict(out_dir, pr, side, sha, "incompatible", reason)


def write_infra(out_dir: Path, pr: str, side: str, sha: str, reason: str) -> None:
    _write_verdict(out_dir, pr, side, sha, "infra", reason)


def clear_incompatible(out_dir: Path, pr: str, side: str) -> None:
    for kind in ("incompatible", "infra"):
        path = _sidecar(out_dir, pr, side, kind)
        if path.is_file():
            path.unlink()


def _record_stopped(out_dir: Path, spec: dict, state: dict) -> None:
    reason = state["reason"]
    if state.get("status") == "infra":
        write_infra(out_dir, spec["pr"], spec["side"], spec["sha"], reason)
    else:
        write_incompatible(out_dir, spec["pr"], spec["side"], spec["sha"], reason)


def _publish_cell(row: dict, spec: dict) -> None:
    """Write the cell. A rerun or rescore goes to a new file and never replaces the original."""
    from obench.cell_columns import (
        folder_quarantine,
        publish_linked_cell,
        rerun_of_from_source,
        stamp_env_columns,
    )
    source = spec.get("rerun_from")
    dest_root = spec.get("results_dir")
    explicit = spec.get("rerun_of")
    if isinstance(explicit, str) and explicit.strip():
        row["rerun_of"] = explicit.strip()
    elif source and dest_root:
        found = rerun_of_from_source(spec["cell_path"], dest_root, source)
        if found:
            row["rerun_of"] = found
    label = folder_quarantine(Path(spec["cell_path"]))
    stamp_env_columns(row, quarantine=label or None)
    path = Path(spec["cell_path"])
    # Stage 4 scored cells only. An A/B spec has no stage marker, so the
    # row published below is the same object this function has always written.
    from obench.stage4 import consider_stage4_write
    decision = consider_stage4_write(row, spec=spec)
    to_write = decision.row if decision is not None else row
    if to_write.get("rerun_of") or to_write.get("rescored_from"):
        publish_linked_cell(path, to_write, source_root=source)
        return
    publish_text(path, json.dumps(to_write, sort_keys=True))


def execute_cell(spec: dict) -> None:
    """Run one cell. The process environment is restored on the way out."""
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    harness = spec.get("harness") or "opencode"
    keys = (
        "OBENCH_OPENCODE_BIN",
        "OBENCH_OPENCODE_CONFIG_JSON",
        "OBENCH_OPENCODE_PERMISSION_CONFIG",
        "OBENCH_OPENCODE_PROXY",
        "OBENCH_OPENCODE_EVIDENCE_DIR",
        "OBENCH_OPENCODE_MODE",
        "OBENCH_OPENCODE_PERMISSIONS",
        "OBENCH_OPENCODE_GLOBAL_AGENTS",
        "OBENCH_OPENCODE_LSP",
        "OBENCH_OPENCODE_BUN",
        "OBENCH_OPENCODE_WEBFETCH_URL",
        "OBENCH_OPENCODE_OUTSIDE_PATH",
        "OBENCH_FINAL_ANSWER",
        "OBENCH_CELL_TEMP_ROOT",
        "TMPDIR",
        "TMP",
        "TEMP",
        "OBENCH_WEBFETCH_COLOUR",
        "OBENCH_WEBFETCH_SEED",
        "OBENCH_OPENCODE_DISABLE_TOOLS",
        "OBENCH_NO_PROGRESS_S",
        "OBENCH_CELL_LEDGER",
        "OBENCH_PI_VERTEX",
        "OBENCH_PI_BIN",
        "OBENCH_PI_SESSION_DIR",
    )
    saved = {key: os.environ.get(key) for key in keys}
    png_server = None
    evidence = ""
    started_at = datetime.now(timezone.utc).isoformat()
    if _running_dir(spec) is not None:
        d = _running_dir(spec)
        spec["concurrent_cells_at_start"] = len(list(d.iterdir())) + 1 if d.is_dir() else 1
        mark_running(spec, True)
    try:
        if harness == "opencode":
            os.environ["OBENCH_OPENCODE_BIN"] = spec["binary"]
            if spec.get("config"):
                os.environ["OBENCH_OPENCODE_CONFIG_JSON"] = json.dumps(spec["config"])
            else:
                os.environ.pop("OBENCH_OPENCODE_CONFIG_JSON", None)
            os.environ["OBENCH_OPENCODE_PERMISSION_CONFIG"] = (
                "1" if spec.get("permission_config") else "0"
            )
            if spec.get("proxy"):
                os.environ["OBENCH_OPENCODE_PROXY"] = json.dumps(spec["proxy"])
            else:
                os.environ.pop("OBENCH_OPENCODE_PROXY", None)
            fixtures = spec.get("fixtures") if isinstance(spec.get("fixtures"), dict) else {}
            mode = str(fixtures.get("mode") or "").strip()
            if mode:
                os.environ["OBENCH_OPENCODE_MODE"] = mode
            else:
                os.environ.pop("OBENCH_OPENCODE_MODE", None)
            permissions = str(fixtures.get("permissions") or "").strip()
            if permissions:
                os.environ["OBENCH_OPENCODE_PERMISSIONS"] = permissions
            else:
                os.environ.pop("OBENCH_OPENCODE_PERMISSIONS", None)
            if fixtures.get("global_agents"):
                os.environ["OBENCH_OPENCODE_GLOBAL_AGENTS"] = "1"
            else:
                os.environ.pop("OBENCH_OPENCODE_GLOBAL_AGENTS", None)
            lsp = fixtures.get("lsp") or []
            if isinstance(lsp, str):
                lsp = [lsp]
            lsp_text = ",".join(str(name).strip() for name in lsp if str(name).strip())
            if lsp_text:
                os.environ["OBENCH_OPENCODE_LSP"] = lsp_text
            else:
                os.environ.pop("OBENCH_OPENCODE_LSP", None)
            disabled = fixtures.get("disable_tools") or []
            if isinstance(disabled, str):
                disabled = disabled.split(",")
            disabled_text = ",".join(
                str(name).strip() for name in disabled if str(name).strip()
            )
            if disabled_text:
                os.environ["OBENCH_OPENCODE_DISABLE_TOOLS"] = disabled_text
            else:
                os.environ.pop("OBENCH_OPENCODE_DISABLE_TOOLS", None)
            bun = ""
            proxy = spec.get("proxy")
            if isinstance(proxy, dict):
                bun = str(proxy.get("bun") or "").strip()
            if bun:
                os.environ["OBENCH_OPENCODE_BUN"] = bun
            else:
                os.environ.pop("OBENCH_OPENCODE_BUN", None)
            raw_cell_seed = spec.get("cell_seed")
            cell_seed = (
                raw_cell_seed
                if isinstance(raw_cell_seed, int) and not isinstance(raw_cell_seed, bool)
                else None
            )
            png_server = bind_local_webfetch(os.environ, fixtures, cell_seed)
            outside = _cell_outside_path(spec)
            if outside:
                os.environ["OBENCH_OPENCODE_OUTSIDE_PATH"] = outside
            else:
                os.environ.pop("OBENCH_OPENCODE_OUTSIDE_PATH", None)
            for key, value in scratch_env(spec).items():
                os.environ[key] = value
            if spec.get("task") == "trig-tmpdir":
                # The scratch directory is this cell's temp root, so the
                # workspace and the agent's mkdtemp calls land in it and the
                # leak count sees what the agent left behind.
                os.environ["OBENCH_CELL_TEMP_ROOT"] = os.environ.get("TMPDIR", "")
            evidence = str(spec.get("evidence_dir") or "").strip()
            if evidence:
                evidence = str(Path(evidence).resolve())
                os.environ["OBENCH_OPENCODE_EVIDENCE_DIR"] = evidence
            else:
                os.environ.pop("OBENCH_OPENCODE_EVIDENCE_DIR", None)
            _export_no_progress(spec)
            cell_ledger = str(spec.get("cell_ledger") or "").strip()
            if cell_ledger:
                os.environ["OBENCH_CELL_LEDGER"] = cell_ledger
            else:
                os.environ.pop("OBENCH_CELL_LEDGER", None)
            os.environ.pop("OBENCH_PI_VERTEX", None)
            os.environ.pop("OBENCH_PI_BIN", None)
            os.environ.pop("OBENCH_PI_SESSION_DIR", None)
        else:
            os.environ.pop("OBENCH_OPENCODE_BIN", None)
            os.environ.pop("OBENCH_OPENCODE_CONFIG_JSON", None)
            os.environ.pop("OBENCH_OPENCODE_PERMISSION_CONFIG", None)
            os.environ.pop("OBENCH_OPENCODE_PROXY", None)
            os.environ.pop("OBENCH_OPENCODE_EVIDENCE_DIR", None)
            os.environ.pop("OBENCH_OPENCODE_MODE", None)
            os.environ.pop("OBENCH_OPENCODE_PERMISSIONS", None)
            os.environ.pop("OBENCH_OPENCODE_GLOBAL_AGENTS", None)
            os.environ.pop("OBENCH_OPENCODE_LSP", None)
            os.environ.pop("OBENCH_OPENCODE_BUN", None)
            os.environ.pop("OBENCH_OPENCODE_WEBFETCH_URL", None)
            os.environ.pop("OBENCH_OPENCODE_OUTSIDE_PATH", None)
            os.environ.pop("OBENCH_FINAL_ANSWER", None)
            os.environ.pop("OBENCH_WEBFETCH_COLOUR", None)
            os.environ.pop("OBENCH_WEBFETCH_SEED", None)
            os.environ.pop("OBENCH_OPENCODE_DISABLE_TOOLS", None)
            _export_no_progress(spec)
            os.environ.pop("OBENCH_CELL_LEDGER", None)
            evidence = str(spec.get("evidence_dir") or "").strip()
            if evidence:
                evidence = str(Path(evidence).resolve())
                os.environ["OBENCH_PI_SESSION_DIR"] = str(Path(evidence) / "session")
            else:
                os.environ.pop("OBENCH_PI_SESSION_DIR", None)
            vertex = spec.get("vertex") or {}
            os.environ["OBENCH_PI_VERTEX"] = json.dumps(vertex)
            os.environ["OBENCH_PI_BIN"] = vertex.get("bin") or spec["binary"]
        from obench.run import load_adapter, run_cell
        adapter = load_adapter(spec["adapters_dir"], harness)
        harness_version = adapter.version() if hasattr(adapter, "version") else None
        transcripts_dir = str(spec.get("transcripts_dir") or "").strip() or None
        workspace_observer = None
        kept_workspace = None
        if harness in {"pi", "omp"}:
            kept_workspace = cell_workspace_dir(spec["cell_path"])

            def workspace_observer(workdir, dest=kept_workspace):
                keep_cell_workspace(workdir, dest)

        from obench.checker_timeout import checker_timeout_s as resolve_checker_timeout
        row = run_cell(
            harness,
            spec["task"],
            spec["model"],
            spec["trial"],
            spec["timeout_s"],
            spec["tasks_dir"],
            spec["adapters_dir"],
            resolve_checker_timeout(
                spec["task"], os.path.join(spec["tasks_dir"], spec["task"]),
            ),
            exec_mode=str(spec.get("exec_mode") or "local"),
            docker_image=(str(spec.get("docker_image") or "").strip() or None),
            harness_version=harness_version,
            version_drift=True,
            transcripts_dir=transcripts_dir,
            results_stem=str(spec.get("side") or ""),
            workspace_observer=workspace_observer,
        )
        if isinstance(row, dict) and kept_workspace is not None and kept_workspace.is_dir():
            row["final_workspace"] = str(kept_workspace)
        installed = row.pop("installed_anthropic", None) if isinstance(row, dict) else None
        installed_text = installed if isinstance(installed, str) else None
        if isinstance(row, dict):
            apply_cell_meter(
                row,
                spec.get("proxy"),
                protocol_model=spec.get("protocol_model"),
                protocol_location=spec.get("protocol_location") or PROTOCOL_LOCATION,
                require_model_match=bool(spec.get("require_model_match")),
            )
            if harness in {"pi", "opencode"} and "proxy_requests" not in row:
                attach_proxy_trace(
                    row, [], spec.get("protocol_model"),
                    ledger_present=False,
                    protocol_location=spec.get("protocol_location") or PROTOCOL_LOCATION,
                    require_model_match=bool(spec.get("require_model_match")),
                )
            attach_thinking(
                row,
                str(spec.get("thinking_mode") or "default"),
                ledger_records(spec.get("proxy")),
            )
            attach_bridge_record(row, spec)
            attach_schedule(row, spec, started_at)
            attach_cell_meta(row, spec, started_at)
            attach_provider_pin(row, spec)
            attach_required_fields(row, spec)
            from thesis.ab.evidence import attach_cell_metrics
            attach_cell_metrics(row, evidence if evidence else None)
            if spec.get("task") == "trig-tmpdir":
                scratch = os.environ.get("TMPDIR", "").strip()
                if scratch:
                    names = leaked_temp_dir_names(scratch)
                    row["tmpdir_leaked_dirs"] = len(names)
                    row["tmpdir_leaked_names"] = names
                    row["scratch_dirs_left"] = scratch_dirs_left(scratch)
                    if evidence:
                        evidence_path = Path(evidence)
                        evidence_path.mkdir(parents=True, exist_ok=True)
                        publish_text(evidence_path / "scratch-tmpdir.txt", scratch + "\n")
            from thesis.ab.watch import apply_watchdog_class
            apply_watchdog_class(row)
            if png_server is not None:
                row["webfetch_seed"] = png_server.seed
                row["webfetch_colour"] = png_server.colour
        apply_toolchain(row, spec.get("toolchain"), installed_text)
        if isinstance(row, dict):
            row["installed_anthropic"] = installed_anthropic_of(row, installed_text)
        toolchain_path = spec.get("toolchain_path")
        if toolchain_path:
            publish_side_toolchain(Path(toolchain_path), spec.get("toolchain"), installed_text)
        if isinstance(row, dict):
            _publish_cell(row, spec)
        else:
            publish_text(Path(spec["cell_path"]), json.dumps(row, sort_keys=True))
    finally:
        mark_running(spec, False)
        if png_server is not None:
            png_server.close()
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _adapters_dir() -> str:
    import obench
    return str(Path(obench.__file__).resolve().parent / "adapters")


def cell_transcripts_dir(out_dir: Path, pr: str, transcripts_root: Path | None = None) -> Path:
    """Directory passed to ``run_cell`` for one PR's local transcripts."""
    if transcripts_root is not None:
        return Path(transcripts_root) / pr / "transcripts"
    return Path(out_dir) / pr / "transcripts"


def _absolute(path: Path | str) -> str:
    return str(Path(path).resolve())


def _cell_scratch_tmpdir(spec: dict) -> str | None:
    """A private temp root for PR 25226 so cells do not share ``/tmp/opencode``.

    OpenCode whitelists ``<os.tmpdir()>/opencode``. This directory is also
    ``OBENCH_CELL_TEMP_ROOT`` for the cell, so the workspace and the agent's
    own temp files sit here and nowhere else.
    """
    if spec.get("task") != "trig-tmpdir":
        return None
    from obench.run import make_cell_temp_root
    directory = Path(make_cell_temp_root("local"))
    ensure_empty_opencode(directory)
    return str(directory)


def ensure_empty_opencode(root: Path) -> Path:
    """Create ``<root>/opencode`` with nothing in it.

    OpenCode whitelists that directory. A leftover file from another cell
    would look like this cell's own scratch.
    """
    opencode = Path(root) / "opencode"
    if opencode.exists():
        shutil.rmtree(opencode)
    opencode.mkdir(mode=0o700)
    return opencode


def _temp_dir_groups(root: str | Path) -> tuple[list[str], list[str]]:
    """``(leaks, scratch)`` as sorted relative directory names.

    Leaks are leftover directories anywhere under the temp root, including
    ``tmp.*`` siblings of the scratch dir. The pre-approved ``opencode``
    scratch and everything inside it are not leaks; those inner directories
    are the scratch group. Counting the scratch as leaks (and missing the
    siblings) inverted the stored value. ``__pycache__`` directories are
    skipped at any depth, so a bytecode cache inside a leak is not a second
    leak and one inside the scratch is not leftover scratch.
    """
    root = Path(root)
    if not root.is_dir():
        return [], []
    leaks = []
    scratch = []
    for path in root.rglob("*"):
        if not path.is_dir():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative.split("/"):
            continue
        if relative == "opencode" or relative.startswith("opencode/"):
            if relative != "opencode":
                scratch.append(relative)
            continue
        leaks.append(relative)
    return sorted(leaks), sorted(scratch)


def leaked_temp_dir_names(root: str | Path) -> list[str]:
    """Leftover directories under the temp root, excluding the opencode scratch.

    ``__pycache__`` directories are not included.
    """
    return _temp_dir_groups(root)[0]


def leaked_temp_dirs(root: str | Path) -> int:
    """How many non-scratch directories remain under the per-cell temp root."""
    return len(leaked_temp_dir_names(root))


def scratch_dirs_left(root: str | Path) -> int:
    """Directories left inside the pre-approved ``opencode`` scratch.

    ``__pycache__`` directories are not included.
    """
    return len(_temp_dir_groups(root)[1])


def scratch_env(spec: dict) -> dict[str, str]:
    """Environment that points this cell's temp directory at its own root."""
    path = _cell_scratch_tmpdir(spec)
    if not path:
        return {}
    return {"TMPDIR": path, "TMP": path, "TEMP": path}


def _cell_outside_path(spec: dict) -> str | None:
    """A clean per-cell path for the outside-file task. Nothing is left shared."""
    if spec.get("task") != "trig-lsp-outside":
        return None
    token = secrets.token_hex(8)
    directory = Path("/tmp") / f"obench-shared-{token}"
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, mode=0o700)
    return str(directory / "greeter_copy.py")


def cell_evidence_dir(transcripts_dir: Path, side: str, task: str, trial: int) -> Path:
    """Per-cell directory for OpenCode session storage and logs."""
    return Path(transcripts_dir) / side / task_component(task) / str(trial)


def ledger_records(proxy: dict | None) -> list:
    """Request rows for this cell, or an empty list when the cell has no ledger."""
    if not isinstance(proxy, dict):
        return []
    ledger = proxy.get("ledger_dir")
    cell = proxy.get("cell_id")
    if not ledger or not cell:
        return []
    from obench.run import read_proxy_ledger
    return read_proxy_ledger(str(ledger), str(cell))


_THINKING_SENT_VALUES = {
    "none", "enabled+budget_tokens", "adaptive", "adaptive+effort",
    "between_tools", "disabled",
}


def attach_thinking(row: dict, mode: str, records: list | None = None) -> dict:
    """Record the configured thinking mode and what each request sent.

    A ledger row stores one ``thinking_sent`` string (``none``,
    ``enabled+budget_tokens``, ``adaptive``, ``adaptive+effort``,
    ``between_tools``, or ``disabled``) and the
    server-returned ``thinking_tokens`` count (``usage.output_tokens_details
    .thinking_tokens``, or null when the server omitted it). A result row
    stores the configured mode and those per-request values in ledger order.
    ``thinking_tokens`` is not the harness ``tokens_reasoning`` column.
    """
    if not isinstance(row, dict):
        return row
    row["thinking_mode"] = mode if mode in {"default", "adaptive", "off"} else "default"
    sent = []
    tokens = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        value = record.get("thinking_sent")
        if value not in _THINKING_SENT_VALUES:
            continue
        sent.append(value)
        raw = record.get("thinking_tokens")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            tokens.append(None)
        else:
            tokens.append(int(raw))
    row["thinking_sent"] = sent
    row["thinking_tokens"] = tokens
    return row


def attach_bridge_record(row: dict, spec: dict) -> dict:
    """Record the cell network and the thinking settings the proxy observed.

    ``network_mode`` is ``local``, ``host``, or ``bridge``. ``proxy_observed``
    is one entry per ledger request (empty when nothing reached the proxy).
    """
    if not isinstance(row, dict):
        return row
    row["network_mode"] = cell_network(
        str(spec.get("exec_mode") or "local"),
        list(spec.get("docker_args") or []),
    )
    proxy = spec.get("proxy") if isinstance(spec.get("proxy"), dict) else None
    ledger = str((proxy or {}).get("ledger_dir") or "").strip()
    cell = str((proxy or {}).get("cell_id") or "").strip()
    row["proxy_observed"] = read_proxy_observed(ledger, cell) if ledger and cell else []
    return row


def _swap_opus_token(text: str) -> str:
    """Replace an Opus 5.5 id with Sonnet 5.5, keeping a provider prefix and ``@default``."""
    if "claude-sonnet-5-5" in text:
        return text
    return text.replace("claude-opus-5-5", "claude-sonnet-5-5")


# Sonnet 5.5's context window. Opus stays 1_000_000. The output limit is
# copied with the rest of the model entry and is not rewritten.
SONNET_CONTEXT_LIMIT = 200_000


def _is_sonnet_55(model_id: str) -> bool:
    return model_id == "claude-sonnet-5-5" or model_id.startswith("claude-sonnet-5-5@")


def _with_sonnet_context(entry: dict) -> dict:
    """Copy ``entry`` with ``limit.context`` set to the Sonnet window.

    The output limit and every other field stay as they were. An entry with
    no ``limit`` object is left alone.
    """
    limit = entry.get("limit")
    if not isinstance(limit, dict):
        return entry
    updated = dict(entry)
    new_limit = dict(limit)
    new_limit["context"] = SONNET_CONTEXT_LIMIT
    updated["limit"] = new_limit
    return updated


def _rename_opus_model_entries(body: dict) -> None:
    providers = body.get("provider")
    if not isinstance(providers, dict):
        return
    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not isinstance(models, dict):
            continue
        renamed = {}
        for key, value in models.items():
            new_key = _swap_opus_token(key) if isinstance(key, str) else key
            entry = value
            if (
                isinstance(key, str)
                and new_key != key
                and isinstance(value, dict)
                and isinstance(value.get("name"), str)
            ):
                entry = dict(value)
                entry["name"] = value["name"].replace("Opus", "Sonnet").replace("opus", "sonnet")
            if isinstance(new_key, str) and _is_sonnet_55(new_key) and isinstance(entry, dict):
                entry = _with_sonnet_context(entry)
            renamed[new_key] = entry
        provider["models"] = renamed


def bind_opencode_model(config, proxy, model: str):
    """Point an assessed Opus OpenCode config at Sonnet when ``--model`` is Sonnet.

    Assessment still probes ``anthropic/claude-opus-5-5``. A cell whose
    recorded model is ``claude-sonnet-5-5`` needs that id in the provider
    map and in ``model_ref``, so ``opencode run -m`` and the row agree.
    The copied model entry keeps its output limit and gets Sonnet's
    200_000 context window. Opus cells, including ``--vertex-model
    claude-sonnet-5-5`` with the default model, are returned unchanged.
    """
    if model != "claude-sonnet-5-5":
        return config, proxy
    body = json.loads(json.dumps(config)) if isinstance(config, dict) else {}
    _rename_opus_model_entries(body)
    for key in ("model", "small_model"):
        value = body.get(key)
        if isinstance(value, str):
            body[key] = _swap_opus_token(value)
    if not isinstance(proxy, dict):
        return body, proxy
    bound = dict(proxy)
    ref = bound.get("model_ref")
    if isinstance(ref, str) and ref.strip():
        bound["model_ref"] = _swap_opus_token(ref)
    else:
        bound["model_ref"] = "anthropic/claude-sonnet-5-5"
    return body, bound


def _fill(spec: dict, prepared: dict, out_dir: Path, tasks_dir: str, adapters: str,
          model: str, timeout_s: int, transcripts_root: Path | None = None,
          no_progress_s: float = 0, thinking_mode: str = "default",
          rerun_from: Path | None = None) -> dict:
    transcripts = cell_transcripts_dir(out_dir, spec["pr"], transcripts_root)
    filled = dict(spec)
    filled.update({
        "binary": prepared["binary"],
        "config": prepared["config"],
        "permission_config": prepared["permission_config"],
        "harness": prepared.get("harness") or "opencode",
        "vertex": prepared.get("vertex"),
        "proxy": prepared.get("proxy"),
        "cell_path": _absolute(cell_file(out_dir, spec["pr"], spec["side"], spec["task"], spec["trial"])),
        "tasks_dir": tasks_dir,
        "adapters_dir": adapters,
        "model": model,
        "timeout_s": cell_timeout(timeout_s),
        **({"exec_mode": EXEC_MODE} if EXEC_MODE != "local" else {}),
        **(
            {"docker_image": DOCKER_IMAGE}
            if EXEC_MODE == "docker" and DOCKER_IMAGE
            else {}
        ),
        **({"cell_meta": dict(CELL_META)} if CELL_META else {}),
        "toolchain": prepared.get("toolchain") or {},
        "toolchain_path": _absolute(out_dir / spec["pr"] / f"{spec['side']}.toolchain.json"),
        "transcripts_dir": _absolute(transcripts),
        "evidence_dir": _absolute(cell_evidence_dir(
            transcripts, spec["side"], spec["task"], spec["trial"],
        )),
        "thinking_mode": (
            thinking_mode if thinking_mode in {"default", "adaptive", "off"} else "default"
        ),
        "results_dir": _absolute(out_dir),
    })
    if model == "claude-sonnet-5-5" and filled.get("harness") == "opencode":
        config, proxy = bind_opencode_model(filled.get("config"), filled.get("proxy"), model)
        filled["config"] = config
        filled["proxy"] = proxy
    if rerun_from is not None:
        filled["rerun_from"] = str(Path(rerun_from).resolve())
    if (
        isinstance(no_progress_s, (int, float))
        and not isinstance(no_progress_s, bool)
        and no_progress_s > 0
    ):
        filled["no_progress_s"] = float(no_progress_s)
    fixtures = filled.get("fixtures") if isinstance(filled.get("fixtures"), dict) else {}
    config = filled.get("config") or {}
    changed = False
    if (
        (filled.get("harness") or "opencode") == "opencode"
        and isinstance(config, dict)
        and config.get("provider")
        and os.environ.get("OBENCH_MATCHED_CONFIG", "").strip().lower() in {"1", "true", "yes", "on"}
    ):
        from thesis.ab.cell_fixtures import apply_matched_pair_config

        config = apply_matched_pair_config(config)
        changed = True
    context = fixtures.get("context")
    if isinstance(context, int) and context > 0:
        config = apply_context_limit(config, context)
        changed = True
    if fixtures.get("modalities") == "image":
        config = apply_image_modalities(config)
        changed = True
    if changed:
        filled["config"] = config
    return filled


def cell_timeout(requested: int) -> int:
    if requested < 1:
        return requested
    return min(int(requested), CELL_TIMEOUT_CAP_S)


def apply_toolchain(row: dict, toolchain: dict | None, installed: str | None = None) -> dict:
    body = {}
    if isinstance(toolchain, dict):
        for key in ("ai", "anthropic", "bun"):
            value = toolchain.get(key)
            if isinstance(value, str) and value.strip():
                body[key] = value.strip()
    if isinstance(installed, str) and installed.strip():
        body["anthropic"] = installed.strip()
    if body:
        row["toolchain"] = body
    return body


def write_toolchain(out_dir: Path, pr: str, side: str, toolchain: dict | None) -> None:
    publish_side_toolchain(out_dir / pr / f"{side}.toolchain.json", toolchain)


def _read_toolchain_file(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return apply_toolchain({}, parsed if isinstance(parsed, dict) else None)


def publish_side_toolchain(path: Path, toolchain: dict | None, installed: str | None = None) -> None:
    incoming = apply_toolchain({}, toolchain)
    installed_text = installed.strip() if isinstance(installed, str) else ""
    if not incoming and not installed_text:
        return
    path = Path(path)
    with exclusive_lock(path.parent / "locks" / f"{path.name}.lock"):
        current = _read_toolchain_file(path)
        merged = dict(current)
        for key in ("ai", "bun"):
            if incoming.get(key) and not merged.get(key):
                merged[key] = incoming[key]
        if installed_text:
            merged["anthropic"] = installed_text
        elif incoming.get("anthropic") and not merged.get("anthropic"):
            merged["anthropic"] = incoming["anthropic"]
        if not merged or merged == current:
            return
        publish_text(path, json.dumps(merged, sort_keys=True))


def toolchain_for_checkout(
    checkout: Path,
    anthropic: str | None = None,
    *,
    pin_known: bool = False,
) -> dict:
    body = {}
    try:
        bun = bun_requirement(checkout).split("+", 1)[0].strip()
    except BuildError:
        bun = ""
    if bun:
        body["bun"] = bun
    ai = ai_version_for_tree(checkout)
    if ai:
        body["ai"] = ai
    if not pin_known:
        anthropic = anthropic_pin_for_tree(checkout)
    if anthropic:
        body["anthropic"] = anthropic
    return body


def bun_for_checkout(cache: Path, checkout: Path) -> Path:
    cache = Path(cache).resolve()
    version = bun_requirement(checkout).split("+", 1)[0].strip()
    return (cache / "bun" / version / "bun").resolve()


def zero_metered(row: dict) -> bool:
    for field in _METERED:
        value = row.get(field)
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)) and value > 0:
            return False
    split = billable_tokens(row)
    if split and any(value > 0 for value in split.values()):
        return False
    return True


def _running_dir(spec: dict) -> Path | None:
    meta = spec.get("cell_meta")
    if not isinstance(meta, dict) or not meta.get("running_dir"):
        return None
    return Path(str(meta["running_dir"]))


def mark_running(spec: dict, on: bool) -> None:
    """Touch or clear a marker so concurrent cells can be counted (opt-in --cell-meta)."""
    d = _running_dir(spec)
    if d is None:
        return
    name = Path(str(spec.get("cell_path") or "cell")).as_posix().replace("/", "_")
    try:
        d.mkdir(parents=True, exist_ok=True)
        f = d / name
        if on:
            f.write_text(str(os.getpid()))
        else:
            f.unlink(missing_ok=True)
    except OSError:
        pass


def attach_cell_meta(row: dict, spec: dict, started_at: str) -> None:
    """Record host, VM type, runner commit, concurrency and ET start/end (opt-in)."""
    if isinstance(row, dict) and os.environ.get("OBENCH_RERUN", "").strip() == "1":
        row["rerun"] = 1  # rerun of an infra (e.g. off-route) cell; same gate + route check
    meta = spec.get("cell_meta")
    if not isinstance(row, dict) or not isinstance(meta, dict):
        return
    from zoneinfo import ZoneInfo
    import socket
    et = ZoneInfo("America/New_York")
    row["host"] = socket.gethostname()
    machine = meta.get("machine")
    if not isinstance(machine, str) or not machine.strip():
        machine = os.environ.get("OBENCH_MACHINE", "").strip() or socket.gethostname().split(".")[0]
    row["machine"] = machine.strip()
    row["vm_type"] = meta.get("vm_type")
    # GCE identity from the driver (OBENCH_VM_NAME / OBENCH_INSTANCE_ID).
    row["vm_name"] = meta.get("vm_name")
    row["instance_id"] = meta.get("instance_id")
    # Cell container image tag (e.g. h1-env:1027-strace); set by the launcher.
    row["cell_image"] = meta.get("cell_image") or os.environ.get("OBENCH_CELL_IMAGE", "").strip() or None
    flag = os.environ.get("OBENCH_PROVIDER_TRACE", "").strip()
    row["provider_trace"] = "off" if flag == "0" or not shutil.which("strace") else "on"
    # strace_on: this cell ran under strace. gate_cell: launcher-marked traced
    # gate cell. Either one makes the cell unscorable (step8_gate.scorable).
    row["strace_on"] = row["provider_trace"] == "on"
    row["gate_cell"] = bool(meta.get("gate_cell")) or os.environ.get("OBENCH_GATE_CELL", "").strip() == "1"
    row["runner_commit"] = meta.get("runner_commit")
    row["exec_mode"] = spec.get("exec_mode") or "local"
    row["timeout_cap_s"] = meta.get("timeout_cap_s")
    if started_at:
        row["started_et"] = datetime.fromisoformat(started_at).astimezone(et).isoformat()
    row["ended_et"] = datetime.now(et).isoformat()
    d = _running_dir(spec)
    if d is not None and d.is_dir():
        row["concurrent_cells_at_end"] = len(list(d.iterdir()))
    if spec.get("concurrent_cells_at_start") is not None:
        row["concurrent_cells_at_start"] = spec["concurrent_cells_at_start"]


# Every field step8_gate (gate, route_check, --complete) and the step-8
# provenance checks read from a saved cell. A field the runner cannot produce
# is written as null and listed in ``missing_fields``: never silently absent.
GATE_CELL_FIELDS = (
    "route", "rerun", "loaded_anthropic", "probe_method", "provider_loaded_version", "provider_loaded_source",
    "provider_loaded_mismatch", "requests_cost_usd", "started_et", "ended_et", "strace_on", "gate_cell",
)
PROVENANCE_CELL_FIELDS = (
    "cell_image", "provider_trace", "opencode_cache", "lockfile_sha256", "build_channel", "runner_commit",
)
REQUIRED_CELL_FIELDS = GATE_CELL_FIELDS + PROVENANCE_CELL_FIELDS
# Legitimately null when the run had nothing to report (no mismatch; not a rerun).
NULLABLE_CELL_FIELDS = {"provider_loaded_mismatch"}


def build_channel_of(binary) -> str | None:
    """``build_channel`` from the binary's build-stamp.json.
    Stamps written before build_channel existed carry only ``kind`` (e.g.
    ``build.ts``); those are local source builds, recorded as ``local:<kind>``.
    """
    stamp = Path(str(binary or "")).parent / "build-stamp.json"
    try:
        data = json.loads(stamp.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    channel = str(data.get("build_channel") or "").strip()
    if channel:
        return channel
    kind = str(data.get("kind") or "").strip()
    return f"local:{kind}" if kind else None


def attach_binary_provenance(row: dict, spec: dict) -> None:
    """sha256 of the harness binary as found on disk after the cell ran."""
    binary = str(spec.get("binary") or "").strip()
    if not binary or row.get("binary_sha256"):
        return
    try:
        h = hashlib.sha256()
        with open(binary, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return
    row["binary_path"] = binary
    row["binary_sha256"] = h.hexdigest()
    row["binary_hash_source"] = "post_hoc_disk"
    row["binary_source"] = os.environ.get("OBENCH_BINARY_SOURCE", "").strip() or None


PROVIDER_VERSIONS_TOML = Path(__file__).with_name("provider_versions.toml")


def proven_provider_versions(path=None) -> dict:
    """binary sha256 -> {"version", "source"} from captured provider loads."""
    import tomllib
    try:
        data = tomllib.loads(Path(path or PROVIDER_VERSIONS_TOML).read_text())
    except (OSError, ValueError):
        return {}
    out = {}
    for sha, entry in (data.get("binary") or {}).items():
        if isinstance(entry, dict) and entry.get("provider_version"):
            out[str(sha).lower()] = {"version": str(entry["provider_version"]),
                                     "source": str(entry.get("source") or "capture")}
    return out


def installed_anthropic_of(row: dict, installed) -> str:
    """The on-disk @ai-sdk/anthropic version for the cell row, or "none".

    The adapter reports it; failing that, the toolchain or provider_versions
    the runner recorded. Every cell row carries the column.
    """
    candidates = [installed]
    toolchain = row.get("toolchain")
    if isinstance(toolchain, dict):
        candidates.append(toolchain.get("anthropic"))
    versions = row.get("provider_versions")
    if isinstance(versions, dict):
        candidates.append(versions.get("@ai-sdk/anthropic"))
    for value in candidates:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "none"


def fill_provenance_fallbacks(row: dict, spec: dict, versions_path=None) -> None:
    """Fill provenance the adapter or launcher left empty, from what the runner can see.

    A traced (strace/embedded) load is proven. Otherwise a binary whose sha256
    is in provider_versions.toml takes the captured version (proven, source
    capture). Failing both, the installed manifest version is recorded as
    provider_manifest_version only, never as the loaded version.
    """
    method = str(row.get("probe_method") or "")
    if method in ("strace", "embedded") and row.get("provider_loaded_version"):
        row.setdefault("provider_version_source", method)
        row.setdefault("provider_version_proven", True)
    else:
        pv = row.get("provider_versions")
        installed = pv.get("@ai-sdk/anthropic") if isinstance(pv, dict) else None
        if isinstance(installed, str) and installed.strip():
            row["provider_manifest_version"] = installed.strip()
        known = proven_provider_versions(versions_path).get(str(row.get("binary_sha256") or "").lower())
        if known:
            row["probe_method"] = method or "capture"
            row["provider_loaded_version"] = known["version"]
            row["provider_version_source"] = "capture"
            row["provider_version_ref"] = known["source"]
            row["provider_version_proven"] = True
        elif row.get("provider_manifest_version"):
            row["probe_method"] = method or "manifest"
            row["provider_loaded_version"] = None
            row["provider_version_source"] = "manifest"
            row["provider_version_proven"] = False
    if not row.get("cell_image"):
        row["cell_image"] = (os.environ.get("OBENCH_CELL_IMAGE", "").strip()
                             or os.environ.get("OBENCH_AGENT_IMAGE", "").strip()
                             or row.get("agent_image") or None)
    if not row.get("runner_commit"):
        row["runner_commit"] = resolve_runner_commit()


def attach_required_fields(row: dict, spec: dict) -> None:
    """Fill rerun/build_channel, then record any required field still missing."""
    if not isinstance(row, dict):
        return
    row.setdefault("rerun", 1 if os.environ.get("OBENCH_RERUN", "").strip() == "1" else 0)
    attach_binary_provenance(row, spec)
    fill_provenance_fallbacks(row, spec)
    if not row.get("build_channel"):
        row["build_channel"] = build_channel_of(spec.get("binary"))
    nullable = set(NULLABLE_CELL_FIELDS)
    if row.get("provider_version_source") == "manifest":
        # Unproven by design: the manifest version lives in provider_manifest_version.
        nullable.add("provider_loaded_version")
    missing = [k for k in REQUIRED_CELL_FIELDS
               if k not in nullable and row.get(k) in (None, "")]
    for k in REQUIRED_CELL_FIELDS:
        row.setdefault(k, None)
    if missing:
        row["missing_fields"] = missing
        print(f"{spec.get('pr')}/{spec.get('side')}: cell missing required fields {missing}", file=sys.stderr)


def attach_provider_pin(row: dict, spec: dict) -> None:
    """Record the pin set this cell was seeded with.

    The sha is the canonical JSON of that set. Resolved versions come from
    the adapter when it read ``node_modules``; this fills the sha if the
    adapter returned before stamping it.
    """
    if not isinstance(row, dict):
        return
    proxy = spec.get("proxy") if isinstance(spec.get("proxy"), dict) else {}
    pin_sha = str(proxy.get("provider_pin_sha256") or "").strip()
    if pin_sha and not row.get("provider_pin_sha256"):
        row["provider_pin_sha256"] = pin_sha
    source = str(proxy.get("pin_source") or "").strip()
    if source and not row.get("pin_source"):
        row["pin_source"] = source
    if row.get("pin_source") and not row.get("pin_source_class"):
        from obench.pin_source_class import stamp
        stamp(row, row["pin_source"])
    for key in ("opencode_cache", "lockfile", "lockfile_sha256"):
        if proxy.get(key) and not row.get(key):
            row[key] = proxy[key]
    # The side JSONL is this row. Keep the version the process resolved.
    for key in (
        "provider_loaded_version",
        "provider_loaded_source",
        "provider_loaded_mismatch",
    ):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            row[key] = value.strip()
    # Monorepo builds: overrides the probe source with bundled/separate_install.
    from thesis.ab.monorepo import attach_bundled_provider
    attach_bundled_provider(row, proxy)


def attach_schedule(row: dict, spec: dict, started_at: str) -> None:
    """Record where this cell sat in the launch schedule and when it started."""
    if not isinstance(row, dict):
        return
    index = spec.get("schedule_index")
    if isinstance(index, int) and not isinstance(index, bool):
        row["schedule_index"] = index
    for key in ("run_seed", "cell_seed"):
        value = spec.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            row[key] = value
    if "warm_up" in spec:
        row["warm_up"] = spec.get("warm_up") is True
    if "first_after_build" in spec:
        row["first_after_build"] = spec.get("first_after_build") is True
    if isinstance(spec.get("first_side"), str):
        row["first_side"] = spec["first_side"]
    if started_at:
        row["started_at"] = started_at


def expose_request_totals(row: dict) -> dict:
    """Publish every proxy request and keep the main session under other names.

    The ledger is every model request for this cell, including subagent and
    child sessions that reused the cell base URL. ``requests_*`` and the
    ``tokens_*`` split become that total. The harness main-session split is
    kept as ``tokens_main_*`` and ``token_basis_main``.
    """
    if row.get("token_basis_proxy") != "proxy_measured":
        return row
    pairs = (
        ("tokens_input_uncached", "tokens_proxy_input_uncached", "requests_input_uncached",
         "tokens_main_input_uncached"),
        ("tokens_output", "tokens_proxy_output", "requests_output", "tokens_main_output"),
        ("tokens_cache_read", "tokens_proxy_cache_read", "requests_cache_read",
         "tokens_main_cache_read"),
        ("tokens_cache_write", "tokens_proxy_cache_write", "requests_cache_write",
         "tokens_main_cache_write"),
    )
    split: dict[str, int | float] = {}
    for name, proxy_name, _request_name, _main_name in pairs:
        value = row.get(proxy_name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return row
        split[name] = int(value) if float(value).is_integer() else float(value)
    calls = row.get("tokens_proxy_calls")
    if isinstance(calls, bool) or not isinstance(calls, (int, float)):
        return row
    basis = row.get("token_basis")
    if basis not in (None, "proxy_measured"):
        for name, _proxy_name, _request_name, main_name in pairs:
            if main_name not in row and name in row:
                row[main_name] = row[name]
        raw = row.get("usage_raw")
        if isinstance(raw, list) and "tokens_main_calls" not in row:
            row["tokens_main_calls"] = len(raw)
        if "token_basis_main" not in row and isinstance(basis, str) and basis:
            row["token_basis_main"] = basis
    for name, _proxy_name, request_name, _main_name in pairs:
        row[name] = split[name]
        row[request_name] = split[name]
    # Usage-bearing calls only. ``apply_cell_meter`` replaces this with the
    # full ledger length, including non-2xx rows that never carried usage.
    row["requests_count"] = int(calls)
    errors = row.get("requests_error")
    if isinstance(errors, int) and not isinstance(errors, bool) and errors > 0:
        row["requests_error"] = errors
    fresh = split["tokens_input_uncached"] + split["tokens_output"]
    row["tokens"] = int(fresh) if float(fresh).is_integer() else fresh
    row["token_basis"] = "proxy_measured"
    cost = row_cost(row)
    if cost is not None:
        row["requests_cost_usd"] = cost
    return row


def promote_proxy_meter(row: dict) -> dict:
    if row.get("token_basis_proxy") != "proxy_measured":
        return row
    if any(
        isinstance(row.get(field), (int, float)) and not isinstance(row.get(field), bool) and row.get(field) > 0
        for field in _METERED
    ):
        return row
    split = billable_tokens(row)
    if split is None or not any(value > 0 for value in split.values()):
        return row
    for field in _METERED:
        value = split[field]
        row[field] = int(value) if float(value).is_integer() else value
    if row.get("tokens") is None:
        fresh = split["tokens_input_uncached"] + split["tokens_output"]
        row["tokens"] = int(fresh) if float(fresh).is_integer() else fresh
    if not row.get("token_basis"):
        row["token_basis"] = "proxy_measured"
    return row


def attach_upstream_model(row: dict, records: list | None) -> dict:
    """Copy the proxy's upstream Vertex model onto the cell's own record.

    The harness ``model`` field is the alias the harness was configured
    with. ``upstream_model`` is what the proxy actually called; cost is
    priced from it. A cell whose ledger names more than one model gets a
    sorted ``+``-joined value, which prices at the default (Opus) rates.
    """
    models = sorted({
        str(record.get("upstream_model"))
        for record in records or []
        if isinstance(record, dict) and record.get("upstream_model")
    })
    if models:
        row["upstream_model"] = models[0] if len(models) == 1 else "+".join(models)
        row["upstream_model_mixed"] = len(models) > 1
    return row


# This batch's Vertex endpoint. ``start_proxy`` defaults to the same constant.
PROTOCOL_LOCATION = LOCATION
PROXY_TRACE_FIELDS = (
    "proxy_requests",
    "trace_requests",
    "untraced_requests",
    "proxy_requests_no_usage",
    "requested_model",
    "requested_model_mixed",
    "upstream_model",
    "upstream_model_mixed",
    "endpoint_location",
    "endpoint_location_mixed",
    "protocol_model",
    "require_model_match",
    "model_match_reason",
    "off_protocol",
)


def harness_trace_requests(row: dict) -> int | None:
    """Model calls the harness recorded in its own event stream.

    OpenCode counts ``step_finish`` events. Pi counts ``turn_end`` events.
    Both land on ``turns``. ``usage_raw`` is the same list when ``turns``
    was not filled in.
    """
    if not isinstance(row, dict):
        return None
    turns = row.get("turns")
    if isinstance(turns, int) and not isinstance(turns, bool):
        return turns
    raw = row.get("usage_raw")
    if isinstance(raw, list):
        return len(raw)
    return None


def _distinct_field(records: list | None, key: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for record in records or []:
        if not isinstance(record, dict):
            continue
        value = record.get(key)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value and value not in seen:
            seen.add(value)
            found.append(value)
    return sorted(found)


def _assign_joined(row: dict, records: list | None, key: str, mixed_key: str) -> None:
    values = _distinct_field(records, key)
    row[mixed_key] = len(values) > 1
    if not values:
        row[key] = None
        return
    row[key] = values[0] if len(values) == 1 else "+".join(values)


def comparable_model_id(value) -> str | None:
    """Model id with a provider prefix and an ``@default`` suffix removed.

    ``anthropic/claude-sonnet-5-5`` and ``claude-sonnet-5-5`` are the same id.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    text = text.split("@", 1)[0].strip()
    return text or None


def model_match_reasons(records: list | None) -> list[str]:
    """Reasons a ledger fails ``--require-model-match``.

    ``model_mismatch``: both ids are present and they differ.
    ``model_unrecorded``: a row has no requested id or no upstream id.
    A missing id is not a mismatch. An empty ledger has neither reason.
    """
    mismatch = False
    unrecorded = False
    for record in records or []:
        if not isinstance(record, dict):
            continue
        requested = comparable_model_id(record.get("requested_model"))
        upstream = comparable_model_id(record.get("upstream_model"))
        if requested is None or upstream is None:
            unrecorded = True
            continue
        if requested != upstream:
            mismatch = True
    reasons = []
    if mismatch:
        reasons.append("model_mismatch")
    if unrecorded:
        reasons.append("model_unrecorded")
    return reasons


def requests_off_protocol(
    records: list | None,
    protocol_model: str | None,
    protocol_location: str | None = None,
) -> bool:
    """True when any ledger request left the cell's protocol model or location.

    The protocol model is the batch's ``--vertex-model`` (``claude-sonnet-5-5``
    for the Pi/OpenCode gate). The protocol location is ``global``. A request
    with no ``endpoint_location`` is off protocol: the proxy did not record
    that the call stayed on ``global``.
    """
    if not isinstance(protocol_model, str) or not protocol_model.strip():
        return False
    expected_model = protocol_model.strip()
    expected_location = PROTOCOL_LOCATION
    if isinstance(protocol_location, str) and protocol_location.strip():
        expected_location = protocol_location.strip()
    for record in records or []:
        if not isinstance(record, dict):
            continue
        if record.get("upstream_model") != expected_model:
            return True
        if record.get("endpoint_location") != expected_location:
            return True
    return False


def attach_proxy_trace(
    row: dict,
    records: list | None,
    protocol_model: str | None = None,
    *,
    ledger_present: bool = True,
    protocol_location: str | None = None,
    require_model_match: bool = False,
) -> dict:
    """Fold proxy-ledger and harness-trace counts onto one cell result.

    ``proxy_requests`` is the ledger length. ``trace_requests`` is the
    harness's own model-call count. ``untraced_requests`` is the difference.
    ``requested_model`` is the id on the incoming proxy body. ``upstream_model``
    is what the proxy sent to Vertex. ``endpoint_location`` is the Vertex
    location on that call (``start_proxy``'s ``location``, normally ``global``).
    More than one distinct value is joined with ``+`` and ``*_mixed`` is true.
    ``off_protocol`` is true when any request's upstream model is not
    ``protocol_model`` or any request's location is not ``global``.
    With ``require_model_match``, a request whose model id differs from the
    upstream id is off protocol (``model_match_reason=model_mismatch``). A
    row with no requested or upstream id is also off protocol, with
    ``model_match_reason=model_unrecorded``, and is not counted as a
    mismatch. That check is off unless the caller opts in, so a harness
    that asks for Opus while Vertex serves Sonnet still scores.
    """
    if not isinstance(row, dict):
        return row
    counted = [record for record in records or [] if isinstance(record, dict)]
    if ledger_present or counted:
        row["proxy_requests"] = len(counted)
    else:
        row["proxy_requests"] = None
    trace = harness_trace_requests(row)
    row["trace_requests"] = trace
    proxy_n = row.get("proxy_requests")
    if isinstance(proxy_n, int) and not isinstance(proxy_n, bool) and isinstance(trace, int):
        row["untraced_requests"] = proxy_n - trace
    else:
        row["untraced_requests"] = None
    _assign_joined(row, counted, "requested_model", "requested_model_mixed")
    _assign_joined(row, counted, "upstream_model", "upstream_model_mixed")
    _assign_joined(row, counted, "endpoint_location", "endpoint_location_mixed")
    model = protocol_model.strip() if isinstance(protocol_model, str) and protocol_model.strip() else None
    row["protocol_model"] = model
    row["require_model_match"] = bool(require_model_match)
    reasons = model_match_reasons(counted) if require_model_match else []
    row["model_match_reason"] = "+".join(reasons) if reasons else None
    off = requests_off_protocol(counted, model, protocol_location)
    if reasons:
        off = True
    row["off_protocol"] = off
    return row


def proxy_trace_public(row: dict) -> dict:
    """The trace fields smoke summaries copy onto the cell record."""
    if not isinstance(row, dict):
        return {key: None for key in PROXY_TRACE_FIELDS}
    return {key: row.get(key) for key in PROXY_TRACE_FIELDS}


def _record_hit_max_tokens(record) -> bool:
    """True when this ledger row stopped because it hit ``max_tokens``."""
    if not isinstance(record, dict):
        return False
    if record.get("hit_max_tokens") is True:
        return True
    if record.get("hit_max_tokens") is False:
        return False
    stop = record.get("stop_reason")
    if not isinstance(stop, str):
        stream = record.get("stream")
        stop = stream.get("stop_reason") if isinstance(stream, dict) else None
    return stop == "max_tokens"


def apply_cell_meter(
    row: dict,
    proxy: dict | None,
    protocol_model: str | None = None,
    protocol_location: str | None = None,
    require_model_match: bool = False,
) -> dict:
    if not isinstance(row, dict) or not isinstance(proxy, dict):
        return row
    ledger = proxy.get("ledger_dir")
    cell = proxy.get("cell_id")
    if not ledger or not cell:
        return row
    from obench.run import apply_proxy_ledger, read_proxy_ledger
    from thesis.ab.vertex_anthropic_proxy import faults_served
    row["faults_served"] = faults_served(str(ledger), str(cell))
    records = read_proxy_ledger(str(ledger), str(cell))
    ledger_path = cell_ledger_path(Path(str(ledger)), str(cell))
    # Streams with no usage sit in a sibling file. They are counted here only,
    # never in proxy_requests, requests_count, cost, or the protocol checks.
    from thesis.ab.vertex_anthropic_proxy import read_no_usage_records, stream_summary
    no_usage = read_no_usage_records(str(ledger), str(cell))
    row["proxy_requests_no_usage"] = len(no_usage)
    observed = list(records or []) + no_usage
    row.update(stream_summary(observed))
    hits = sum(1 for record in observed if _record_hit_max_tokens(record))
    row["proxy_hit_max_tokens"] = hits
    row["proxy_hit_max_tokens_any"] = hits > 0
    from thesis.ab.route import route_label
    row["route"] = route_label(proxy, sum(1 for r in records or [] if isinstance(r, dict)))
    if not records:
        # An empty ledger file is a measured zero. A missing file is not.
        present = ledger_path.is_file()
        if present:
            row["requests_count"] = 0
            row["proxy_cost_usd"] = 0.0
        attach_proxy_trace(
            row, records, protocol_model,
            ledger_present=present, protocol_location=protocol_location,
            require_model_match=require_model_match,
        )
        return row
    apply_proxy_ledger(row, records)
    attach_upstream_model(row, records)
    from obench.provider_ua import aggregate as _ua_aggregate
    row["loaded_anthropic"] = _ua_aggregate(
        record.get("loaded_anthropic") for record in records if isinstance(record, dict)
    ) or None
    row["proxy_cost_usd"] = proxy_cost_from_records(
        records, str(row.get("upstream_model") or ""),
    )
    expose_request_totals(row)
    promote_proxy_meter(row)
    # Every ledger row, not only 2xx rows that carried a usage object.
    # ``requests_error`` stays the non-2xx subset.
    row["requests_count"] = sum(1 for record in records if isinstance(record, dict))
    stripped = [
        record.get("cc_identity_stripped", {}).get("sampling_params_removed") or []
        for record in records if isinstance(record, dict)
        and isinstance(record.get("cc_identity_stripped"), dict)
    ]
    row["params_stripped_requests"] = sum(1 for item in stripped if item)
    row["params_stripped"] = sorted({label for item in stripped for label in item})
    # Count the harness trace before the ledger's usage objects are copied
    # onto ``usage_raw``. That copy is not the harness's own trace.
    attach_proxy_trace(
        row, records, protocol_model,
        ledger_present=True, protocol_location=protocol_location,
        require_model_match=require_model_match,
    )
    from obench.failure_class import provider_failure_class
    kind = provider_failure_class(row, str(row.get("output_tail") or ""))
    if kind:
        row["failure_class"] = kind
        message = row.get("provider_error")
        if (
            kind == "infra"
            and isinstance(message, str)
            and message
            and not row.get("failure_reason")
        ):
            row["failure_reason"] = message
    if row.get("usage_raw") is None:
        usages = [
            record.get("usage")
            for record in records
            if isinstance(record, dict) and isinstance(record.get("usage"), dict)
        ]
        if usages:
            row["usage_raw"] = usages
    return row


def _proxy_bases(proxy: dict | None, vertex: dict | None) -> list[str]:
    """Bare proxy URLs this cell should rewrite, OpenCode first then Pi/omp."""
    found: list[str] = []
    if isinstance(proxy, dict):
        base = str(proxy.get("base_url") or "").strip()
        if base:
            found.append(base)
    if isinstance(vertex, dict):
        base = str(vertex.get("proxy_url") or "").strip()
        if base and base not in found:
            found.append(base)
    return found


def bind_cell_proxy(filled: dict, ledger_dir: Path) -> dict:
    proxy = filled.get("proxy") if isinstance(filled.get("proxy"), dict) else None
    vertex = filled.get("vertex") if isinstance(filled.get("vertex"), dict) else None
    bases = _proxy_bases(proxy, vertex)
    if not bases:
        return filled
    cell_id = secrets.token_hex(8)
    # One cell id for every base this cell posts to. OpenCode's config uses
    # the /v1 form; Pi/omp models_body uses the bare proxy URL. Both origins
    # go through proxy_origin_for_network, so a bridge cell gets one scheme,
    # host, and port. Host-network and local cells stay on loopback.
    network = cell_network(
        str(filled.get("exec_mode") or "local"),
        list(filled.get("docker_args") or []),
    )
    rewritten = {
        base: cell_proxy_base(proxy_origin_for_network(base, network), cell_id)
        for base in bases
    }
    filled = dict(filled)
    config = filled.get("config")
    if isinstance(config, dict):
        encoded = json.dumps(config)
        for base, cell_base in rewritten.items():
            encoded = encoded.replace(base, cell_base)
        filled["config"] = json.loads(encoded)
    if vertex is not None:
        vertex = dict(vertex)
        body = vertex.get("models_body")
        if isinstance(body, str):
            for base, cell_base in rewritten.items():
                body = body.replace(base, cell_base)
            vertex["models_body"] = body
        own = str(vertex.get("proxy_url") or "").strip()
        if own in rewritten:
            vertex["proxy_url"] = rewritten[own]
        filled["vertex"] = vertex
    if proxy is None:
        proxy = {}
    else:
        proxy = dict(proxy)
    primary = str(proxy.get("base_url") or "").strip() or bases[0]
    proxy["base_url"] = rewritten[primary]
    proxy["cell_id"] = cell_id
    proxy["ledger_dir"] = str(ledger_dir)
    filled["proxy"] = proxy
    filled["cell_ledger"] = str(cell_ledger_path(Path(ledger_dir), cell_id))
    return filled


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_DRAWING_RE = re.compile(r"[\u2500-\u259f]")


def _readable_tail(text: str) -> str:
    """Drop the OpenCode banner so an incompatible reason stays one line."""
    cleaned = _DRAWING_RE.sub(" ", _ANSI_RE.sub("", text))
    return " ".join(cleaned.split())


def preflight_stop_reason(row: dict | None) -> str | None:
    if isinstance(row, dict):
        drift = row.get("sdk_drift")
        if isinstance(drift, str) and drift.strip():
            return drift.strip()
    reason = provider_stream_failure(row)
    if reason:
        return reason
    if not isinstance(row, dict) or row.get("completed") or not zero_metered(row):
        return None
    err = str(row.get("error") or "")
    if not re.fullmatch(r"exit \d+", err):
        return None
    tail = _readable_tail(str(row.get("output_tail") or ""))
    detail = f"{err}: {tail[:180]}" if tail else err
    return f"preflight exited before any metered call: {detail}"


def provider_stream_failure(row: dict | None) -> str | None:
    if not isinstance(row, dict) or not zero_metered(row):
        return None
    text = "\n".join(str(row.get(key) or "") for key in ("error", "output_tail", "full_output"))
    match = _STREAM_RE.search(text)
    if match is None:
        return None
    line = next((item.strip() for item in text.splitlines() if _STREAM_RE.search(item)), match.group(0))
    return f"provider stream error with no metered tokens: {line[:180]}"


def _side_key(spec: dict) -> tuple[str, str]:
    return (spec.get("repo") or "", spec["sha"])


def _side_has_metered_work(out_dir: Path, spec: dict, ignore: Path) -> bool:
    root = out_dir / spec["pr"] / "cells" / spec["side"]
    if not root.is_dir():
        return False
    ignored = ignore.resolve()
    for path in root.glob("*/*.json"):
        if path.resolve() == ignored:
            continue
        row = read_cell(path)
        if row and row.get("failure_class") != "incompatible" and not zero_metered(row):
            return True
    return False


def _finished_rows(out_dir: Path, spec: dict) -> list[dict]:
    root = out_dir / spec["pr"] / "cells" / spec["side"]
    if not root.is_dir():
        return []
    rows = []
    for path in sorted(root.glob("*/*.json")):
        row = read_cell(path)
        if row is not None:
            rows.append(row)
    return rows


def unmetered_side(rows: list[dict]) -> str | None:
    if len(rows) < 2 or any(not zero_metered(row) for row in rows):
        return None
    return "finished cells have no metered tokens"


def _cell_runtime_s(row: dict) -> float | None:
    for key in ("t_agent_s", "wall_time_s"):
        value = row.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value >= 0:
            return float(value)
    return None


def early_death_marker(row: dict | None) -> str | None:
    """Return the crash signature when a cell died in under 10 seconds.

    ``incompatible`` rows are left alone: a zero-token stream error already
    stops the side. A passing checker is not a death.
    """
    if not isinstance(row, dict) or row.get("success") is True:
        return None
    if row.get("failure_class") == "incompatible":
        return None
    runtime = _cell_runtime_s(row)
    if runtime is None or runtime >= EARLY_DEATH_S:
        return None
    text = "\n".join(
        str(row.get(key) or "")
        for key in ("error", "output_tail", "full_output")
    )
    match = _EARLY_DEATH_RE.search(text)
    if match is None:
        return None
    return match.group(0)


def _reclassify_early_deaths(out_dir: Path, spec: dict) -> None:
    root = out_dir / spec["pr"] / "cells" / spec["side"]
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/*.json")):
        row = read_cell(path)
        marker = early_death_marker(row)
        if marker is None or not isinstance(row, dict):
            continue
        reason = f"early death under 10s: {marker}"
        if row.get("failure_class") == "infra" and row.get("failure_reason") == reason:
            continue
        row["failure_class"] = "infra"
        row["failure_reason"] = reason
        row["success"] = False
        row["score"] = 0.0
        publish_text(path, json.dumps(row, sort_keys=True))


def _ordered_side_rows(rows: list[dict]) -> list[dict]:
    if rows and all(isinstance(row.get("ts_iso"), str) and row.get("ts_iso") for row in rows):
        return sorted(rows, key=lambda row: str(row["ts_iso"]))
    return list(rows)


def early_death_side(rows: list[dict]) -> str | None:
    """Stop a side once its first three cells are fast provider crashes.

    One fast crash is infra and is not scored. Three in a row means the
    binary will keep dying the same way, so the remaining trials are not launched.
    """
    ordered = _ordered_side_rows(rows)
    if len(ordered) < EARLY_DEATH_CELLS:
        return None
    head = ordered[:EARLY_DEATH_CELLS]
    if any(early_death_marker(row) is None for row in head):
        return None
    return "first cells died in under 10s"


PR_EARLY_STOP_WINDOW = 10
PR_EARLY_STOP_MAX_INFRA = 3


def _pr_stop_key(pr: str) -> tuple[str, str]:
    return ("__pr_early_stop__", str(pr))


def pr_early_stop(rows: list[dict]) -> str | None:
    """Abort a PR when more than 3 of its first 10 completed cells are infra.

    ``rows`` are every finished cell of one PR, all sides. Completion order is
    ``ts_iso`` when every row has it, else the given order.
    """
    ordered = _ordered_side_rows(rows)
    if len(ordered) < PR_EARLY_STOP_WINDOW:
        head = ordered
    else:
        head = ordered[:PR_EARLY_STOP_WINDOW]
    from obench.failure_class import class_for_report
    infra = sum(1 for row in head if class_for_report(row) == "infra")
    if infra > PR_EARLY_STOP_MAX_INFRA:
        return (
            f"pr early stop: {infra} of the first {len(head)} completed cells are infra"
        )
    return None


def _pr_finished_rows(out_dir: Path, pr: str) -> list[dict]:
    root = out_dir / pr / "cells"
    rows = []
    if root.is_dir():
        for path in sorted(root.glob("*/*/*.json")):
            row = read_cell(path)
            if isinstance(row, dict) and row.get("failure_class") != "incompatible":
                rows.append(row)
    return rows


def _absorb_pr_early_stop(spec: dict, out_dir: Path, prepared: dict) -> None:
    key = _pr_stop_key(spec["pr"])
    if key in prepared:
        return
    reason = pr_early_stop(_pr_finished_rows(out_dir, spec["pr"]))
    if reason:
        prepared[key] = {"ok": False, "reason": reason, "status": "infra"}
        publish_text(out_dir / spec["pr"] / "early-stop.json", json.dumps({
            "pr": spec["pr"], "reason": reason, "status": "infra",
        }, sort_keys=True))
        print(f"{spec['pr']}: {reason}; skipping its remaining cells", file=sys.stderr)


def _cell_rel(spec: dict) -> str:
    """``<pr>/cells/<side>/<task>/<trial>.json``, the key step8_gate rerun lists use."""
    return f"{spec['pr']}/cells/{spec['side']}/{task_component(spec['task'])}/{spec['trial']}.json"


def parse_cells(value: str, prs=()) -> set[str]:
    """``--cells``: a file path or a comma list of cells.

    Each cell is ``side/task/trial`` or ``pr/side/task/trial``. A file holds one
    cell per line (``#`` comments allowed), or JSON: a list of those strings,
    of ``<pr>/cells/<side>/<task>/<trial>.json`` keys, or a step8_gate output
    with a ``rerun`` list. Returns ``_cell_rel`` keys. Without a PR prefix the
    cell applies to every ``--pr``.
    """
    raw = str(value or "").strip()
    if not raw:
        raise RunError("--cells is empty")
    path = Path(raw)
    if path.is_file():
        text = path.read_text()
        try:
            data = json.loads(text)
        except ValueError:
            items = [ln.split("#", 1)[0].strip() for ln in text.splitlines()]
        else:
            items = data.get("rerun", []) if isinstance(data, dict) else data
    else:
        items = raw.split(",")
    pr_ids = [pr.pr for pr in prs]
    keys: set[str] = set()
    for item in items:
        item = str(item).strip()
        if not item:
            continue
        parts = item.split("/")
        if len(parts) == 5 and parts[1] == "cells" and parts[4].endswith(".json"):
            parts = [parts[0], parts[2], parts[3], parts[4][: -len(".json")]]
        if len(parts) == 3:
            if not pr_ids:
                raise RunError(f"--cells {item!r} has no PR and no --pr was given")
            targets = [(pr, *parts) for pr in pr_ids]
        elif len(parts) == 4:
            targets = [tuple(parts)]
        else:
            raise RunError(f"--cells entry {item!r} is not [pr/]side/task/trial")
        for pr, side, task, trial in targets:
            if not trial.isdigit() or int(trial) < 1:
                raise RunError(f"--cells entry {item!r}: trial must be a positive integer")
            keys.add(_cell_rel({"pr": pr, "side": side, "task": task, "trial": int(trial)}))
    if not keys:
        raise RunError("--cells lists no cells")
    return keys


def _cells_max_trial(keys) -> int:
    return max(int(Path(k).stem) for k in keys)


def rerun_cells_from_env() -> set[str] | None:
    """OBENCH_RERUN_CELLS=<json>: a list of cell keys, or a step8_gate output
    with a ``rerun`` list. Only those cells are scheduled."""
    path = os.environ.get("OBENCH_RERUN_CELLS", "").strip()
    if not path:
        return None
    data = json.loads(Path(path).read_text())
    items = data.get("rerun", []) if isinstance(data, dict) else data
    return {str(item) for item in items}


ROUTE_HALT_MAX_OFF = 2


def off_protocol_halt(out_dir: Path) -> str | None:
    """Stop the batch when a finished cell left its protocol model or location.

    One off-protocol cell is enough. Cells already in flight finish; nothing
    further is launched. The protocol model is the cell's ``--vertex-model``.
    The protocol location for this batch is ``global``.
    """
    root = Path(out_dir)
    for path in sorted(root.glob("*/cells/*/*/*.json")):
        row = read_cell(path)
        if not isinstance(row, dict) or row.get("off_protocol") is not True:
            continue
        rel = path.relative_to(root).as_posix()
        return (
            "off-protocol halt: "
            f"{rel} upstream_model={row.get('upstream_model')} "
            f"protocol_model={row.get('protocol_model')} "
            f"endpoint_location={row.get('endpoint_location')} "
            f"requested_model={row.get('requested_model')} "
            f"model_match_reason={row.get('model_match_reason')}; "
            "not launching more cells"
        )
    return None


def batch_exit_code(stopped: str | None) -> int:
    """Non-zero when the batch stopped because a cell was off protocol."""
    if isinstance(stopped, str) and stopped.startswith("off-protocol halt"):
        return 1
    return 0


def _absorb_route_halt(spec: dict, out_dir: Path, prepared: dict) -> None:
    """OBENCH_ROUTE_HALT=1: >2 off-route cells on a side stops launching that
    side's remaining cells at once (cells already in flight finish)."""
    if os.environ.get("OBENCH_ROUTE_HALT", "").strip() != "1":
        return
    if not prepared.get(_side_key(spec), {}).get("ok", True):
        return
    from thesis.ab.route import off_route
    off = sum(1 for row in _finished_rows(out_dir, spec) if off_route(row))
    if off > ROUTE_HALT_MAX_OFF:
        reason = f"route halt: {off} off-route cells on {spec['pr']}/{spec['side']}"
        write_infra(out_dir, spec["pr"], spec["side"], spec["sha"], reason)
        prepared[_side_key(spec)] = {"ok": False, "reason": reason, "status": "infra"}
        (out_dir / spec["pr"] / f"route-halt-{spec['side']}.json").write_text(json.dumps({
            "pr": spec["pr"], "side": spec["side"], "off_route": off, "reason": reason,
            "halted_at": datetime.now().astimezone().isoformat(),
        }, sort_keys=True))
        print(f"{spec['pr']}/{spec['side']}: {reason}; not launching its remaining cells", file=sys.stderr)


def _absorb_finished(spec: dict, out_dir: Path, prepared: dict) -> None:
    path = cell_file(out_dir, spec["pr"], spec["side"], spec["task"], spec["trial"])
    row = read_cell(path)
    reason = provider_stream_failure(row)
    if reason and isinstance(row, dict):
        row["failure_class"] = "incompatible"
        row["failure_reason"] = reason
        publish_text(path, json.dumps(row, sort_keys=True))
        if not _side_has_metered_work(out_dir, spec, path):
            write_incompatible(out_dir, spec["pr"], spec["side"], spec["sha"], reason)
            prepared[_side_key(spec)] = {"ok": False, "reason": reason}
    elif prepared.get(_side_key(spec), {}).get("ok", True):
        infra_reason = unmetered_side(_finished_rows(out_dir, spec))
        if infra_reason:
            write_infra(out_dir, spec["pr"], spec["side"], spec["sha"], infra_reason)
            prepared[_side_key(spec)] = {
                "ok": False,
                "reason": infra_reason,
                "status": "infra",
            }
    _reclassify_early_deaths(out_dir, spec)
    if prepared.get(_side_key(spec), {}).get("ok", True):
        death = early_death_side(_finished_rows(out_dir, spec))
        if death:
            write_infra(out_dir, spec["pr"], spec["side"], spec["sha"], death)
            prepared[_side_key(spec)] = {
                "ok": False,
                "reason": death,
                "status": "infra",
            }
    _absorb_route_halt(spec, out_dir, prepared)
    project_side(out_dir, spec["pr"], spec["side"])
    _absorb_pr_early_stop(spec, out_dir, prepared)


_CACHE_VERSION_FILES = (
    Path("packages/opencode/src/global/index.ts"),
    Path("packages/opencode/src/global.ts"),
    Path("packages/core/src/global.ts"),
)


def cache_version_for_checkout(checkout: Path) -> str:
    """Return CACHE_VERSION from the checkout, or "" when the tree has none.

    v1.0 keeps the constant in ``packages/opencode/src/global/index.ts``.
    Later trees move global state; the same regex is applied to the other
    two paths when the historical file is absent.
    """
    root = Path(checkout)
    for relative in _CACHE_VERSION_FILES:
        path = root / relative
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _CACHE_VERSION_RE.search(text)
        if match:
            return match.group(1)
    return ""


def _pin_stop(reason: str, toolchain) -> dict:
    """Prepared-state stop for a pin error.

    A ``provider_pin_mismatch`` reason is infra. Other prepare errors stay
    incompatible, which is what a missing toolchain already was.
    """
    stopped = {"ok": False, "reason": reason, "toolchain": toolchain}
    if str(reason).startswith("provider_pin_mismatch"):
        stopped["status"] = "infra"
    return stopped


def _decorate_toolchain(state: dict, cache: Path, sha: str, repo: str) -> tuple[dict, str | None]:
    proxy = state.get("proxy")
    if not isinstance(proxy, dict):
        return state, None
    harness = state.get("harness") or "opencode"
    if harness != "opencode":
        return state, None
    checkout = Path(cache) / "worktrees" / sha.strip().lower()
    if not (checkout / "package.json").is_file():
        return state, None
    proxy = dict(proxy)
    # Recorded on every cell so a scored (untraced) cell names the cache and
    # lockfile its provider resolved from.
    proxy["opencode_cache"] = str(Path(cache).resolve())
    for lock in ("bun.lock", "bun.lockb"):
        if (checkout / lock).is_file():
            proxy["lockfile"] = lock
            proxy["lockfile_sha256"] = hashlib.sha256((checkout / lock).read_bytes()).hexdigest()
            break
    try:
        bun = bun_for_checkout(cache, checkout)
    except BuildError as exc:
        return state, f"bun: {exc}"
    if bun.is_file():
        proxy["bun"] = str(bun)
    from thesis.ab.monorepo import (
        bundled_provider_for_tree,
        bundled_proxy,
        bundled_reason,
        is_monorepo_tree,
    )
    if is_monorepo_tree(checkout):
        # Post-monorepo build: the provider is bundled, so nothing is pinned
        # or seeded. See thesis/ab/monorepo.py.
        provider = bundled_provider_for_tree(checkout)
        reason = bundled_reason("monorepo", provider)
        cache_version = cache_version_for_checkout(checkout)
        if cache_version:
            proxy["cache_version"] = cache_version
        state = dict(state)
        state["toolchain"] = toolchain_for_checkout(checkout)
        if reason:
            state["proxy"] = proxy
            return state, f"monorepo: {reason}"
        state["proxy"] = bundled_proxy(proxy, provider)
        tool = dict(state.get("toolchain") or {})
        tool.pop("anthropic", None)
        tool["provider_bundled"] = f"{provider['package']}@{provider['version']}"
        state["toolchain"] = tool
        return state, None
    # Bundled --single binaries embed the provider from this commit's
    # packages/opencode/package.json. The checkout may be a different
    # commit, and bun.lock's @ai-sdk/anthropic entry can belong to another
    # package. That path does not open bun.lock. A non-bundled tree still
    # goes through anthropic_pin_for_tree, which is the lockfile pin.
    override = os.environ.get(PIN_OVERRIDE_ENV, "").strip()
    if override:
        pin, pin_error, bundled = override, None, False
    else:
        pin, pin_error, bundled = bundled_anthropic_pin(checkout, sha)
        if not bundled:
            pin = anthropic_pin_for_tree(checkout)
            pin_error = None
    if pin_error:
        state = dict(state)
        state["proxy"] = proxy
        state["toolchain"] = toolchain_for_checkout(checkout, pin_known=True)
        return state, pin_error
    if pin:
        proxy["anthropic_sdk"] = pin
    if bundled:
        proxy["pin_source"] = BUNDLED_PIN_SOURCE
    proxy["sdk_install_alias"] = install_alias_for_tree(checkout)
    proxy["sdk_install_gate"] = install_gate_for_tree(checkout)
    cache_version = cache_version_for_checkout(checkout)
    if cache_version:
        proxy["cache_version"] = cache_version
    state = dict(state)
    state["proxy"] = proxy
    state["toolchain"] = toolchain_for_checkout(checkout, anthropic=pin, pin_known=True)
    if not pin and proxy.get("needs_sdk"):
        return state, "no @ai-sdk/anthropic release matches this build's ai package"
    return state, None


def _overlay_provider_pin(state: dict, cache: Path, spec: dict) -> dict:
    """Attach this side's pin without mutating the shared prepared state.

    The manifest wins over the lockfile pin. A missing worktree still gets
    the manifest pin, which is the VM case where the checkout was deleted
    and the binary would otherwise install ``@latest``.
    """
    proxy = state.get("proxy")
    if not isinstance(proxy, dict) or proxy.get("provider_bundled"):
        return state
    from thesis.ab.provider_pin import apply_provider_pin
    pinned = apply_provider_pin(
        proxy,
        cache,
        str(spec.get("sha") or ""),
        str(spec.get("side") or ""),
        str(spec.get("pr") or ""),
    )
    tool = dict(state.get("toolchain") or {})
    anthropic = str(pinned.get("anthropic_sdk") or "").strip()
    if anthropic:
        tool["anthropic"] = anthropic
    state = dict(state)
    state["proxy"] = pinned
    if tool:
        state["toolchain"] = tool
    return state


def _fail_closed_unpinned(state: dict, cache: Path, spec: dict) -> dict:
    """Stop an OpenCode cell that would run with no provider pin.

    A missing worktree still keeps a manifest pin. A worktree whose ``.git``
    file points outside the mount still keeps the lockfile pin, because the
    pin is read from ``bun.lock``. When neither resolves, the cell is infra
    and is not launched.
    """
    if not state.get("ok"):
        return state
    harness = state.get("harness") or "opencode"
    if harness != "opencode":
        return state
    proxy = state.get("proxy")
    if not isinstance(proxy, dict) or proxy.get("provider_pins"):
        return state
    if proxy.get("provider_bundled"):
        # Monorepo build: the provider ships in the binary. Not unpinned.
        return state
    checkout = Path(cache) / "worktrees" / str(spec.get("sha") or "").strip().lower()
    if (checkout / "package.json").is_file():
        reason = "provider_pin_mismatch: toolchain unresolved"
    else:
        reason = "provider_pin_mismatch: worktree unresolved"
    return {
        "ok": False,
        "status": "infra",
        "reason": reason,
        "toolchain": state.get("toolchain"),
    }


def resolve_runner_commit(explicit: str | None = None, root: Path | None = None) -> str | None:
    """Runner SHA for ``--cell-meta``.

    ``--runner-commit`` wins, then ``OBENCH_RUNNER_COMMIT``, then
    ``git rev-parse``. A worktree whose ``.git`` file points at a git dir
    outside the mount uses that git dir when it is visible. A missing git
    dir returns None so the cell stays explicit about the gap.
    """
    import subprocess
    chosen = str(explicit or "").strip()
    if not chosen:
        chosen = os.environ.get("OBENCH_RUNNER_COMMIT", "").strip()
    if chosen:
        return chosen
    repo = Path(root) if root is not None else Path(__file__).resolve().parents[2]

    def _head(argv: list[str]) -> str | None:
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        text = (proc.stdout or "").strip()
        if text and all(char in "0123456789abcdefABCDEF" for char in text):
            return text
        return None

    found = _head(["git", "-C", str(repo), "rev-parse", "HEAD"])
    if found:
        return found
    gitfile = repo / ".git"
    if not gitfile.is_file():
        return None
    try:
        line = gitfile.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not line.startswith("gitdir:"):
        return None
    gitdir = Path(line.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = (repo / gitdir).resolve()
    if not gitdir.is_dir():
        return None
    return _head(["git", "--git-dir", str(gitdir), "rev-parse", "HEAD"])


def _default_preflight(binary: str, state: dict) -> str | None:
    proxy = state.get("proxy") or {}
    if not proxy.get("needs_sdk"):
        return None
    keys = (
        "OBENCH_OPENCODE_BIN",
        "OBENCH_OPENCODE_CONFIG_JSON",
        "OBENCH_OPENCODE_PERMISSION_CONFIG",
        "OBENCH_OPENCODE_PROXY",
    )
    saved = {key: os.environ.get(key) for key in keys}
    row = None
    try:
        os.environ["OBENCH_OPENCODE_BIN"] = binary
        if state.get("config"):
            os.environ["OBENCH_OPENCODE_CONFIG_JSON"] = json.dumps(state["config"])
        else:
            os.environ.pop("OBENCH_OPENCODE_CONFIG_JSON", None)
        os.environ["OBENCH_OPENCODE_PERMISSION_CONFIG"] = (
            "1" if state.get("permission_config") else "0"
        )
        os.environ["OBENCH_OPENCODE_PROXY"] = json.dumps(proxy)
        from obench.adapters import opencode as opencode_adapter
        with tempfile.TemporaryDirectory(prefix="opencode-preflight-") as tmp:
            row = opencode_adapter.run("Reply with ok.", tmp, "claude-opus-5-5", 60)
    except FileNotFoundError as exc:
        return f"preflight failed: {exc}"
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return preflight_stop_reason(row)


def _default_build(sha, cache, repo=""):
    name = harness_name(repo) if repo else "opencode"
    if name == "pi":
        from thesis.ab.build_pi import binary as build_pi
        return build_pi(sha, cache)
    if name == "omp":
        from thesis.ab.build_omp import binary as build_omp
        return build_omp(sha, cache)
    return build_opencode(sha, cache)


def _default_assess(binary_path, repo, cache, sha, proxy_url, model_route,
                    omp_thinking="default"):
    name = harness_name(repo) if repo else "opencode"
    if name == "opencode":
        if model_route == "proxy":
            return assess(str(binary_path), route="proxy", proxy_url=proxy_url or "")
        return assess(str(binary_path), route="vertex")
    from thesis.ab.compat_cli import assess_cli
    root = Path(cache) / "worktrees" / name / sha.strip().lower()
    options = thinking_options(omp_thinking) if name == "omp" else {}
    return assess_cli(str(binary_path), root, name, proxy_url, **options)


def _needs_proxy(prs, model_route: str) -> bool:
    if model_route == "proxy":
        return True
    return any(harness_name(pr.repo) in {"pi", "omp"} for pr in prs if pr.repo)


def _spec_lsp(spec: dict) -> list[str]:
    fixtures = spec.get("fixtures") if isinstance(spec.get("fixtures"), dict) else {}
    lsp = fixtures.get("lsp") or []
    if isinstance(lsp, str):
        lsp = lsp.split(",")
    return [str(name).strip() for name in lsp if str(name).strip()]


def _preinstall_shared_lsp(pending: list[dict], ensure_fn=None) -> str | None:
    """Install roslyn-language-server once, before any C# cell launches.

    Cells then find it in the shared tool path (``obench.lsp_cell``) instead
    of each running ``dotnet tool install`` inside its own 180 s budget.
    A failure is printed and returned; the cells still try the same locked
    shared install and fail as infra if it cannot complete.
    """
    if not any("dotnet" in _spec_lsp(spec) for spec in pending):
        return None
    if ensure_fn is None:
        from obench.lsp_cell import ensure_shared_roslyn as ensure_fn
    from obench.lsp_cell import LspProvisionError
    try:
        where = ensure_fn()
    except LspProvisionError as exc:
        print(f"roslyn-language-server pre-install failed: {exc}", file=sys.stderr)
        return str(exc)
    print(f"roslyn-language-server ready in {where}", file=sys.stderr)
    return None


_VERTEX_CLAUDE = frozenset({"claude-opus-5-5", "claude-sonnet-5-5"})


def resolve_vertex_model(model: str, vertex_model: str | None) -> str:
    """Vertex id the shared proxy calls.

    An explicit ``--vertex-model`` is kept. ``--vertex-model claude-sonnet-5-5``
    with the default ``--model claude-opus-5-5`` still serves Sonnet and the
    harness row stays Opus.

    When the flag is omitted, a Claude ``--model`` is served as itself, so
    ``--model claude-sonnet-5-5`` calls Vertex Sonnet. Any other model keeps
    the Opus default.
    """
    if isinstance(vertex_model, str) and vertex_model.strip():
        return vertex_model.strip()
    if model in _VERTEX_CLAUDE:
        return model
    return "claude-opus-5-5"


def _matched_config_on() -> bool:
    return os.environ.get("OBENCH_MATCHED_CONFIG", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def drive(prs, tasks, trials, out_dir, *, jobs, model, timeout_s, cache,
          max_cost_usd, dry_run, tasks_dir, build_fn=None, assess_fn=None,
          worker=None, proxy_url=None, model_route="proxy", preflight_fn=None,
          transcripts_dir=None, aa: bool = False, fixtures=None,
          order: str = "sides", seed: int | None = None, with_aa: bool = False,
          no_progress_s: float = 300, omp_thinking: str = "default",
          vertex_model: str | None = None,
          require_model_match: bool = False,
          rerun_from: Path | None = None,
          cells: set[str] | None = None,
          matched_config: bool = False,
          matched_effort: str | None = None):
    """Set the matched-pair env for the call, then run ``_drive_impl``.

    The env is restored afterwards. Workers spawned inside the call inherit
    it. ``matched_config`` or an already-set ``OBENCH_MATCHED_CONFIG`` turns
    the profile on; neither leaves historical plans and configs alone.
    ``matched_effort`` sets ``OBENCH_MATCHED_EFFORT`` for the Opus 5.5
    ``output_config.effort`` value and is restored afterwards.
    """
    requested = bool(matched_config) or _matched_config_on()
    previous = os.environ.get("OBENCH_MATCHED_CONFIG")
    effort_text = matched_effort.strip().lower() if isinstance(matched_effort, str) else ""
    effort_previous = os.environ.get("OBENCH_MATCHED_EFFORT")
    if requested:
        os.environ["OBENCH_MATCHED_CONFIG"] = "1"
    if effort_text:
        os.environ["OBENCH_MATCHED_EFFORT"] = effort_text
    try:
        return _drive_impl(
            prs, tasks, trials, out_dir, jobs=jobs, model=model, timeout_s=timeout_s,
            cache=cache, max_cost_usd=max_cost_usd, dry_run=dry_run, tasks_dir=tasks_dir,
            build_fn=build_fn, assess_fn=assess_fn, worker=worker, proxy_url=proxy_url,
            model_route=model_route, preflight_fn=preflight_fn,
            transcripts_dir=transcripts_dir, aa=aa, fixtures=fixtures, order=order,
            seed=seed, with_aa=with_aa, no_progress_s=no_progress_s,
            omp_thinking=omp_thinking, vertex_model=vertex_model,
            require_model_match=require_model_match, rerun_from=rerun_from,
            cells=cells, matched_config=requested,
        )
    finally:
        if requested:
            if previous is None:
                os.environ.pop("OBENCH_MATCHED_CONFIG", None)
            else:
                os.environ["OBENCH_MATCHED_CONFIG"] = previous
        if effort_text:
            if effort_previous is None:
                os.environ.pop("OBENCH_MATCHED_EFFORT", None)
            else:
                os.environ["OBENCH_MATCHED_EFFORT"] = effort_previous


def _drive_impl(prs, tasks, trials, out_dir, *, jobs, model, timeout_s, cache,
          max_cost_usd, dry_run, tasks_dir, build_fn=None, assess_fn=None,
          worker=None, proxy_url=None, model_route="proxy", preflight_fn=None,
          transcripts_dir=None, aa: bool = False, fixtures=None,
          order: str = "sides", seed: int | None = None, with_aa: bool = False,
          no_progress_s: float = 300, omp_thinking: str = "default",
          vertex_model: str = "claude-opus-5-5",
          require_model_match: bool = False,
          rerun_from: Path | None = None,
          cells: set[str] | None = None,
          matched_config: bool = False):
    """Build, assess, and run. Returns ``(plan_text, launched, stopped_reason)``.

    ``tasks`` is one tuple shared by every PR, or a ``{pr: tasks}`` map.
    ``aa`` runs the parent SHA on ``aa-1`` and ``aa-2``. Both sides share
    the prepared binary for that SHA. ``with_aa`` runs without, with, aa-1,
    and aa-2 into the same output directory. ``order`` is ``sides``,
    ``interleave``, ``random`` (with ``seed``), or ``abba``. ``abba`` is
    meant for ``jobs`` 1: it runs two blocks per side and marks the first
    cell of each block ``warm_up``.
    """
    vertex_model = resolve_vertex_model(model, vertex_model)
    out_dir = Path(out_dir)
    cache = Path(cache).resolve()
    if not isinstance(tasks, dict):
        tasks = tuple(tasks)
    plan = format_plan(
        prs, tasks, trials, aa=aa, fixtures=fixtures, with_aa=with_aa,
        order=order, seed=seed, matched_config=matched_config,
    )
    if dry_run and cells:
        plan += f"cells: {len(cells)} listed (--cells)\n" + "".join(f"  {k}\n" for k in sorted(cells))
    if dry_run:
        return plan, 0, None
    if aa or with_aa:
        for pr in prs:
            publish_text(out_dir / pr.pr / "arm.json", json.dumps({
                "arm": "parent-vs-parent",
                "sha": pr.without_sha,
                "sides": list(AA_SIDES),
            }, sort_keys=True))
    own_assess = assess_fn is None
    build_fn = build_fn or _default_build
    worker = worker or execute_cell
    if own_assess and preflight_fn is None:
        preflight_fn = _default_preflight
    tasks_dir_s = str(tasks_dir)
    adapters = _adapters_dir()
    prepared: dict[tuple[str, str], dict] = {}
    pending = []
    # --cells: plan the full grid out to the highest listed trial, order it
    # with the same seed, then keep only the listed cells. Trial ids, seeded
    # order and cell keys are exactly what a full run would have used.
    plan_trials = max(trials, _cells_max_trial(cells)) if cells else trials
    scheduled = order_cells(
        plan_cells(prs, tasks, plan_trials, aa=aa, fixtures=fixtures, with_aa=with_aa),
        order=order,
        seed=seed,
    )
    if cells:
        planned = {_cell_rel(spec) for spec in scheduled}
        unknown = sorted(cells - planned)
        if unknown:
            raise RunError("--cells not in the plan (check --pr/--tasks/side): " + ", ".join(unknown))
        scheduled = [spec for spec in scheduled if _cell_rel(spec) in cells]
        # A rerun must never overwrite an existing row: refuse before anything runs.
        present = sorted(
            _cell_rel(spec) for spec in scheduled
            if cell_file(out_dir, spec["pr"], spec["side"], spec["task"], spec["trial"]).exists()
        )
        if present:
            raise RunError(
                "--cells targets already exist under the output dir; refusing to run: "
                + ", ".join(present)
            )
    only = rerun_cells_from_env()
    if only is not None:
        scheduled = [spec for spec in scheduled if _cell_rel(spec) in only]
    for spec in scheduled:
        path = cell_file(out_dir, spec["pr"], spec["side"], spec["task"], spec["trial"])
        if read_cell(path) is not None:
            _absorb_finished(spec, out_dir, prepared)
            continue
        pending.append(spec)
    _preinstall_shared_lsp(pending)
    announced: set[tuple[str, str, str]] = set()
    server = None
    ledger_dir = (out_dir / "proxy-ledger").resolve()
    if own_assess and proxy_url is None and _needs_proxy(prs, model_route):
        from thesis.ab.vertex_anthropic_proxy import ProxyError, start_from_env
        try:
            server = start_from_env(ledger_dir=ledger_dir, thinking_mode=omp_thinking,
                                    model=vertex_model)
        except ProxyError as exc:
            raise RunError(str(exc)) from exc
        proxy_url = server.base_url
        # Host assessment keeps this loopback URL. bind_cell_proxy rewrites
        # bridge cells onto host.docker.internal. One forwarder on the bridge
        # gateway serves every harness in the batch. Host-network runs leave
        # EXEC_MODE at local and do not publish it.
        if EXEC_MODE == "docker" and cell_network("docker", []) == "bridge":
            try:
                server.publish_on_docker_bridge()
            except ProxyError as exc:
                raise RunError(f"bridge proxy forwarder: {exc}") from exc

    def materialize(spec: dict) -> dict | None:
        sha = spec["sha"]
        repo = spec.get("repo") or ""
        key = (repo, sha)
        stop = prepared.get(_pr_stop_key(spec["pr"]))
        if stop is not None:
            _record_stopped(out_dir, spec, stop)
            return None
        if key in prepared and not prepared[key].get("ok", True):
            _record_stopped(out_dir, spec, prepared[key])
            return None
        if key not in prepared:
            try:
                built = build_fn(sha, Path(cache), repo)
            except Incompatible as exc:
                prepared[key] = {"ok": False, "reason": str(exc)}
            except (BuildError, OSError) as exc:
                prepared[key] = {"ok": False, "reason": f"build failed: {exc}"}
            else:
                if own_assess:
                    assessment = _default_assess(
                        built, repo, cache, sha, proxy_url or "", model_route,
                        omp_thinking=omp_thinking,
                    )
                else:
                    assessment = assess_fn(str(built))
                if assessment.status == "incompatible":
                    prepared[key] = {"ok": False, "reason": assessment.reason}
                elif assessment.status == "infra":
                    prepared[key] = {
                        "ok": False,
                        "reason": assessment.reason,
                        "status": "infra",
                    }
                else:
                    prepared[key] = {
                        "ok": True,
                        "binary": str(built),
                        "config": assessment.config,
                        "permission_config": assessment.permission_config,
                        "harness": harness_name(repo) if repo else assessment.harness,
                        "vertex": assessment.vertex,
                        "proxy": assessment.proxy,
                        "reason": assessment.reason,
                    }
                    decorated, pin_error = _decorate_toolchain(prepared[key], cache, sha, repo)
                    tool = decorated.get("toolchain")
                    if pin_error:
                        prepared[key] = _pin_stop(pin_error, tool)
                    else:
                        prepared[key] = decorated
                        if preflight_fn is not None:
                            reason = preflight_fn(str(decorated["binary"]), decorated)
                            if reason:
                                prepared[key] = {
                                    "ok": False,
                                    "reason": reason,
                                    "toolchain": tool,
                                }
        state = prepared[key]
        if state.get("ok"):
            state = _overlay_provider_pin(state, cache, spec)
            state = _fail_closed_unpinned(state, cache, spec)
        write_toolchain(out_dir, spec["pr"], spec["side"], state.get("toolchain"))
        if not state["ok"]:
            _record_stopped(out_dir, spec, state)
            key = (spec["pr"], spec["side"], sha)
            if key not in announced:
                announced.add(key)
                label = "infra" if state.get("status") == "infra" else "incompatible"
                print(
                    f"{spec['pr']} {spec['side']} {label}: {state['reason']}",
                    file=sys.stderr,
                )
            return None
        clear_incompatible(out_dir, spec["pr"], spec["side"])
        return state

    launched = 0
    stopped = off_protocol_halt(out_dir)
    if stopped:
        print(stopped, file=sys.stderr)

    def take(spec):
        nonlocal stopped
        if stopped:
            return None
        stopped = off_protocol_halt(out_dir)
        if stopped:
            print(stopped, file=sys.stderr)
            return None
        stopped = over_budget(out_dir, max_cost_usd)
        if stopped:
            print(stopped, file=sys.stderr)
            return None
        state = materialize(spec)
        if state is None:
            return None
        filled = _fill(
            spec, state, out_dir, tasks_dir_s, adapters, model, timeout_s,
            transcripts_root=transcripts_dir,
            no_progress_s=no_progress_s,
            thinking_mode=omp_thinking,
            rerun_from=rerun_from,
        )
        filled["protocol_model"] = vertex_model
        filled["protocol_location"] = PROTOCOL_LOCATION
        filled["require_model_match"] = bool(require_model_match)
        if server is not None:
            filled = bind_cell_proxy(filled, ledger_dir)
            fault = ""
            cell_fixtures = filled.get("fixtures")
            if isinstance(cell_fixtures, dict):
                fault = str(cell_fixtures.get("fault") or "").strip()
            if fault:
                cell_id = str((filled.get("proxy") or {}).get("cell_id") or "")
                count = 1
                raw_count = cell_fixtures.get("fault_count") if isinstance(cell_fixtures, dict) else None
                if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count > 0:
                    count = raw_count
                server.arm_fault(cell_id, fault, count)
        return filled

    try:
        if jobs <= 1:
            for spec in pending:
                filled = take(spec)
                if stopped:
                    break
                if filled is None:
                    continue
                worker(filled)
                launched += 1
                _absorb_finished(spec, out_dir, prepared)
            return plan, launched, stopped

        import multiprocessing
        context = multiprocessing.get_context("spawn")
        errors = []
        with ProcessPoolExecutor(max_workers=jobs, mp_context=context) as pool:
            inflight = {}
            index = 0

            def submit_more():
                nonlocal index, stopped, launched
                while len(inflight) < jobs and index < len(pending):
                    spec = pending[index]
                    index += 1
                    filled = take(spec)
                    if stopped:
                        return
                    if filled is None:
                        continue
                    inflight[pool.submit(worker, filled)] = spec
                    launched += 1

            submit_more()
            while inflight:
                done, _ = wait(set(inflight), return_when=FIRST_COMPLETED)
                for fut in done:
                    spec = inflight.pop(fut)
                    try:
                        fut.result()
                    except Exception as exc:  # noqa: BLE001 - recorded, other cells finish
                        errors.append(exc)
                        stopped = stopped or f"cell failed: {exc}"
                    _absorb_finished(spec, out_dir, prepared)
                if not errors:
                    submit_more()
        if errors:
            raise errors[0]
        return plan, launched, stopped
    finally:
        if server is not None:
            server.close()


def _tasks_dir_from_discovery() -> Path:
    roots = build_task_roots(include_imported=False)
    if not roots:
        raise RunError("no core tasks directory found")
    return Path(roots[0][1])


def main(argv: list[str] | None = None) -> int:
    global CELL_TIMEOUT_CAP_S, EXEC_MODE, CELL_META, DOCKER_IMAGE
    parser = argparse.ArgumentParser(description="A/B harness commits on the same tasks")
    parser.add_argument("prs", type=Path, help="PR list CSV or JSONL")
    parser.add_argument("--pr", action="append", default=[], help="PR id, or comma-separated ids")
    parser.add_argument(
        "--tasks", "--task",
        action="append",
        default=[],
        help="task name, or comma-separated names. With --task-map, keeps only those names from each PR's row.",
    )
    parser.add_argument(
        "--task-map",
        type=Path,
        default=None,
        help=(
            "CSV (pr,task,status[,options]) of per-PR trigger tasks. "
            "Replaces the default task set. options is applied to that PR's cells. "
            "Pass --task as well to keep only those mapped names "
            "(PR 4204 maps to two tasks; --task trig-subagent-followup screens one)."
        ),
    )
    parser.add_argument(
        "--aa",
        action="store_true",
        help=(
            "Parent-vs-parent noise arm. Run the parent build on aa-1 and aa-2. "
            "Not a without/with harness comparison. Both sides reuse that parent binary."
        ),
    )
    parser.add_argument(
        "--with-aa",
        action="store_true",
        help=(
            "Run without, with, aa-1, and aa-2 in one schedule. Cells land in the "
            "same --out directory (without.jsonl, with.jsonl, aa-1.jsonl, aa-2.jsonl, "
            "arm.json). The default order shuffles those four inside each trial block; "
            "pass --seed, or --order interleave for a fixed order."
        ),
    )
    parser.add_argument(
        "--order",
        choices=ORDER_MODES,
        default="sides",
        help=(
            "Launch order. sides runs every A cell, then every B cell. "
            "interleave alternates sides inside each trial. "
            "random shuffles each trial block; requires --seed. interleave-seeded alternates sides inside each trial, with a per-PR side launched first chosen from --seed (recorded as first_side). "
            "abba runs parent (without) for N/2 trials, then merge (with) "
            "for N trials as two blocks, then parent for the remaining N/2. "
            "The first cell of each block is warm_up and is kept. "
            "Meant for --jobs 1."
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help=(
            "Seed for per-cell randomness, such as the webfetch colour, recorded "
            "on each cell. Also shuffles --order random, which requires it. "
            "--order interleave and --order abba keep their fixed order when a seed is set."
        ),
    )
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument(
        "--model",
        default="claude-opus-5-5",
        help=(
            "Harness model recorded on the cell and passed to the adapter. "
            "claude-sonnet-5-5 uses the OpenCode proxy route and is labeled "
            "claude-sonnet-5-5. The default claude-opus-5-5 stays the recorded "
            "label when --vertex-model serves a different Vertex model."
        ),
    )
    parser.add_argument(
        "--vertex-model",
        default=None,
        help=(
            "Vertex model the shared proxy calls. When omitted, a Claude "
            "--model is served as itself (claude-opus-5-5 or claude-sonnet-5-5). "
            "An explicit value wins, so --vertex-model claude-sonnet-5-5 with "
            "the default --model still serves Sonnet and records the harness "
            "as Opus. A cell whose upstream model differs, or whose Vertex "
            "location is not global, is off_protocol and the batch stops."
        ),
    )
    parser.add_argument(
        "--require-model-match",
        action="store_true",
        help=(
            "Also mark a cell off_protocol, and halt, when the model id on the "
            "incoming request differs from the Vertex model that was served. "
            "A ledger row with no requested or upstream model is off_protocol "
            "with model_match_reason=model_unrecorded, not model_mismatch. "
            "Off by default, so H2 and PR 3052 reruns that ask for Opus and "
            "are served Sonnet still run."
        ),
    )
    parser.add_argument(
        "--matched-config",
        action="store_true",
        help=(
            "Pi vs OpenCode matched pair. Pi context window 200000 and "
            "thinking level off; OpenCode context limit 200000. Sonnet 5.5 "
            "requests send thinking.type=between_tools. Opus 5.5 requests "
            "send thinking.type=adaptive plus output_config.effort "
            "(--matched-effort, default low). Other models send "
            "thinking.type=disabled. Off by default, so historical configs "
            "stay unchanged. Sets OBENCH_MATCHED_CONFIG=1 for the process "
            "and its cells."
        ),
    )
    parser.add_argument(
        "--matched-effort",
        default=None,
        help=(
            "Opus 5.5 output_config.effort while --matched-config is on. "
            "Default is low, the lowest documented level. Any identifier "
            "is forwarded so a smoke can step upward without a code change. "
            "Sets OBENCH_MATCHED_EFFORT for the process."
        ),
    )
    parser.add_argument(
        "--omp-thinking",
        choices=("default", "adaptive", "off"),
        default="default",
        help=(
            "Thinking pin for Oh My Pi vertex-anthropic models.yml. "
            "default leaves reasoning on. adaptive sets thinking.type to adaptive. "
            "off sets reasoning to false. Recorded on every ledger row and result row."
        ),
    )
    parser.add_argument(
        "--model-route",
        choices=("proxy", "vertex"),
        default="proxy",
        help="OpenCode model path. proxy is the shared Anthropic proxy. vertex is the native provider.",
    )
    parser.add_argument("--timeout", type=int, default=2400)
    parser.add_argument("--tasks-dir", type=Path, default=None,
                        help="Task directory or pack (e.g. data/packs/openbench-tb-hard). Default: core tasks.")
    parser.add_argument("--timeout-cap-s", type=int, default=None,
                        help=f"Per-cell timeout cap in seconds (default {CELL_TIMEOUT_CAP_S}). A cell that hits it fails.")
    parser.add_argument("--exec", dest="exec_mode", choices=["local", "docker"], default="local",
                        help=("Cell execution mode passed to obench run_cell. "
                              "docker passes --image, or OBENCH_CELL_IMAGE, when the task has no image. "
                              "A Pi cache is mounted at /h1/pi-src and PI_NODE_PREFIX at /opt/node-v22.19.0. "
                              "An OpenCode cache is mounted at /h1/opencode-src; set OPENCODE_NODE_PREFIX to mount Node."))
    parser.add_argument(
        "--image",
        default=os.environ.get("OBENCH_CELL_IMAGE", ""),
        help=(
            "Docker image for --exec docker when the task does not declare docker_image. "
            "Defaults to OBENCH_CELL_IMAGE. A task image still wins inside run_cell."
        ),
    )
    parser.add_argument("--cell-meta", action="store_true",
                        help="Record host, machine, VM type ($OBENCH_VM_TYPE), runner commit, concurrency and ET start/end on each cell.")
    parser.add_argument(
        "--runner-commit",
        default=None,
        help=(
            "Git SHA recorded as runner_commit when --cell-meta is set. "
            "Overrides OBENCH_RUNNER_COMMIT. When both are unset, the runner "
            "uses git rev-parse, then a worktree gitdir when .git is a gitfile "
            "and that directory is visible."
        ),
    )
    parser.add_argument(
        "--no-progress-s",
        type=float,
        default=300,
        help=(
            "Kill the agent when stdout, OpenCode logs and storage, and "
            "metered proxy bytes are all idle for this many seconds. "
            "0 disables the watchdog. A fatal Aborted( or tree-sitter wasm "
            "ENOENT still kills immediately while the watchdog is on."
        ),
    )
    parser.add_argument("--out", type=Path, default=Path("results/ab"))
    parser.add_argument(
        "--cells",
        default=None,
        help=(
            "Run only these cells: a file, or a comma list of [pr/]side/task/trial "
            "(e.g. with/model-extraction-relu-logits/3). Original trial ids, seeded "
            "order and cell paths are kept. Unset: the full plan, unchanged."
        ),
    )
    parser.add_argument(
        "--rerun-from",
        type=Path,
        default=None,
        help=(
            "Results folder of the cells being rerun. --out must be a different "
            "folder. Each new cell records rerun_of as the original cell id and "
            "is refused if that path already exists. Does not modify --rerun-from."
        ),
    )
    parser.add_argument(
        "--transcripts-dir",
        type=Path,
        default=None,
        help=(
            "Root for local transcripts, OpenCode session storage, and logs. "
            "Defaults to <out>/<pr>/transcripts."
        ),
    )
    parser.add_argument("--cache", type=Path, default=None)
    parser.add_argument(
        "--max-spend",
        type=float,
        default=None,
        help=(
            "Stop launching cells when cumulative proxy_cost_usd reaches this "
            "many USD. proxy_cost_usd is the proxy ledger priced at Vertex list "
            "rates, not the harness-reported token split."
        ),
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=None,
        help="Alias of --max-spend.",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.trials < 1:
        print("error: --trials must be >= 1", file=sys.stderr)
        return 2
    if args.jobs < 1:
        print("error: --jobs must be >= 1", file=sys.stderr)
        return 2
    if args.max_spend is not None and args.max_cost_usd is not None and args.max_spend != args.max_cost_usd:
        print("error: pass only one of --max-spend and --max-cost-usd", file=sys.stderr)
        return 2
    spend_cap = args.max_spend if args.max_spend is not None else args.max_cost_usd
    if spend_cap is not None and spend_cap < 0:
        print("error: --max-spend must be >= 0", file=sys.stderr)
        return 2
    if args.no_progress_s < 0:
        print("error: --no-progress-s must be >= 0", file=sys.stderr)
        return 2
    if args.aa and args.with_aa:
        print("error: pass either --aa or --with-aa", file=sys.stderr)
        return 2
    order = args.order
    if args.with_aa and order == "sides":
        order = "random"
    if order == "random" and args.seed is None:
        if args.with_aa and args.order == "sides":
            print(
                "error: --with-aa shuffles each trial block; pass --seed N, "
                "or --order interleave for a fixed order",
                file=sys.stderr,
            )
        else:
            print("error: --order random requires --seed", file=sys.stderr)
        return 2
    if order == "abba" and args.trials % 2:
        print(
            "error: --order abba needs an even --trials so each side splits into two equal blocks",
            file=sys.stderr,
        )
        return 2
    if order == "abba" and (args.aa or args.with_aa):
        print(
            "error: --order abba schedules parent then merge and does not apply to --aa or --with-aa",
            file=sys.stderr,
        )
        return 2
    if order == "interleave-seeded" and args.seed is None:
        print("error: --order interleave-seeded requires --seed", file=sys.stderr)
        return 2
    if args.rerun_from is not None:
        from obench.cell_columns import CellWriteError, assert_new_results_folder
        if not args.rerun_from.is_dir():
            print(f"error: --rerun-from is not a directory: {args.rerun_from}", file=sys.stderr)
            return 2
        try:
            assert_new_results_folder(args.rerun_from, args.out)
        except CellWriteError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if args.seed is not None and order not in {"random", "interleave", "abba", "interleave-seeded"}:
        print(
            "error: --seed applies to --order random, interleave, interleave-seeded, and abba",
            file=sys.stderr,
        )
        return 2
    if args.timeout_cap_s is not None:
        if args.timeout_cap_s < 1:
            print("error: --timeout-cap-s must be >= 1", file=sys.stderr)
            return 2
        CELL_TIMEOUT_CAP_S = args.timeout_cap_s
    EXEC_MODE = args.exec_mode
    DOCKER_IMAGE = (args.image or "").strip() or None
    if args.cell_meta:
        import socket
        machine = os.environ.get("OBENCH_MACHINE", "").strip() or socket.gethostname().split(".")[0]
        CELL_META = {"vm_type": os.environ.get("OBENCH_VM_TYPE"),
                     "cell_image": os.environ.get("OBENCH_CELL_IMAGE", "").strip() or None,
                     "runner_commit": resolve_runner_commit(args.runner_commit),
                     "machine": machine,
                     # GCE identity, set by the driver from the metadata server.
                     "vm_name": os.environ.get("OBENCH_VM_NAME", "").strip() or None,
                     "instance_id": os.environ.get("OBENCH_INSTANCE_ID", "").strip() or None,
                     "timeout_cap_s": CELL_TIMEOUT_CAP_S,
                     "running_dir": str((Path(args.out) / ".running").resolve())}
    try:
        prs = select_prs(parse_prs(args.prs), args.pr or None)
        fixtures = None
        if args.task_map is not None:
            mapping = load_task_map(args.task_map)
            prs, tasks = select_task_map(prs, mapping, args.task_map, explicit=bool(args.pr))
            if args.tasks:
                wanted = resolve_tasks(args.tasks)
                prs, tasks = restrict_mapped_tasks(
                    prs, tasks, wanted, explicit=bool(args.pr),
                )
            resolve_tasks([name for chosen in tasks.values() for name in chosen], args.tasks_dir)
            fixtures = {pr.pr: mapping[pr.pr].options for pr in prs}
        else:
            tasks = resolve_tasks(args.tasks or None, args.tasks_dir)
        tasks_dir = args.tasks_dir.resolve() if args.tasks_dir else _tasks_dir_from_discovery()
        if args.cache is not None:
            cache = args.cache
        elif any(pr.repo for pr in prs):
            cache = Path("results/harness-src")
        else:
            cache = Path("results/opencode-src")
        plan, launched, stopped = drive(
            prs, tasks, args.trials, args.out,
            jobs=args.jobs, model=args.model, timeout_s=args.timeout,
            cache=cache, max_cost_usd=spend_cap, dry_run=args.dry_run,
            tasks_dir=tasks_dir, model_route=args.model_route,
            transcripts_dir=args.transcripts_dir, aa=args.aa,
            fixtures=fixtures, order=order, seed=args.seed, with_aa=args.with_aa,
            no_progress_s=args.no_progress_s, omp_thinking=args.omp_thinking,
            vertex_model=args.vertex_model,
            require_model_match=args.require_model_match,
            rerun_from=args.rerun_from,
            cells=parse_cells(args.cells, prs) if args.cells else None,
            matched_config=args.matched_config,
            matched_effort=args.matched_effort,
        )
    except (PrListError, RunError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.dry_run:
        sys.stdout.write(plan)
        return 0
    print(f"launched {launched}")
    if stopped:
        print(stopped)
    return batch_exit_code(stopped)


if __name__ == "__main__":
    raise SystemExit(main())
