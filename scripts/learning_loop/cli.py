"""Command-line interface for the learning loop overlay and defect census.

Subcommands:
    learning_loop ingest   --db PATH [--reviews-dir DIR] [--intercore-db DB]
                           [--dispatch-receipts FILE] [--t3-db DB] [--rulings FILE]
    learning_loop record   --db PATH (--json FILE | --event-kind ... [flags])
    learning_loop census   (--db PATH | --reviews-dir DIR ...) [--format json|markdown]
                           [--include-proposals] [--min-rank-n 10] [--out FILE]
    learning_loop propose  (--db PATH | --reviews-dir DIR ...) [--format json|markdown]
                           [--min-rank-n 10]

Never writes into the current working directory. Read-only census/propose never modify any DB.
Refuses any output that overlaps an input or another output (including symlinks, hard links,
and SQLite -wal/-shm/-journal sidecars) before opening anything for writing.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

from .census import MIN_RANK_N, build_census, render_census_markdown
from .classify import FilterConfig
from .ingest import MAX_JSON_FILE_BYTES, CollectBundle, build_manual_event, collect_bundle
from .proposals import generate_proposals
from .store import (
    DEFAULT_TIMEOUT,
    LearningLoopStore,
    StoreError,
    atomic_write_text,
    resolve_db_path,
    validate_no_io_overlap,
    validate_output_file_path,
)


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


def _collect_source_inputs(args: argparse.Namespace) -> list[tuple[str, pathlib.Path, str]]:
    inputs: list[tuple[str, pathlib.Path, str]] = []
    if getattr(args, "reviews_dir", None):
        inputs.append(("--reviews-dir", pathlib.Path(args.reviews_dir), "dir"))
    if getattr(args, "intercore_db", None):
        inputs.append(("--intercore-db", pathlib.Path(args.intercore_db), "sqlite"))
    if getattr(args, "dispatch_receipts", None):
        inputs.append(("--dispatch-receipts", pathlib.Path(args.dispatch_receipts), "file"))
    if getattr(args, "t3_db", None):
        inputs.append(("--t3-db", pathlib.Path(args.t3_db), "sqlite"))
    if getattr(args, "rulings", None):
        inputs.append(("--rulings", pathlib.Path(args.rulings), "file"))
    if getattr(args, "filter_config", None):
        inputs.append(("--filter-config", pathlib.Path(args.filter_config), "file"))
    return inputs


def cmd_ingest(args: argparse.Namespace) -> int:
    try:
        db_path = resolve_db_path(args.db)
        validate_no_io_overlap(
            _collect_source_inputs(args),
            [("--db", db_path, "sqlite")],
        )
        fcfg = _load_filter_config(args.filter_config)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    store = LearningLoopStore(db_path, timeout=args.sqlite_timeout)
    seed_reviews: list[dict[str, Any]] | None = None
    seed_merges: dict[str, dict[str, Any]] | None = None
    if args.rulings and db_path.exists():
        try:
            seed_reviews, seed_merges, _, _ = store.read_bundle()
        except StoreError as exc:
            # A database without learning tables has nothing to seed. Any other read failure would
            # silently drop links to earlier merges, so stop before writing.
            if exc.code != "missing_table":
                return _emit_error(exc.code, str(exc))

    bundle = collect_bundle(
        reviews_dir=args.reviews_dir,
        intercore_db=args.intercore_db,
        dispatch_receipts=args.dispatch_receipts,
        t3_db=args.t3_db,
        rulings=args.rulings,
        timeout=args.sqlite_timeout,
        filter_config=fcfg,
        seed_reviews=seed_reviews,
        seed_merges=seed_merges,
    )
    try:
        counts = store.ingest_bundle(
            bundle.events,
            merges=bundle.merges,
            producer_runs=bundle.producer_runs,
            malformed=bundle.malformed,
            filter_config=fcfg,
        )
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    result = {
        "ok": True,
        "db": str(db_path),
        "collected": len(bundle.events),
        "merges_collected": len(bundle.merges),
        "malformed_total": len(bundle.malformed),
        **counts,
        "sources": bundle.sources,
    }
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    try:
        db_path = resolve_db_path(args.db)
        inputs: list[tuple[str, pathlib.Path, str]] = []
        if args.json and args.json != "-":
            inputs.append(("--json", pathlib.Path(args.json), "file"))
        validate_no_io_overlap(inputs, [("--db", db_path, "sqlite")])
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    try:
        if args.json:
            if args.json == "-":
                raw_text = sys.stdin.read(MAX_JSON_FILE_BYTES + 1)
                if len(raw_text) > MAX_JSON_FILE_BYTES:
                    raise ValueError(f"stdin JSON exceeds {MAX_JSON_FILE_BYTES} bytes")
            else:
                jp = pathlib.Path(args.json)
                if jp.stat().st_size > MAX_JSON_FILE_BYTES:
                    raise ValueError(f"JSON file exceeds {MAX_JSON_FILE_BYTES} bytes: {jp}")
                raw_text = jp.read_text(encoding="utf-8")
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


def _resolve_report_inputs(args: argparse.Namespace) -> tuple[bool, pathlib.Path | None, list[tuple[str, pathlib.Path, str]]]:
    has_direct_sources = any(
        getattr(args, attr, None) is not None
        for attr in ("reviews_dir", "intercore_db", "dispatch_receipts", "t3_db", "rulings")
    )
    if args.db and has_direct_sources:
        raise StoreError("invalid_args", "pass either --db or direct source flags, not both")
    if has_direct_sources:
        return True, None, _collect_source_inputs(args)
    db_path = resolve_db_path(args.db, forbid_cwd=False)
    inputs = [("--db", db_path, "sqlite")]
    if getattr(args, "filter_config", None):
        inputs.append(("--filter-config", pathlib.Path(args.filter_config), "file"))
    return False, db_path, inputs


def _load_for_report(args: argparse.Namespace, *, has_direct_sources: bool, db_path: pathlib.Path | None) -> CollectBundle:
    if has_direct_sources:
        fcfg = _load_filter_config(args.filter_config)
        return collect_bundle(
            reviews_dir=args.reviews_dir,
            intercore_db=args.intercore_db,
            dispatch_receipts=args.dispatch_receipts,
            t3_db=args.t3_db,
            rulings=args.rulings,
            timeout=args.sqlite_timeout,
            filter_config=fcfg,
        )

    assert db_path is not None
    store = LearningLoopStore(db_path, timeout=args.sqlite_timeout)
    events, merges, producer_runs, malformed = store.read_bundle()
    return CollectBundle(
        events=events,
        sources={
            "learning_loop_db": {
                "status": "ok",
                "path": str(db_path),
                "events": len(events),
                "merges": len(merges),
                "malformed": len(malformed),
            }
        },
        merges=merges,
        producer_runs=producer_runs,
        malformed=malformed,
    )


def cmd_census(args: argparse.Namespace) -> int:
    try:
        has_direct, db_path, inputs = _resolve_report_inputs(args)
        out_path: pathlib.Path | None = None
        if args.out is not None:
            out_path = validate_output_file_path(args.out)
            validate_no_io_overlap(inputs, [("--out", out_path, "file")])
        bundle = _load_for_report(args, has_direct_sources=has_direct, db_path=db_path)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    census = build_census(
        bundle.events,
        sources=bundle.sources,
        merged_work_items=bundle.merges,
        producer_runs=bundle.producer_runs,
        malformed=bundle.malformed,
        min_rank_n=args.min_rank_n,
    )
    proposals = generate_proposals(census, min_rank_n=args.min_rank_n) if args.include_proposals else None
    if proposals is not None:
        census["proposals"] = proposals

    if args.format == "markdown":
        text = render_census_markdown(census, proposals=proposals)
    else:
        text = json.dumps(census, sort_keys=True, indent=2) + "\n"

    if out_path is not None:
        try:
            atomic_write_text(out_path, text)
        except StoreError as exc:
            return _emit_error(exc.code, str(exc))
    else:
        sys.stdout.write(text)
    return 0


def cmd_propose(args: argparse.Namespace) -> int:
    try:
        has_direct, db_path, _inputs = _resolve_report_inputs(args)
        bundle = _load_for_report(args, has_direct_sources=has_direct, db_path=db_path)
    except StoreError as exc:
        return _emit_error(exc.code, str(exc))

    census = build_census(
        bundle.events,
        sources=bundle.sources,
        merged_work_items=bundle.merges,
        producer_runs=bundle.producer_runs,
        malformed=bundle.malformed,
        min_rank_n=args.min_rank_n,
    )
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
