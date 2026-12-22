"""Tests for scripts/learning_loop: ingest, classification, census and proposals.

Run directly:
    python3 -B tests/test_learning_loop.py
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from learning_loop.census import CONFOUNDING_CAVEAT, build_census, render_census_markdown
from learning_loop.classify import FilterConfig, RowClassifier
from learning_loop.cli import main as cli_main
from learning_loop.ingest import (
    _finalize_stats,
    _JoinIndex,
    _new_source_stats,
    _pick_work_item,
    _tally_event,
    build_manual_event,
    collect_events,
)
from learning_loop.normalize import (
    extract_work_refs,
    normalize_defect_class,
    normalize_model,
    normalize_verdict,
    parse_verdict_block,
)
from learning_loop.proposals import generate_proposals
from learning_loop.store import SCHEMA_SQL, LearningLoopStore, StoreError, resolve_db_path


def _make_intercore_db(path: pathlib.Path, *, review_events=(), routing_decisions=()) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE review_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT,
            finding_id TEXT NOT NULL,
            agents_json TEXT NOT NULL,
            resolution TEXT NOT NULL,
            dismissal_reason TEXT,
            chosen_severity TEXT NOT NULL,
            impact TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'disagreement_resolved',
            session_id TEXT,
            project_dir TEXT,
            created_at INTEGER NOT NULL DEFAULT 1780000000
        );
        CREATE TABLE routing_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            dispatch_id TEXT,
            run_id TEXT,
            session_id TEXT,
            bead_id TEXT,
            project_dir TEXT,
            phase TEXT,
            agent TEXT,
            category TEXT,
            selected_model TEXT,
            rule_matched TEXT,
            context_json TEXT,
            decided_at INTEGER
        );
        """
    )
    for row in review_events:
        con.execute(
            "INSERT INTO review_events (run_id, finding_id, agents_json, resolution, dismissal_reason, chosen_severity, impact, event_type, session_id, project_dir, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    for row in routing_decisions:
        if len(row) == 6:
            con.execute(
                "INSERT INTO routing_decisions (dispatch_id, bead_id, agent, selected_model, context_json, decided_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                row,
            )
        else:
            con.execute(
                "INSERT INTO routing_decisions (dispatch_id, bead_id, project_dir, agent, selected_model, context_json, decided_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                row,
            )
    con.commit()
    con.close()


def _make_t3_db(path: pathlib.Path, subagents: list[tuple]) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE orchestration_v2_projection_subagents (
            subagent_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            payload_json TEXT
        );
        """
    )
    for row in subagents:
        con.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?, ?, ?, ?, ?, ?)",
            row,
        )
    con.commit()
    con.close()


class LearningLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.state_db = self.fake_home / ".local" / "state" / "interspect" / "learning-loop.db"
        self.orig_cwd = pathlib.Path.cwd()

    def tearDown(self) -> None:
        os.chdir(self.orig_cwd)
        self._tmp.cleanup()

    # --- 1. Normalization ---
    def test_normalization_models_and_verdicts(self) -> None:
        self.assertEqual(normalize_model("claude/claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(normalize_model("anthropic/claude-opus-5-5"), "claude-opus-5-5")
        self.assertEqual(normalize_model("codex/gpt-6.1-sol"), "gpt-6.1-sol")
        self.assertEqual(normalize_model("claude:claude-sonnet-5-5"), "claude-sonnet-5-5")
        self.assertEqual(normalize_model("claude-sonnet-5-5:some-role"), "claude-sonnet-5-5")
        self.assertIsNone(normalize_model(None))
        self.assertIsNone(normalize_model(""))
        self.assertIsNone(normalize_model("unknown"))
        self.assertIsNone(normalize_model("none"))
        self.assertIsNone(normalize_model("other-model"))
        self.assertIsNone(normalize_model("identity"))
        self.assertIsNone(normalize_model("claude"))

        self.assertEqual(normalize_verdict("PASS"), "PASS")
        self.assertEqual(normalize_verdict("ACCEPT"), "PASS")
        self.assertEqual(normalize_verdict("PASS WITH NOTES"), "PASS_WITH_NOTES")
        self.assertEqual(normalize_verdict("PASS-NOTES"), "PASS_WITH_NOTES")
        self.assertEqual(normalize_verdict("approve-with-changes"), "PASS_WITH_NOTES")
        self.assertEqual(normalize_verdict("BLOCK"), "BLOCK")
        self.assertEqual(normalize_verdict("REJECT"), "BLOCK")
        self.assertEqual(normalize_verdict("revise"), "BLOCK")
        self.assertEqual(normalize_verdict(None), "UNKNOWN")
        self.assertEqual(normalize_verdict(""), "UNKNOWN")
        self.assertEqual(normalize_verdict("NONE"), "UNKNOWN")
        self.assertEqual(normalize_verdict("maybe later"), "UNKNOWN")

        self.assertEqual(normalize_defect_class("operational-slip"), "operational-slip")
        self.assertEqual(normalize_defect_class("semantic-drift"), "semantic-drift")
        self.assertIsNone(normalize_defect_class("something-else"))

        parsed = parse_verdict_block(
            "--- VERDICT ---\nSTATUS: pass\nFINDINGS: 3 (P0: 0, P1: 1, P2: 1, P3: 1)\n"
            "SUMMARY: Reviewer verdict: PASS WITH NOTES.\n---"
        )
        self.assertEqual(parsed["verdict"], "PASS_WITH_NOTES")
        self.assertEqual(parsed["findings_total"], 3)
        self.assertEqual(parsed["blocking_findings"], 1)

        parsed_err = parse_verdict_block(
            "--- VERDICT ---\nSTATUS: error\nFINDINGS: unknown\nSUMMARY: quota_exhausted\n---"
        )
        self.assertEqual(parsed_err["verdict"], "UNKNOWN")
        self.assertIsNone(parsed_err["findings_total"])

    # --- 2. Duplicate event (single & cross-source) ---
    def test_duplicate_event_single_and_cross_source(self) -> None:
        reviews_dir = self.root / "reviews"
        (reviews_dir / "org__repo").mkdir(parents=True)
        (reviews_dir / "org__repo" / "1-aaa.json").write_text(
            json.dumps({
                "kind": "cross-lab-review-receipt",
                "dispatch_id": "disp-001",
                "attempt_id": "att-1",
                "repo": "org/repo",
                "pr": 1,
                "head_sha": "a" * 40,
                "bead_id": "proj-100",
                "producer_identity": "claude/claude-sonnet-5-5",
                "reviewer_identity": "gpt-6.1-sol",
                "verdict": "BLOCK",
                "findings": [{"severity": "P1"}, {"severity": "P3"}],
                "created_at": "2026-12-01T10:00:00Z",
            }),
            encoding="utf-8",
        )
        dr_path = self.root / "dispatch-receipts.jsonl"
        dr_path.write_text(
            json.dumps({
                "dispatch_id": "disp-001",
                "attempt_id": "att-1",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "FAIL",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "repository": "org/repo",
                "pr_number": 1,
                "tokens_in": 20000,
                "tokens_out": 800,
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:01:00Z",
            }) + "\n",
            encoding="utf-8",
        )
        ic_path = self.root / "intercore.db"
        _make_intercore_db(
            ic_path,
            routing_decisions=[(
                "disp-001",
                "proj-100",
                "/srv/work/org-repo",
                "cross-lab-review",
                "gpt-6.1-sol",
                json.dumps({
                    "state": "completed",
                    "terminal": True,
                    "attempt_id": "att-1",
                    "producer_identity": "claude-sonnet-5-5",
                    "result": {"verdict": "BLOCK"},
                }),
                1780000100,
            )],
        )

        events, sources, _ = collect_events(
            reviews_dir=reviews_dir,
            intercore_db=ic_path,
            dispatch_receipts=dr_path,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["source_kind"], "clavain_review_receipt")
        self.assertEqual(events[0]["findings_total"], 2)
        self.assertEqual(events[0]["blocking_findings"], 1)
        self.assertEqual(sources["intercore"]["skipped_dup"], 1)
        self.assertEqual(sources["dispatch_receipts"]["skipped_dup"], 1)

        store = LearningLoopStore(self.state_db)
        first = store.insert_events(events)
        second = store.insert_events(events)
        self.assertEqual(first, {"inserted": 1, "upgraded": 0, "duplicates": 0})
        self.assertEqual(second, {"inserted": 0, "upgraded": 0, "duplicates": 1})
        self.assertEqual(len(store.read_all_events()), 1)

        # Non-terminal started row must NOT shadow terminal completed row;
        # observed_model="unknown" must fall back to model.
        ic_started = self.root / "intercore-started.db"
        _make_intercore_db(
            ic_started,
            routing_decisions=[
                (
                    "disp-002",
                    "proj-101",
                    "/srv/work/org-repo",
                    "cross-lab-review",
                    "gpt-6.1-sol",
                    json.dumps({"state": "started", "terminal": False, "attempt_id": "a1"}),
                    1780000200,
                ),
                (
                    "disp-002",
                    "proj-101",
                    "/srv/work/org-repo",
                    "cross-lab-review",
                    "gpt-6.1-sol",
                    json.dumps({
                        "state": "completed",
                        "terminal": True,
                        "attempt_id": "a1",
                        "producer_identity": "claude-sonnet-5-5",
                        "result": {"verdict": "--- VERDICT ---\nSTATUS: pass\nFINDINGS: 1 (P0: 0, P1: 0, P2: 0, P3: 1)\nSUMMARY: Reviewer verdict: PASS WITH NOTES.\n---"},
                    }),
                    1780000210,
                ),
            ],
        )
        dr_obs = self.root / "dispatch-observed-unknown.jsonl"
        dr_obs.write_text(
            json.dumps({
                "dispatch_id": "disp-003",
                "attempt_id": "a1",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "PASS",
                "observed_model": "unknown",
                "model": "claude-opus-5-5",
                "producer_identity": "gpt-6.1-sol",
                "repository": "org/repo",
                "pr_number": 3,
                "tokens_in": 25000,
                "tokens_out": 900,
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:30Z",
            }) + "\n",
            encoding="utf-8",
        )
        ev_reg, _, _ = collect_events(intercore_db=ic_started, dispatch_receipts=dr_obs)
        self.assertEqual(len(ev_reg), 2)
        by_src = {e["source_kind"]: e for e in ev_reg}
        self.assertEqual(by_src["intercore_routing_decision"]["verdict"], "PASS_WITH_NOTES")
        self.assertEqual(by_src["intercore_routing_decision"]["findings_total"], 1)
        self.assertEqual(by_src["clavain_dispatch_receipt"]["reviewer_model"], "claude-opus-5-5")

    # --- 3. Missing model ---
    def test_missing_model_stays_null_and_never_ranked(self) -> None:
        events = [
            build_manual_event({
                "event_kind": "review_verdict",
                "source_id": f"m-{i}",
                "pr_ref": f"org/repo#{i + 1}",
                "producer_model": "unknown",
                "reviewer_model": None,
                "verdict": "BLOCK" if i % 2 == 0 else "PASS",
            })
            for i in range(12)
        ]
        store = LearningLoopStore(self.state_db)
        store.insert_events(events)
        stored = store.read_all_events()
        self.assertEqual(len(stored), 12)
        self.assertTrue(all(e["producer_model"] is None for e in stored))
        self.assertTrue(all(e["reviewer_model"] is None for e in stored))

        census = build_census(stored, min_rank_n=10)
        self.assertEqual(census["totals"]["unknown_producer_reviews"], 12)
        self.assertEqual(census["totals"]["unknown_reviewer_reviews"], 12)
        row = census["by_producer_model"][0]
        self.assertIsNone(row["producer_model"])
        self.assertFalse(row["rank_eligible"])
        self.assertIsNone(row["rank"])
        self.assertEqual(row["reject_rate"], 0.5)
        self.assertEqual(row["reject_rate_n"], 12)

    # --- 4. Unknown verdict / verdictless separation ---
    def test_unknown_verdict_reported_separately_from_review_verdicts(self) -> None:
        events = [
            build_manual_event({
                "event_kind": "review_verdict",
                "source_id": "u-1",
                "pr_ref": "org/repo#1",
                "producer_model": "model-x",
                "reviewer_model": "model-r",
                "verdict": "totally-unparseable-text",
            }),
            build_manual_event({
                "event_kind": "review_verdict",
                "source_id": "u-2",
                "pr_ref": "org/repo#2",
                "producer_model": "model-x",
                "reviewer_model": "model-r",
                "verdict": None,
            }),
            build_manual_event({
                "event_kind": "review_verdict",
                "source_id": "u-3",
                "pr_ref": "org/repo#3",
                "producer_model": "model-x",
                "reviewer_model": "model-r",
                "verdict": "BLOCK",
            }),
            build_manual_event({
                "event_kind": "review_verdict",
                "source_id": "u-4",
                "pr_ref": "org/repo#4",
                "producer_model": "model-x",
                "reviewer_model": "model-r",
                "verdict": "PASS",
            }),
        ]
        census = build_census(events, min_rank_n=10)
        # Only 2 rows have real verdicts; the 2 verdict-less rows are reported separately!
        self.assertEqual(census["totals"]["review_verdicts_total"], 2)
        self.assertEqual(census["totals"]["verdictless_dispatches_total"], 2)
        self.assertEqual(census["verdictless_dispatches"]["total"], 2)

        row = census["by_producer_model"][0]
        self.assertEqual(row["reviews_with_verdict"], 2)
        self.assertEqual(row["verdictless_dispatches_n"], 2)
        self.assertEqual(row["reject_rate"], 0.5)  # 1 BLOCK / 2 verdicts
        self.assertEqual(row["reject_rate_n"], 2)
        self.assertEqual(row["verdictless_rate"], 0.5)
        self.assertEqual(row["verdictless_rate_n"], 4)

        # All-verdictless set -> 0 review verdicts, reject_rate is None (null) with n=0
        only_unk = build_census(events[:2], min_rank_n=10)
        self.assertEqual(only_unk["totals"]["review_verdicts_total"], 0)
        self.assertEqual(only_unk["totals"]["verdictless_dispatches_total"], 2)
        self.assertIsNone(only_unk["totals"]["reject_rate"])
        self.assertEqual(only_unk["totals"]["reject_rate_n"], 0)

    # --- 5. Synthetic exclusion & per-source/per-rule counts ---
    def test_synthetic_rows_excluded_and_counted_per_source_and_rule(self) -> None:
        reviews_dir = self.root / "reviews"
        (reviews_dir / "org__repo").mkdir(parents=True)
        # Non-receipt sidecar JSON (e.g. notes/accepted_failures) -> excluded(non_receipt_sidecar)
        (reviews_dir / "org__repo" / "1-notes.json").write_text(
            json.dumps({"notes": "sidecar", "receipt_sha256": "abc"}),
            encoding="utf-8",
        )
        # Real receipt -> included
        (reviews_dir / "org__repo" / "2-real.json").write_text(
            json.dumps({
                "kind": "cross-lab-review-receipt",
                "dispatch_id": "d-real-1",
                "repo": "org/repo",
                "pr": 2,
                "head_sha": "c" * 40,
                "producer_identity": "claude-sonnet-5-5",
                "reviewer_identity": "gpt-6.1-sol",
                "verdict": "BLOCK",
                "created_at": "2026-12-01T10:00:00Z",
            }),
            encoding="utf-8",
        )

        # Dispatch receipts with 4 distinct synthetic signatures + 1 real review
        dr_path = self.root / "dispatch-receipts.jsonl"
        dr_rows = [
            # 1. o/r synthetic repo
            {
                "dispatch_id": "d-syn-or",
                "role": "cross-lab-review",
                "outcome": "completed",
                "repository": "o/r",
                "pr_number": 7,
                "verdict_class": "PASS",
                "model": "gpt-6.2-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # 2. fixture model gpt-9-fixture-b
            {
                "dispatch_id": "d-syn-fixmodel",
                "role": "plan-review",
                "outcome": "completed",
                "verdict_class": "PASS",
                "model": "gpt-9-fixture-b",
                "producer_identity": "gpt-9-fixture-producer",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # 3. tiny token stub (10 + 9 = 19 tokens, no repo/bead)
            {
                "dispatch_id": "d-syn-tinytok",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "PASS",
                "model": "claude-opus-5-5",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 10,
                "tokens_out": 9,
                "usage_status": "complete",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # 4. instant zero-token PASS stub (no repo, no bead, <=2s, 0 tokens, PASS)
            {
                "dispatch_id": "d-syn-instpass",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "PASS",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # 5. genuine real review
            {
                "dispatch_id": "d-real-dr",
                "role": "cross-lab-review",
                "outcome": "completed",
                "repository": "org/app",
                "pr_number": 99,
                "verdict_class": "PASS",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 30000,
                "tokens_out": 1200,
                "usage_status": "complete",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:45Z",
            },
        ]
        dr_path.write_text("\n".join(json.dumps(r) for r in dr_rows) + "\n", encoding="utf-8")

        # Intercore routing_decisions:
        # - bd-parent-1 synthetic bead
        # - /tmp/bats-run temp_workdir
        # - duplicate of d-syn-or (inherits o/r via pre-scan and MUST be excluded, NOT slip through as real!)
        ic_path = self.root / "intercore.db"
        _make_intercore_db(
            ic_path,
            routing_decisions=[
                (
                    "d-ic-bead",
                    "bd-parent-1",
                    "/srv/work/org-repo",
                    "plan-review",
                    "claude-opus-5-5",
                    json.dumps({"state": "completed", "terminal": True, "producer_identity": "gpt-6.1-sol", "result": {"verdict": "PASS"}}),
                    1780000100,
                ),
                (
                    "d-ic-tmp",
                    None,
                    "/tmp/bats-run-abc/work",
                    "cross-lab-review",
                    "gpt-6.1-sol",
                    json.dumps({"state": "completed", "terminal": True, "producer_identity": "claude-sonnet-5-5", "result": {"verdict": "PASS"}}),
                    1780000105,
                ),
                (
                    "d-syn-or",
                    None,
                    "/srv/work/org-repo",
                    "cross-lab-review",
                    "gpt-6.2-sol",
                    json.dumps({"state": "completed", "terminal": True, "producer_identity": "claude-sonnet-5-5", "result": {"verdict": "PASS"}}),
                    1780000110,
                ),
            ],
        )

        events, sources, _ = collect_events(
            reviews_dir=reviews_dir,
            intercore_db=ic_path,
            dispatch_receipts=dr_path,
        )
        census = build_census(events, sources=sources, min_rank_n=10)

        # Headline includes ONLY the 2 real reviews (1 BLOCK + 1 PASS -> 50.0% reject rate, n=2)
        self.assertEqual(census["totals"]["review_verdicts_total"], 2)
        self.assertEqual(census["totals"]["reject_rate"], 0.5)
        self.assertEqual(census["totals"]["reject_rate_n"], 2)

        # Excluded rows are NEVER dropped silently: counted per source and per rule!
        ex = census["excluded"]
        self.assertEqual(ex["total"], 7)
        self.assertEqual(ex["by_reason"]["non_receipt_sidecar"], 1)
        self.assertEqual(ex["by_reason"]["synthetic_repo"], 1)  # d-syn-or caught in intercore & deduped in dr
        self.assertEqual(ex["by_reason"]["fixture_model"], 1)
        self.assertEqual(ex["by_reason"]["tiny_token_stub"], 1)
        self.assertEqual(ex["by_reason"]["instant_zero_token_pass_stub"], 1)
        self.assertEqual(ex["by_reason"]["synthetic_bead"], 1)
        self.assertEqual(ex["by_reason"]["temp_workdir"], 1)
        self.assertEqual(sources["clavain_reviews"]["excluded_by_rule"]["non_receipt_sidecar"], 1)
        self.assertEqual(sources["intercore"]["excluded_by_rule"]["synthetic_repo"], 1)

    # --- 6. Genuine fast review kept; ambiguous rows go to unclassified outside headline ---
    def test_genuine_fast_review_kept_and_unclassified_outside_headline(self) -> None:
        dr_path = self.root / "dispatch-fast.jsonl"
        rows = [
            # Genuine fast (1s) review WITH real repository provenance -> KEPT as real
            {
                "dispatch_id": "d-fast-real-repo",
                "role": "cross-lab-review",
                "outcome": "completed",
                "repository": "org/real-service",
                "pr_number": 42,
                "verdict_class": "FAIL",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # Genuine fast (1s) review WITH real bead provenance -> KEPT as real
            {
                "dispatch_id": "d-fast-real-bead",
                "role": "plan-review",
                "outcome": "completed",
                "bead_id": "proj-999",
                "verdict_class": "PASS",
                "model": "claude-opus-5-5",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:01:00Z",
                "ended_at": "2026-12-01T10:01:01Z",
            },
            # Ambiguous fast (1s) FAIL with NO repo and NO bead -> UNCLASSIFIED (outside headline!)
            {
                "dispatch_id": "d-ambig-fast-fail",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "FAIL",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:02:00Z",
                "ended_at": "2026-12-01T10:02:01Z",
            },
            # Ambiguous slow (15s) zero-token PASS with NO repo and NO bead -> UNCLASSIFIED (outside headline!)
            {
                "dispatch_id": "d-ambig-zerotok",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "PASS",
                "model": "gpt-6.1-sol",
                "producer_identity": "claude-sonnet-5-5",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:03:00Z",
                "ended_at": "2026-12-01T10:03:15Z",
            },
        ]
        dr_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        events, sources, _ = collect_events(dispatch_receipts=dr_path)
        census = build_census(events, sources=sources, min_rank_n=10)

        # Headline contains ONLY the 2 genuine fast reviews with real provenance (1 FAIL + 1 PASS -> 50%)
        self.assertEqual(census["totals"]["review_verdicts_total"], 2)
        self.assertEqual(census["totals"]["reject_rate"], 0.5)
        self.assertEqual(census["totals"]["reject_rate_n"], 2)

        # Unclassified contains the 2 ambiguous rows, counted by reason and outside headline rates
        un = census["unclassified"]
        self.assertEqual(un["total"], 2)
        self.assertEqual(un["by_reason"]["fast_no_provenance"], 1)
        self.assertEqual(un["by_reason"]["zero_token_no_provenance"], 1)
        self.assertEqual(census["totals"]["unclassified_total"], 2)

        # Persisted in DB and read back via census --db preserves excluded/unclassified separation
        store = LearningLoopStore(self.state_db)
        store.insert_events(events)
        census_from_db = build_census(store.read_all_events(), min_rank_n=10)
        self.assertEqual(census_from_db["totals"]["review_verdicts_total"], 2)
        self.assertEqual(census_from_db["unclassified"]["total"], 2)

    # --- 7. Configurable FilterConfig ---
    def test_filter_config_override(self) -> None:
        cfg = FilterConfig.from_dict({
            "extra_synthetic_repo_patterns": [r"^local-sandbox/"],
            "real_repo_allowlist": ["o/r"],
        })
        clf = RowClassifier(cfg)
        self.assertEqual(clf.classify(source_kind="clavain_dispatch_receipt", repo="local-sandbox/demo"), ("excluded", "synthetic_repo"))
        self.assertEqual(clf.classify(source_kind="clavain_dispatch_receipt", repo="o/r"), ("real", None))

    # --- 8. Wrong working directory ---
    def test_wrong_working_directory_writes_nothing_to_cwd(self) -> None:
        wrong_cwd = self.root / "wrong-cwd"
        wrong_cwd.mkdir()
        os.chdir(wrong_cwd)

        with self.assertRaises(StoreError) as ctx:
            resolve_db_path("local.db")
        self.assertEqual(ctx.exception.code, "invalid_db_path")

        with self.assertRaises(StoreError) as ctx:
            resolve_db_path(str(wrong_cwd / ".clavain" / "interspect" / "interspect.db"))
        self.assertEqual(ctx.exception.code, "wrong_working_directory")

        with self.assertRaises(StoreError) as ctx:
            resolve_db_path("/tmp/.clavain/interspect/interspect.db")
        self.assertEqual(ctx.exception.code, "forbidden_path")

        with self.assertRaises(StoreError) as ctx:
            resolve_db_path("/tmp/foo.db")
        self.assertEqual(ctx.exception.code, "forbidden_path")

        env = dict(os.environ)
        env["HOME"] = str(self.fake_home)
        env.pop("XDG_STATE_HOME", None)
        env.pop("INTERSPECT_LOOP_DB", None)
        env["PYTHONPATH"] = str(SCRIPTS_DIR)

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "learning_loop",
                "record",
                "--event-kind",
                "review_verdict",
                "--source-id",
                "cwd-check-1",
                "--pr-ref",
                "org/repo#9",
                "--producer-model",
                "model-a",
                "--reviewer-model",
                "model-b",
                "--verdict",
                "PASS",
            ],
            cwd=str(wrong_cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(list(wrong_cwd.iterdir()), [], "Must NOT write any file or directory into CWD")
        self.assertTrue(self.state_db.exists())

        os.chdir(self.fake_home)
        with self.assertRaises(StoreError) as ctx:
            resolve_db_path(None, env={"HOME": str(self.fake_home)})
        self.assertEqual(ctx.exception.code, "wrong_working_directory")

    # --- 9. Database missing or locked ---
    def test_database_missing_and_locked(self) -> None:
        missing_ic = self.root / "missing-intercore.db"
        missing_t3 = self.root / "missing-t3.db"
        missing_rev = self.root / "missing-reviews"
        missing_rul = self.root / "missing-rulings.jsonl"

        events, sources, _ = collect_events(
            reviews_dir=missing_rev,
            intercore_db=missing_ic,
            t3_db=missing_t3,
            rulings=missing_rul,
            timeout=0.1,
        )
        self.assertEqual(events, [])
        self.assertEqual(sources["intercore"]["status"], "missing")
        self.assertEqual(sources["t3"]["status"], "missing")
        self.assertEqual(sources["clavain_reviews"]["status"], "missing")
        self.assertEqual(sources["rulings"]["status"], "missing")
        self.assertFalse(missing_ic.exists())
        self.assertFalse(missing_t3.exists())

        missing_target = self.root / "never-created.db"
        rc = cli_main(["census", "--db", str(missing_target), "--sqlite-timeout", "0.1"])
        self.assertNotEqual(rc, 0)
        self.assertFalse(missing_target.exists())

        locked_ic = self.root / "locked-intercore.db"
        _make_intercore_db(locked_ic)
        holder = sqlite3.connect(str(locked_ic), isolation_level=None)
        try:
            holder.execute("BEGIN EXCLUSIVE")
            events2, sources2, _ = collect_events(intercore_db=locked_ic, timeout=0.05)
            self.assertEqual(events2, [])
            self.assertEqual(sources2["intercore"]["status"], "locked")
        finally:
            holder.execute("ROLLBACK")
            holder.close()

        store = LearningLoopStore(self.state_db, timeout=0.05)
        store.ensure_schema()
        holder2 = sqlite3.connect(str(self.state_db), isolation_level=None)
        try:
            holder2.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(StoreError) as ctx:
                store.insert_events([
                    build_manual_event({
                        "event_kind": "review_verdict",
                        "source_id": "lock-1",
                        "pr_ref": "org/repo#1",
                        "verdict": "PASS",
                    })
                ])
            self.assertEqual(ctx.exception.code, "locked")
        finally:
            holder2.execute("ROLLBACK")
            holder2.close()

    # --- 10. Census, first-round rate, confounding caveat, n<10 guard, proposals ---
    def test_census_first_round_rate_ranking_and_proposals(self) -> None:
        events: list[dict] = []
        # Producer 'model-high-reject': 6 PRs, 5 blocked on round 1 (4 later pass), 1 passes on round 1
        # -> 6 BLOCK + 4 PASS + 1 PASS? Let's make 6 BLOCK + 4 PASS = 10 reviews across 6 PRs:
        # PR 100..103: round 1 BLOCK, round 2 PASS (4 PRs, 8 reviews)
        # PR 104: round 1 BLOCK, round 2 BLOCK (1 PR, 2 reviews)
        # Wait: let's add PR 105: round 1 PASS (1 PR, 1 review) -> 11 reviews, 6 BLOCK (54.5%), first-round BLOCK = 5/6 (83.3%)!
        for i in range(4):
            events.append(build_manual_event({
                "event_kind": "review_verdict",
                "source_id": f"hr-b-{i}",
                "pr_ref": f"org/repo#{100 + i}",
                "producer_model": "model-high-reject",
                "reviewer_model": "rev-strict",
                "verdict": "BLOCK",
                "findings_total": 3,
                "blocking_findings": 1,
                "occurred_at": f"2026-12-0{i + 1}T10:00:00Z",
            }))
            events.append(build_manual_event({
                "event_kind": "review_verdict",
                "source_id": f"hr-p-{i}",
                "pr_ref": f"org/repo#{100 + i}",
                "producer_model": "model-high-reject",
                "reviewer_model": "rev-strict",
                "verdict": "PASS",
                "findings_total": 0,
                "blocking_findings": 0,
                "occurred_at": f"2026-12-0{i + 1}T11:00:00Z",
            }))
        events.append(build_manual_event({
            "event_kind": "review_verdict",
            "source_id": "hr-b-4a",
            "pr_ref": "org/repo#104",
            "producer_model": "model-high-reject",
            "reviewer_model": "rev-strict",
            "verdict": "BLOCK",
            "occurred_at": "2026-12-05T10:00:00Z",
        }))
        events.append(build_manual_event({
            "event_kind": "review_verdict",
            "source_id": "hr-b-4b",
            "pr_ref": "org/repo#104",
            "producer_model": "model-high-reject",
            "reviewer_model": "rev-strict",
            "verdict": "BLOCK",
            "occurred_at": "2026-12-05T11:00:00Z",
        }))
        events.append(build_manual_event({
            "event_kind": "review_verdict",
            "source_id": "hr-p-5",
            "pr_ref": "org/repo#105",
            "producer_model": "model-high-reject",
            "reviewer_model": "rev-strict",
            "verdict": "PASS",
            "occurred_at": "2026-12-06T10:00:00Z",
        }))

        for i in range(10):
            events.append(build_manual_event({
                "event_kind": "review_verdict",
                "source_id": f"cl-{i}",
                "pr_ref": f"org/repo#{200 + i}",
                "producer_model": "model-clean",
                "reviewer_model": "rev-balanced",
                "verdict": "BLOCK" if i == 0 else "PASS",
                "findings_total": 1 if i == 0 else 0,
                "blocking_findings": 1 if i == 0 else 0,
                "occurred_at": f"2026-12-10T1{i}:00:00Z",
            }))
        for i in range(9):
            events.append(build_manual_event({
                "event_kind": "review_verdict",
                "source_id": f"sm-{i}",
                "pr_ref": f"org/repo#{300 + i}",
                "producer_model": "model-small",
                "reviewer_model": "rev-balanced",
                "verdict": "BLOCK",
                "occurred_at": f"2026-12-11T1{i}:00:00Z",
            }))
        for i in range(2):
            events.append(build_manual_event({
                "event_kind": "agent_override",
                "source_id": f"esc-{i}",
                "pr_ref": f"org/repo#{100 + i}",
                "producer_model": "model-high-reject",
                "reviewer_model": "rev-balanced",
                "override_kind": "escaped_defect",
                "defect_class": "semantic-drift",
                "escaped_from": f"org/repo#{100 + i}",
            }))

        census = build_census(events, min_rank_n=10)
        by_prod = {r["producer_model"]: r for r in census["by_producer_model"]}

        # n=9 stays unranked
        self.assertFalse(by_prod["model-small"]["rank_eligible"])
        self.assertIsNone(by_prod["model-small"]["rank"])
        self.assertEqual(by_prod["model-small"]["reject_rate_n"], 9)

        # First-round reject rate vs all-rounds reject rate
        hr = by_prod["model-high-reject"]
        self.assertEqual(hr["rank"], 1)
        self.assertEqual(hr["reject_rate"], round(6 / 11, 4))
        self.assertEqual(hr["reject_rate_n"], 11)
        self.assertEqual(hr["first_round_blocks"], 5)
        self.assertEqual(hr["first_round_n"], 6)
        self.assertEqual(hr["first_round_reject_rate"], round(5 / 6, 4))
        self.assertEqual(hr["total_fix_rounds"], 5)
        self.assertEqual(hr["escaped_defects"], 2)

        proposals = generate_proposals(census, min_rank_n=10)
        ids = {p["proposal_id"] for p in proposals}
        self.assertIn("routing-producer-reject-model-high-reject", ids)
        self.assertIn("checklist-escaped-defects-model-high-reject", ids)
        self.assertNotIn("routing-producer-reject-model-small", ids)
        self.assertTrue(all(p["auto_apply"] is False for p in proposals))

        md = render_census_markdown(census, proposals=proposals)
        self.assertIn(CONFOUNDING_CAVEAT, md)
        self.assertIn("First-round reject", md)
        self.assertIn("Real Verdict-Less Dispatches", md)
        self.assertIn("Unclassified Rows (Outside Headline Rates)", md)

    # --- 11. T3 & rulings join ---
    def test_t3_and_rulings_ingest(self) -> None:
        t3_path = self.root / "statev2.sqlite"
        _make_t3_db(
            t3_path,
            [
                (
                    "sub-impl-1",
                    "thr-parent-1",
                    "completed",
                    "2026-12-20T10:00:00Z",
                    "2026-12-20T10:05:00Z",
                    json.dumps({
                        "title": "Feature impl PR #77",
                        "model": "gemini-4-neon",
                        "prompt": "Implement org/app#77",
                        "result": "Done",
                    }),
                ),
                (
                    "sub-rev-1",
                    "thr-parent-1",
                    "completed",
                    "2026-12-20T10:06:00Z",
                    "2026-12-20T10:09:00Z",
                    json.dumps({
                        "title": "Code Review PR #77",
                        "executedModel": "gpt-6.3-astra",
                        "prompt": "Review org/app#77",
                        "result": "VERDICT: REJECT\nFINDINGS: 2 (P0: 0, P1: 1, P2: 1, P3: 0)",
                    }),
                ),
                (
                    "sub-fix-1",
                    "thr-parent-1",
                    "completed",
                    "2026-12-20T10:10:00Z",
                    "2026-12-20T10:15:00Z",
                    json.dumps({
                        "title": "Fix round 1 PR #77",
                        "model": "gemini-4-neon",
                        "prompt": "Fix org/app#77",
                        "result": "Fixed",
                    }),
                ),
            ],
        )
        rulings_path = self.root / "rulings.jsonl"
        rulings_path.write_text(
            "\n".join([
                json.dumps({
                    "id": "r-merge-77",
                    "kind": "merge",
                    "repo": "org/app",
                    "pr": 77,
                    "head_sha": "b" * 40,
                    "producer_identity": "gemini-4-neon",
                    "reviewer": "gpt-6.3-astra",
                    "ts": "2026-12-20T11:00:00Z",
                }),
                json.dumps({
                    "id": "r-esc-78",
                    "kind": "merge",
                    "repo": "org/app",
                    "pr": 78,
                    "escaped_from": "r-merge-77",
                    "class": "operational-slip",
                    "ts": "2026-12-20T12:00:00Z",
                }),
            ]) + "\n",
            encoding="utf-8",
        )

        events, sources, merged = collect_events(t3_db=t3_path, rulings=rulings_path)
        self.assertEqual(sources["t3"]["emitted_reviews"], 1)
        self.assertEqual(sources["t3"]["emitted_overrides"], 1)
        self.assertEqual(sources["rulings"]["emitted"], 1)
        self.assertIn("org/app#77", merged)

        rev = next(e for e in events if e["event_kind"] == "review_verdict")
        self.assertEqual(rev["producer_model"], "gemini-4-neon")
        self.assertEqual(rev["reviewer_model"], "gpt-6.3-astra")
        self.assertEqual(rev["verdict"], "BLOCK")

        esc = next(e for e in events if e["override_kind"] == "escaped_defect")
        self.assertEqual(esc["producer_model"], "gemini-4-neon")
        self.assertEqual(esc["reviewer_model"], "gpt-6.3-astra")
        self.assertEqual(esc["defect_class"], "operational-slip")
        self.assertEqual(esc["escaped_from"], "r-merge-77")

    # --- 12. Validator-replay symmetry, cached stub vs real cache, sidecar & failed synthetic retention ---
    def test_validator_replay_symmetry_and_failed_synthetic_not_dropped(self) -> None:
        # 1. parse_verdict_block handles Validator replay PASS & FAIL symmetrically, plus NEEDS-FIXES/NOT CLEAN
        self.assertEqual(
            parse_verdict_block("--- VERDICT ---\nSTATUS: pass\nSUMMARY: Validator replay PASS.\n---")["verdict"],
            "PASS",
        )
        self.assertEqual(
            parse_verdict_block("--- VERDICT ---\nSTATUS: warn\nSUMMARY: Validator replay FAIL: criterion not stated\n---")["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            parse_verdict_block("--- VERDICT ---\nSTATUS: warn\nSUMMARY: NEEDS-FIXES\n---")["verdict"],
            "BLOCK",
        )
        self.assertEqual(
            parse_verdict_block("--- VERDICT ---\nSTATUS: warn\nSUMMARY: NOT CLEAN\n---")["verdict"],
            "BLOCK",
        )
        # Disagreed block must stay UNKNOWN
        self.assertEqual(
            parse_verdict_block(
                "--- VERDICT ---\nSTATUS: warn\nSUMMARY: Validator replay PASS. (trailing verdict block disagreed: STATUS: warn)\n---"
            )["verdict"],
            "UNKNOWN",
        )

        # 2. Failed synthetic rows, 69-token cached stubs, .dispositions.json sidecars, and .tmp-tests/pytmp
        reviews_dir = self.root / "reviews-sym"
        (reviews_dir / "org__app").mkdir(parents=True)
        (reviews_dir / "org__app" / "10-abc.dispositions.json").write_text(
            json.dumps({"repo": "org/app", "pr": 10, "verdict": "PASS WITH NOTES"}),
            encoding="utf-8",
        )

        dr_path = self.root / "dr-sym.jsonl"
        dr_rows = [
            # Failed o/r row with no verdict must be counted as excluded:synthetic_repo, NOT silently dropped
            {
                "dispatch_id": "d-or-failed",
                "role": "cross-lab-review",
                "outcome": "failed",
                "repository": "o/r",
                "pr_number": 7,
                "verdict_class": "NONE",
                "model": "gpt-6.2-sol",
                "tokens_in": 0,
                "usage_status": "unavailable",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:01Z",
            },
            # 69-token cached Claude stub (10+9+30+20) with no provenance -> excluded:tiny_token_stub
            {
                "dispatch_id": "d-stub-69",
                "role": "plan-review",
                "outcome": "failed",
                "model": "claude-opus-5-5",
                "tokens_in": 10,
                "tokens_out": 9,
                "tokens_cached_in": 30,
                "tokens_cache_write_in": 20,
                "usage_status": "complete",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:00Z",
            },
            # Genuine cached review (tokens_in=10 but tokens_cached_in=50000) -> KEPT as real
            {
                "dispatch_id": "d-real-cached",
                "role": "cross-lab-review",
                "outcome": "completed",
                "verdict_class": "BLOCK",
                "model": "claude-opus-5-5",
                "producer_identity": "gpt-6.1-sol",
                "tokens_in": 10,
                "tokens_out": 400,
                "tokens_cached_in": 50000,
                "usage_status": "complete",
                "started_at": "2026-12-01T10:00:00Z",
                "ended_at": "2026-12-01T10:00:30Z",
            },
        ]
        dr_path.write_text("\n".join(json.dumps(r) for r in dr_rows) + "\n", encoding="utf-8")

        ic_path = self.root / "ic-sym.db"
        _make_intercore_db(
            ic_path,
            routing_decisions=[
                (
                    "d-pytmp-1",
                    None,
                    "/srv/workspace/.tmp-tests/pytmp/b3/test_case0",
                    "validation",
                    "gpt-6.1-sol",
                    json.dumps({"state": "failed", "terminal": True, "result": {}}),
                    1780000200,
                ),
            ],
        )

        events, sources, _ = collect_events(
            reviews_dir=reviews_dir,
            intercore_db=ic_path,
            dispatch_receipts=dr_path,
        )
        census = build_census(events, sources=sources, min_rank_n=10)
        self.assertEqual(census["totals"]["review_verdicts_total"], 1)
        self.assertEqual(census["excluded"]["by_reason"]["non_receipt_sidecar"], 1)
        self.assertEqual(census["excluded"]["by_reason"]["synthetic_repo"], 1)
        self.assertEqual(census["excluded"]["by_reason"]["tiny_token_stub"], 1)
        self.assertEqual(census["excluded"]["by_reason"]["temp_workdir"], 1)

    # --- 13. Public-repo hygiene check ---
    def test_package_has_no_home_paths_or_thread_ids(self) -> None:
        private = re.compile(r"/(?:home|Users)/[a-z]|\bthr_[A-Za-z0-9]")
        for py in (REPO_ROOT / "scripts" / "learning_loop").rglob("*.py"):
            self.assertIsNone(private.search(py.read_text(encoding="utf-8")), py.name)

    # --- 14. Migration, retries and identity ---
    def _event(self, **over):
        ev = {
            "dedup_key": "review_dispatch:d1:a1",
            "event_kind": "review_verdict",
            "source_kind": "clavain_review_receipt",
            "source_id": "d1",
            "verdict": "UNKNOWN",
            "classification": "real",
        }
        ev.update(over)
        return ev

    def test_v1_database_gains_columns_and_indexes(self) -> None:
        self.state_db.parent.mkdir(parents=True)
        v1 = re.sub(r"    classification TEXT.*?\n    classification_reason TEXT,\n", "", SCHEMA_SQL, flags=re.S)
        self.assertNotIn("classification", v1)
        con = sqlite3.connect(str(self.state_db))
        con.executescript(v1)
        con.execute(
            "INSERT INTO learning_events (dedup_key, event_kind, source_kind, source_id, recorded_at) "
            "VALUES ('old', 'review_verdict', 's', '1', 't')"
        )
        con.commit()
        con.close()
        store = LearningLoopStore(self.state_db)
        self.assertEqual(store.insert_events([self._event()])["inserted"], 1)
        self.assertEqual({e["dedup_key"] for e in store.read_all_events()}, {"old", "review_dispatch:d1:a1"})
        con = sqlite3.connect(str(self.state_db))
        names = {r[1] for r in con.execute("PRAGMA index_list(learning_events)")}
        con.close()
        self.assertIn("idx_le_class", names)

    def test_stored_unknown_takes_a_later_verdict_once(self) -> None:
        store = LearningLoopStore(self.state_db)
        store.insert_events([self._event(producer_model="claude-opus-5-6")])
        counts = store.insert_events([self._event(verdict="BLOCK", findings_total=2)])
        self.assertEqual(counts, {"inserted": 0, "upgraded": 1, "duplicates": 0})
        counts = store.insert_events([self._event(verdict="PASS")])
        self.assertEqual(counts, {"inserted": 0, "upgraded": 0, "duplicates": 1})
        (row,) = store.read_all_events()
        self.assertEqual((row["verdict"], row["findings_total"], row["producer_model"]), ("BLOCK", 2, "claude-opus-5-6"))

    def test_stored_excluded_row_is_not_upgraded(self) -> None:
        store = LearningLoopStore(self.state_db)
        store.insert_events([self._event(classification="excluded", classification_reason="temp_workdir")])
        self.assertEqual(store.insert_events([self._event(verdict="BLOCK")])["upgraded"], 0)

    def test_timeout_then_block_keeps_the_block(self) -> None:
        old_stats, new_stats = _new_source_stats(self.root), _new_source_stats(self.root)
        idx = _JoinIndex()
        first = self._event(pr_ref="org/app#7")
        self.assertTrue(idx.register_review(first, dispatch_id="d1", stats=old_stats))
        _tally_event(old_stats, first)
        _finalize_stats(old_stats)
        retry = self._event(dedup_key="review_dispatch:d1:a2", verdict="BLOCK", producer_model="claude-opus-5-6")
        self.assertFalse(idx.register_review(retry, dispatch_id="d1", stats=new_stats))
        self.assertEqual((first["verdict"], first["dedup_key"]), ("BLOCK", "review_dispatch:d1:a1"))
        self.assertEqual(old_stats["emitted"], 1)
        self.assertEqual((old_stats["real_verdict_bearing"], old_stats["real_verdictless"]), (1, 0))
        self.assertEqual(new_stats["emitted"], 0)
        self.assertEqual(idx.lookup(pr_ref="org/app#7")["verdict"], "BLOCK")
        # A later disagreeing verdict does not replace the first one.
        idx.register_review(self._event(dedup_key="x", verdict="PASS"), dispatch_id="d1", stats=new_stats)
        self.assertEqual(first["verdict"], "BLOCK")

    def test_accepted_finding_is_not_a_pass(self) -> None:
        db = self.root / "ic.db"
        _make_intercore_db(db, review_events=[
            ("run-1", "f-1", "{}", "accepted", None, "P2", "none", "disagreement_resolved", None, "/srv/app", 1780000000),
        ])
        events, _sources, _merged = collect_events(intercore_db=db)
        self.assertEqual([(e["event_kind"], e["verdict"]) for e in events], [("review_verdict", "UNKNOWN")])

    def test_pr_number_without_repo_is_not_an_identity(self) -> None:
        self.assertIsNone(_pick_work_item("#12", None))
        self.assertEqual(_pick_work_item("#12", "ab-1x2y"), "ab-1x2y")
        idx, stats = _JoinIndex(), _new_source_stats(self.root)

        def add(key, ref):
            idx.register_review(self._event(dedup_key=key, pr_ref=ref, producer_model="m-" + key), stats=stats)

        add("1", "#12")
        self.assertIsNone(idx.lookup(pr_ref="#12"))
        self.assertIsNone(idx.lookup(pr_ref="org/app#12"))
        add("2", "org/app#12")
        self.assertEqual(idx.lookup(pr_ref="app#12")["producer_model"], "m-2")
        self.assertIsNone(idx.lookup(pr_ref="other/app#12"))
        add("3", "other/app#12")
        self.assertIsNone(idx.lookup(pr_ref="app#12"))
        self.assertEqual(idx.lookup(pr_ref="org/app#12")["producer_model"], "m-2")

    def test_bead_ids_are_not_ordinary_words(self) -> None:
        for text in ("pre-merge check", "re-check it", "gpt-astra", "gpt-5sol", "pr-1234", "utf-8abc"):
            self.assertIsNone(extract_work_refs(text)["bead_id"], text)
        self.assertEqual(extract_work_refs("pre-merge for ab-1x2y.3")["bead_id"], "ab-1x2y.3")
        self.assertEqual(extract_work_refs("Review: bead=ab-wxyz round=1")["bead_id"], "ab-wxyz")

    def test_verdict_spellings(self) -> None:
        for text in ("NEEDS FIX", "needs-fixes", "NEEDS_ATTENTION", "Needs Attention."):
            self.assertEqual(normalize_verdict(text), "BLOCK", text)
        for text in ("PASS NOTES", "pass_notes", "PASS-WITH-NOTES"):
            self.assertEqual(normalize_verdict(text), "PASS_WITH_NOTES", text)
        self.assertEqual(normalize_verdict("NOT A PASS"), "UNKNOWN")
        self.assertEqual(parse_verdict_block("SUMMARY: NEEDS FIX")["verdict"], "BLOCK")
        self.assertEqual(parse_verdict_block("PASS\nNotes: none")["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
