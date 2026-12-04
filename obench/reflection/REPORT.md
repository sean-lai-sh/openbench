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

`confirmed` is `yes` or `no` when the confirmation comparison finished, and
`unresolved` only when it did not. `stopped_by_cap` by itself is not enough:
an arm stopped by the cap is unresolved only when that confirmation did not
finish N on both arms (`confirmation_complete`, or both
`confirmation_alt_completed` and `confirmation_baseline_completed` equal
`n_trials`). A confirmation alternative that finished N and beat the baseline
stays `yes` even if the confirmation-baseline arm was stopped by the cap.
Unresolved rows are left out of the Wilson denominator and counted on their
own line.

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

Selection gain is selection passes minus the fresh baseline passes.
Confirmation gain is confirmation passes minus the new confirmation-baseline
passes.

Host load is the first trial's `host_load.start` and the last trial's
`host_load.end` on the confirmation alternative arm (else the selection arm),
plus `cpus`. It is not an average. The query-optimize runtime ratio is the
median of non-null `runtime_ratio` values on that same arm, and only then.

## Table 2 and the headline

Wilson intervals use `obench.stats.wilson_ci` (95%). The confirmed rate is
the number of `confirmed: yes` rows divided by the Table 1 rows that are
not `unresolved`. Unresolved rows are printed as a separate count.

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
