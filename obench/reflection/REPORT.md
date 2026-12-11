# Reflection-loop report

Read-only. The report reads a finished run directory and writes markdown.
It does not modify trials, manifests, or credit tables.

```text
python3 -m obench.reflection.report --run <run dir> [--out report.md]
```

`--out` is refused when it sits inside the run directory. Omit it to print
the report on stdout.

Missing inputs are the words `not available`. The report does not fill them
in from another run, and it does not call `credit_agreement` (that command
writes `credit_agreement.jsonl`).

## Table 1

One row per confirmation-stage candidate: a result row that was sent to
confirmation (`confirm_skipped` is not `not_top`, and the row has a
confirmation outcome, confirmation arm, or a cap stop while it was still a
selection candidate). That is up to `confirm_k` per cell (3 in the SEA-110
top-3 plan, 24 across 8 cells).

`confirmed` is `yes` or `no` only when the confirmation finished: both arms
reached N, or `confirmation_complete` is true. If either confirmation arm
stopped before N, the row is `unresolved`, including when the alternative
finished N and `confirmation_beats_baseline` is true but the
confirmation-baseline arm was capped. The headline counts every Table 1 slot
(`confirmed out of` that count) and prints the unresolved count beside it.
The Wilson interval uses resolved rows only and says so.

Patch id is `proposal_id`, the content hash `patch_id` from `patches.py`.
The duplicate-patch flag on a Table 1 row is `yes` when that id is on more
than one accepted proposal in `ideation.jsonl`. Table 2 flags a cell when
its Table 1 rows contain fewer unique patch ids than rows.

Rank is 1..k inside the cell, using the selection ordering in
`ideation._candidate_rank` (more selection passes, then earlier draw order,
then lower alternative index, then proposal id). Fisher p is not part of
the rank.

Sensitivity p-values are the recorded confirmation Fisher p. Holm p is the
step-down adjustment (Holm 1979, the same rule as `p.adjust(..., "holm")`):
sort p ascending, multiply the i-th by `(m - i + 1)`, take the cumulative
maximum from the smallest, and cap at 1. Ties keep input order. "Within
cell" uses that cell's confirmation-stage p-values. "Across" uses every
confirmation-stage p-value in the report (24 when every top-3 slot ran).
No-headroom slots and no-candidate slots are not in that family: those
slots have no Fisher p, and the report does not invent one. Holm family
size stays the Table 1 row count.

Selection gain is selection passes minus the fresh baseline passes.
Confirmation gain is confirmation passes minus the new confirmation-baseline
passes.

Host load is the first trial's `host_load.start` and the last trial's
`host_load.end` on the confirmation alternative arm (else the selection arm),
plus `cpus`. It is not an average. The query-optimize runtime ratio is the
median of non-null `runtime_ratio` values on that same arm, and only then.

## Table 2 and the headline

Wilson intervals use `obench.stats.wilson_ci` (95%) over resolved Table 1
rows (not `unresolved`), plus no-headroom slots and no-candidate slots.
The headline fraction is Table 1 rows plus those slots. Unresolved is
printed beside it. A zero no-headroom count omits that clause, and a zero
no-candidate count omits that clause. When both are zero the headline
matches a run that has neither shortfall.

That fraction is the drawn-cell plan: `confirm_k` slots for each cell the
draw marked `IN` (`credit_draw.json`). Eight drawn cells at `confirm_k` 3
are 24. The report does not hardcode 24. When the draw file is present and
the fraction is not `confirm_k` times the number of `IN` cells, the headline
prints a denominator check and does not change the fraction to force a
match. A missing draw file skips the check.

### No headroom

A cell counts as no headroom when all three hold:

- it has a row in `credit_baseline.json`
- `_baseline_rate` reports `passes == n_trials` with `n_trials >= 1`
  (30/30 when N is 30, not 29/30). A cap stop returns no rate. So does a
  `completed` count that is present and not equal to `n_trials`. A missing
  `completed` still counts, matching `_baseline_rate`.
- `ideation_results.jsonl` has no row for that cell

Selection did not run, so there is no confirmation row. The cell's slots
still count as resolved not-confirmed. The reason is that the pilot-3
failure did not reproduce: the fresh baseline already passed every trial.
Slots are the run's recorded `confirm_k`, read with `_recorded_confirm_k`
over every result row (3 on the top-3 plan). With no result rows anywhere,
that falls back to `DEFAULT_CONFIRM_K` (1).

Each such cell is one `no_headroom_cells` entry: `cell`, `baseline_passes`,
`n_trials`, `slots`, and `reason`. `no_headroom` is the sum of `slots`.
The reason text is `no headroom: fresh baseline 30/30, pilot-3 failure did
not reproduce`, with that cell's passes and N. The headline prints one line
per cell, separate from the unresolved count. Table 2 sets `any candidate
confirmed` to `no (no headroom)`.

These slots are resolved not-confirmed. That split is deliberate:

- Included in the Wilson denominator (`wilson_n`). They do not increase the
  confirmed numerator. When the count is non-zero, the Wilson note says the
  interval is over resolved confirmation rows and no-headroom slots.
- Included in the cells-with->=1 denominator. The cell is a Table 2 row, and
  `number confirmed` stays 0, so it does not increase the numerator.
- Excluded from the Holm family. There is no Fisher p, and none is invented.
- Excluded from the expected-null sums. There is no q. The slots are not
  entered as q = 0, which would shrink the expected null, and a missing q
  on this cell does not blank the sum over cells that have one. A
  `passes == n` baseline is also inside the provisional near-30 band, so
  the binomial estimate would not be used for that p-hat anyway.

A 29/30 cell with no result rows is not in this set. It stays `no` in
Table 2 and adds no slots. A 30/30 cell that has any ideation result row,
including a `not_top` row only, is not no headroom. If that cell's
candidates are still fewer than `confirm_k`, the shortfall is no candidate
instead.

### No candidate

A cell counts as no candidate when it has ideation result rows, selection
for the cell has finished, and fewer than `confirm_k` of those rows have
`candidate` true (the arm beat the fresh baseline). Each missing slot up
to `confirm_k` is resolved not-confirmed. A cell with rows and zero such
arms is missing every slot. The reason is `no candidate: fewer than 3 arms
beat the fresh baseline`, with the run's `confirm_k` in place of 3.

`no_candidate_cells` entries are `cell`, `candidates`, `confirm_k`,
`slots`, and `reason`. `no_candidate` is the sum of `slots`. The headline
prints one line per cell. Table 2 sets `any candidate confirmed` to
`no (no candidate)` when the cell has that shortfall, nothing was
confirmed, and no confirmation row is unresolved. A confirmed yes stays
`yes`. An unresolved confirmation stays `unresolved`.

Selection is not finished, and the shortfall is not counted, when a row is
a selection cap (`stopped_by_cap` with `candidate` null) or `ideation.jsonl`
still has an accepted proposal for the cell with no result row. With no
`ideation.jsonl`, the result rows are the whole cell.

These slots use the same split as no headroom:

- Included in the Wilson denominator and in the cells-with->=1 denominator.
- Excluded from the Holm family and from the expected-null sums. A cell
  whose every slot is this shortfall has no Table 1 row, so it is not
  entered as q = 0. A cell that also has Table 1 rows contributes q only
  for those rows.

### Expected null count

This is the Researcher's formula. The null is that the alternative is no
better than the baseline, so both arms have the same pass probability `p`.
p-hat for a cell is the fresh baseline's `passes / n_trials` (30 on the
scored plan), from `credit_baseline.json`, or from the result row's
`selection_baseline_passes` and `n_trials` when the manifest has no row.

```text
q(p) = P(X > Y), X and Y independent Binomial(n, p); ties do not count
     = (1 - P(X = Y)) / 2
P(X = Y) = sum_{k=0}^{n} C(n, k)^2 p^{2k} (1-p)^{2(n-k)}
```

- The expected null count across the confirmation slots is the sum of
  `q(p-hat)` over Table 1 rows. Each slot uses its cell's p-hat.
  No-headroom slots and no-candidate slots are not terms in this sum:
  those slots have no q.
- A cell with `k` confirmation slots (`k` <= 3) has null probability of at
  least one confirmation `1 - (1 - q)^k`. That is the Table 2 null rate.
- The headline prints both the mean of those cell rates and their sum (the
  expected number of cells with at least one confirmation).

Two caveats. Confirmation is a fresh sample, independent of selection. The
`k` candidates in a cell are treated as independent unless they are duplicate
patches. `proposal_id` is the content hash `patch_id` from `patches.py`.
Table 2 sets `duplicate patches` to `yes` when unique patch ids are fewer
than the cell's Table 1 rows.

A fresh baseline near 0 (`passes <= 1`) or near 30 (`passes >= n_trials - 1`,
so 29 or 30 when N is 30) does not use this estimate. The report gives each
alternative's absolute confirmation pass count instead. Both thresholds are
provisional. A baseline that did not finish `n` trials, or a non-numeric
rate, leaves `q` as `not available`.

## Table 3

Method A vs Method B is read from `credit_agreement.jsonl` when that file is
already in the run and at least one Method B row has status `ok`. When
`credit_b.jsonl` is missing, or every Method B status is `empty_window`,
`empty_trace`, or `judge_error`, the section is `not available`. The report
does not derive `same_step` itself. On an `empty_window` draw that column
would only repeat the shared locator.

Corewars uncensored vs censored is `not available` unless the run directory
itself contains `relabel.csv`. This report does not import the pilot archive
or recompute the 27/30 and 19/30 readings.

Set-aside and infrastructure counts, and cost per arm, use the spend-ledger
walk: every `trials.jsonl` under `credit_baseline/` and `ideation/`, in the
ledger's order (`credit_baseline` then `ideation`, each `rglob` sorted). A
trial id counts once, at the cost on the first file. The run-root
`trials.jsonl` is not read for these totals. Rows under
`credit_baseline/history/` count in the spend total only. They are not listed
as scored arms. Set-aside statuses are `provider_blocked` and
`model_refused`. Every other non-settled runner status is infrastructure.
Cap stops are `stopped_by_cap` on fresh-baseline rows and on ideation result
rows.
