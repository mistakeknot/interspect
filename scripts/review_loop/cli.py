"""Command line for the review-loop job.

    review_loop freeze    --receipts DIR --week 2026-W44 --run-at ISO --out FILE
    review_loop sample    --snapshot FILE --out FILE
    review_loop aggregate --snapshot FILE --sample FILE --judgments FILE --report FILE [--digest FILE]
    review_loop run       --receipts DIR --out-root DIR --clavain-root DIR --decision-context FILE
                          [--week 2026-W44] [--text-root DIR ...] [--no-calibration]

Each step reads and writes JSON files, so a week can be replayed byte-for-byte
from its snapshot. Nothing here edits policy or files an issue.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import sys

from . import core, driver

CODE_VERSION = "review-loop-1"


def _read_receipts(directory: pathlib.Path) -> list[dict]:
    rows = []
    for path in sorted(directory.rglob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


def _write(path: str, obj) -> None:
    pathlib.Path(path).write_text(json.dumps(obj, sort_keys=True, indent=2) + "\n")


def _load(path: str):
    return json.loads(pathlib.Path(path).read_text())


def cmd_freeze(a) -> int:
    rows = _read_receipts(pathlib.Path(a.receipts))
    receipts = core.load_receipts(rows)
    run_at = core.parse_time(a.run_at)
    try:
        snap = core.freeze(receipts, a.week, run_at, code_version=CODE_VERSION)
    except ValueError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    snap["dropped_unattributable"] = len(rows) - len(receipts)
    _write(a.out, snap)
    print(f"froze {a.week}: {len(snap['population']['frame'])} frame PRs, "
          f"{snap['population']['n_block_receipts']} BLOCK receipts")
    return 0


def cmd_sample(a) -> int:
    snap = _load(a.snapshot)
    drawn = core.draw(snap["population"]["frame"], snap["manifest"]["bootstrap_seed"])
    _write(a.out, drawn)
    print(f"sampled {len(drawn['sample'])} PRs")
    return 0


def cmd_aggregate(a) -> int:
    snap = _load(a.snapshot)
    drawn = _load(a.sample)
    judgments = _load(a.judgments)
    try:
        agg = core.aggregate(drawn["sample"], judgments, snap["manifest"], snap["population"])
    except ValueError as exc:
        print(f"refusing to aggregate: {exc}", file=sys.stderr)
        return 2
    mechs = core.mechanism_counts(drawn["sample"], judgments)
    proposals = core.backlog_proposals(mechs, judgments.get("_changes") if isinstance(judgments, dict) else None)
    recoverable = _recovered(drawn["sample"], judgments)
    report = core.render_report(snap["manifest"], snap["population"], drawn["allocation"], agg,
                                mechs, proposals, recoverable)
    pathlib.Path(a.report).write_text(report)
    if a.digest:
        pathlib.Path(a.digest).write_text(core.digest_block(snap["manifest"], agg, proposals, recoverable))
    print(f"L={agg['L']:.4f} U={agg['U']:.4f}")
    return 0


def cmd_run(a) -> int:
    now = core.parse_time(a.run_at)
    out_root = pathlib.Path(a.out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    receipt_rows = driver.read_receipts(pathlib.Path(a.receipts))
    index = driver.TextIndex([pathlib.Path(r) for r in a.text_root], receipts=receipt_rows)
    selected_root = pathlib.Path(a.clavain_root)
    try:
        policy = selected_root / "config" / "routing.yaml"
        env = driver.Env(
            evidence=driver.make_real_evidence(index),
            dispatch=driver.make_real_dispatch(selected_root, pathlib.Path(a.decision_context), pathlib.Path(a.ledger)),
            quota=driver.real_quota,
            now=lambda: now,
            policy_sha256=lambda: hashlib.sha256(policy.read_bytes()).hexdigest(),
            log_call=lambda row: print(json.dumps(row, sort_keys=True), file=sys.stderr, flush=True))
        summary = driver.run_week(env, receipt_rows, out_root,
                                  week=a.week, with_calibration=not a.no_calibration)
    except ValueError as exc:
        print(f"refusing to run: {exc}", file=sys.stderr)
        return 2
    except driver.Paused as exc:
        print(f"paused: {exc}; rerun to resume", file=sys.stderr)
        return 3
    except driver.Blocked as exc:
        print(str(exc), file=sys.stderr)
        return 5
    except (RuntimeError, OSError) as exc:
        print(f"judge dispatch failed: {exc}; finished calls are kept, rerun to resume", file=sys.stderr)
        return 4
    print(json.dumps(summary, sort_keys=True))
    print(f"finding text by source: {json.dumps(index.source_counts, sort_keys=True)}", file=sys.stderr)
    return 0


def _recovered(sample: list[dict], judgments: dict) -> dict:
    total = rec = 0
    for s in sample:
        j = judgments.get(s["pr"])
        for r in (j["receipts"] if j else []):
            total += 1
            if r.get("text_recovered", True):
                rec += 1
    return {"recovered": rec, "total": total}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="review_loop")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("freeze")
    f.add_argument("--receipts", required=True)
    f.add_argument("--week", required=True)
    f.add_argument("--run-at", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    f.add_argument("--out", required=True)
    f.set_defaults(fn=cmd_freeze)
    s = sub.add_parser("sample")
    s.add_argument("--snapshot", required=True)
    s.add_argument("--out", required=True)
    s.set_defaults(fn=cmd_sample)
    g = sub.add_parser("aggregate")
    g.add_argument("--snapshot", required=True)
    g.add_argument("--sample", required=True)
    g.add_argument("--judgments", required=True)
    g.add_argument("--report", required=True)
    g.add_argument("--digest")
    g.set_defaults(fn=cmd_aggregate)
    r = sub.add_parser("run")
    r.add_argument("--receipts", required=True)
    r.add_argument("--out-root", required=True)
    r.add_argument("--clavain-root", required=True)
    r.add_argument("--decision-context", required=True)
    r.add_argument("--ledger", default=str(pathlib.Path.home() / ".local/state/clavain/dispatch-receipts.jsonl"))
    r.add_argument("--week")
    r.add_argument("--text-root", action="append", default=[])
    r.add_argument("--run-at", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    r.add_argument("--no-calibration", action="store_true")
    r.set_defaults(fn=cmd_run)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    raise SystemExit(main())
