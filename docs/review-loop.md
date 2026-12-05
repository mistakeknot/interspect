# Review loop (weekly job)

Samples the BLOCK verdicts of one finished ISO week, has a judge on a different
lab label each finding, and reports bounds on the share of BLOCK receipts that
carried a confirmed warranted defect, plus backlog proposals per mechanism.
It files nothing and edits no policy: its output is a report that a person turns
into issues and pull requests.

## Steps

Each step reads and writes JSON files so a week replays byte for byte from its snapshot.

    scripts/review_loop/run.sh freeze --receipts DIR --week 2026-W40 --run-at 2026-10-25T00:00:00Z --out snap.json
    scripts/review_loop/run.sh sample --snapshot snap.json --out sample.json
    (judge each sampled PR: see review_loop/judge.py for the prompt and reply format)
    scripts/review_loop/run.sh aggregate --snapshot snap.json --sample sample.json --judgments j.json --report report.md --digest digest.txt

`freeze` refuses to run until 14 days after the week closes.

## Weekly driver

`run` does all of the above in one command and is what a timer calls:

    scripts/review_loop/run.sh run --receipts DIR --out-root DIR --clavain-root DIR \
        --decision-context FILE [--week 2026-W40] [--text-root DIR ...] [--no-calibration]

With no `--week` it takes the latest week whose 14-day horizon has elapsed. Output goes to
`OUT_ROOT/<week>/`: `population.json`, `sample.json`, `judgments-a.json` (Stage A, headline),
`judgments-b.json` (Stage B, comparison), `judgments-state.json` (resume state and the judge
log), `report.md` and `digest.txt`. The driver sends nothing; whatever runs it forwards the
digest.

- Judge: packaged `dispatch.sh --role validation --producer-identity <reviewer>`, so the seat
  lands on a different lab than the reviewer and the dispatch ledger records the real model and
  effort. Same-lab or unrecorded identities are declared in the report. The judge runs in an
  fresh empty scratch directory per call, read-only, and its prompt says the embedded text is data.
- Stage A sees the original head's diff, the PR description and the stored finding text. Stage B
  also sees the earlier Stage A labels and what landed. Every changed label is counted.
- Finding text comes from `--text-root` directories: review output files that name exactly one
  full head sha and contain a VERDICT line. A receipt with no text is not sent to a judge; it is
  unresolved with reason `text_unrecovered` and widens the upper bound. This is the fallback until
  receipts carry their findings.
- A second judge re-judges 5 text-recovered receipts, blind to the first judge; a fixed set of 10
  synthetic items with known outcomes (`calibration.json`, extended only by adding) is judged
  every run, and fewer than 8 matches is reported as drift.
- Quota: before every judge call the driver reads the account pool and pauses (exit 3) when no
  enabled account has headroom below 80% in every limit window, or the reading is unavailable or malformed
  (an account counts only when explicitly enabled and every window is a finite number in 0 to 1).
  Every finished judge call is kept, including Stage A of a PR whose Stage B was cut short, second-judge
  items and calibration items; rerun to resume. A second run on a week another run holds is refused.
- A judge reply that cannot be parsed or fails type checks leaves its receipts unresolved; it does not
  stop the week. Stage B never inherits Stage A's findings: a missing Stage B judgment is unresolved.
- A PR's rounds are batched per reviewer lab, so each batch has a judge on another lab than its own
  reviewer. If the receipt directory changed after the week was frozen, the report says so and keeps
  the frozen population.
- The judge seat can use tools in its own sandbox. Diffs and review text are untrusted input, so
  they are sanitised and size-capped, and the scratch directory holds nothing of value.

## Judge failures and recovery

Each dispatcher call writes a JSON row to the run's stderr and records it in
`judgments-state.json` under `log`. The row includes the dispatcher's exit code
and the failure class. The class comes from the matching dispatch receipt when
available, or from specific dispatcher diagnostics. Unrecognized failures are
`unknown`. A driver timeout has a null process exit code.

`stderr_tail` keeps up to 4096 bytes of recognized diagnostic markers. The
SHA-256 in `stderr_remainder_sha256` covers raw stderr lines that were omitted
or shortened. This keeps prefixed, truncated, and otherwise transformed prompt
echoes out of the log. SIGINT and SIGTERM stop the active dispatch process group
before the driver exits.

| Driver exit | Meaning |
| --- | --- |
| 3 | Paused by the account pool headroom check before a call |
| 4 | Dispatch failure after any allowed retry |
| 5 | Dispatcher reported `denied` or `quota`, or an earlier block still applies |

A refusal records the frozen input and selected routing-policy SHA-256 hashes.
A denied call remains blocked until one of those hashes changes. A quota block,
including a rate limit, also expires after 24 hours. While the block applies,
the driver reports `blocked since <date>: <class>` without calling the dispatcher.
New source receipts leave an already frozen week's hash in place. A `transient`
or `unknown` failure gets one retry after a recorded five-second wait. An
`oversize` failure stops immediately.

The state file is replaced atomically. A finished stage or calibration call and
its log row share a checkpoint. A dispatch that exits unsuccessfully leaves
its stage unfinished. If the process is killed before the checkpoint is
replaced, recovery starts from the last committed checkpoint.

Call rows carry `dispatch_id`, `attempt_id` from the matched ledger receipt,
`repository`, `pr_number`, `head_sha` and `receipt_path`. For a batch with
several receipts, `items` carries the anchors for each receipt and the
top-level fields carry values common to all items. Missing anchors are null.
The dispatcher also receives the judged PR's repository slug as the project,
its owner/repo as the repository, and its positive PR number. Unavailable
caller anchors are unset.

## Design

- A PR belongs to the week of its first review of any verdict. The frame is the
  PRs with at least one BLOCK inside the 14-day horizon. A PR is the sampling and
  analysis unit; its stratum is its first BLOCK's reviewer and producer.
- Budget 30 PRs; the whole frame is taken when it has 30 or fewer.
- Lower bound L = weighted confirmed / weighted sampled receipts (Hajek ratio).
  Upper bound U adds weighted unresolved receipts without a confirmed defect over
  the same denominator, so 0 <= L <= U <= 100%.
- The interval is a Rao-Wu rescaled bootstrap with finite-population correction,
  recomputing both bounds in each replicate. Under 8 sampled PRs only counts and
  bounds are printed.
- A backlog proposal needs 3 defects across 2 PRs for one mechanism, or one
  high-severity defect. A proposal whose change would relax a check is rejected.
- The report does not rank reviewer or author models.

## Tests

    pytest tests/review_loop
