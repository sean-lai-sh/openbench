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

`confirmed` is `yes`, `no`, or `unresolved` when `stopped_by_cap` is set.
Patch id is `proposal_id` (the patch hash). The duplicate-patch flag is `yes`
when that id is on more than one accepted proposal in `ideation.jsonl`.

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
the number of `confirmed: yes` rows divided by the number of Table 1 rows.
Unresolved cap stops stay in that denominator.

### Expected null count (provisional)

**Needs the Researcher's confirmation.** `CREDIT_ASSIGNMENT.md` and
`IDEATION.md` do not define a null count for confirmation.

Assumption, used only so the column is explicit and replaceable: under the
null that no alternative is real, a confirmation alternative and its new
confirmation baseline are i.i.d. `Binomial(n, p)` draws. A candidate confirms
only when the alternative has strictly more passes. For two i.i.d. discrete
random variables,

```text
q(n, p) = P(X > Y) = (1 - P(X = Y)) / 2
P(X = Y) = sum_{k=0}^{n} C(n, k)^2 p^{2k} (1-p)^{2(n-k)}
```

The plug-in `p` is the fresh baseline pass rate,
`passes / n_trials` from `credit_baseline.json` (the result row's
`selection_baseline_passes` and `n_trials` when the manifest has no row).
`n` is that `n_trials`. A baseline that did not finish `n` trials, or a
non-numeric rate, leaves `q` as `not available`.

- One candidate's null contribution is `q`.
- The headline expected null count is the sum of `q` over Table 1 rows.
- A cell's expected null count is `m * q`, where `m` is how many Table 1
  rows that cell has.
- A cell's null rate is `1 - (1 - q)^m`: the probability the cell has at
  least one confirmation if its `m` confirmation attempts are independent.
  That independence is part of what needs confirmation.
- The headline cell line always prints this null rate next to the observed
  `cells with >= 1 confirmation` count. The expected number of such cells
  is the sum of the per-cell null rates.

A fresh baseline with `passes <= 1` is reported as near `0/30`. The note
lists each Table 1 alternative's confirmation pass count (absolute), not a
rate. This threshold is also provisional.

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
