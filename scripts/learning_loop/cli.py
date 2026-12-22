"""Command-line interface for the learning loop overlay and defect census.

Subcommands:
    learning_loop ingest   --db PATH [--reviews-dir DIR] [--intercore-db DB]
                           [--dispatch-receipts FILE] [--t3-db DB] [--rulings FILE]
    learning_loop record   --db PATH (--json FILE | --event-kind ... [flags])
    learning_loop census   (--db PATH | --reviews-dir DIR ...) [--format json|markdown]
                           [--include-proposals] [--min-rank-n 10]
    learning_loop propose  (--db PATH | --reviews-dir DIR ...) [--format json|markdown]
                           [--min-rank-n 10]

Never writes into the current working directory. Read-only census/propose never modify any DB.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

from .census import MIN_RANK_N, build_census, render_census_markdown
from .classify import FilterConfig
from .ingest import build_manual_event, collect_events
from .proposals import generate_proposals
from .store import DEFAULT_TIMEOUT, LearningLoopStore, StoreError, resolve_db_path


def _add_source_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--reviews-dir", help="Path to review receipts directory (read-only)")
    p.add_argument("--intercore-db", help="Path to intercore SQLite DB (read-only)")
    p.add_argument("--dispatch-receipts", help="Path to dispatch-receipts.jsonl (read-only)")
    p.add_argument("--t3-db", help="Path to T3 statev2.sqlite (read-only)")
    p.add_argument("--rulings", help="Path to merge/override rulings JSONL (read-only)")
    p.add_argument("--filter-config", help="Optional JSON file overriding synthetic/unclassified filter rules")
    p.add_argument("--sqlite-timeout", type=float, default=DEFAULT_TIMEOUT, help="SQLite busy timeout in seconds")


def _emit_error(code: str, message: str) -> int:
    print(json.dumps({"ok": False, "error_code": code, "error": message}, sort_keys=True), file=sys.stderr)
    return 2


def _load_filter_config(path: str | None) -> FilterConfig | None:
    if not path:
        return None
    try:
        return FilterConfig.from_file(path)
    except (OSError, ValueError) as exc:
        raise StoreError("invalid_filter_config", f"cannot load filter config {path}: {exc}") from exc


def cmd_ingest(args: argparse.Namespace) -> int:
    try:
        db_path = resolve_db_path(args.db)
        fcfg = _load_filter_config(args.filter_config)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    events, sources, _merged = collect_events(
        reviews_dir=args.reviews_dir,
        intercore_db=args.intercore_db,
        dispatch_receipts=args.dispatch_receipts,
        t3_db=args.t3_db,
        rulings=args.rulings,
        timeout=args.sqlite_timeout,
        filter_config=fcfg,
    )
    store = LearningLoopStore(db_path, timeout=args.sqlite_timeout)
    try:
        counts = store.insert_events(events)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    result = {
        "ok": True,
        "db": str(db_path),
        "collected": len(events),
        **counts,
        "sources": sources,
    }
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    try:
        db_path = resolve_db_path(args.db)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    try:
        if args.json:
            raw_text = sys.stdin.read() if args.json == "-" else pathlib.Path(args.json).read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        else:
            payload = {
                "event_kind": args.event_kind,
                "source_kind": args.source_kind,
                "source_id": args.source_id,
                "dedup_key": args.dedup_key,
                "bead_id": args.bead_id,
                "pr_ref": args.pr_ref,
                "repo": args.repo,
                "head_sha": args.head_sha,
                "producer_model": args.producer_model,
                "reviewer_model": args.reviewer_model,
                "verdict": args.verdict,
                "override_kind": args.override_kind,
                "defect_class": args.defect_class,
                "escaped_from": args.escaped_from,
                "findings_total": args.findings_total,
                "blocking_findings": args.blocking_findings,
                "occurred_at": args.occurred_at,
            }
        event = build_manual_event(payload)
    except (OSError, ValueError) as exc:
        return _emit_error("invalid_event", str(exc))

    store = LearningLoopStore(db_path, timeout=args.sqlite_timeout)
    try:
        counts = store.insert_events([event])
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    print(
        json.dumps(
            {"ok": True, "db": str(db_path), "dedup_key": event["dedup_key"], **counts},
            sort_keys=True,
            indent=2,
        )
    )
    return 0


def _load_for_report(args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, dict[str, Any]] | None]:
    has_direct_sources = any(
        getattr(args, attr, None) is not None
        for attr in ("reviews_dir", "intercore_db", "dispatch_receipts", "t3_db", "rulings")
    )
    if args.db and has_direct_sources:
        raise StoreError("invalid_args", "pass either --db or direct source flags, not both")

    if has_direct_sources:
        fcfg = _load_filter_config(args.filter_config)
        return collect_events(
            reviews_dir=args.reviews_dir,
            intercore_db=args.intercore_db,
            dispatch_receipts=args.dispatch_receipts,
            t3_db=args.t3_db,
            rulings=args.rulings,
            timeout=args.sqlite_timeout,
            filter_config=fcfg,
        )

    db_path = resolve_db_path(args.db, forbid_cwd=False)
    store = LearningLoopStore(db_path, timeout=args.sqlite_timeout)
    events = store.read_all_events()
    return events, {"learning_loop_db": {"status": "ok", "path": str(db_path), "events": len(events)}}, None


def cmd_census(args: argparse.Namespace) -> int:
    try:
        events, sources, merged = _load_for_report(args)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    census = build_census(events, sources=sources, merged_work_items=merged, min_rank_n=args.min_rank_n)
    proposals = generate_proposals(census, min_rank_n=args.min_rank_n) if args.include_proposals else None
    if proposals is not None:
        census["proposals"] = proposals

    if args.format == "markdown":
        text = render_census_markdown(census, proposals=proposals)
    else:
        text = json.dumps(census, sort_keys=True, indent=2) + "\n"

    if args.out:
        out_path = pathlib.Path(args.out)
        if not out_path.is_absolute():
            return _emit_error("invalid_out_path", f"--out must be an absolute path: {args.out}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    try:
        events, sources, merged = _load_for_report(args)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    census = build_census(events, sources=sources, merged_work_items=merged, min_rank_n=args.min_rank_n)
    proposals = generate_proposals(census, min_rank_n=args.min_rank_n)
    if args.format == "markdown":
        if not proposals:
            text = "# Action Proposals\n\nNo threshold tripped.\n"
        else:
            blocks = ["# Action Proposals (PR Text Only — Nothing Auto-Applied)", ""]
            for p in proposals:
                blocks.extend([
                    f"## {p['proposal_id']}",
                    f"Title: `{p['pr_title']}`",
                    f"Trigger: `{p['trigger_rule']}` | Target: `{p['target_type']}` | Auto-apply: `{p['auto_apply']}`",
                    "",
                    p["pr_body_markdown"].rstrip(),
                    "",
                ])
            text = "\n".join(blocks).rstrip() + "\n"
    else:
        text = json.dumps({"auto_apply": False, "proposals": proposals}, sort_keys=True, indent=2) + "\n"

    sys.stdout.write(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="learning_loop")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="Idempotently ingest existing review/override sources into target DB")
    p_ing.add_argument("--db", help="Absolute path to target learning-loop SQLite DB")
    _add_source_args(p_ing)
    p_ing.set_defaults(fn=cmd_ingest)

    p_rec = sub.add_parser("record", help="Record one normalized review_verdict or agent_override event")
    p_rec.add_argument("--db", help="Absolute path to target learning-loop SQLite DB")
    p_rec.add_argument("--json", help="Path to JSON event file or '-' for stdin")
    p_rec.add_argument("--event-kind", choices=("review_verdict", "agent_override"))
    p_rec.add_argument("--source-kind", default="manual")
    p_rec.add_argument("--source-id")
    p_rec.add_argument("--dedup-key")
    p_rec.add_argument("--bead-id")
    p_rec.add_argument("--pr-ref")
    p_rec.add_argument("--repo")
    p_rec.add_argument("--head-sha")
    p_rec.add_argument("--producer-model")
    p_rec.add_argument("--reviewer-model")
    p_rec.add_argument("--verdict")
    p_rec.add_argument("--override-kind")
    p_rec.add_argument("--defect-class")
    p_rec.add_argument("--escaped-from")
    p_rec.add_argument("--findings-total", type=int)
    p_rec.add_argument("--blocking-findings", type=int)
    p_rec.add_argument("--occurred-at")
    p_rec.add_argument("--sqlite-timeout", type=float, default=DEFAULT_TIMEOUT)
    p_rec.set_defaults(fn=cmd_record)

    p_cen = sub.add_parser("census", help="Run read-only defect census by producer and reviewer model")
    p_cen.add_argument("--db", help="Path to learning-loop SQLite DB (read-only)")
    _add_source_args(p_cen)
    p_cen.add_argument("--format", choices=("json", "markdown"), default="json")
    p_cen.add_argument("--include-proposals", action="store_true")
    p_cen.add_argument("--min-rank-n", type=int, default=MIN_RANK_N)
    p_cen.add_argument("--out", help="Optional absolute output file path")
    p_cen.set_defaults(fn=cmd_census)

    p_pro = sub.add_parser("propose", help="Generate PR-text-only routing/checklist proposals from census thresholds")
    p_pro.add_argument("--db", help="Path to learning-loop SQLite DB (read-only)")
    _add_source_args(p_pro)
    p_pro.add_argument("--format", choices=("json", "markdown"), default="markdown")
    p_pro.add_argument("--min-rank-n", type=int, default=MIN_RANK_N)
    p_pro.set_defaults(fn=cmd_propose)

    args = parser.parse_args(argv)
    return args.fn(args)
