"""Read-only markdown report for a finished reflection-loop run.

    python3 -m obench.reflection.report --run <run dir> [--out report.md]
    python3 -m obench.reflection.report --run <run dir> --pilot3-images pilot3-images.json --image-record image-packages.json

``--pilot3-images`` is a JSON object mapping an image ref to the pilot-3 local
id (``sha256:`` plus 64 hex digits), same shape as ``--frozen-images``. It is
only the comparison table. Omitted, those ids are ``not available``.
``--image-record`` is the path of the saved package lists (``dpkg-query -W``,
``pip freeze``) and resolved base digests. Omitted, that path is ``not available``.

A ``plan.json`` with no ``frozen_images`` (missing, null, or empty) prints
that the run had no frozen image set, so the digest check before decide
could only compare rows with each other. A frozen set prints the manifest
path, its sha256, and the image count. The rebuild disclosure is printed
only when that set is present or ``--pilot3-images`` or ``--image-record``
is given.

The report never writes inside the run directory. Missing inputs are the
words ``not available``. The null count is the Researcher's formula
(REPORT.md): q = P(X > Y) for i.i.d. binomial arms, summed over Table 1.

A fresh baseline with ``passes == n_trials`` and no ideation result rows is
no headroom. A cell that did run selection but had fewer than ``confirm_k``
arms beat that baseline is no candidate. Both kinds of slots count as
resolved not-confirmed in the headline and the Wilson denominator. They
stay out of the Holm family and the null sums: the cell has no Fisher p
and no q for those slots. The headline denominator is Table 1 plus those
slots, which is ``confirm_k`` times the drawn cells when ``credit_draw.json``
lists them.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path

from obench.reflection import ideation as idn
from obench.reflection import runner as rn
from obench.stats import wilson_ci

NA = "not available"
# Provisional edges of the binomial null. Near 0: passes <= 1. Near 30:
# passes >= n_trials - 1 (29 or 30 when n is 30). The estimate is not used there.
NEAR_EDGE_PASSES = 1
_B_UNUSABLE = frozenset({"empty_window", "empty_trace", "judge_error"})
_ARM_LABELS = ("confirm-baseline", "confirm", "select")


def holm(p_values: list[float | None]) -> list[float | None]:
    """Holm step-down adjusted p-values, capped at 1.

    Numeric inputs are the family. ``None`` stays ``None``. Ties keep the
    original order, matching ``p.adjust(..., method="holm")``.
    """
    indexed = [(i, p) for i, p in enumerate(p_values) if isinstance(p, (int, float)) and not isinstance(p, bool)]
    adjusted: list[float | None] = [None] * len(p_values)
    if not indexed:
        return adjusted
    m = len(indexed)
    ordered = sorted(indexed, key=lambda item: (item[1], item[0]))
    running = 0.0
    for rank, (idx, p) in enumerate(ordered, start=1):
        running = max(running, min(1.0, (m - rank + 1) * float(p)))
        adjusted[idx] = running
    return adjusted


def pair_tie_probability(n: int, p: float) -> float:
    """P(X = Y) for X, Y i.i.d. Binomial(n, p)."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"n must be a non-negative int, got {n!r}")
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0.0 <= float(p) <= 1.0:
        raise ValueError(f"p must be in [0, 1], got {p!r}")
    rate = float(p)
    other = 1.0 - rate
    total = 0.0
    for k in range(n + 1):
        total += math.comb(n, k) ** 2 * rate ** (2 * k) * other ** (2 * (n - k))
    return total


def null_confirm_probability(n: int, p: float) -> float:
    """P(X > Y) for X, Y i.i.d. Binomial(n, p). See REPORT.md."""
    return (1.0 - pair_tie_probability(n, p)) / 2.0


def _read_json(path: Path):
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _passes(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _cell_name(row: dict) -> str:
    model, task = row.get("model"), row.get("task")
    if isinstance(model, str) and isinstance(task, str) and model and task:
        return f"{model}/{task}"
    return NA


def _md(value) -> str:
    text = NA if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _fmt_float(value: float | None, digits: int = 4) -> str:
    if value is None:
        return NA
    return f"{value:.{digits}f}"


def _yes_no(value) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return NA


def _confirmation_finished(row: dict) -> bool:
    """True when both confirmation arms reached N, or ``confirmation_complete`` says so.

    ``stopped_by_cap`` is not this check. A cap flag can sit on a row whose
    comparison still finished.
    """
    if row.get("confirmation_complete") is True:
        return True
    n = _passes(row.get("n_trials"))
    if n is None:
        return False
    return _passes(row.get("confirmation_alt_completed")) == n and _passes(row.get("confirmation_baseline_completed")) == n


def _confirmed_text(row: dict) -> str:
    """``yes`` / ``no`` only when both confirmation arms finished N.

    If either arm stopped before N, the row is ``unresolved``. ``finished`` is
    both completion counts equal to ``n_trials``, or ``confirmation_complete``.
    A capped confirmation-baseline arm is unresolved even when the alternative
    finished N and ``confirmation_beats_baseline`` is true.
    """
    if not _confirmation_finished(row):
        return "unresolved"
    if row.get("confirmed") is True or row.get("confirmation_beats_baseline") is True:
        return "yes"
    if row.get("confirmed") is False or row.get("confirmation_beats_baseline") is False:
        return "no"
    alt_p = _passes(row.get("confirmation_alt_passes"))
    base_p = _passes(row.get("confirmation_baseline_passes"))
    if alt_p is not None and base_p is not None:
        return "yes" if alt_p > base_p else "no"
    return NA


def _gain(alt, base) -> str:
    left, right = _passes(alt), _passes(base)
    if left is None or right is None:
        return NA
    return f"{left - right:+d}"


def _rate_pair(passes, n) -> str:
    got, trials = _passes(passes), _passes(n)
    if got is None or trials is None:
        return NA
    return f"{got}/{trials}"


def is_confirmation_stage(row: dict) -> bool:
    """A result row that entered confirmation, including a cap stop there.

    ``confirm_skipped: not_top`` stays out. A selection cap stop has
    ``candidate`` null and stays out too.
    """
    if row.get("confirm_skipped") == idn.CONFIRM_SKIPPED_NOT_TOP:
        return False
    if row.get("confirmation_run_dirs"):
        return True
    if row.get("confirmed") is True or row.get("confirmed") is False:
        return True
    return bool(row.get("stopped_by_cap") and row.get("candidate") is True)


def _recorded_confirm_k(rows: list[dict]) -> int:
    """First valid ``confirm_k`` on these rows, else ``DEFAULT_CONFIRM_K`` (1).

    One cell's rows, or every result row when the run shares one k. An empty
    list falls back to the default.
    """
    for row in rows:
        k = row.get("confirm_k")
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            continue
        return k
    return idn.DEFAULT_CONFIRM_K


def _stranded_by_selection_cap(row: dict, capped: set[str]) -> bool:
    """A selection candidate whose confirmation never started because the cell capped.

    The result row stays ``candidate`` true. This does not mark ``not_top``.
    """
    if _cell_name(row) not in capped or row.get("candidate") is not True:
        return False
    if row.get("confirm_skipped") == idn.CONFIRM_SKIPPED_NOT_TOP:
        return False
    if row.get("confirmation_run_dirs"):
        return False
    if row.get("confirmed") is True or row.get("confirmed") is False:
        return False
    if row.get("stopped_by_cap"):
        return False
    return True


def _confirmation_rows(results: list[dict]) -> list[dict]:
    """Confirmation-stage rows, plus the top ``confirm_k`` a selection cap left unconfirmed.

    ``confirm=top`` returns before ``_confirm_top`` when selection hits the cap,
    so earlier candidates stay ``candidate`` true with confirmation fields null.
    Only the top ``confirm_k`` of those, ranked by ``ideation.top_candidates``,
    are unresolved with reason ``stopped_by_cap`` and stay in the denominator.
    The others stay out of Table 1, the same as ``not_top``. The ranking for a
    capped cell is provisional because the cell never finished selection. A
    selection cap has ``candidate`` null. A confirmation cap keeps ``candidate``
    true and is already a confirmation-stage row. The reason is report-only;
    the result row on disk is not changed.
    """
    capped: set[str] = set()
    for row in results:
        if row.get("stopped_by_cap") and row.get("candidate") is not True:
            name = _cell_name(row)
            if name != NA:
                capped.add(name)
    stranded: dict[str, list[dict]] = {}
    for row in results:
        if _stranded_by_selection_cap(row, capped):
            stranded.setdefault(_cell_name(row), []).append(row)
    chosen: set[int] = set()
    for group in stranded.values():
        for row in idn.top_candidates(group, _recorded_confirm_k(group)):
            chosen.add(id(row))
    rows: list[dict] = []
    for row in results:
        if is_confirmation_stage(row):
            rows.append(row)
        elif id(row) in chosen:
            rows.append({**row, "unresolved_reason": "stopped_by_cap"})
    return rows


def _confirmed_label(row: dict) -> str:
    """Confirmed cell. A selection cap's stranded candidates name the reason."""
    text = row["confirmed"]
    reason = row.get("unresolved_reason")
    if isinstance(reason, str) and reason:
        return f"{text} ({reason})"
    return text


def _draw_orders(run_dir: Path) -> dict[str, int]:
    doc = _read_json(run_dir / "credit_draw.json")
    orders: dict[str, int] = {}
    if not isinstance(doc, dict):
        return orders
    for rec in doc.values():
        if not isinstance(rec, dict):
            continue
        for pick in rec.get("picks") or []:
            if not isinstance(pick, dict):
                continue
            trial_id, order = pick.get("trial_id"), pick.get("draw_order")
            if isinstance(trial_id, str) and isinstance(order, int) and not isinstance(order, bool):
                orders[trial_id] = order
    return orders


def _resolved_draw_order(row: dict, orders: dict[str, int]) -> int | None:
    """Draw order on the result row, else the seeded pick in ``credit_draw.json``.

    ``confirm=all`` leaves ``draw_order`` null. Ranking and Table 1 both use
    this value, so a tie follows earlier draw, then lower index, then proposal id.
    """
    draw_order = row.get("draw_order")
    if isinstance(draw_order, int) and not isinstance(draw_order, bool):
        return draw_order
    parent = row.get("parent_trial_id")
    fallback = orders.get(parent) if isinstance(parent, str) else None
    if isinstance(fallback, int) and not isinstance(fallback, bool):
        return fallback
    return None


def _baselines(run_dir: Path) -> dict[str, dict]:
    doc = _read_json(run_dir / "credit_baseline.json")
    if not isinstance(doc, dict):
        return {}
    return {key: row for key, row in doc.items() if isinstance(row, dict)}


def _accepted_patch_counts(run_dir: Path) -> Counter:
    counts: Counter = Counter()
    for row in rn.read_rows(run_dir / "ideation.jsonl"):
        if row.get("status") != "accepted":
            continue
        proposal_id = row.get("proposal_id")
        if isinstance(proposal_id, str) and proposal_id:
            counts[proposal_id] += 1
    return counts


def _b_statuses(run_dir: Path) -> list[str] | None:
    path = run_dir / "credit_b.jsonl"
    if not path.is_file():
        return None
    return [str(row.get("status") or "") for row in rn.read_rows(path)]


def _agreement(run_dir: Path) -> dict:
    """Read an existing agreement table. Never write one.

    ``credit_b.jsonl`` has to be in the run. A missing file, an empty file,
    or a file whose every row is ``empty_window``, ``empty_trace``, or
    ``judge_error`` is ``not available`` even when ``credit_agreement.jsonl``
    is present. The report does not derive a tautological ``same_step``.
    """
    statuses = _b_statuses(run_dir)
    if statuses is None:
        return {
            "status": NA,
            "reason": "credit_b.jsonl is not in the run directory, so A/B agreement is not available.",
        }
    if not statuses or all(status in _B_UNUSABLE for status in statuses):
        detail = "empty_window" if statuses and all(status == "empty_window" for status in statuses) else "no usable Method B window"
        return {"status": NA, "reason": f"Method B rows are {detail}, so A/B agreement is not available."}
    path = run_dir / "credit_agreement.jsonl"
    if not path.is_file():
        return {"status": NA, "reason": "credit_agreement.jsonl is not in the run directory."}
    rows = rn.read_rows(path)
    if not rows:
        return {"status": NA, "reason": "credit_agreement.jsonl has no rows."}
    return {
        "status": "present",
        "rows": len(rows),
        "same_step": sum(1 for row in rows if row.get("same_step") is True),
        "probe_errors": sum(1 for row in rows if row.get("probe_error") is True),
        "earliest_near_error": sum(1 for row in rows if row.get("earliest_near_error_step") is not None),
        "reason": "Counts are the rows already in credit_agreement.jsonl.",
    }


def _corewars(run_dir: Path) -> dict:
    """Uncensored vs censored corewars, only from files already in this run.

    The pilot's 27/30 and 19/30 readings, and the separate uncensored 28/30
    archive, are not copied in from outside ``run_dir`` and are not recomputed.
    """
    if (run_dir / "relabel.csv").is_file():
        return {
            "status": NA,
            "reason": "relabel.csv is present, but uncensored vs censored pass rates are not recomputed.",
        }
    return {
        "status": NA,
        "reason": "No relabel.csv in this run directory. The pilot archive is not consulted.",
    }


def _ledger_cost(row: dict) -> float:
    cost = row.get("cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return 0.0
    return float(cost)


def _is_history(rel: Path) -> bool:
    parts = rel.parts
    return len(parts) >= 2 and parts[0] == "credit_baseline" and parts[1] == "history"


def _arm_kind(rel: Path) -> str:
    parts = rel.parts
    if len(parts) >= 2 and parts[0] == "credit_baseline" and parts[1] == "runs":
        return "baseline"
    if parts and parts[0] == "ideation":
        for label in _ARM_LABELS:
            if label in parts:
                return label
    return "other"


def _spend(run_dir: Path) -> dict:
    """Same trial-id rule as ``SpendLedger.seed_run``.

    History rows add to the spend total and to ``history_usd``. They are not
    scored arms. The run-root ``trials.jsonl`` is not opened for this total.
    """
    seen: set[str] = set()
    arms: dict[str, dict] = {}
    history_usd = 0.0
    history_trials = 0
    history_dir = run_dir / "credit_baseline" / "history"
    set_aside = 0
    infra = 0
    for name in ("credit_baseline", "ideation"):
        root = run_dir / name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("trials.jsonl")):
            rel = path.relative_to(run_dir)
            history = _is_history(rel)
            kind = "history" if history else _arm_kind(rel)
            key = rel.parent.as_posix()
            bucket = arms.setdefault(key, {"arm": key, "kind": kind, "trials": 0, "cost_usd": 0.0, "history": history})
            for row in rn.read_rows(path):
                trial_id = row.get("trial_id")
                if not isinstance(trial_id, str) or not trial_id or trial_id in seen:
                    continue
                seen.add(trial_id)
                amount = _ledger_cost(row)
                status = row.get("status")
                if status in rn.SET_ASIDE:
                    set_aside += 1
                elif status in rn.INFRA_STATUSES:
                    infra += 1
                if history:
                    history_usd += amount
                    history_trials += 1
                else:
                    bucket["trials"] += 1
                    bucket["cost_usd"] += amount
    scored = [row for row in arms.values() if not row["history"] and (row["trials"] or row["cost_usd"])]
    for row in scored:
        row["cost_usd"] = round(row["cost_usd"], 6)
    history_usd = round(history_usd, 6)
    total = round(sum(row["cost_usd"] for row in scored) + history_usd, 6)
    root = run_dir / "trials.jsonl"
    root_rows = len(rn.read_rows(root)) if root.is_file() else None
    return {
        "total_usd": total,
        "history_usd": history_usd if history_dir.is_dir() else None,
        "history_trials": history_trials if history_dir.is_dir() else None,
        "arms": sorted(scored, key=lambda row: (row["kind"], row["arm"])),
        "set_aside": set_aside,
        "infra": infra,
        "root_rows": root_rows,
        "arm_trial_ids": len(seen),
    }


def _cap_stops(baselines: dict[str, dict], results: list[dict]) -> int:
    stops = sum(1 for row in baselines.values() if row.get("stopped_by_cap"))
    stops += sum(1 for row in results if row.get("stopped_by_cap"))
    return stops


def _baseline_rate(baseline: dict | None, sample: dict | None) -> tuple[int | None, int | None]:
    if isinstance(baseline, dict) and not baseline.get("stopped_by_cap"):
        passes, n = _passes(baseline.get("passes")), _passes(baseline.get("n_trials"))
        completed = _passes(baseline.get("completed"))
        if passes is not None and n is not None and completed == n:
            return passes, n
        if passes is not None and n is not None and completed is None:
            return passes, n
    if isinstance(sample, dict):
        passes = _passes(sample.get("selection_baseline_passes"))
        n = _passes(sample.get("n_trials"))
        completed = _passes(sample.get("selection_baseline_completed"))
        if passes is not None and n is not None and (completed is None or completed == n):
            return passes, n
    return None, None


def _no_headroom_cells(baselines: dict[str, dict], results: list[dict] | None) -> list[dict]:
    """Cells whose fresh baseline left no room for an alternative to win.

    Selection is skipped for a cell that is in ``credit_baseline.json``,
    whose ``_baseline_rate`` is ``passes == n_trials`` with ``n_trials >= 1``
    (30/30, not 29/30), and that has no ``ideation_results.jsonl`` row at all.
    A cap stop returns no rate. So does a ``completed`` count that is present
    and not equal to ``n_trials``. A missing ``completed`` still counts, which
    is what ``_baseline_rate`` already does. Each such cell stands for the
    run's recorded ``confirm_k`` slots (``DEFAULT_CONFIRM_K`` when the run
    has no result rows). Those slots are resolved not-confirmed. They are
    not Holm hypotheses and they have no q, so the caller keeps them out of
    both of those sums.
    """
    result_cells = {_cell_name(row) for row in (results or []) if _cell_name(row) != NA}
    slots = _recorded_confirm_k(results or [])
    found = []
    for cell in sorted(baselines):
        if cell in result_cells:
            continue
        passes, n = _baseline_rate(baselines.get(cell), None)
        if passes is None or n is None or n < 1 or passes != n:
            continue
        found.append({
            "cell": cell,
            "baseline_passes": passes,
            "n_trials": n,
            "slots": slots,
            "reason": f"no headroom: fresh baseline {passes}/{n}, pilot-3 failure did not reproduce",
        })
    return found


def _draw_cell_name(key: str) -> str:
    """``model/task`` from a draw key. A ``@patch`` suffix is not a separate cell."""
    model, _, rest = key.partition("/")
    if not model or not rest:
        return key
    return f"{model}/{rest.split('@', 1)[0]}"


def _drawn_cell_names(run_dir: Path) -> list[str] | None:
    """Cells the draw marked ``IN``, or None when ``credit_draw.json`` is absent.

    That file is the selection plan. A missing file means the report cannot
    check the headline denominator, and it does not invent a cell count.
    ``EXCLUDED``, ``NOT_LISTED``, and ``NO_ROWS`` are not drawn cells.
    """
    doc = _read_json(run_dir / "credit_draw.json")
    if not isinstance(doc, dict):
        return None
    names: list[str] = []
    seen: set[str] = set()
    for key in sorted(doc):
        rec = doc[key]
        if not isinstance(key, str) or not isinstance(rec, dict) or rec.get("status") != "IN":
            continue
        name = _draw_cell_name(key)
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def _ideation_proposals(run_dir: Path) -> list[dict] | None:
    path = run_dir / "ideation.jsonl"
    if not path.is_file():
        return None
    return rn.read_rows(path)


def _selection_still_open(cell: str, rows: list[dict], proposals: list[dict] | None) -> bool:
    """True when this cell's selection has not finished.

    A shortfall is not "no candidate" until the arms that ran have been
    decided. A selection cap (``candidate`` null) stopped the pool early.
    An accepted proposal with no result row is still in progress. With no
    ``ideation.jsonl``, the result rows are the whole cell.
    """
    if any(row.get("stopped_by_cap") and row.get("candidate") is not True for row in rows):
        return True
    if proposals is None:
        return False
    model, _, task = cell.partition("/")
    have = {(row.get("parent_trial_id"), row.get("proposal_id")) for row in rows}
    for proposal in proposals:
        if proposal.get("status") != "accepted":
            continue
        if proposal.get("model") != model or proposal.get("task") != task:
            continue
        key = (proposal.get("parent_trial_id"), proposal.get("proposal_id"))
        if key not in have:
            return True
    return False


def _no_candidate_cells(results: list[dict] | None, proposals: list[dict] | None,
                        confirm_k: int) -> list[dict]:
    """Cells with selection rows and fewer than ``confirm_k`` candidates.

    A candidate is a result row with ``candidate`` true: the arm beat the
    fresh baseline. Each missing slot up to ``confirm_k`` is resolved
    not-confirmed. A cell with rows and zero such arms is missing every
    slot. A cell whose selection is still open is left out. These slots
    have no Fisher p and no q.
    """
    grouped: dict[str, list[dict]] = {}
    for row in results or []:
        name = _cell_name(row)
        if name == NA:
            continue
        grouped.setdefault(name, []).append(row)
    found = []
    for cell in sorted(grouped):
        rows = grouped[cell]
        if _selection_still_open(cell, rows, proposals):
            continue
        candidates = sum(1 for row in rows if row.get("candidate") is True)
        if candidates >= confirm_k:
            continue
        slots = confirm_k - candidates
        found.append({
            "cell": cell,
            "candidates": candidates,
            "confirm_k": confirm_k,
            "slots": slots,
            "reason": f"no candidate: fewer than {confirm_k} arms beat the fresh baseline",
        })
    return found


def _baseline_edge(passes: int | None, n: int | None) -> str | None:
    """Provisional edges where the binomial null is not used.

    Near 0 is ``passes <= 1``. Near 30 is ``passes >= n_trials - 1`` (29 or 30
    when N is 30). Both thresholds are provisional.
    """
    if passes is None or n is None or n < 1:
        return None
    if passes <= NEAR_EDGE_PASSES:
        return "near-0"
    if passes >= n - NEAR_EDGE_PASSES:
        return "near-30"
    return None


def _null_q(passes: int | None, n: int | None) -> float | None:
    if passes is None or n is None or n < 1 or passes < 0 or passes > n:
        return None
    return null_confirm_probability(n, passes / n)


def _arm_trials(run_dir: Path, row: dict) -> list[dict]:
    dirs = row.get("confirmation_run_dirs")
    rel = None
    if isinstance(dirs, list) and dirs:
        rel = dirs[0]
    elif isinstance(row.get("selection_run_dir"), str):
        rel = row["selection_run_dir"]
    if not isinstance(rel, str) or not rel:
        return []
    path = run_dir / rel / "trials.jsonl"
    if not path.is_file():
        return []
    return rn.read_rows(path)


def _host_load(trials: list[dict]) -> str:
    loads = [row.get("host_load") for row in trials if isinstance(row.get("host_load"), dict)]
    if not loads:
        return NA
    cpus = sorted({str(item.get("cpus")) for item in loads})
    start, end = loads[0].get("start"), loads[-1].get("end")
    return f"cpus={','.join(cpus)}; first start={start}; last end={end}"


def _runtime_ratio(task: str, trials: list[dict]) -> str:
    if task != "query-optimize":
        return NA
    values = [_number(row.get("runtime_ratio")) for row in trials]
    values = [value for value in values if value is not None]
    if not values:
        return NA
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
    return f"{median:.4f} (median of {len(values)})"


def _metadata(run_dir: Path, row: dict, baseline: dict | None) -> dict:
    image = baseline.get("image") if isinstance(baseline, dict) else None
    image_id = image.get("id") if isinstance(image, dict) else None
    matches = baseline.get("image_matches_pin") if isinstance(baseline, dict) and "image_matches_pin" in baseline else None
    if matches is True:
        matches_text = "true"
    elif matches is False:
        matches_text = "false"
    elif isinstance(baseline, dict) and "image_matches_pin" in baseline:
        matches_text = "null"
    else:
        matches_text = NA
    workers = baseline.get("workers") if isinstance(baseline, dict) else None
    if isinstance(workers, bool) or not isinstance(workers, int):
        workers_text = NA
    else:
        workers_text = str(workers)
    commit = row.get("baseline_commit") or row.get("code_commit")
    if not isinstance(commit, str) or not commit:
        commit = baseline.get("baseline_commit") if isinstance(baseline, dict) else None
    trials = _arm_trials(run_dir, row)
    return {
        "commit": commit if isinstance(commit, str) and commit else NA,
        "image_id": image_id if isinstance(image_id, str) and image_id else NA,
        "image_matches_pin": matches_text,
        "workers": workers_text,
        "host_load": _host_load(trials),
        "runtime_ratio": _runtime_ratio(str(row.get("task") or ""), trials),
    }


def _new_image_ids(run_dir: Path) -> dict[str, str]:
    """Local ids this run froze or actually ran. Pilot-3 ids are not read here."""
    found: dict[str, str] = {}
    frozen = False
    for plan_path in sorted(run_dir.rglob("plan.json")):
        plan = _read_json(plan_path)
        record = plan.get("frozen_images") if isinstance(plan, dict) else None
        images = record.get("images") if isinstance(record, dict) else None
        if not isinstance(images, dict):
            continue
        frozen = True
        for ref, rec in images.items():
            image_id = rec.get("id") if isinstance(rec, dict) else None
            if isinstance(ref, str) and isinstance(image_id, str) and image_id:
                found[ref] = image_id
    if frozen:
        return dict(sorted(found.items()))
    for root_name in ("credit_baseline", "ideation"):
        root = run_dir / root_name
        if not root.is_dir():
            continue
        for trials in sorted(root.rglob("trials.jsonl")):
            for row in rn.read_rows(trials):
                ref = row.get("image_ref")
                digest = row.get("image_digest")
                if not isinstance(digest, str) or not digest:
                    digest = row.get("image_id")
                if isinstance(ref, str) and ref and isinstance(digest, str) and digest:
                    found.setdefault(ref, digest)
    manifest = _read_json(run_dir / "credit_baseline.json")
    if isinstance(manifest, dict):
        for row in manifest.values():
            image = row.get("image") if isinstance(row, dict) and isinstance(row.get("image"), dict) else None
            if not image:
                continue
            ref, image_id = image.get("ref"), image.get("id")
            if isinstance(ref, str) and ref and isinstance(image_id, str) and image_id:
                found.setdefault(ref, image_id)
    return dict(sorted(found.items()))


def _frozen_image_sets(run_dir: Path) -> list[dict]:
    """Distinct non-empty ``plan.json`` ``frozen_images`` records.

    Missing, null, and empty records (no image map) are omitted. Each item
    is the manifest path, its sha256, and the image count.
    """
    found: list[dict] = []
    seen: set[tuple] = set()
    for plan_path in sorted(run_dir.rglob("plan.json")):
        plan = _read_json(plan_path)
        record = plan.get("frozen_images") if isinstance(plan, dict) else None
        if not isinstance(record, dict) or not record:
            continue
        images = record.get("images")
        if not isinstance(images, dict) or not images:
            continue
        path = record.get("path")
        sha = record.get("sha256")
        item = {
            "path": path if isinstance(path, str) and path else None,
            "sha256": sha if isinstance(sha, str) and sha else None,
            "count": len(images),
        }
        key = (item["path"], item["sha256"], item["count"])
        if key in seen:
            continue
        seen.add(key)
        found.append(item)
    return found


def _excluded_pairs(results: list[dict] | None) -> list[dict]:
    pairs = []
    for row in results or []:
        reason = row.get("exclude_reason")
        if not isinstance(reason, str) or not reason:
            continue
        proposal = row.get("proposal_id")
        stage = row.get("exclude_stage")
        pairs.append({
            "cell": _cell_name(row),
            "proposal_id": proposal if isinstance(proposal, str) and proposal else NA,
            "stage": stage if isinstance(stage, str) and stage else NA,
            "reason": reason,
        })
    return pairs


def assemble(run_dir: Path, pilot3_images: dict | None = None, image_record: str | None = None) -> dict:
    """Structured report. Reads the run directory and writes nothing."""
    run_dir = Path(run_dir)
    results = rn.read_rows(run_dir / "ideation_results.jsonl") if (run_dir / "ideation_results.jsonl").is_file() else None
    baselines = _baselines(run_dir)
    confirm_k = _recorded_confirm_k(results or [])
    no_headroom_cells = _no_headroom_cells(baselines, results)
    no_headroom_names = {item["cell"] for item in no_headroom_cells}
    no_headroom = sum(item["slots"] for item in no_headroom_cells)
    no_candidate_cells = _no_candidate_cells(results, _ideation_proposals(run_dir), confirm_k)
    no_candidate_names = {item["cell"] for item in no_candidate_cells}
    no_candidate = sum(item["slots"] for item in no_candidate_cells)
    orders = _draw_orders(run_dir)
    patch_counts = _accepted_patch_counts(run_dir)
    stage = _confirmation_rows(results or [])
    by_cell: dict[str, list[dict]] = {}
    for row in stage:
        by_cell.setdefault(_cell_name(row), []).append(row)
    for rows in by_cell.values():
        # Recover draw_order before sorting. confirm=all leaves it null, and
        # _candidate_rank would otherwise break the tie on index or proposal id.
        rows.sort(key=lambda row: idn._candidate_rank(
            {**row, "draw_order": _resolved_draw_order(row, orders)}))

    fisher = [_number(row.get("confirmation_fisher_p")) for row in stage]
    holm_all = holm(fisher)
    position = {id(row): i for i, row in enumerate(stage)}
    table1 = []
    for cell, rows in by_cell.items():
        local = holm([_number(row.get("confirmation_fisher_p")) for row in rows])
        for rank, row in enumerate(rows, start=1):
            idx = position[id(row)]
            parent = row.get("parent_trial_id")
            draw_order = _resolved_draw_order(row, orders)
            proposal_id = row.get("proposal_id") if isinstance(row.get("proposal_id"), str) else None
            duplicate = None
            if proposal_id and patch_counts:
                duplicate = patch_counts[proposal_id] > 1
            elif proposal_id:
                duplicate = sum(1 for item in stage if item.get("proposal_id") == proposal_id) > 1
            n = row.get("n_trials")
            meta = _metadata(run_dir, row, baselines.get(cell))
            table1.append({
                "cell": cell,
                "parent_trial_id": parent if isinstance(parent, str) else NA,
                "proposal_id": proposal_id or NA,
                "patch_id": proposal_id or NA,
                "duplicate_patch": _yes_no(duplicate) if duplicate is not None else NA,
                "rank": rank,
                "draw_order": draw_order if isinstance(draw_order, int) and not isinstance(draw_order, bool) else NA,
                "selection": _rate_pair(row.get("selection_alt_passes"), n),
                "fresh_baseline": _rate_pair(row.get("selection_baseline_passes"), n),
                "confirmation": _rate_pair(row.get("confirmation_alt_passes"), n),
                "confirmation_baseline": _rate_pair(row.get("confirmation_baseline_passes"), n),
                "candidate": _yes_no(row.get("candidate")) if "candidate" in row else NA,
                "confirmed": _confirmed_text(row),
                "unresolved_reason": row.get("unresolved_reason"),
                "fisher_p": _fmt_float(_number(row.get("confirmation_fisher_p")), 6),
                "holm_within_cell": _fmt_float(local[rank - 1], 6),
                "holm_across": _fmt_float(holm_all[idx], 6),
                "selection_gain": _gain(row.get("selection_alt_passes"), row.get("selection_baseline_passes")),
                "confirmation_gain": _gain(row.get("confirmation_alt_passes"), row.get("confirmation_baseline_passes")),
                **meta,
                "_fisher": _number(row.get("confirmation_fisher_p")),
                "_selection_baseline_passes": _passes(row.get("selection_baseline_passes")),
                "_confirmation_passes": _passes(row.get("confirmation_alt_passes")),
                "_n": _passes(n),
            })
    table1.sort(key=lambda item: (item["cell"], item["rank"] if isinstance(item["rank"], int) else 10**9))

    cell_names = sorted(set(baselines) | set(by_cell) | {
        _cell_name(row) for row in (results or []) if _cell_name(row) != NA
    })
    # Group table1 by cell for nulls. Also keep result samples for fallback p.
    sample_by_cell: dict[str, dict] = {}
    for row in results or []:
        sample_by_cell.setdefault(_cell_name(row), row)
    cells = []
    for cell in cell_names:
        rows = [item for item in table1 if item["cell"] == cell]
        confirmed_n = sum(1 for item in rows if item["confirmed"] == "yes")
        any_unresolved = any(item["confirmed"] == "unresolved" for item in rows)
        if confirmed_n:
            any_confirmed = "yes"
        elif any_unresolved:
            any_confirmed = "unresolved"
        elif cell in no_headroom_names:
            any_confirmed = "no (no headroom)"
        elif cell in no_candidate_names:
            any_confirmed = "no (no candidate)"
        elif rows:
            any_confirmed = "no"
        else:
            any_confirmed = "no" if cell in baselines or cell in sample_by_cell else NA
        patches = {item["patch_id"] for item in rows if item["patch_id"] != NA}
        passes, n = _baseline_rate(baselines.get(cell), sample_by_cell.get(cell))
        q = _null_q(passes, n)
        m = len(rows)
        extreme = _baseline_edge(passes, n)
        # Near 0/30 or 29-30/30: do not plug this p-hat into q. Absolute passes
        # are reported instead. Other cells keep the Researcher's estimate.
        # A cell whose every slot is a no-candidate shortfall has no Table 1
        # row and no q, so it is not a zero term in the cell-level mean.
        if extreme or q is None or (cell in no_candidate_names and m == 0):
            expected, null_rate, q_used = None, None, None
        else:
            expected = m * q
            null_rate = 1.0 - (1.0 - q) ** m
            q_used = q
        baseline_row = baselines.get(cell) if isinstance(baselines.get(cell), dict) else {}
        cells.append({
            "cell": cell,
            "any_confirmed": any_confirmed,
            "number_confirmed": confirmed_n,
            "unique_patches": len(patches),
            "duplicate_patches": "yes" if rows and len(patches) < len(rows) else ("no" if rows else NA),
            "expected_null_count": expected,
            "null_rate": null_rate,
            "baseline_passes": passes,
            "n_trials": n,
            "extreme": extreme,
            "absolute_passes": [item["_confirmation_passes"] for item in rows],
            "q": q_used,
            "m": m,
            "infra_retries": _passes(baseline_row.get("infra_retries")) if "infra_retries" in baseline_row else None,
            "top_up_slots": _passes(baseline_row.get("top_up_slots")) if "top_up_slots" in baseline_row else None,
        })

    confirmed = sum(1 for item in table1 if item["confirmed"] == "yes")
    unresolved = sum(1 for item in table1 if item["confirmed"] == "unresolved")
    family = len(table1)
    # Wilson denominator is resolved confirmation rows plus no-headroom and
    # no-candidate slots. Those slots are resolved not-confirmed. Unresolved
    # rows stay out. Holm stays `family`: neither kind of slot has a Fisher p.
    wilson_n = family - unresolved + no_headroom + no_candidate
    drawn_cells = _drawn_cell_names(run_dir)
    denominator = family + no_headroom + no_candidate
    denominator_warning = None
    if drawn_cells is not None:
        expected_slots = confirm_k * len(drawn_cells)
        if denominator != expected_slots:
            slot_word = "slot" if denominator == 1 else "slots"
            cell_word = "cell" if len(drawn_cells) == 1 else "cells"
            denominator_warning = (
                f"Denominator check: {denominator} {slot_word}, confirm_k {confirm_k} "
                f"times {len(drawn_cells)} drawn {cell_word} is {expected_slots}."
            )
    skipped = None if results is None else sum(
        1 for row in results if row.get("confirm_skipped") == idn.CONFIRM_SKIPPED_NOT_TOP)
    if wilson_n:
        low, high = wilson_ci(confirmed, wilson_n)
    else:
        low, high = (None, None)
    # Sum q only over Table 1 rows whose cell is not on a near-0 or near-30 baseline.
    # No-headroom and no-candidate slots are not terms: they have no Fisher row and no q.
    q_of = {cell["cell"]: cell["q"] for cell in cells}
    extreme_cells = {cell["cell"] for cell in cells if cell["extreme"]}
    estimated_rows = [item for item in table1 if q_of.get(item["cell"]) is not None]
    missing_q = [item for item in table1 if item["cell"] not in extreme_cells and q_of.get(item["cell"]) is None]
    expected_null = None
    if table1 and not missing_q and estimated_rows:
        expected_null = sum(q_of[item["cell"]] for item in estimated_rows)
    missing_cell = any(cell["m"] and not cell["extreme"] and cell["q"] is None for cell in cells)
    rated = [cell for cell in cells if cell["null_rate"] is not None]
    if missing_cell or not rated:
        cell_null_expected = None
        cell_null_rate = None
    else:
        cell_null_expected = sum(cell["null_rate"] for cell in rated)
        cell_null_rate = cell_null_expected / len(rated)
    cells_hit = sum(1 for cell in cells if cell["number_confirmed"] >= 1)
    spend = _spend(run_dir)
    recorded_set_aside = []
    for row in baselines.values():
        if "set_aside" in row and _passes(row.get("set_aside")) is not None:
            recorded_set_aside.append(row["set_aside"])
    return {
        "run_dir": str(run_dir),
        "results_present": results is not None,
        "confirmed": confirmed,
        "confirmation_candidates": family,
        "confirm_skipped_not_top": skipped,
        "unresolved": unresolved,
        "no_headroom": no_headroom,
        "no_headroom_cells": no_headroom_cells,
        "no_candidate": no_candidate,
        "no_candidate_cells": no_candidate_cells,
        "drawn_cells": drawn_cells,
        "denominator_warning": denominator_warning,
        "wilson_n": wilson_n,
        "wilson": (low, high),
        "expected_null_count": expected_null,
        "cells_with_confirmation": cells_hit,
        "cell_count": len(cells),
        "cell_null_expected": cell_null_expected,
        "cell_null_rate": cell_null_rate,
        "table1": table1,
        "cells": cells,
        "agreement": _agreement(run_dir),
        "corewars": _corewars(run_dir),
        "spend": spend,
        "cap_stops": _cap_stops(baselines, results or []),
        "recorded_set_aside": None if not baselines else sum(recorded_set_aside) if len(recorded_set_aside) == len(baselines) else None,
        # Table 1 only. No-headroom and no-candidate slots have no Fisher p.
        "holm_family": family,
        "pilot3_images": pilot3_images,
        "new_images": _new_image_ids(run_dir),
        "frozen_images": _frozen_image_sets(run_dir),
        "image_record": image_record,
        "excluded_pairs": _excluded_pairs(results),
    }


def _table(headers: list[str], rows: list[list]) -> str:
    head = "| " + " | ".join(headers) + " |"
    rule = "| " + " | ".join("---" for _ in headers) + " |"
    body = ["| " + " | ".join(_md(cell) for cell in row) + " |" for row in rows]
    return "\n".join([head, rule, *body]) if body else "\n".join([head, rule, "| " + " | ".join(NA for _ in headers) + " |"])


def render(doc: dict) -> str:
    """Markdown for an ``assemble`` document."""
    confirmed = doc["confirmed"]
    slots = doc["confirmation_candidates"]
    no_headroom = doc["no_headroom"]
    no_headroom_cells = doc["no_headroom_cells"]
    no_candidate = doc["no_candidate"]
    no_candidate_cells = doc["no_candidate_cells"]
    wilson_n = doc["wilson_n"]
    # Both shortfall counts at zero keep the previous sentence, including a missing results file.
    extra = no_headroom + no_candidate
    if doc["results_present"] or extra:
        rate = f"{confirmed} confirmed out of {slots + extra}"
    else:
        rate = NA
    if doc["wilson"][0] is None:
        wilson = NA
    else:
        wilson = f"[{doc['wilson'][0]:.4f}, {doc['wilson'][1]:.4f}]"
    expected = _fmt_float(doc["expected_null_count"])
    skipped = doc["confirm_skipped_not_top"]
    skipped_text = NA if skipped is None else str(skipped)
    cell_n = doc["cell_count"]
    cell_hit = doc["cells_with_confirmation"]
    cell_line = NA if not doc["results_present"] and not cell_n else f"{cell_hit} out of {cell_n}"
    cell_null = _fmt_float(doc["cell_null_rate"])
    cell_null_count = _fmt_float(doc["cell_null_expected"])
    headroom_clause = f", no headroom {no_headroom}" if no_headroom else ""
    candidate_clause = f", no candidate {no_candidate}" if no_candidate else ""
    if no_headroom and no_candidate:
        wilson_scope = "computed over resolved confirmation rows, no-headroom slots, and no-candidate slots"
    elif no_headroom:
        wilson_scope = "computed over resolved confirmation rows and no-headroom slots"
    elif no_candidate:
        wilson_scope = "computed over resolved confirmation rows and no-candidate slots"
    else:
        wilson_scope = "computed over resolved rows only"
    headline = (
        f"Confirmed candidates: {rate}, unresolved {doc['unresolved']}{headroom_clause}{candidate_clause}. "
        f"Wilson 95% CI {wilson} ({wilson_scope}, n={wilson_n}). "
        f"Expected null count: {expected}."
    )
    lines = [
        "# Reflection loop report",
        "",
        f"Run: `{doc['run_dir']}`",
        "",
        "Read-only. This file is not part of the run data.",
        "",
        "## Headline",
        "",
        headline,
        "",
    ]
    if no_headroom_cells:
        for item in no_headroom_cells:
            lines.append(f"{item['cell']}: {item['reason']}")
        lines.append("")
    if no_candidate_cells:
        for item in no_candidate_cells:
            lines.append(f"{item['cell']}: {item['reason']}")
        lines.append("")
    if no_headroom_cells or no_candidate_cells:
        lines.append(
            "These slots are resolved not-confirmed. They are in the Wilson denominator "
            "and in the cells-with-at-least-one denominator. They are not in the Holm family "
            "and not in the expected-null sums: the cell has no Fisher p and no q."
        )
        lines.append("")
    if doc.get("denominator_warning"):
        lines.append(doc["denominator_warning"])
        lines.append("")
    lines.extend([
        f"confirm_skipped: not_top: {skipped_text}",
        "",
        f"Cells with >=1 confirmation: {cell_line}. Null rate: {cell_null}. Expected null count: {cell_null_count}.",
        "",
        "Null count is the Researcher's formula (see below). Two caveats: the confirmation "
        "arms are a fresh sample, independent of selection; the k candidates in a cell are "
        "treated as independent unless the cell's Table 1 rows share a patch.",
        "",
    ])
    lines.extend(_image_section(doc))
    lines.extend([
        "## Table 1. Confirmation-stage candidates",
        "",
        "One row per candidate that entered confirmation. Patch id is `proposal_id`, the "
        "content hash from `patches.patch_id`. Holm p is sensitivity only and does not change confirmed.",
        "",
        f"Holm family size: {doc['holm_family']}.",
        "",
    ])
    if any(row.get("unresolved_reason") == "stopped_by_cap" for row in doc["table1"]):
        lines.extend([
            "The ranking for a capped cell is provisional because the cell never finished selection.",
            "",
        ])
    headers = [
        "cell", "parent trial id", "proposal id", "patch id", "duplicate patch", "rank", "draw order",
        "selection passes", "fresh baseline passes", "confirmation passes", "confirmation-baseline passes",
        "candidate", "confirmed", "Fisher p", "Holm p within cell", "Holm p across",
        "selection gain", "confirmation gain", "commit", "image id", "image_matches_pin", "workers",
        "host_load", "query-optimize runtime ratio",
    ]
    body = [[
        row["cell"], row["parent_trial_id"], row["proposal_id"], row["patch_id"], row["duplicate_patch"],
        row["rank"], row["draw_order"], row["selection"], row["fresh_baseline"], row["confirmation"],
        row["confirmation_baseline"], row["candidate"], _confirmed_label(row), row["fisher_p"],
        row["holm_within_cell"], row["holm_across"], row["selection_gain"], row["confirmation_gain"],
        row["commit"], row["image_id"], row["image_matches_pin"], row["workers"], row["host_load"],
        row["runtime_ratio"],
    ] for row in doc["table1"]]
    lines.append(_table(headers, body) if body else NA)
    lines.extend(["", "## Table 2. Cells", ""])
    cell_headers = [
        "cell", "any candidate confirmed", "number confirmed", "unique patches", "duplicate patches",
        "expected null count", "null rate", "infra retries", "top-up slots",
    ]
    cell_body = [[
        cell["cell"], cell["any_confirmed"], cell["number_confirmed"], cell["unique_patches"],
        cell["duplicate_patches"],
        _fmt_float(cell["expected_null_count"]), _fmt_float(cell["null_rate"]),
        NA if cell.get("infra_retries") is None else str(cell["infra_retries"]),
        NA if cell.get("top_up_slots") is None else str(cell["top_up_slots"]),
    ] for cell in doc["cells"]]
    lines.append(_table(cell_headers, cell_body) if cell_body else NA)
    lines.extend(["", "### Baseline near 0/30 or near 30/30", ""])
    near = [cell for cell in doc["cells"] if cell["extreme"]]
    lines.append(
        f"Provisional thresholds: fresh baseline passes <= {NEAR_EDGE_PASSES} (near 0), "
        f"or passes >= n_trials - {NEAR_EDGE_PASSES} (near 30: 29 or 30 when N is 30). "
        "The null estimate is not used on these cells. The note is each alternative's "
        "absolute confirmation pass count."
    )
    lines.append("")
    if not near:
        lines.append("none")
    else:
        for cell in near:
            shown = []
            for value in cell["absolute_passes"]:
                shown.append(NA if value is None else str(value))
            base = NA if cell["baseline_passes"] is None else f"{cell['baseline_passes']}/{cell['n_trials']}"
            lines.append(
                f"- {cell['cell']} ({cell['extreme']}): fresh baseline {base}; "
                f"confirmation passes: {', '.join(shown) or NA}"
            )
    lines.append("")
    lines.extend(["## Table 3. Agreement and limits", "", "### Method A vs Method B", ""])
    agreement = doc["agreement"]
    if agreement["status"] == NA:
        lines.append(NA)
        lines.append("")
        lines.append(agreement["reason"])
    else:
        lines.append(_table(
            ["rows", "same_step", "probe_errors", "earliest_near_error"],
            [[agreement["rows"], agreement["same_step"], agreement["probe_errors"], agreement["earliest_near_error"]]],
        ))
        lines.append("")
        lines.append(agreement["reason"])
    lines.extend(["", "### Corewars uncensored vs censored", "", doc["corewars"]["status"], ""])
    lines.append(doc["corewars"]["reason"])
    lines.append("")
    lines.extend(["### Limits", ""])
    spend = doc["spend"]
    set_aside_recorded = NA if doc["recorded_set_aside"] is None else str(doc["recorded_set_aside"])
    root_rows = NA if spend["root_rows"] is None else str(spend["root_rows"])
    history = NA if spend["history_usd"] is None else f"{spend['history_usd']:.6f} ({spend['history_trials']} trial ids)"
    lines.append(f"Set-aside trials (unique ids under credit_baseline/ and ideation/, including history/): {spend['set_aside']}.")
    lines.append("")
    lines.append(f"Infrastructure trials (same walk): {spend['infra']}.")
    lines.append("")
    lines.append(f"Fresh-baseline set_aside sum (credit_baseline.json): {set_aside_recorded}.")
    lines.append("")
    lines.append("Infra retries and set-aside top-up slots are per fresh baseline "
                 "(credit_baseline.json), in Table 2. Passes count completed rows only.")
    lines.append("")
    lines.append(f"Cap stops (stopped_by_cap on baseline rows and ideation results): {doc['cap_stops']}.")
    lines.append("")
    lines.append(f"Run-root trials.jsonl rows excluded from spend: {root_rows}.")
    lines.append("")
    lines.append(f"Spend total (each trial id once): {spend['total_usd']:.6f}.")
    lines.append("")
    lines.append(f"credit_baseline/history/ (spend only, not a scored arm): {history}.")
    lines.append("")
    lines.append("### Cost per arm")
    lines.append("")
    lines.append("Each trial id is charged to the first trials.jsonl in ledger order. History is omitted here.")
    lines.append("")
    arm_rows = [[row["arm"], row["kind"], row["trials"], f"{row['cost_usd']:.6f}"] for row in spend["arms"]]
    lines.append(_table(["arm", "kind", "trials", "cost_usd"], arm_rows) if arm_rows else NA)
    lines.extend([
        "",
        "## Null formula",
        "",
        "This is the Researcher's formula. The null is that the alternative is no better than "
        "the baseline: both arms have the same pass probability p. p-hat for a cell is the "
        "fresh baseline passes divided by n_trials (30 in the scored plan).",
        "",
        "q(p) = P(X > Y) for X and Y independent Binomial(n, p). Ties do not count. "
        "That is (1 - P(X = Y)) / 2, with "
        "P(X = Y) = sum_k C(n, k)^2 p^(2k) (1-p)^(2(n-k)).",
        "",
        "Expected null count across the confirmation slots is the sum of q(p-hat) over Table 1 "
        "rows, each slot using its cell's p-hat. One cell with k confirmation slots has null "
        "probability of at least one confirmation 1 - (1 - q)^k. The headline null rate is the "
        "mean of those cell probabilities. The headline expected cell count is their sum.",
        "",
        "Caveats. Confirmation is a fresh sample, independent of selection. The k candidates "
        "in a cell are treated as independent only when they are not duplicate patches. "
        "`proposal_id` is the content hash `patch_id` from `patches.py`; Table 2 flags a cell "
        "when its Table 1 rows have fewer unique patch ids than rows. Cells with a fresh "
        "baseline near 0 (passes <= 1) or near 30 (passes >= n_trials - 1) do not use q; "
        "the report gives the alternative's absolute confirmation pass count instead. "
        "Those two thresholds are provisional.",
        "",
    ])
    return "\n".join(lines)


def _frozen_set_line(item: dict) -> str:
    path = item.get("path") if isinstance(item.get("path"), str) and item.get("path") else NA
    sha = item.get("sha256") if isinstance(item.get("sha256"), str) and item.get("sha256") else NA
    count = item.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        count_text, noun = NA, "images"
    else:
        count_text, noun = str(count), "image" if count == 1 else "images"
    return f"Frozen image set: manifest path `{path}`, sha256 `{sha}`, {count_text} {noun}."


def _image_section(doc: dict) -> list[str]:
    """Frozen-set status, the rebuild disclosure when it applies, pilot-3 ids, and excluded pairs."""
    lines = ["## Images", ""]
    frozen = doc.get("frozen_images") if isinstance(doc.get("frozen_images"), list) else []
    if frozen:
        for item in frozen:
            lines.append(_frozen_set_line(item))
    else:
        lines.append(
            "This run had no frozen image set, so the digest check before decide "
            "could only compare rows with each other."
        )
    lines.append("")
    if frozen or doc.get("pilot3_images") is not None or doc.get("image_record") is not None:
        record = doc.get("image_record")
        record_text = f"`{record}`" if isinstance(record, str) and record else NA
        lines.extend([
            "Images were rebuilt on the new project with unpinned apt-get/pip installs and base images "
            "pulled by tag. Installed package lists (dpkg-query -W, pip freeze) and resolved base digests "
            f"are saved alongside the image digest record: {record_text}.",
            "",
        ])
    pilot3 = doc.get("pilot3_images")
    new = doc.get("new_images") if isinstance(doc.get("new_images"), dict) else {}
    if pilot3 is None and not new:
        lines.append(f"Pilot-3 image ids: {NA}.")
        lines.append("")
    else:
        refs = sorted(set(new) | (set(pilot3) if isinstance(pilot3, dict) else set()))
        body = []
        for ref in refs:
            if isinstance(pilot3, dict):
                old = pilot3.get(ref)
                old_text = old if isinstance(old, str) and old else NA
            else:
                old_text = NA
            body.append([ref, old_text, new.get(ref) or NA])
        lines.append(_table(["image", "pilot-3 id", "new id"], body))
        lines.append("")
    lines.extend(["## Excluded pairs", ""])
    pairs = doc.get("excluded_pairs") or []
    if not pairs:
        lines.append("none")
    else:
        lines.append(_table(
            ["cell", "proposal id", "stage", "reason"],
            [[row["cell"], row["proposal_id"], row["stage"], row["reason"]] for row in pairs],
        ))
    lines.append("")
    return lines


def _out_inside_run(run_dir: Path, out: Path) -> bool:
    run_resolved = run_dir.resolve()
    out_resolved = out.resolve()
    return out_resolved == run_resolved or run_resolved in out_resolved.parents


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only reflection-loop report (markdown)")
    parser.add_argument("--run", type=Path, required=True, help="finished run directory (not modified)")
    parser.add_argument("--out", type=Path, help="write the markdown here (default: stdout). Refused inside --run")
    parser.add_argument("--pilot3-images", type=Path, default=None,
                        help="JSON object mapping image ref to the pilot-3 local id (sha256: + 64 hex). "
                             "Comparison table only; never a pin. Omitted: pilot-3 ids are not available.")
    parser.add_argument("--image-record", type=Path, default=None,
                        help="Path of the saved package lists (dpkg-query -W, pip freeze) and resolved base "
                             "digests. Omitted: the report prints not available.")
    args = parser.parse_args(argv)
    run_dir = args.run
    if not run_dir.is_dir():
        raise SystemExit(f"run directory does not exist: {run_dir}")
    if args.out is not None and _out_inside_run(run_dir, args.out):
        raise SystemExit(f"refusing to write {args.out} inside the run directory")
    pilot3 = None
    if args.pilot3_images is not None:
        from obench.reflection.runner import load_frozen_images
        pilot3 = load_frozen_images(args.pilot3_images, kind="pilot-3 image manifest")["ids"]
    record = str(args.image_record) if args.image_record is not None else None
    text = render(assemble(run_dir, pilot3_images=pilot3, image_record=record))
    if args.out is None:
        print(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(json.dumps({"out": str(args.out), "bytes": len(text.encode("utf-8"))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
