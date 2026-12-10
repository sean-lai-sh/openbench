# Ideation (SEA-110)

`ideation.py` and `patches.py`. Run per failed trial, after credit assignment.

## Allowed change surface: enforced by construction

A proposal is a patch, `{"schema": "openbench.reflection.patch/v1", "ops": [...]}`.
It may contain at most 8 ops from a **closed set**:

| Op | Fields | Changes |
|---|---|---|
| `system_append` | `text` | Appends to the system prompt |
| `system_replace` | `find`, `replace` | Replaces text in the system prompt |
| `tool_description` | `tool`, `description` | A tool's description |
| `tool_param_description` | `tool`, `param`, `description` | One parameter's description |

The recording proxy (`wire_proxy.WireProxy(patch=...)`) applies the patch to
every model request of the alternative's trials. It handles the Anthropic,
OpenAI-chat and Gemini wire formats, and logs per op whether anything changed
(`thinking_enforced.patch_log`, plus `patch_id` on the wire record).

**Out of surface, rejected by `validate_patch`:**
- unknown ops;
- extra keys on a patch or op, such as `file`, `diff` or `temperature`;
- task instructions, checkers or agent code;
- model, route or sampling changes;
- tool type or schema changes other than descriptions;
- message history.

Rejected proposals are stored with reasons and never run.

## Proposals (`ideation.jsonl`, `openbench.reflection.ideation/v1`)

`propose_drawn(run_dir, ideator)` is the driver. It asks the ideator **once
per drawn failure** (`credit_draw.json` picks of `IN` cells, in cell order
then `draw_order`). `EXCLUDED`, `NOT_LISTED`, and `NO_ROWS` cells are not
ideated. That one input contains Method A and Method B evidence together
(prompt `I2`). It is not one ideation per method. A re-ask is still that
same failure.

A single-method `propose(..., "A"|"B")` remains for a library check (prompt
`I1`) and does not require citations.

- The ideator (`IDEATOR_MODEL`, default `claude-opus-5-5` on Vertex, thinking
  set explicitly; **open**, configurable) gets the trial's task, model, trace,
  and the evidence items below.
- Method A contributes `A:failing_step` (pointer `trace#step=N`, or
  `credit_a.jsonl#<trial>#step=N`).
- Method B, when `status` is `ok`, contributes `B:window` and one `B:step:<n>`
  per labelled step (pointer `credit_b.jsonl#<trial>#step=<n>`). A short
  window is included as it is; `method_b_window_length` is that length.
- When Method B's `status` is `empty_window` (the failure is at step 1, so
  there is no prior step), the ideator input contains only Method A's
  evidence. The proposal row records `method_b_status: empty_window` and
  `ideator_evidence: ["A"]`. The B credit row is still listed in `credit_rows`.
  `empty_trace` and `judge_error` also contribute no B item; the row records
  that status.
- It must return **exactly 5** alternatives. A wrong count, any invalid patch,
  or a missing citation gets one re-ask with the reasons.
- Each alternative cites the evidence it uses: `citations` is a non-empty
  list of `{method: A|B|both, evidence: <id or [ids]>}`. `A` or `B` names one
  id of that method. `both` names one A id and one B id. The stored citation
  keeps the pointer. An alternative with no citation is `rejected`,
  `uncited: true`, and is not run.
- Each row records:
  - `prompt_version` (`I2` for a drawn failure, `I1` for a single-method call) and `ideator_model`;
  - `parent_trial_id`, `task`, `model`;
  - **`credit_method`** and `credit_rows` (pointers into `credit_a.jsonl` / `credit_b.jsonl`);
  - `ideator_evidence` (`["A", "B"]` or `["A"]`), `method_b_status`, `method_b_window_length`;
  - `citations` (each with `method`, `evidence`, and `pointer`) and `uncited`;
  - `rationale`, `patch` and `proposal_id` (a hash of the patch);
  - `status` (`accepted` or `rejected`), `rejection_reasons` and `complete_set`;
  - the raw ideator output and its usage.

## Evaluation: selection, then confirmation (`ideation_results.jsonl`)

Two stages (João Sedoc via Sean, SEA-110). `evaluate(run_dir, proposal, executor)` runs both.
The cell is evaluated when the fresh baseline's `set_aside` count is at most
`max_set_aside` (default **3**, about 10% of 30), the same cap as credit
assignment. `evaluate(..., max_set_aside=n)` overrides the default.

The selection baseline is the fresh baseline in `credit_baseline.json` (see
`CREDIT_ASSIGNMENT.md`), not the pilot `summary.jsonl` row. A cell with no
fresh baseline raises. There is no fallback. `summary_row_baseline` raises if
called.

1. **Selection.** The alternative runs **N = 30** trials on the parent's task
   and model, with its patch (`ideation/<proposal_id>/select/`). It is a
   **candidate** iff both it and the fresh baseline completed all N trials
   and it has **more passes** (`decide`: a bare beat, no significance gate).
   **1/30 vs 0/30 qualifies. A tie does not.**
2. **Confirmation (candidates only).** A **fresh** N-trial run of the
   alternative (`.../confirm/`) **and** a **new** N-trial baseline run with
   no patch (`.../confirm-baseline/`). Each arm has its own run id, so its
   trial ids are new. The confirmation baseline is that new run, not the
   selection baseline and not the pilot summary. OpenCode has no sampling
   seed: every trial is an independent sample. **`success`** iff the
   alternative beats the new baseline: full N on both sides, more passes.

   **`confirm`** chooses which candidates are confirmed. The default is
   `all`: every selection candidate, which is the behaviour above. `top`
   confirms `confirm_k` candidates per cell `(model, task)`. `confirm_k`
   defaults to 1. The pool is every accepted alternative of that cell's drawn
   failures (`credit_draw.json`, status `IN`), and the choice waits until
   each of those failures has a proposal row and every accepted proposal has
   a selection row. Until then the cell stays unconfirmed (`confirmed` null,
   `confirm_skipped` null). The ranking is most `selection_alt_passes`, then
   the earlier seeded pick (`draw_order`), then the lower `alternative_index`
   (the proposal's `index`), then `proposal_id`. Fisher p is not a tie-break:
   the cell shares one baseline, so the same pass count is the same p. A cell
   with fewer than `confirm_k` candidates confirms all of them. The others
   stay candidates, with `confirm_skipped` `not_top` and confirmation fields
   null. Each confirmed candidate gets its own fresh N-trial alternative and
   its own fresh N-trial baseline, keyed by `(parent_trial_id, proposal_id)`,
   including when two failures share a patch. Eight cells at `confirm_k` 1
   are eight confirmations. `confirm` and `confirm_k` are stored on every
   result row, and a `top` row records `draw_order`. `confirm_k` must be an
   integer >= 1. A value other than 1 is an error when `confirm` is `all`.
   Each confirmed candidate is written to `ideation_results.jsonl` as soon as
   its confirmation finishes. A later confirmation that raises leaves those
   rows in the file, and the confirmations after it do not start.

   An arm directory is `ideation/<proposal_id>/<label>`, with the parent trial
   id added only when one cell confirms the same patch more than once. Before
   the arm runs, an existing `plan.json` whose model, task, or `parent_trial_id`
   belongs to a different arm is an error. The directory is not overwritten. The
   same arm run again resumes. Selection of one patch on the same model and task
   stays one directory across that cell's failures, which is the `confirm_k` 1
   layout.

   Selection, confirmation, and confirmation-baseline arms fill with the same
   rule as `credit_baseline --retry-infra`: `runner.cell_fill`, called from
   `Runner.run(fill_set_aside=True)` inside `_arm`. Infrastructure slots,
   including `timeout`, are retried up to 3 times (new row, `retry_of` set,
   original kept). `provider_blocked` and `model_refused` rows are not
   replaced. While the arm's set-aside count stays at most `--max-set-aside`
   (default 3), a new trial index past N is added until `completed == N`.
   Those slots count toward the cell cap and toward `--max-usd`. A slot that
   exhausts its 3 re-runs, or a set-aside count above the cap, leaves the arm
   short of N completed, and `decide` refuses (`completed == N` on both
   sides; set-aside is not added into that count). A resume that sets
   `--max-usd` enforces that total on the seeded ledger and records it on
   `plan.json` and `status.json`. A resume whose per-cell map differs from
   `plan.json` is still refused.

```text
python3 -m obench.reflection.ideation --run <run dir> --fixture passes.json [--config ideation.json] [--confirm top|all] [--confirm-k K] [--max-usd D] [--max-usd-per-cell D] [--max-usd-per-cell-map JSON|path] [--workers N]
python3 -m obench.reflection.ideation --run <run dir> --live --opencode <bin/<sha>/opencode> [--n-trials 30] [--config ideation.json] [--confirm top|all] [--confirm-k K] [--max-usd D] [--max-usd-per-cell D] [--max-usd-per-cell-map JSON|path] [--workers N]
```

Exactly one of `--fixture` and `--live` is required. `--fixture` is the offline
pass table and does not start a provider. `--live` builds a `CellExecutor`,
the same executor `python3 -m obench.reflection.runner --cell` and
`credit_baseline --live` build (one container of the recorded image per trial,
pinned OpenCode, recording proxy), and passes it to `evaluate`. `--live` needs
`GOOGLE_CLOUD_PROJECT` and `--opencode`. `--estimates`, `--default-image`, and
`--use-image-tag` match `runner --cell`. Smoke compaction stays off, including
when `OBENCH_SMOKE_COMPACTION` is set. The ADC token is checked before the
first trial.

A 2-trial smoke is one accepted proposal and a 2-trial selection arm. Run it
in a copy of the run directory, not in the scored run. The copy contains the
parent `plan.json` (`evaluate` reads it), `credit_baseline.json`,
`credit_baseline/`, and an `ideation.jsonl` with exactly one accepted
proposal. Do not copy `ideation/` or any other accepted proposal. The CLI
evaluates every accepted proposal in that file. A 2-trial arm left in the
real run directory is resumed by the scored 30-trial run.

The per-cell cap counts the cell's 30-trial baseline, so
`--max-usd-per-cell` is that recorded baseline spend plus $6, not a flat 6.
$6 is 1.5× two trials at the Opus per-trial estimate ($2): the room for this
selection arm. Read the baseline spend from the trials under
`credit_baseline/`. Sum `cost_usd` once per `trial_id` for that cell in every
`trials.jsonl` there, including `credit_baseline/runs/` and
`credit_baseline/history/`. The manifest's `cost_usd` is the published
attempt only, and the pilot `trials.jsonl` at the run root is not counted.
This smoke does not pass `--use-image-tag`.

```text
python3 - <<'PY'
import json
from pathlib import Path
run = Path("<run dir>")
model, task = "<model>", "<task>"
seen = {}
for path in sorted((run / "credit_baseline").rglob("trials.jsonl")):
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        trial_id = row.get("trial_id")
        if not isinstance(trial_id, str) or trial_id in seen:
            continue
        if row.get("model") != model or row.get("task") != task:
            continue
        cost = row.get("cost_usd")
        seen[trial_id] = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else 0.0
baseline = round(sum(seen.values()), 6)
print(baseline)                 # recorded baseline spend
print(round(baseline + 6, 6))   # --max-usd-per-cell
PY
mkdir -p <smoke>
cp <run dir>/plan.json <run dir>/credit_baseline.json <smoke>/
cp -a <run dir>/credit_baseline <smoke>/credit_baseline
# <smoke>/ideation.jsonl: exactly one accepted proposal for this cell
python3 -m obench.reflection.ideation --run <smoke> --live --opencode <bin/<sha>/opencode> --n-trials 2 --max-usd-per-cell <baseline spend + 6>
```

`--max-usd` is the total for the whole experiment: baseline, selection, and
confirmation trials already under the run, plus this invocation.
`--max-usd-per-cell` maps onto `spend_cap_usd` / `evaluate(...,
spend_cap_usd=)`: the same check for one `(model, task)` cell, shared by that
cell's baseline and its selection and confirmation arms, including
`confirm=top` / `confirm_k`. Other cells continue. The total stops the
invocation. Both are optional and must be > 0 when set. Unset, scoring is
unchanged. The estimate used before each trial is `estimate_cost_usd` (the
same number `ideation_estimate` uses). The intended per-cell cap is 1.5× that
cell's estimate.

`--max-usd-per-cell-map` is `{"<model>/<task>": usd}` inline, or a path to a
JSON file of that object. A listed cell uses its own cap (`stopped_by_cap`,
`stop_reason` still `max_usd_per_cell`). Every cell being run needs its own
entry. A missing cell refuses the launch before any trial and names that
cell, even when `--max-usd-per-cell` is also set. The scalar does not cover
a cell the map omits. A key that matches no selected cell refuses the launch
before any trial. The cap is cumulative: selection, confirmation, and
confirmation-baseline arms of that cell share one total, including arms
already on disk, and it does not reset per arm or per process. `plan.json`
records each cell's effective cap and `cell_cap_scope`
`cumulative_select_and_confirm`, and keeps `max_usd_per_cell`. A resume whose
map differs from `plan.json` is refused. Omit the map and the scalar cap is
unchanged.

At startup the ledger reads every `trials.jsonl` under `credit_baseline/` and
`ideation/`. A trial id already in one of those files counts once. A later
append of that same id, or a second read after a restart, does not add it
again. The pilot `trials.jsonl` at the run root is not counted. In-flight
trials that have not written a row are reserved at their estimate. A row that
has landed counts at its recorded cost, not also as a reservation.

Before each trial the check is that total plus this trial's estimate. If that
would pass either cap, the trial does not start. In-flight trials still
finish and their rows stay. An arm that stops before N is `stopped_by_cap`
with `trials_completed` and `stop_reason` (`max_usd` or `max_usd_per_cell`,
and `stop_cell`). `decide` is not called on a partial arm. A partial
selection is unresolved: `candidate` is null, not false. A partial
confirmation leaves the candidate unconfirmed (`confirmed` null), not failed.
The printed summary's `stop_reason` is `max_usd` when the invocation stopped,
`max_usd_per_cell` when a cell stopped and the invocation did not, and null
when nothing stopped. Exit code is 0 either way.

`--workers N` (default 1) is `runner --workers` on each selection and
confirmation arm. Arms run one at a time. Within an arm, up to N trials run
at once, and their estimates are reserved so they cannot together pass a cap.
`workers` is recorded on `plan.json` and on every trial row. `evaluate`
refuses to run when N differs from the fresh baseline's recorded `workers`
for that cell. A baseline row that predates the field warns and is not
refused. The host lock is `~/.obench/arm.lock`. If another arm holds it, the
command refuses and does not wait. `plan.json` records `arm_lock`.

Each trial row has `host_load` (`start`, `end`, `cpus`). Rows also record
`runtime_measured_s`, `runtime_golden_s`, and `runtime_ratio` parsed from
checker output when the checker prints query-optimize's medians, and null
otherwise.

`--config` is an `IdeationConfig` JSON object (`{"confirm": "top", "confirm_k": 3}`
or `"all"`). `--confirm` and `--confirm-k` override the file. The default is
`confirm=all` and `confirm_k=1`. `evaluate(..., confirm="top"|"all", confirm_k=1)`
is the same setting. The command prints `confirm` and `confirm_k` with the run
counts.

Every arm runs through the SEA-107 runner in `fixed_tasks` mode: exactly the
parent's task (even a pool task), never a suite swap. Each arm, including the
confirmation baseline, reuses the fresh baseline's recorded image
(`recorded_image`: ref, id, and `image_matches_pin`) and runs with smoke
compaction off. A trial that reports a different image is refused. The image
is not re-pinned.

Every arm row records `code_commit`: the fresh baseline manifest, and the
selection, confirmation, and confirmation-baseline summaries. `evaluate`
refuses (raises, and does not write a result row) when any arm's
`code_commit` differs from the fresh baseline's `baseline_commit`. The fresh
baseline's own `code_commit` must equal `baseline_commit`.

**Columns, one row per evaluated proposal:**

| Stage | Columns |
|---|---|
| Selection | `selection_baseline_passes`, `selection_baseline_completed`, `selection_alt_passes`, `selection_alt_completed`, `selection_beats_baseline`, `selection_complete`, `selection_fisher_p`, `candidate`, `selection_spend_usd`, `selection_run_dir`, `selection_run_state`, `selection_code_commit` |
| Confirmation | `confirmation_baseline_passes`, `confirmation_baseline_completed`, `confirmation_alt_passes`, `confirmation_alt_completed`, `confirmation_beats_baseline`, `confirmation_complete`, `confirmation_fisher_p`, `confirmed`, `confirmation_spend_usd`, `confirmation_run_dirs`, `confirmation_run_states`, `confirmation_code_commit`, `confirmation_baseline_code_commit`. All null for non-candidates and for candidates skipped under `confirm=top`. |
| Outcome | `success` (= `confirmed`), `confirm` (`all` or `top`, on every row), `confirm_k` (on every row; default 1), `confirm_skipped` (`not_top` when a candidate in the cell was outside the confirmed set; otherwise null), `alternative_index`, `draw_order` (the seeded pick, set under `top`; null under `all`), `credit_method`, `parent_trial_id`, `task`, `model`, `n_trials`, `alpha`, `baseline_commit`, `code_commit`, `citations`, `uncited`. A cap stop adds `stopped_by_cap`, `trials_completed`, `stop_reason`, `stop_cell`. `candidate` and `alpha` are null when selection stopped early. `confirmed` and `success` are null when confirmation stopped early. `workers` and `host_load` stay on each trial row and on `plan.json` |

`alpha` is the value `evaluate` used. It is `1.0` on a scored row. `evaluate` has no
`alpha` parameter and refuses to write a scored row whose alpha is not 1.0.
A `stopped_by_cap` row is not scored: `alpha` is null and `decide` did not run.
`baseline_commit` is the fresh baseline's checkout.

`*_fisher_p` is the one-sided Fisher exact p for that stage, **reported only,
never a gate**. A higher pass count is a candidate even when that p is above
0.10. `decide(alpha=...)` can still apply a gate for a library check.
`evaluate` does not. A p-gated reading belongs only in a report, as a separate
sensitivity column computed from the recorded Fisher p. It does not change
`candidate`, `confirmed`, or `success`.

## Cost

`runner.ideation_estimate(executor, {model: failures}, n_alternatives=5,
n_trials=30, candidate_fraction=1.0, confirm="all", cells=None, confirm_k=1)`:
- selection costs `failures × 5 × 30` trials either way;
- `confirm=all` adds `failures × 5 × candidate_fraction × (30 + 30)` trials
  (every candidate: the fresh alternative plus the fresh baseline);
- `confirm=top` adds `cells × confirm_k × (30 + 30)` trials. `cells` is
  `{model: cell count}` and is required. `confirm_k` defaults to 1, so one
  cell is one confirmation, however many drawn failures it holds.
  `candidate_fraction` does not change that count.

The worst case for `confirm=all` (`candidate_fraction = 1`) is 3× the
selection cost. For example, one failure at Opus's provisional $2/trial costs
$300 to select and up to $600 more to confirm. Three failures in one cell at
`confirm=top` and `confirm_k` 1 still cost $900 to select and $120 to confirm
($1020). `confirm_k` 3 on that cell costs $360 to confirm. Eight cells at
`confirm_k` 1 are eight confirmations ($960 at $2/trial). The estimate records
`confirm`, `confirm_k`, and `cells`.
