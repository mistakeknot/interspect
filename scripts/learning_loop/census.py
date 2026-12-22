"""Read-only defect census by producer model, reviewer model, and model pair.

Key invariants:
- Synthetic/test rows (`classification == 'excluded'`) are excluded from headline metrics
  and counted explicitly per source and per rule (never dropped silently).
- Ambiguous or unverified rows (`classification == 'unclassified'`, including missing
  classification) are reported in `unclassified`, strictly OUTSIDE headline rates and proposals.
- Verdict-less dispatches (`verdict == 'UNKNOWN'`) are reported separately from
  verdict-bearing reviews (`PASS`, `PASS_WITH_NOTES`, `BLOCK`) and are never called
  review verdicts.
- Fix rounds are counted ONLY when there is evidence of a changed head_sha or a completed
  producer/fix run between reviews; independent subsequent reviews without rework evidence
  are reported separately in `subsequent_reviews_without_rework`.
- Unknown stays None (`null` in JSON) and is explicitly counted.
- Every rate includes its exact sample size `n`.
- Groups with `n < min_rank_n` (default 10), and the `null` group, receive `rank = None`.
- Reports BOTH all-rounds reject rate AND first-round-only reject rate per attributed
  work item, with an explicit confounding caveat next to every model table.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from typing import Any

from .normalize import parse_timestamp

MIN_RANK_N = 10
KNOWN_VERDICTS = frozenset({"PASS", "PASS_WITH_NOTES", "BLOCK"})

CONFOUNDING_CAVEAT = (
    "Producer reject rates are not adjusted for task difficulty, repository/domain mix, "
    "or repeat review rounds on the same work item; inspect first-round reject rate alongside "
    "all-rounds reject rate."
)


def _rate(num: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(num / den, 4)


def _mean(total: int, den: int) -> float | None:
    if den <= 0:
        return None
    return round(total / den, 4)


def _sort_key_for_review(ev: dict[str, Any]) -> tuple[int, str, int, str]:
    ts_raw = ev.get("occurred_at")
    parsed, ok = parse_timestamp(ts_raw)
    if ok and parsed is not None:
        if parsed.tzinfo is not None:
            ts_key = parsed.astimezone(dt.timezone.utc).isoformat()
        else:
            ts_key = parsed.isoformat()
        has_ts = 0
    else:
        ts_key = str(ts_raw or "")
        has_ts = 1
    rn = ev.get("round_num")
    rn_int = rn if isinstance(rn, int) and not isinstance(rn, bool) else 0
    return (has_ts, ts_key, rn_int, str(ev.get("dedup_key") or ""))


def _ts_comparable(a: dt.datetime | None, b: dt.datetime | None) -> bool:
    return a is not None and b is not None and (a.tzinfo is None) == (b.tzinfo is None)


def _build_group_stats(
    model_key: Any,
    verdict_reviews: list[dict[str, Any]],
    verdictless_dispatches: list[dict[str, Any]],
    overrides: list[dict[str, Any]],
    merged_work_items_count: int | None,
    rework_timestamps_by_item: dict[str, list[dt.datetime]],
    *,
    min_rank_n: int = MIN_RANK_N,
) -> dict[str, Any]:
    verdicts = Counter({"PASS": 0, "PASS_WITH_NOTES": 0, "BLOCK": 0})
    findings_reported_n = 0
    findings_unknown_n = 0
    findings_total = 0
    blocking_reported_n = 0
    blocking_total = 0

    by_work_item: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unattributed_reviews = 0

    for r in verdict_reviews:
        v = r.get("verdict")
        if v in verdicts:
            verdicts[v] += 1

        ft = r.get("findings_total")
        if isinstance(ft, int) and not isinstance(ft, bool):
            findings_reported_n += 1
            findings_total += ft
        else:
            findings_unknown_n += 1

        bf = r.get("blocking_findings")
        if isinstance(bf, int) and not isinstance(bf, bool):
            blocking_reported_n += 1
            blocking_total += bf

        wid = r.get("work_item_id")
        if wid:
            by_work_item[wid].append(r)
        else:
            unattributed_reviews += 1

    # First-round-only reject rate and evidence-backed fix rounds per attributed work item
    work_items_n = len(by_work_item)
    first_round_blocks = 0
    blocked_work_items_n = 0
    reworked_work_items_n = 0
    total_fix_rounds = 0
    subsequent_without_rework = 0

    for wid, items in by_work_item.items():
        items_sorted = sorted(items, key=_sort_key_for_review)
        rework_ts = rework_timestamps_by_item.get(wid, ())

        # First round: initial review plus any concurrent reviews on the same non-None head
        # before any intervening rework.
        if items_sorted:
            first_sha = items_sorted[0].get("head_sha")
            first_ts, _ = parse_timestamp(items_sorted[0].get("occurred_at"))
            round0_blocked = items_sorted[0].get("verdict") == "BLOCK"
            if not round0_blocked and first_sha:
                for it in items_sorted[1:]:
                    if it.get("head_sha") != first_sha:
                        break
                    it_ts, _ = parse_timestamp(it.get("occurred_at"))
                    if any(
                        _ts_comparable(first_ts, rts) and _ts_comparable(rts, it_ts) and first_ts < rts <= it_ts
                        for rts in rework_ts
                    ):
                        break
                    if it.get("verdict") == "BLOCK":
                        round0_blocked = True
                        break
            if round0_blocked:
                first_round_blocks += 1

        first_block_idx = next((i for i, it in enumerate(items_sorted) if it.get("verdict") == "BLOCK"), None)
        if first_block_idx is not None:
            blocked_work_items_n += 1
            anchor_sha = items_sorted[first_block_idx].get("head_sha")
            anchor_ts, _ = parse_timestamp(items_sorted[first_block_idx].get("occurred_at"))
            consumed_rework = 0
            # Skip producer runs that completed at or before the initial BLOCK.
            if anchor_ts is not None:
                while consumed_rework < len(rework_ts):
                    rts = rework_ts[consumed_rework]
                    if _ts_comparable(rts, anchor_ts) and rts <= anchor_ts:
                        consumed_rework += 1
                    else:
                        break

            item_fix_rounds = 0
            for it in items_sorted[first_block_idx + 1:]:
                cur_sha = it.get("head_sha")
                cur_ts, _ = parse_timestamp(it.get("occurred_at"))

                head_changed = bool(anchor_sha and cur_sha and cur_sha != anchor_sha)

                has_producer_between = False
                next_consumed = consumed_rework
                if anchor_ts is not None and cur_ts is not None:
                    while next_consumed < len(rework_ts):
                        rts = rework_ts[next_consumed]
                        if not _ts_comparable(rts, cur_ts) or not _ts_comparable(anchor_ts, rts):
                            break
                        if rts <= cur_ts:
                            if rts > anchor_ts:
                                has_producer_between = True
                            next_consumed += 1
                        else:
                            break

                if head_changed or has_producer_between:
                    item_fix_rounds += 1
                    if cur_sha:
                        anchor_sha = cur_sha
                    if cur_ts is not None:
                        anchor_ts = cur_ts
                    consumed_rework = next_consumed
                else:
                    subsequent_without_rework += 1
                    if not anchor_sha and cur_sha:
                        anchor_sha = cur_sha
                    if cur_ts is not None and (anchor_ts is None or (_ts_comparable(anchor_ts, cur_ts) and cur_ts > anchor_ts)):
                        anchor_ts = cur_ts

            total_fix_rounds += item_fix_rounds
            if item_fix_rounds > 0:
                reworked_work_items_n += 1

    # Overrides: follow-up fixes, explicit fix_round overrides, and post-merge escaped defects
    followup_fixes = 0
    explicit_fix_overrides = 0
    escaped_defects = 0
    escaped_by_class: dict[str, int] = {"operational-slip": 0, "semantic-drift": 0, "null": 0}
    other_overrides = 0

    for ov in overrides:
        ok = ov.get("override_kind") or ""
        if ok == "escaped_defect":
            escaped_defects += 1
            dc = ov.get("defect_class")
            if dc in ("operational-slip", "semantic-drift"):
                escaped_by_class[dc] += 1
            else:
                escaped_by_class["null"] += 1
        elif ok in ("followup_fix", "corrects"):
            followup_fixes += 1
        elif ok == "fix_round":
            explicit_fix_overrides += 1
        else:
            other_overrides += 1

    reviews_with_verdict = len(verdict_reviews)
    verdictless_n = len(verdictless_dispatches)
    dispatches_total = reviews_with_verdict + verdictless_n

    reject_rate = _rate(verdicts["BLOCK"], reviews_with_verdict)
    first_round_reject_rate = _rate(first_round_blocks, work_items_n)
    verdictless_rate = _rate(verdictless_n, dispatches_total)

    is_unknown_key = model_key is None or (isinstance(model_key, tuple) and any(x is None for x in model_key))
    rank_eligible = (not is_unknown_key) and (reviews_with_verdict >= min_rank_n)

    merged_n = merged_work_items_count if (merged_work_items_count is not None and merged_work_items_count > 0) else None
    escaped_rate = _rate(escaped_defects, merged_n) if merged_n is not None else None

    return {
        "reviews_with_verdict": reviews_with_verdict,
        "verdictless_dispatches_n": verdictless_n,
        "dispatches_total": dispatches_total,
        "verdicts": dict(verdicts),
        "known_verdicts_n": reviews_with_verdict,
        "reject_rate": reject_rate,
        "reject_rate_n": reviews_with_verdict,
        "first_round_blocks": first_round_blocks,
        "first_round_reject_rate": first_round_reject_rate,
        "first_round_n": work_items_n,
        "verdictless_rate": verdictless_rate,
        "verdictless_rate_n": dispatches_total,
        "findings_total": findings_total if findings_reported_n > 0 else None,
        "findings_reported_n": findings_reported_n,
        "findings_unknown_n": findings_unknown_n,
        "mean_findings_per_review": _mean(findings_total, findings_reported_n),
        "blocking_findings_total": blocking_total if blocking_reported_n > 0 else None,
        "blocking_findings_reported_n": blocking_reported_n,
        "work_items_n": work_items_n,
        "unattributed_reviews_n": unattributed_reviews,
        "blocked_work_items_n": blocked_work_items_n,
        "reworked_work_items_n": reworked_work_items_n,
        "total_fix_rounds": total_fix_rounds,
        "subsequent_reviews_without_rework": subsequent_without_rework,
        "explicit_fix_overrides_n": explicit_fix_overrides,
        "mean_fix_rounds_per_work_item": _mean(total_fix_rounds, work_items_n),
        "mean_fix_rounds_per_blocked_item": _mean(total_fix_rounds, blocked_work_items_n),
        "followup_fixes": followup_fixes,
        "escaped_defects": escaped_defects,
        "escaped_by_class": escaped_by_class,
        "merged_items_n": merged_n,
        "escaped_defect_rate": escaped_rate,
        "escaped_defect_rate_n": merged_n,
        "other_overrides": other_overrides,
        "rank_eligible": rank_eligible,
        "rank": None,
    }


def _assign_ranks(rows: list[dict[str, Any]], *, sort_field: str = "reject_rate") -> None:
    """Assign 1-based ranks ONLY to rank_eligible groups (n >= min_rank_n, non-null model)."""
    eligible = [r for r in rows if r["rank_eligible"] and r.get(sort_field) is not None]
    eligible.sort(
        key=lambda r: (
            -(r[sort_field] if r[sort_field] is not None else -1.0),
            -r["known_verdicts_n"],
            str(r.get("producer_model") or r.get("reviewer_model") or ""),
        )
    )
    for pos, r in enumerate(eligible, 1):
        r["rank"] = pos


def _summarize_bucket(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_source: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    by_source_reason: dict[str, Counter[str]] = defaultdict(Counter)
    verdicts: Counter[str] = Counter({"PASS": 0, "PASS_WITH_NOTES": 0, "BLOCK": 0, "UNKNOWN": 0})
    for ev in items:
        src = ev.get("source_kind") or "unknown"
        rsn = ev.get("classification_reason") or "unspecified"
        by_source[src] += 1
        by_reason[rsn] += 1
        by_source_reason[src][rsn] += 1
        if ev.get("event_kind") == "review_verdict":
            v = ev.get("verdict") or "UNKNOWN"
            verdicts[v if v in verdicts else "UNKNOWN"] += 1
    return {
        "total": len(items),
        "by_source": dict(sorted(by_source.items())),
        "by_reason": dict(sorted(by_reason.items())),
        "by_source_and_reason": {k: dict(sorted(v.items())) for k, v in sorted(by_source_reason.items())},
        "verdicts": dict(verdicts),
    }


def _summarize_malformed(
    malformed: list[dict[str, Any]] | None,
    sources: dict[str, Any] | None,
) -> dict[str, Any]:
    by_source: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    if malformed is not None:
        for mf in malformed:
            by_source[str(mf.get("source_kind") or "unknown")] += 1
            by_reason[str(mf.get("reason") or "unspecified")] += 1
        return {
            "total": len(malformed),
            "by_source": dict(sorted(by_source.items())),
            "by_reason": dict(sorted(by_reason.items())),
        }
    total = 0
    if isinstance(sources, dict):
        for sname, sdata in sources.items():
            if not isinstance(sdata, dict):
                continue
            cnt = sdata.get("malformed")
            if isinstance(cnt, int) and cnt > 0:
                total += cnt
                by_source[sname] += cnt
                for rsn, rcnt in (sdata.get("malformed_by_reason") or {}).items():
                    by_reason[str(rsn)] += int(rcnt)
    return {
        "total": total,
        "by_source": dict(sorted(by_source.items())),
        "by_reason": dict(sorted(by_reason.items())),
    }


def _build_rework_timestamps(
    real_overrides: list[dict[str, Any]],
    producer_runs: list[dict[str, Any]] | None,
) -> dict[str, list[dt.datetime]]:
    by_item: dict[str, list[dt.datetime]] = defaultdict(list)
    for ov in real_overrides:
        if ov.get("override_kind") == "fix_round" and ov.get("work_item_id"):
            ts, ok = parse_timestamp(ov.get("occurred_at"))
            if ok and ts is not None:
                by_item[str(ov["work_item_id"])].append(ts)
    for run in (producer_runs or ()):
        if run.get("classification", "real") != "real":
            continue
        wid = run.get("work_item_id")
        if not wid:
            continue
        ts, ok = parse_timestamp(run.get("completed_at") or run.get("started_at"))
        if ok and ts is not None:
            by_item[str(wid)].append(ts)
    out: dict[str, list[dt.datetime]] = {}
    for wid, ts_list in by_item.items():
        # Sort separately if mixed naive/aware exist so sort never raises TypeError.
        aware = sorted({t for t in ts_list if t.tzinfo is not None})
        naive = sorted({t for t in ts_list if t.tzinfo is None})
        out[wid] = aware + naive
    return out


def build_census(
    events: list[dict[str, Any]],
    *,
    sources: dict[str, Any] | None = None,
    merged_work_items: dict[str, dict[str, Any]] | None = None,
    producer_runs: list[dict[str, Any]] | None = None,
    malformed: list[dict[str, Any]] | None = None,
    min_rank_n: int = MIN_RANK_N,
) -> dict[str, Any]:
    """Compute the read-only defect census with excluded, unclassified, and verdictless separated."""
    excluded_events = [e for e in events if e.get("classification") == "excluded"]
    real_events = [e for e in events if e.get("classification") == "real"]
    unclassified_events = [e for e in events if e.get("classification") not in ("real", "excluded")]

    verdict_reviews = [
        e for e in real_events
        if e.get("event_kind") == "review_verdict" and e.get("verdict") in KNOWN_VERDICTS
    ]
    verdictless_dispatches = [
        e for e in real_events
        if e.get("event_kind") == "review_verdict" and e.get("verdict") not in KNOWN_VERDICTS
    ]
    real_overrides = [e for e in real_events if e.get("event_kind") == "agent_override"]

    rework_by_item = _build_rework_timestamps(real_overrides, producer_runs)

    real_merges = {
        k: info
        for k, info in (merged_work_items or {}).items()
        if isinstance(info, dict) and info.get("classification", "real") == "real"
    }
    merged_by_prod: dict[str | None, set[str]] = defaultdict(set)
    merged_by_rev: dict[str | None, set[str]] = defaultdict(set)
    merged_by_pair: dict[tuple[str | None, str | None], set[str]] = defaultdict(set)
    for key, info in real_merges.items():
        pm = info.get("producer_model")
        rm = info.get("reviewer_model")
        merged_by_prod[pm].add(key)
        merged_by_rev[rm].add(key)
        merged_by_pair[(pm, rm)].add(key)

    # Group by producer_model
    prod_rev: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    prod_vless: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    prod_ov: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in verdict_reviews:
        prod_rev[r.get("producer_model")].append(r)
    for r in verdictless_dispatches:
        prod_vless[r.get("producer_model")].append(r)
    for o in real_overrides:
        prod_ov[o.get("producer_model")].append(o)

    by_producer: list[dict[str, Any]] = []
    for pm in sorted(set(prod_rev) | set(prod_ov), key=lambda x: (x is None, x or "")):
        m_cnt = len(merged_by_prod[pm]) if real_merges else None
        stats = _build_group_stats(
            pm, prod_rev[pm], prod_vless[pm], prod_ov[pm], m_cnt, rework_by_item, min_rank_n=min_rank_n
        )
        by_producer.append({"producer_model": pm, **stats})
    _assign_ranks(by_producer)

    # Group by reviewer_model
    rev_rev: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    rev_vless: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    rev_ov: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for r in verdict_reviews:
        rev_rev[r.get("reviewer_model")].append(r)
    for r in verdictless_dispatches:
        rev_vless[r.get("reviewer_model")].append(r)
    for o in real_overrides:
        rev_ov[o.get("reviewer_model")].append(o)

    by_reviewer: list[dict[str, Any]] = []
    for rm in sorted(set(rev_rev) | set(rev_ov), key=lambda x: (x is None, x or "")):
        m_cnt = len(merged_by_rev[rm]) if real_merges else None
        stats = _build_group_stats(
            rm, rev_rev[rm], rev_vless[rm], rev_ov[rm], m_cnt, rework_by_item, min_rank_n=min_rank_n
        )
        by_reviewer.append({"reviewer_model": rm, **stats})
    _assign_ranks(by_reviewer)

    # Group by (producer_model, reviewer_model) pair
    pair_rev: dict[tuple[str | None, str | None], list[dict[str, Any]]] = defaultdict(list)
    pair_vless: dict[tuple[str | None, str | None], list[dict[str, Any]]] = defaultdict(list)
    pair_ov: dict[tuple[str | None, str | None], list[dict[str, Any]]] = defaultdict(list)
    for r in verdict_reviews:
        pair_rev[(r.get("producer_model"), r.get("reviewer_model"))].append(r)
    for r in verdictless_dispatches:
        pair_vless[(r.get("producer_model"), r.get("reviewer_model"))].append(r)
    for o in real_overrides:
        pair_ov[(o.get("producer_model"), o.get("reviewer_model"))].append(o)

    by_pair: list[dict[str, Any]] = []
    for pair in sorted(
        set(pair_rev) | set(pair_ov),
        key=lambda x: (x[0] is None, x[0] or "", x[1] is None, x[1] or ""),
    ):
        m_cnt = len(merged_by_pair[pair]) if real_merges else None
        stats = _build_group_stats(
            pair, pair_rev[pair], pair_vless[pair], pair_ov[pair], m_cnt, rework_by_item, min_rank_n=min_rank_n
        )
        by_pair.append({"producer_model": pair[0], "reviewer_model": pair[1], **stats})
    _assign_ranks(by_pair)

    overall_m = len(real_merges) if real_merges else None
    overall = _build_group_stats(
        "overall", verdict_reviews, verdictless_dispatches, real_overrides, overall_m, rework_by_item, min_rank_n=min_rank_n
    )
    overall["rank"] = None
    overall["rank_eligible"] = False

    unknown_producer_reviews = sum(1 for r in verdict_reviews if r.get("producer_model") is None)
    unknown_reviewer_reviews = sum(1 for r in verdict_reviews if r.get("reviewer_model") is None)

    vless_by_source = Counter(e.get("source_kind") or "unknown" for e in verdictless_dispatches)
    vless_by_prod = Counter(e.get("producer_model") for e in verdictless_dispatches)
    vless_by_rev = Counter(e.get("reviewer_model") for e in verdictless_dispatches)

    malformed_summary = _summarize_malformed(malformed, sources)

    return {
        "schema_version": 3,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "min_rank_n": min_rank_n,
        "read_only": True,
        "caveats": [CONFOUNDING_CAVEAT],
        "sources": sources or {},
        "excluded": _summarize_bucket(excluded_events),
        "unclassified": _summarize_bucket(unclassified_events),
        "malformed": malformed_summary,
        "verdictless_dispatches": {
            "total": len(verdictless_dispatches),
            "by_source": dict(sorted(vless_by_source.items())),
            "by_producer_model": {
                ("null" if k is None else k): v
                for k, v in sorted(vless_by_prod.items(), key=lambda kv: (-kv[1], str(kv[0] or "")))
            },
            "by_reviewer_model": {
                ("null" if k is None else k): v
                for k, v in sorted(vless_by_rev.items(), key=lambda kv: (-kv[1], str(kv[0] or "")))
            },
        },
        "totals": {
            "events_scanned": len(events),
            "real_events_total": len(real_events),
            "review_verdicts_total": len(verdict_reviews),
            "verdictless_dispatches_total": len(verdictless_dispatches),
            "agent_overrides_total": len(real_overrides),
            "excluded_total": len(excluded_events),
            "unclassified_total": len(unclassified_events),
            "malformed_total": malformed_summary["total"],
            "unknown_producer_reviews": unknown_producer_reviews,
            "unknown_producer_rate": _rate(unknown_producer_reviews, len(verdict_reviews)),
            "unknown_reviewer_reviews": unknown_reviewer_reviews,
            "unknown_reviewer_rate": _rate(unknown_reviewer_reviews, len(verdict_reviews)),
            **overall,
        },
        "by_producer_model": by_producer,
        "by_reviewer_model": by_reviewer,
        "by_pair": by_pair,
    }


def _fmt_pct(rate: float | None, n: int | None) -> str:
    if rate is None or n is None or n == 0:
        return f"null (n={n or 0})"
    return f"{rate * 100:.1f}% (n={n})"


def _fmt_float(val: float | None, n: int | None) -> str:
    if val is None or n is None or n == 0:
        return f"null (n={n or 0})"
    return f"{val:.2f} (n={n})"


def _fmt_model(m: str | None) -> str:
    return "null" if m is None else m


def _render_table(rows: list[dict[str, Any]], label_key: str, *, ranked: bool) -> list[str]:
    lines: list[str] = []
    if ranked:
        selected = sorted([r for r in rows if r["rank"] is not None], key=lambda r: r["rank"])
        header = (
            f"| Rank | {label_key} | Reviews | Reject rate | First-round reject | "
            f"Mean findings | Fix rounds/item | Follow-ups | Escapes (op/sem/null) | Verdictless |"
        )
        sep = "|---:|---|---:|---:|---:|---:|---:|---:|---|---:|"
    else:
        selected = sorted(
            [r for r in rows if r["rank"] is None],
            key=lambda r: (-r["reviews_with_verdict"], str(r.get(label_key) or "")),
        )
        header = (
            f"| {label_key} | Reviews | Reject rate | First-round reject | "
            f"Mean findings | Fix rounds/item | Follow-ups | Escapes (op/sem/null) | Verdictless |"
        )
        sep = "|---|---:|---:|---:|---:|---:|---:|---|---:|"

    if not selected:
        return ["_None._"]

    lines.extend([header, sep])
    for r in selected:
        esc = r["escaped_by_class"]
        esc_str = f"{r['escaped_defects']} ({esc['operational-slip']}/{esc['semantic-drift']}/{esc['null']})"
        name = _fmt_model(r.get(label_key))
        cols = (
            f"{r['reviews_with_verdict']} | "
            f"{_fmt_pct(r['reject_rate'], r['reject_rate_n'])} | "
            f"{_fmt_pct(r['first_round_reject_rate'], r['first_round_n'])} | "
            f"{_fmt_float(r['mean_findings_per_review'], r['findings_reported_n'])} | "
            f"{_fmt_float(r['mean_fix_rounds_per_work_item'], r['work_items_n'])} | "
            f"{r['followup_fixes']} | {esc_str} | {r['verdictless_dispatches_n']}"
        )
        if ranked:
            lines.append(f"| {r['rank']} | `{name}` | {cols} |")
        else:
            lines.append(f"| `{name}` | {cols} |")
    return lines


def render_census_markdown(census: dict[str, Any], proposals: list[dict[str, Any]] | None = None) -> str:
    """Render the defect census (and optional PR-only proposals) as Markdown."""
    t = census["totals"]
    min_n = census["min_rank_n"]
    ex = census["excluded"]
    un = census["unclassified"]
    vl = census["verdictless_dispatches"]
    mf = census.get("malformed") or {"total": 0, "by_source": {}, "by_reason": {}}

    lines = [
        "# Defect Census Report (Read-Only)",
        "",
        f"Generated: `{census['generated_at']}` | Minimum sample size for ranking: `n >= {min_n}` | Unknown stays `null`.",
        "",
        "## Totals (Real Verdict-Bearing Reviews Only)",
        f"- Events scanned: {t['events_scanned']} (real verdict-bearing reviews={t['review_verdicts_total']}, "
        f"real verdict-less dispatches={t['verdictless_dispatches_total']}, real overrides={t['agent_overrides_total']}, "
        f"excluded synthetic={t['excluded_total']}, unclassified={t['unclassified_total']}, malformed={mf['total']})",
        f"- Review verdicts: PASS={t['verdicts']['PASS']}, PASS_WITH_NOTES={t['verdicts']['PASS_WITH_NOTES']}, "
        f"BLOCK={t['verdicts']['BLOCK']} (all-rounds reject rate {_fmt_pct(t['reject_rate'], t['reject_rate_n'])}; "
        f"first-round-only reject rate {_fmt_pct(t['first_round_reject_rate'], t['first_round_n'])})",
        f"- Attribution gaps (verdict-bearing): unknown producer={t['unknown_producer_reviews']} "
        f"({_fmt_pct(t['unknown_producer_rate'], t['review_verdicts_total'])}), "
        f"unknown reviewer={t['unknown_reviewer_reviews']} ({_fmt_pct(t['unknown_reviewer_rate'], t['review_verdicts_total'])})",
        f"- Findings (verdict-bearing): total={t['findings_total']} across {t['findings_reported_n']} reviews "
        f"(mean {_fmt_float(t['mean_findings_per_review'], t['findings_reported_n'])}; unknown on {t['findings_unknown_n']} reviews; "
        f"blocking={t['blocking_findings_total']} across {t['blocking_findings_reported_n']} reviews)",
        f"- Fix rounds: {t['total_fix_rounds']} across {t['work_items_n']} attributed work items "
        f"({t['blocked_work_items_n']} blocked, mean/blocked={_fmt_float(t['mean_fix_rounds_per_blocked_item'], t['blocked_work_items_n'])}; "
        f"subsequent reviews without rework={t.get('subsequent_reviews_without_rework', 0)})",
        f"- Follow-up fixes: {t['followup_fixes']} | Escaped defects: {t['escaped_defects']} "
        f"(operational-slip={t['escaped_by_class']['operational-slip']}, "
        f"semantic-drift={t['escaped_by_class']['semantic-drift']}, "
        f"null={t['escaped_by_class']['null']}; merged={t['merged_items_n']}, rate={_fmt_pct(t['escaped_defect_rate'], t['escaped_defect_rate_n'])})",
        "",
        "## Excluded Synthetic / Non-Receipt Rows (Outside Headline Rates)",
        f"- Total excluded: {ex['total']} | By source: `{ex['by_source']}` | By rule: `{ex['by_reason']}`",
        "",
        "## Unclassified Rows (Outside Headline Rates)",
        f"- Total unclassified: {un['total']} | By source: `{un['by_source']}` | By reason: `{un['by_reason']}` | Verdicts: `{un['verdicts']}`",
        "",
        "## Malformed Records (Skipped Without Aborting Neighbors)",
        f"- Total malformed: {mf['total']} | By source: `{mf['by_source']}` | By reason: `{mf['by_reason']}`",
        "",
        "## Real Verdict-Less Dispatches (Separate from Review Verdicts)",
        f"- Total real verdict-less dispatches: {vl['total']} "
        f"({_fmt_pct(t['verdictless_rate'], t['verdictless_rate_n'])} of real review dispatches) | By source: `{vl['by_source']}`",
        "",
        f"## By Producer Model (Ranked, real verdict-bearing reviews n >= {min_n})",
        f"> **Caveat:** {CONFOUNDING_CAVEAT}",
        "",
        *_render_table(census["by_producer_model"], "producer_model", ranked=True),
        "",
        f"## By Producer Model (Unranked: n < {min_n} or null)",
        *_render_table(census["by_producer_model"], "producer_model", ranked=False),
        "",
        f"## By Reviewer Model (Ranked, real verdict-bearing reviews n >= {min_n})",
        f"> **Caveat:** {CONFOUNDING_CAVEAT}",
        "",
        *_render_table(census["by_reviewer_model"], "reviewer_model", ranked=True),
        "",
        f"## By Reviewer Model (Unranked: n < {min_n} or null)",
        *_render_table(census["by_reviewer_model"], "reviewer_model", ranked=False),
        "",
    ]

    if proposals is not None:
        lines.append("## Action Proposals (PR Text Only — Nothing Auto-Applied)")
        if not proposals:
            lines.append("_No threshold tripped._")
        else:
            for p in proposals:
                lines.extend([
                    f"### {p['proposal_id']}: {p['pr_title']}",
                    f"- Trigger: `{p['trigger_rule']}` | Target: `{p['target_type']}` | Auto-apply: `{p['auto_apply']}`",
                    f"- Evidence: subject=`{p['subject_model']}`, observed=`{p['observed_metric']}`, threshold=`{p['threshold']}`, n=`{p['sample_size']}`",
                    "",
                    "```markdown",
                    p["pr_body_markdown"].rstrip(),
                    "```",
                    "",
                ])

    return "\n".join(lines).rstrip() + "\n"
