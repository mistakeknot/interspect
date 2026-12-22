"""Deterministic threshold evaluator that emits PR-text-only proposals.

Nothing here applies itself, mutates routing policy, edits checklists, or calls a model.
Every proposal explicitly sets `auto_apply = False` and renders draft PR title + body text.
"""

from __future__ import annotations

import statistics
from typing import Any

from .census import MIN_RANK_N

PRODUCER_REJECT_RATE_THRESHOLD = 0.40
PRODUCER_REJECT_DELTA_OVER_MEDIAN = 0.10
PRODUCER_MIN_WORK_ITEMS = 5

FIX_ROUNDS_PER_BLOCKED_THRESHOLD = 2.0

ESCAPED_DEFECT_COUNT_THRESHOLD = 2
ESCAPED_DEFECT_RATE_THRESHOLD = 0.05

REVIEWER_HIGH_BLOCK_THRESHOLD = 0.60
REVIEWER_HIGH_BLOCK_DELTA_OVER_MEDIAN = 0.20
REVIEWER_LOW_BLOCK_THRESHOLD = 0.05

TELEMETRY_UNKNOWN_RATE_THRESHOLD = 0.15


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _pct(v: float | None) -> str:
    return "null" if v is None else f"{v * 100:.1f}%"


def generate_proposals(
    census: dict[str, Any],
    *,
    min_rank_n: int = MIN_RANK_N,
) -> list[dict[str, Any]]:
    """Evaluate census metrics against action thresholds and emit PR-only proposals."""
    proposals: list[dict[str, Any]] = []
    totals = census.get("totals") or {}
    producers = census.get("by_producer_model") or []
    reviewers = census.get("by_reviewer_model") or []

    # Eligible producer reject rates for fleet median comparison
    elig_prod_rates = [
        r["reject_rate"]
        for r in producers
        if r.get("producer_model") is not None
        and (r.get("known_verdicts_n") or 0) >= min_rank_n
        and r.get("reject_rate") is not None
    ]
    prod_median = _median(elig_prod_rates)

    # 1. High producer reject rate -> routing / pre-review checklist PR proposal
    for r in producers:
        model = r.get("producer_model")
        n = r.get("known_verdicts_n") or 0
        w_n = r.get("work_items_n") or 0
        rate = r.get("reject_rate")
        if model is None or n < min_rank_n or w_n < PRODUCER_MIN_WORK_ITEMS or rate is None:
            continue
        above_median = (
            len(elig_prod_rates) < 2
            or prod_median is None
            or (rate - prod_median) >= PRODUCER_REJECT_DELTA_OVER_MEDIAN
        )
        if rate >= PRODUCER_REJECT_RATE_THRESHOLD and above_median:
            pr_title = f"chore(routing): add pre-review checklist / lower routine tier for {model}"
            pr_body = "\n".join([
                "## Summary",
                f"Read-only defect census flagged producer model `{model}` above the reject-rate threshold.",
                "",
                "## Evidence (read-only census)",
                f"- Reject rate: {_pct(rate)} (n={n} real verdict-bearing reviews; BLOCK={r['verdicts']['BLOCK']}, PASS={r['verdicts']['PASS']}, PASS_WITH_NOTES={r['verdicts']['PASS_WITH_NOTES']})",
                f"- First-round-only reject rate: {_pct(r.get('first_round_reject_rate'))} (n={r.get('first_round_n', 0)} attributed work items)",
                f"- Fleet eligible producer median: {_pct(prod_median)} (threshold >= {_pct(PRODUCER_REJECT_RATE_THRESHOLD)} and >= +{_pct(PRODUCER_REJECT_DELTA_OVER_MEDIAN)} vs median)",
                f"- Distinct work items: {w_n}; blocked items: {r['blocked_work_items_n']}; mean fix rounds/blocked item: {r['mean_fix_rounds_per_blocked_item']}",
                f"- Verdict-less dispatches reported separately: {r.get('verdictless_dispatches_n', 0)}",
                "- Caveat: unadjusted for task difficulty or repeat rounds on the same work item.",
                "",
                "## Proposed Change (manual review required)",
                "- Add a mandatory pre-review self-verification checklist for this producer tier, or narrow its routine-execution routing scope.",
                "- Do not weaken or skip independent review gates.",
                "- Rollback: revert this PR commit.",
            ])
            proposals.append({
                "proposal_id": f"routing-producer-reject-{model}",
                "trigger_rule": "producer_high_reject_rate",
                "target_type": "routing",
                "subject_model": model,
                "sample_size": n,
                "observed_metric": rate,
                "threshold": PRODUCER_REJECT_RATE_THRESHOLD,
                "auto_apply": False,
                "pr_title": pr_title,
                "pr_body_markdown": pr_body,
            })

    # 2. High fix-round churn -> fix-escalation / reproduction-test checklist PR proposal
    for r in producers:
        model = r.get("producer_model")
        bn = r.get("blocked_work_items_n") or 0
        mfr = r.get("mean_fix_rounds_per_blocked_item")
        if model is None or bn < min_rank_n or mfr is None:
            continue
        if mfr >= FIX_ROUNDS_PER_BLOCKED_THRESHOLD:
            pr_title = f"chore(checklist): require failing-test reproduction before re-review for {model}"
            pr_body = "\n".join([
                "## Summary",
                f"Producer `{model}` averages {mfr:.2f} fix rounds per blocked work item (n={bn} blocked items; threshold >= {FIX_ROUNDS_PER_BLOCKED_THRESHOLD:.1f}).",
                "",
                "## Evidence (read-only census)",
                f"- Blocked work items: {bn}; total subsequent review rounds: {r['total_fix_rounds']}",
                f"- Reject rate: {_pct(r['reject_rate'])} (n={r['known_verdicts_n']})",
                "",
                "## Proposed Change (manual review required)",
                "- Require a reproducing test for every blocking finding before submitting the next review round.",
                "- Escalate to a stronger author tier after 2 consecutive rejected rounds on the same defect class.",
                "- Rollback: revert this PR commit.",
            ])
            proposals.append({
                "proposal_id": f"checklist-fix-churn-{model}",
                "trigger_rule": "producer_high_fix_rounds",
                "target_type": "checklist",
                "subject_model": model,
                "sample_size": bn,
                "observed_metric": mfr,
                "threshold": FIX_ROUNDS_PER_BLOCKED_THRESHOLD,
                "auto_apply": False,
                "pr_title": pr_title,
                "pr_body_markdown": pr_body,
            })

    # 3. Escaped defects -> review checklist / invariant gate PR proposal
    for r in producers:
        model = r.get("producer_model")
        esc = r.get("escaped_defects") or 0
        mn = r.get("merged_items_n")
        erate = r.get("escaped_defect_rate")
        if model is None:
            continue
        has_eligible_denom = mn is not None and mn >= min_rank_n and erate is not None
        rate_tripped = has_eligible_denom and erate >= ESCAPED_DEFECT_RATE_THRESHOLD
        count_tripped = (not has_eligible_denom) and esc >= ESCAPED_DEFECT_COUNT_THRESHOLD
        if rate_tripped or count_tripped:
            cls = r["escaped_by_class"]
            focus = (
                "integration/invariant test checks (semantic-drift escapes)"
                if cls["semantic-drift"] >= cls["operational-slip"] and cls["semantic-drift"] > 0
                else "pre-merge smoke/lint verification (operational-slip or unclassified escapes)"
            )
            pr_title = f"chore(checklist): tighten pre-merge verification after escaped defects ({model})"
            pr_body = "\n".join([
                "## Summary",
                f"Recorded {esc} post-merge escaped defect(s) attributed to producer `{model}`.",
                "",
                "## Evidence (read-only census)",
                f"- Escaped defects: {esc} (operational-slip={cls['operational-slip']}, semantic-drift={cls['semantic-drift']}, null={cls['null']})",
                f"- Escaped defect rate: {_pct(erate)} (n={mn or 0} merged items)",
                f"- Follow-up fixes: {r['followup_fixes']}",
                "",
                "## Proposed Change (manual review required)",
                f"- Add targeted {focus} to the review checklist and merge gate.",
                "- Strengthening check only; never relaxes or waives existing gates.",
                "- Rollback: revert this PR commit.",
            ])
            proposals.append({
                "proposal_id": f"checklist-escaped-defects-{model}",
                "trigger_rule": "producer_escaped_defects",
                "target_type": "checklist",
                "subject_model": model,
                "sample_size": mn if rate_tripped else esc,
                "observed_metric": erate if rate_tripped else float(esc),
                "threshold": ESCAPED_DEFECT_RATE_THRESHOLD if rate_tripped else float(ESCAPED_DEFECT_COUNT_THRESHOLD),
                "auto_apply": False,
                "pr_title": pr_title,
                "pr_body_markdown": pr_body,
            })

    # 4. Reviewer calibration outliers (over-blocking or low-block with escapes)
    elig_rev_rates = [
        r["reject_rate"]
        for r in reviewers
        if r.get("reviewer_model") is not None
        and (r.get("known_verdicts_n") or 0) >= min_rank_n
        and r.get("reject_rate") is not None
    ]
    rev_median = _median(elig_rev_rates)

    for r in reviewers:
        model = r.get("reviewer_model")
        n = r.get("known_verdicts_n") or 0
        rate = r.get("reject_rate")
        esc = r.get("escaped_defects") or 0
        if model is None or n < min_rank_n or rate is None:
            continue
        if (
            rate >= REVIEWER_HIGH_BLOCK_THRESHOLD
            and (len(elig_rev_rates) < 2 or rev_median is None or (rate - rev_median) >= REVIEWER_HIGH_BLOCK_DELTA_OVER_MEDIAN)
        ):
            pr_title = f"chore(review-checklist): audit high block rate rubric for reviewer {model}"
            pr_body = "\n".join([
                "## Summary",
                f"Reviewer `{model}` blocks {_pct(rate)} of reviews (n={n}; peer median {_pct(rev_median)}).",
                "",
                "## Evidence (read-only census)",
                f"- Verdicts: BLOCK={r['verdicts']['BLOCK']}, PASS={r['verdicts']['PASS']}, PASS_WITH_NOTES={r['verdicts']['PASS_WITH_NOTES']} (verdict-less dispatches: {r.get('verdictless_dispatches_n', 0)})",
                f"- Threshold: >= {_pct(REVIEWER_HIGH_BLOCK_THRESHOLD)} and >= +{_pct(REVIEWER_HIGH_BLOCK_DELTA_OVER_MEDIAN)} above peer median",
                "",
                "## Proposed Change (manual review required)",
                "- Audit sampled BLOCK findings with the weekly review-loop rubric before changing any severity policy.",
                "- Clarify blocking vs non-blocking criteria without relaxing defect detection.",
                "- Rollback: revert this PR commit.",
            ])
            proposals.append({
                "proposal_id": f"checklist-reviewer-high-block-{model}",
                "trigger_rule": "reviewer_high_block_outlier",
                "target_type": "checklist",
                "subject_model": model,
                "sample_size": n,
                "observed_metric": rate,
                "threshold": REVIEWER_HIGH_BLOCK_THRESHOLD,
                "auto_apply": False,
                "pr_title": pr_title,
                "pr_body_markdown": pr_body,
            })

        if rate <= REVIEWER_LOW_BLOCK_THRESHOLD and esc >= ESCAPED_DEFECT_COUNT_THRESHOLD:
            pr_title = f"chore(routing): strengthen review rubric or reassign reviewer tier for {model}"
            pr_body = "\n".join([
                "## Summary",
                f"Reviewer `{model}` has a low block rate ({_pct(rate)}, n={n}) alongside {esc} escaped defect(s).",
                "",
                "## Evidence (read-only census)",
                f"- Reject rate: {_pct(rate)} (n={n}; threshold <= {_pct(REVIEWER_LOW_BLOCK_THRESHOLD)})",
                f"- Escaped defects passed by this reviewer: {esc}",
                "",
                "## Proposed Change (manual review required)",
                "- Require explicit verification checklist items or route high-risk reviews to a stronger cross-lab reviewer.",
                "- Rollback: revert this PR commit.",
            ])
            proposals.append({
                "proposal_id": f"routing-reviewer-low-block-escapes-{model}",
                "trigger_rule": "reviewer_low_block_with_escapes",
                "target_type": "routing",
                "subject_model": model,
                "sample_size": n,
                "observed_metric": rate,
                "threshold": REVIEWER_LOW_BLOCK_THRESHOLD,
                "auto_apply": False,
                "pr_title": pr_title,
                "pr_body_markdown": pr_body,
            })

    # 5. Telemetry blind-spot alert -> instrumentation PR proposal
    rev_total = totals.get("review_verdicts_total") or 0
    disp_total = totals.get("dispatches_total") or rev_total
    unk_prod_rate = totals.get("unknown_producer_rate")
    vless_rate = totals.get("verdictless_rate")
    if disp_total >= min_rank_n and (
        (rev_total >= min_rank_n and unk_prod_rate is not None and unk_prod_rate >= TELEMETRY_UNKNOWN_RATE_THRESHOLD)
        or (vless_rate is not None and vless_rate >= TELEMETRY_UNKNOWN_RATE_THRESHOLD)
    ):
        worst = max(unk_prod_rate or 0.0, vless_rate or 0.0)
        pr_title = "chore(telemetry): populate structured producer_model and verdict on review dispatches"
        pr_body = "\n".join([
            "## Summary",
            f"Telemetry blind-spot threshold tripped across {disp_total} real review dispatches ({rev_total} verdict-bearing, {totals.get('verdictless_dispatches_total', 0)} verdict-less).",
            "",
            "## Evidence (read-only census)",
            f"- Unknown producer rate (verdict-bearing): {_pct(unk_prod_rate)} ({totals.get('unknown_producer_reviews', 0)}/{rev_total})",
            f"- Verdict-less dispatch rate (real dispatches): {_pct(vless_rate)} ({totals.get('verdictless_dispatches_total', 0)}/{disp_total})",
            f"- Threshold: >= {_pct(TELEMETRY_UNKNOWN_RATE_THRESHOLD)} with n >= {min_rank_n}",
            "",
            "## Proposed Change (manual review required)",
            "- Emit normalized `producer_identity`, `bead_id`, `verdict` (`PASS|PASS_WITH_NOTES|BLOCK`), and blocking finding counts at dispatch/merge time.",
            "- Emit `escaped_from` and `class` (`operational-slip|semantic-drift`) on forward-fix/revert merge rulings.",
            "- Rollback: revert this PR commit.",
        ])
        proposals.append({
            "proposal_id": "instrumentation-attribution-gap",
            "trigger_rule": "telemetry_unknown_rate_high",
            "target_type": "instrumentation",
            "subject_model": None,
            "sample_size": disp_total,
            "observed_metric": round(worst, 4),
            "threshold": TELEMETRY_UNKNOWN_RATE_THRESHOLD,
            "auto_apply": False,
            "pr_title": pr_title,
            "pr_body_markdown": pr_body,
        })

    return proposals
