"""Read-only ingest of existing review verdicts and agent overrides/corrections.

Prefers already-existing structured records over manual logging or prompts:
1. Clavain review receipts directory (`reviews/**/*.json`)
2. Intercore SQLite database (`review_events` and `routing_decisions`, opened `mode=ro`)
3. Clavain dispatch receipts JSONL (`dispatch-receipts.jsonl`)
4. T3 SQLite database (`orchestration_v2_projection_subagents`, opened `mode=ro`)
5. Merge and correction rulings JSONL (`rulings.jsonl`)

Every row is classified via RowClassifier into 'real', 'excluded', or 'unclassified'.
Nothing is dropped silently: excluded and unclassified counts are preserved per source
and per rule/reason. No model calls; never copies prompts, message prose, or secrets.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import sqlite3
from collections import Counter, defaultdict
from typing import Any

from .classify import FilterConfig, RowClassifier
from .normalize import (
    count_blocking_findings,
    extract_explicit_producer,
    extract_work_refs,
    first_model,
    is_repo_qualified,
    normalize_defect_class,
    normalize_pr_ref,
    normalize_verdict,
    parse_verdict_block,
)
from .store import DEFAULT_TIMEOUT, REAL_VERDICTS, StoreError, open_readonly

REVIEW_ROLES = frozenset({"cross-lab-review", "plan-review", "validation"})

_T3_REVIEW_TOKENS = ("review", "reviewer", "fixcheck", "fix-check", "fix check", "audit")
_T3_FIX_TOKENS = ("fix", "correction", "rework", "escalat")
_T3_IMPL_TOKENS = ("impl", "build", "builder", "author", "fix", "correction", "rework")


def _iso_from_epoch(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            return dt.datetime.fromtimestamp(int(value), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _duration_seconds(started_at: Any, ended_at: Any) -> float | None:
    if not isinstance(started_at, str) or not isinstance(ended_at, str):
        return None
    try:
        t1 = dt.datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        t2 = dt.datetime.fromisoformat(ended_at.replace("Z", "+00:00"))
        delta = (t2 - t1).total_seconds()
        return delta if delta >= 0 else None
    except ValueError:
        return None


def _total_tokens_from_receipt(d: dict[str, Any]) -> tuple[int | None, bool]:
    """Extract total token count and whether usage telemetry fields are present."""
    keys = ("tokens_in", "tokens_out", "tokens_cached_in", "tokens_cache_write_in")
    has_any = any(k in d for k in keys) or ("usage_status" in d)
    if not has_any:
        return None, False
    vals = [d.get(k) for k in keys if isinstance(d.get(k), int) and not isinstance(d.get(k), bool)]
    if not vals:
        return None, True
    return sum(vals), True


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _pick_work_item(pr_ref: str | None, bead_id: str | None) -> str | None:
    """Prefer the PR, then the bead. A PR number without its repository names no work item."""
    return pr_ref if is_repo_qualified(pr_ref) else bead_id


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        return s if s else None
    return None


def _review_dedup_key(dispatch_id: str | None, attempt_id: str | None, fallback: str) -> str:
    if dispatch_id:
        if attempt_id:
            return f"review_dispatch:{dispatch_id}:{attempt_id}"
        return f"review_dispatch:{dispatch_id}"
    return fallback


class _JoinIndex:
    """In-memory read-only lookup index built during ingest to join rulings and receipts."""

    def __init__(self) -> None:
        self.seen_dedup_keys: set[str] = set()
        self._kept_by_key: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self._kept_by_dispatch: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self.by_head_sha: dict[str, dict[str, Any]] = {}
        self.by_pr_ref: dict[str, dict[str, Any]] = {}
        self.full_refs_by_short: dict[str, set[str]] = defaultdict(set)
        self.by_bead_id: dict[str, dict[str, Any]] = {}
        self.merged_by_work_item: dict[str, dict[str, Any]] = {}
        self.receipt_meta_by_dispatch: dict[str, dict[str, Any]] = {}

    def register_review(
        self,
        ev: dict[str, Any],
        dispatch_id: str | None = None,
        *,
        stats: dict[str, Any],
    ) -> bool:
        """Register a review; False means it repeats one already kept.

        When the kept row has no verdict and the repeat has one (a timed-out
        attempt followed by a finished one), the kept row takes the verdict and
        its source counters move with it.
        """
        kept = self._kept_by_key.get(ev["dedup_key"])
        if kept is None and dispatch_id:
            kept = self._kept_by_dispatch.get(dispatch_id)
        if kept is not None:
            self._adopt_verdict(*kept, ev)
            return False
        if ev["dedup_key"] in self.seen_dedup_keys:
            return False
        self.seen_dedup_keys.add(ev["dedup_key"])
        self._kept_by_key[ev["dedup_key"]] = (ev, stats)
        if dispatch_id:
            self._kept_by_dispatch[dispatch_id] = (ev, stats)
        self._index(ev)
        return True

    def _adopt_verdict(self, kept: dict[str, Any], stats: dict[str, Any], ev: dict[str, Any]) -> None:
        if (
            kept.get("verdict") in REAL_VERDICTS
            or ev.get("verdict") not in REAL_VERDICTS
            or kept.get("classification") == "excluded"
        ):
            return
        _tally_event(stats, kept, -1)
        for field in ("verdict", "findings_total", "blocking_findings", "classification", "classification_reason", "meta"):
            kept[field] = ev.get(field)
        if ev.get("occurred_at"):
            kept["occurred_at"] = ev["occurred_at"]
        for field in ("work_item_id", "bead_id", "pr_ref", "head_sha", "producer_model", "reviewer_model", "round_num"):
            if kept.get(field) is None:
                kept[field] = ev.get(field)
        _tally_event(stats, kept)
        self._index(kept)

    def _index(self, ev: dict[str, Any]) -> None:
        # Only index REAL reviews for merge-ruling join attribution
        if ev.get("classification") != "real":
            return
        info = {
            "producer_model": ev.get("producer_model"),
            "reviewer_model": ev.get("reviewer_model"),
            "pr_ref": ev.get("pr_ref"),
            "bead_id": ev.get("bead_id"),
            "head_sha": ev.get("head_sha"),
            "verdict": ev.get("verdict"),
        }
        sha = ev.get("head_sha")
        if sha and (sha not in self.by_head_sha or info["producer_model"]):
            self.by_head_sha[sha] = info
        pr_ref = ev.get("pr_ref")
        if is_repo_qualified(pr_ref):
            if pr_ref not in self.by_pr_ref or info["producer_model"]:
                self.by_pr_ref[pr_ref] = info
            if "/" in pr_ref:
                self.full_refs_by_short[pr_ref.split("/", 1)[1]].add(pr_ref)
        bead = ev.get("bead_id")
        if bead and (bead not in self.by_bead_id or info["producer_model"]):
            self.by_bead_id[bead] = info

    def lookup(
        self,
        *,
        head_sha: str | None = None,
        pr_ref: str | None = None,
        bead_id: str | None = None,
    ) -> dict[str, Any] | None:
        if head_sha and head_sha in self.by_head_sha:
            return self.by_head_sha[head_sha]
        if pr_ref:
            if pr_ref in self.by_pr_ref:
                return self.by_pr_ref[pr_ref]
            short = pr_ref.split("/", 1)[1] if "/" in pr_ref else pr_ref
            full_refs = self.full_refs_by_short.get(short, set())
            if "/" in pr_ref:
                # A review that named only the repo joins unless another owner's
                # repo of the same name could be the one it meant.
                if short in self.by_pr_ref and not full_refs - {pr_ref}:
                    return self.by_pr_ref[short]
            elif len(full_refs) == 1:
                return self.by_pr_ref[next(iter(full_refs))]
        if bead_id and bead_id in self.by_bead_id:
            return self.by_bead_id[bead_id]
        return None


def _new_source_stats(path: pathlib.Path) -> dict[str, Any]:
    return {
        "status": "ok",
        "path": str(path),
        "emitted": 0,
        "real_verdict_bearing": 0,
        "real_verdictless": 0,
        "real_overrides": 0,
        "excluded_total": 0,
        "excluded_by_rule": Counter(),
        "unclassified_total": 0,
        "unclassified_by_reason": Counter(),
        "skipped_dup": 0,
        "malformed": 0,
    }


def _finalize_stats(stats: dict[str, Any]) -> dict[str, Any]:
    # In place: a later source can still supply the verdict of a row counted here.
    stats["excluded_by_rule"] = dict(sorted(stats["excluded_by_rule"].items()))
    stats["unclassified_by_reason"] = dict(sorted(stats["unclassified_by_reason"].items()))
    return stats


def _bump(counts: dict[str, Any], key: str, step: int) -> None:
    counts[key] = counts.get(key, 0) + step
    if not counts[key]:
        del counts[key]


def _tally_event(stats: dict[str, Any], ev: dict[str, Any], step: int = 1) -> None:
    """Count an event in its source; step=-1 takes it back out."""
    stats["emitted"] += step
    cls = ev.get("classification") or "real"
    reason = ev.get("classification_reason") or "unspecified"
    if cls == "excluded":
        stats["excluded_total"] += step
        _bump(stats["excluded_by_rule"], reason, step)
    elif cls == "unclassified":
        stats["unclassified_total"] += step
        _bump(stats["unclassified_by_reason"], reason, step)
    elif ev.get("event_kind") == "agent_override":
        stats["real_overrides"] += step
    elif ev.get("verdict") in REAL_VERDICTS:
        stats["real_verdict_bearing"] += step
    else:
        stats["real_verdictless"] += step


def _prescan_dispatch_receipts(receipts_path: pathlib.Path, idx: _JoinIndex) -> None:
    """Pre-index dispatch-receipt telemetry by dispatch_id so intercore rows share provenance."""
    if not receipts_path.exists() or not receipts_path.is_file():
        return
    try:
        fh = receipts_path.open("r", encoding="utf-8")
    except OSError:
        return
    with fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if _clean_str(d.get("role")) not in REVIEW_ROLES:
                continue
            did = _clean_str(d.get("dispatch_id"))
            if not did:
                continue
            tot_tok, has_usage = _total_tokens_from_receipt(d)
            meta = {
                "repo": _clean_str(d.get("repository") or d.get("repo")),
                "pr_number": d.get("pr_number") if d.get("pr_number") is not None else d.get("pr"),
                "bead_id": _clean_str(d.get("bead_id")),
                "workdir": _clean_str(d.get("workdir_realpath") or d.get("workdir_git")),
                "duration_seconds": _duration_seconds(d.get("started_at"), d.get("ended_at")),
                "total_tokens": tot_tok,
                "usage_status": _clean_str(d.get("usage_status")),
                "has_usage_telemetry": has_usage,
                "raw_model": _clean_str(d.get("model") or d.get("observed_model")),
                "raw_producer": _clean_str(d.get("producer_identity") or d.get("producer_model")),
            }
            # Prefer a row with tokens/repo if multiple attempts exist for the same dispatch_id
            prev = idx.receipt_meta_by_dispatch.get(did)
            if prev is None or (meta["repo"] and not prev["repo"]) or ((meta["total_tokens"] or 0) > (prev["total_tokens"] or 0)):
                idx.receipt_meta_by_dispatch[did] = meta


def _ingest_reviews_dir(
    reviews_dir: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
) -> dict[str, Any]:
    stats = _new_source_stats(reviews_dir)
    if not reviews_dir.exists() or not reviews_dir.is_dir():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    for path in sorted(reviews_dir.rglob("*.json")):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stats["malformed"] += 1
            continue
        if not isinstance(d, dict):
            stats["malformed"] += 1
            continue

        kind = _clean_str(d.get("kind"))
        repo = _clean_str(d.get("repo"))
        pr_val = d.get("pr")
        verdict_raw = d.get("verdict")

        # Separate non-receipt sidecar JSONs (notes, dispositions, accepted_failures, stderr captures) explicitly
        is_sidecar_name = path.name.endswith(".dispositions.json")
        is_receipt = (not is_sidecar_name) and (
            kind == "cross-lab-review-receipt"
            or (repo is not None and pr_val is not None and verdict_raw is not None)
        )
        if not is_receipt:
            dedup_key = f"review_sidecar:{_short_hash(str(path))}"
            if dedup_key in idx.seen_dedup_keys:
                stats["skipped_dup"] += 1
                continue
            idx.seen_dedup_keys.add(dedup_key)
            ev = {
                "dedup_key": dedup_key,
                "event_kind": "review_verdict",
                "source_kind": "clavain_review_receipt",
                "source_id": path.name,
                "occurred_at": _iso_from_epoch(d.get("created_at") or d.get("decided_at")),
                "work_item_id": None,
                "bead_id": _clean_str(d.get("bead_id") or d.get("bead")),
                "pr_ref": normalize_pr_ref(repo, pr_val),
                "head_sha": _clean_str(d.get("head_sha") or d.get("head")),
                "producer_model": None,
                "reviewer_model": None,
                "verdict": "UNKNOWN",
                "override_kind": None,
                "defect_class": None,
                "escaped_from": None,
                "findings_total": None,
                "blocking_findings": None,
                "round_num": None,
                "classification": "excluded",
                "classification_reason": "non_receipt_sidecar",
                "meta": {"kind": kind},
            }
            events.append(ev)
            _tally_event(stats, ev)
            continue

        dispatch_id = _clean_str(d.get("dispatch_id"))
        attempt_id = _clean_str(d.get("attempt_id"))
        pr_ref = normalize_pr_ref(repo, pr_val)
        bead_id = _clean_str(d.get("bead_id")) or _clean_str(d.get("bead"))
        head_sha = _clean_str(d.get("head_sha"))
        occurred_at = _iso_from_epoch(d.get("created_at"))
        raw_prod = _clean_str(d.get("producer_identity") or d.get("producer_model"))
        raw_rev = _clean_str(d.get("reviewer_identity") or d.get("reviewer_model"))
        producer = first_model(d.get("producer_identity"), d.get("producer_model"))
        reviewer = first_model(d.get("reviewer_identity"), d.get("reviewer_model"))
        verdict = normalize_verdict(verdict_raw)

        findings_total, blocking_findings = count_blocking_findings(d.get("findings"))
        if findings_total is None and isinstance(d.get("findings_total"), int) and not isinstance(d.get("findings_total"), bool):
            findings_total = d["findings_total"]
            if findings_total == 0:
                blocking_findings = 0

        cls, cls_reason = classifier.classify(
            source_kind="clavain_review_receipt",
            repo=repo,
            pr_ref=pr_ref,
            bead_id=bead_id,
            producer_model=producer,
            reviewer_model=reviewer,
            raw_producer=raw_prod,
            raw_reviewer=raw_rev,
            verdict=verdict,
        )

        fallback = f"review_receipt:{_short_hash(f'{pr_ref}|{head_sha}|{occurred_at}|{reviewer}|{path.name}')}"
        dedup_key = _review_dedup_key(dispatch_id, attempt_id, fallback)
        ev = {
            "dedup_key": dedup_key,
            "event_kind": "review_verdict",
            "source_kind": "clavain_review_receipt",
            "source_id": dispatch_id or path.name,
            "occurred_at": occurred_at,
            "work_item_id": _pick_work_item(pr_ref, bead_id),
            "bead_id": bead_id,
            "pr_ref": pr_ref,
            "head_sha": head_sha,
            "producer_model": producer,
            "reviewer_model": reviewer,
            "verdict": verdict,
            "override_kind": None,
            "defect_class": None,
            "escaped_from": None,
            "findings_total": findings_total,
            "blocking_findings": blocking_findings,
            "round_num": d.get("sequence") if isinstance(d.get("sequence"), int) else None,
            "classification": cls,
            "classification_reason": cls_reason,
            "meta": {"role": _clean_str(d.get("role"))},
        }
        if idx.register_review(ev, dispatch_id=dispatch_id, stats=stats):
            events.append(ev)
            _tally_event(stats, ev)
        else:
            stats["skipped_dup"] += 1

    return _finalize_stats(stats)


def _ingest_intercore(
    intercore_db: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    stats = _new_source_stats(intercore_db)
    stats["emitted_review_events"] = 0
    stats["emitted_routing_decisions"] = 0
    try:
        con = open_readonly(intercore_db, timeout=timeout)
    except StoreError as exc:
        stats["status"] = exc.code
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "review_events" in tables:
            cols = {r[1] for r in con.execute("PRAGMA table_info(review_events)").fetchall()}
            has_et = "event_type" in cols
            sql = (
                "SELECT id, run_id, finding_id, agents_json, resolution, dismissal_reason, "
                "chosen_severity, impact, "
                + ("event_type, " if has_et else "'disagreement_resolved' AS event_type, ")
                + "session_id, project_dir, created_at FROM review_events ORDER BY id"
            )
            for row in con.execute(sql):
                rid, run_id, finding_id, agents_json, resolution, dismissal_reason, severity, _impact, ev_type, _sid, proj_dir, created_at = row
                dedup_key = f"intercore_review_event:{rid}"
                if dedup_key in idx.seen_dedup_keys:
                    stats["skipped_dup"] += 1
                    continue
                idx.seen_dedup_keys.add(dedup_key)

                producer_model: str | None = None
                reviewer_model: str | None = None
                try:
                    agents_obj = json.loads(agents_json) if agents_json else {}
                except ValueError:
                    agents_obj = {}
                if isinstance(agents_obj, dict):
                    producer_model = first_model(agents_obj.get("producer"), agents_obj.get("producer_model"))
                    reviewer_model = first_model(agents_obj.get("reviewer"), agents_obj.get("reviewer_model"))

                res_low = (resolution or "").strip().lower()
                is_override = ev_type == "execution_defect" or res_low in {"dismissed", "overridden", "override", "rejected"}
                # The resolution says what became of one finding ("accepted" means
                # the finding stands), so it is not a verdict on the work.
                verdict = None if is_override else "UNKNOWN"
                cls, cls_reason = classifier.classify(
                    source_kind="intercore_review_event",
                    producer_model=producer_model,
                    reviewer_model=reviewer_model,
                    verdict=verdict,
                    project_dir=_clean_str(proj_dir),
                )
                ev = {
                    "dedup_key": dedup_key,
                    "event_kind": "agent_override" if is_override else "review_verdict",
                    "source_kind": "intercore_review_event",
                    "source_id": str(rid),
                    "occurred_at": _iso_from_epoch(created_at),
                    "work_item_id": _clean_str(run_id) or _clean_str(finding_id),
                    "bead_id": None,
                    "pr_ref": None,
                    "head_sha": None,
                    "producer_model": producer_model,
                    "reviewer_model": reviewer_model,
                    "verdict": verdict,
                    "override_kind": (
                        "escaped_defect" if ev_type == "execution_defect"
                        else ("dismissal" if is_override else None)
                    ),
                    "defect_class": normalize_defect_class(dismissal_reason),
                    "escaped_from": None,
                    "findings_total": 1 if finding_id else None,
                    "blocking_findings": 1 if (severity or "").upper() in {"P0", "P1", "HIGH", "CRITICAL"} else 0,
                    "round_num": None,
                    "classification": cls,
                    "classification_reason": cls_reason,
                    "meta": {"event_type": ev_type, "resolution": _clean_str(resolution)},
                }
                events.append(ev)
                stats["emitted_review_events"] += 1
                _tally_event(stats, ev)

        if "routing_decisions" in tables:
            sql = (
                "SELECT id, dispatch_id, bead_id, project_dir, agent, selected_model, context_json, decided_at "
                "FROM routing_decisions "
                "WHERE agent IN ('cross-lab-review', 'plan-review', 'validation') "
                "ORDER BY id"
            )
            for row in con.execute(sql):
                row_id, dispatch_id, bead_id, proj_dir, agent, selected_model, context_json, decided_at = row
                ctx: dict[str, Any] = {}
                if isinstance(context_json, str) and context_json.strip():
                    try:
                        parsed = json.loads(context_json)
                        if isinstance(parsed, dict):
                            ctx = parsed
                    except ValueError:
                        ctx = {}

                # Skip non-terminal launch/preflight rows so they never shadow the terminal verdict row.
                state_val = _clean_str(ctx.get("state"))
                if ctx.get("terminal") is False or (state_val and state_val.lower() in {"started", "preflight", "queued", "running"}):
                    continue

                did = _clean_str(dispatch_id) or _clean_str(ctx.get("dispatch_id"))
                aid = _clean_str(ctx.get("attempt_id"))
                rmeta = idx.receipt_meta_by_dispatch.get(did) if did else None

                bead = _clean_str(bead_id) or _clean_str(ctx.get("bead_id")) or (rmeta["bead_id"] if rmeta else None)
                res = ctx.get("result") if isinstance(ctx.get("result"), dict) else {}

                verdict_raw = res.get("verdict_class") or res.get("verdict")
                if isinstance(verdict_raw, str) and "--- VERDICT ---" in verdict_raw:
                    vp = parse_verdict_block(verdict_raw)
                    verdict = vp["verdict"]
                    findings_total = vp["findings_total"]
                    blocking_findings = vp["blocking_findings"]
                else:
                    verdict = normalize_verdict(verdict_raw)
                    findings_total, blocking_findings = count_blocking_findings(res.get("findings"))

                raw_prod = _clean_str(ctx.get("producer_identity") or ctx.get("producer_model") or res.get("producer_identity"))
                raw_rev = _clean_str(selected_model or ctx.get("selected_model"))
                producer = first_model(
                    ctx.get("producer_identity"),
                    ctx.get("producer_model"),
                    res.get("producer_identity"),
                    rmeta["raw_producer"] if rmeta else None,
                )
                reviewer = first_model(
                    selected_model,
                    ctx.get("selected_model"),
                    rmeta["raw_model"] if rmeta else None,
                )
                repo = _clean_str(ctx.get("repository") or ctx.get("repo")) or (rmeta["repo"] if rmeta else None)
                pr_val = ctx.get("pr_number") if ctx.get("pr_number") is not None else ctx.get("pr")
                if pr_val is None and rmeta:
                    pr_val = rmeta["pr_number"]
                pr_ref = normalize_pr_ref(repo, pr_val)
                head_sha = _clean_str(ctx.get("head_sha"))

                cls, cls_reason = classifier.classify(
                    source_kind="intercore_routing_decision",
                    repo=repo,
                    pr_ref=pr_ref,
                    bead_id=bead,
                    producer_model=producer,
                    reviewer_model=reviewer,
                    raw_producer=raw_prod or (rmeta["raw_producer"] if rmeta else None),
                    raw_reviewer=raw_rev or (rmeta["raw_model"] if rmeta else None),
                    verdict=verdict,
                    workdir=rmeta["workdir"] if rmeta else None,
                    project_dir=_clean_str(proj_dir),
                    duration_seconds=rmeta["duration_seconds"] if rmeta else None,
                    total_tokens=rmeta["total_tokens"] if rmeta else None,
                    usage_status=rmeta["usage_status"] if rmeta else None,
                    has_usage_telemetry=rmeta["has_usage_telemetry"] if rmeta else False,
                )

                dedup_key = _review_dedup_key(did, aid, f"routing_decision:{row_id}")
                ev = {
                    "dedup_key": dedup_key,
                    "event_kind": "review_verdict",
                    "source_kind": "intercore_routing_decision",
                    "source_id": str(row_id),
                    "occurred_at": _iso_from_epoch(decided_at),
                    "work_item_id": _pick_work_item(pr_ref, bead),
                    "bead_id": bead,
                    "pr_ref": pr_ref,
                    "head_sha": head_sha,
                    "producer_model": producer,
                    "reviewer_model": reviewer,
                    "verdict": verdict,
                    "override_kind": None,
                    "defect_class": None,
                    "escaped_from": None,
                    "findings_total": findings_total,
                    "blocking_findings": blocking_findings,
                    "round_num": None,
                    "classification": cls,
                    "classification_reason": cls_reason,
                    "meta": {"role": _clean_str(agent)},
                }
                if idx.register_review(ev, dispatch_id=did, stats=stats):
                    events.append(ev)
                    stats["emitted_routing_decisions"] += 1
                    _tally_event(stats, ev)
                else:
                    stats["skipped_dup"] += 1
    except sqlite3.Error as exc:
        code = "locked" if ("locked" in str(exc).lower() or "busy" in str(exc).lower()) else "sqlite_error"
        stats["status"] = code
        stats["error"] = str(exc)
        return _finalize_stats(stats)
    finally:
        con.close()

    return _finalize_stats(stats)


def _ingest_dispatch_receipts(
    receipts_path: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
) -> dict[str, Any]:
    stats = _new_source_stats(receipts_path)
    if not receipts_path.exists() or not receipts_path.is_file():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    try:
        fh = receipts_path.open("r", encoding="utf-8")
    except OSError as exc:
        stats["status"] = "error"
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    with fh:
        for line_no, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                stats["malformed"] += 1
                continue
            if not isinstance(d, dict):
                stats["malformed"] += 1
                continue

            role = _clean_str(d.get("role"))
            if role not in REVIEW_ROLES:
                continue

            outcome = _clean_str(d.get("outcome"))
            verdict_raw = d.get("verdict_class") or d.get("verdict")
            verdict = normalize_verdict(verdict_raw)

            did = _clean_str(d.get("dispatch_id"))
            aid = _clean_str(d.get("attempt_id"))
            bead = _clean_str(d.get("bead_id"))
            repo = _clean_str(d.get("repository") or d.get("repo"))
            pr_ref = normalize_pr_ref(repo, d.get("pr_number") if d.get("pr_number") is not None else d.get("pr"))
            head_sha = _clean_str(d.get("head_sha"))
            raw_prod = _clean_str(d.get("producer_identity") or d.get("producer_model"))
            raw_rev = _clean_str(d.get("observed_model") or d.get("model"))
            producer = first_model(d.get("producer_identity"), d.get("producer_model"))
            reviewer = first_model(d.get("observed_model"), d.get("model"))
            occurred_at = _iso_from_epoch(d.get("ended_at") or d.get("started_at"))
            dur_s = _duration_seconds(d.get("started_at"), d.get("ended_at"))
            tot_tok, has_usage = _total_tokens_from_receipt(d)
            workdir = _clean_str(d.get("workdir_realpath") or d.get("workdir_git"))

            cls, cls_reason = classifier.classify(
                source_kind="clavain_dispatch_receipt",
                repo=repo,
                pr_ref=pr_ref,
                bead_id=bead,
                producer_model=producer,
                reviewer_model=reviewer,
                raw_producer=raw_prod,
                raw_reviewer=raw_rev,
                verdict=verdict,
                workdir=workdir,
                duration_seconds=dur_s,
                total_tokens=tot_tok,
                usage_status=_clean_str(d.get("usage_status")),
                has_usage_telemetry=has_usage,
            )

            dedup_key = _review_dedup_key(did, aid, f"dispatch_receipt:{line_no}:{_short_hash(raw[:256])}")
            ev = {
                "dedup_key": dedup_key,
                "event_kind": "review_verdict",
                "source_kind": "clavain_dispatch_receipt",
                "source_id": did or f"line:{line_no}",
                "occurred_at": occurred_at,
                "work_item_id": _pick_work_item(pr_ref, bead),
                "bead_id": bead,
                "pr_ref": pr_ref,
                "head_sha": head_sha,
                "producer_model": producer,
                "reviewer_model": reviewer,
                "verdict": verdict,
                "override_kind": None,
                "defect_class": None,
                "escaped_from": None,
                "findings_total": None,
                "blocking_findings": None,
                "round_num": None,
                "classification": cls,
                "classification_reason": cls_reason,
                "meta": {"role": role, "outcome": outcome},
            }
            if idx.register_review(ev, dispatch_id=did, stats=stats):
                events.append(ev)
                _tally_event(stats, ev)
            else:
                stats["skipped_dup"] += 1

    return _finalize_stats(stats)


def _classify_t3_title(title: str) -> str:
    low = title.lower()
    if any(tok in low for tok in _T3_REVIEW_TOKENS):
        return "review"
    if any(tok in low for tok in _T3_FIX_TOKENS):
        return "fix"
    if any(tok in low for tok in _T3_IMPL_TOKENS):
        return "impl"
    return "other"


def _ingest_t3(
    t3_db: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    stats = _new_source_stats(t3_db)
    stats["emitted_reviews"] = 0
    stats["emitted_overrides"] = 0
    try:
        con = open_readonly(t3_db, timeout=timeout)
    except StoreError as exc:
        stats["status"] = exc.code
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    try:
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "orchestration_v2_projection_subagents" not in tables:
            stats["status"] = "missing_table"
            return _finalize_stats(stats)

        rows = con.execute(
            "SELECT subagent_id, thread_id, status, started_at, completed_at, payload_json "
            "FROM orchestration_v2_projection_subagents "
            "ORDER BY COALESCE(started_at, ''), subagent_id"
        ).fetchall()

        by_parent: dict[str, list[dict[str, Any]]] = {}
        parsed_rows: list[dict[str, Any]] = []
        for sid, tid, status, started_at, completed_at, pj in rows:
            if not pj:
                continue
            try:
                o = json.loads(pj)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            title = str(o.get("title") or "")
            kind = _classify_t3_title(title)
            ms = o.get("modelSelection") if isinstance(o.get("modelSelection"), dict) else {}
            raw_model = _clean_str(o.get("executedModel") or o.get("model") or ms.get("model"))
            model = first_model(o.get("executedModel"), o.get("model"), ms.get("model"))
            prompt = o.get("prompt") if isinstance(o.get("prompt"), str) else ""
            res = o.get("result") if isinstance(o.get("result"), str) else ""

            refs_title = extract_work_refs(title)
            refs_prompt = extract_work_refs(prompt)
            pr_ref = refs_title["pr_ref"] or refs_prompt["pr_ref"]
            # "PR #77" in the title and "org/app#77" in the prompt are one PR.
            if pr_ref and not is_repo_qualified(pr_ref) and (refs_prompt["pr_ref"] or "").endswith(pr_ref):
                pr_ref = refs_prompt["pr_ref"]
            bead_id = refs_title["bead_id"] or refs_prompt["bead_id"]
            head_sha = refs_title["head_sha"] or refs_prompt["head_sha"]

            rec = {
                "subagent_id": str(sid),
                "thread_id": str(tid),
                "status": str(status or ""),
                "started_at": _iso_from_epoch(started_at),
                "completed_at": _iso_from_epoch(completed_at),
                "duration_seconds": _duration_seconds(started_at, completed_at),
                "kind": kind,
                "title": title,
                "raw_model": raw_model,
                "model": model,
                "pr_ref": pr_ref,
                "bead_id": bead_id,
                "head_sha": head_sha,
                "explicit_producer": extract_explicit_producer(prompt),
                "verdict_info": parse_verdict_block(res) if kind == "review" else None,
            }
            parsed_rows.append(rec)
            by_parent.setdefault(rec["thread_id"], []).append(rec)

        last_reject_by_parent_item: dict[tuple[str, str], dict[str, Any]] = {}
        for rec in parsed_rows:
            if rec["status"] != "completed":
                continue
            work_item = _pick_work_item(rec["pr_ref"], rec["bead_id"])
            parent_siblings = by_parent.get(rec["thread_id"], [])

            if rec["kind"] == "review":
                producer = rec["explicit_producer"]
                if producer is None and work_item is not None:
                    prior = [
                        s for s in parent_siblings
                        if s["kind"] in ("impl", "fix")
                        and s["model"] is not None
                        and (s["started_at"] or "") < (rec["started_at"] or "")
                        and _pick_work_item(s["pr_ref"], s["bead_id"]) == work_item
                    ]
                    if prior:
                        producer = prior[-1]["model"]

                vinfo = rec["verdict_info"] or {"verdict": "UNKNOWN", "findings_total": None, "blocking_findings": None}
                cls, cls_reason = classifier.classify(
                    source_kind="t3_delegate",
                    pr_ref=rec["pr_ref"],
                    bead_id=rec["bead_id"],
                    producer_model=producer,
                    reviewer_model=rec["model"],
                    raw_reviewer=rec["raw_model"],
                    verdict=vinfo["verdict"],
                    duration_seconds=rec["duration_seconds"],
                    title=rec["title"],
                )
                dedup_key = f"t3_delegate:{rec['subagent_id']}"
                ev = {
                    "dedup_key": dedup_key,
                    "event_kind": "review_verdict",
                    "source_kind": "t3_delegate",
                    "source_id": rec["subagent_id"],
                    "occurred_at": rec["completed_at"] or rec["started_at"],
                    "work_item_id": work_item,
                    "bead_id": rec["bead_id"],
                    "pr_ref": rec["pr_ref"],
                    "head_sha": rec["head_sha"],
                    "producer_model": producer,
                    "reviewer_model": rec["model"],
                    "verdict": vinfo["verdict"],
                    "override_kind": None,
                    "defect_class": None,
                    "escaped_from": None,
                    "findings_total": vinfo["findings_total"],
                    "blocking_findings": vinfo["blocking_findings"],
                    "round_num": None,
                    "classification": cls,
                    "classification_reason": cls_reason,
                    "meta": {"role": "t3-review"},
                }
                if idx.register_review(ev, stats=stats):
                    events.append(ev)
                    stats["emitted_reviews"] += 1
                    _tally_event(stats, ev)
                    if cls == "real" and vinfo["verdict"] == "BLOCK" and work_item is not None:
                        last_reject_by_parent_item[(rec["thread_id"], work_item)] = ev
                else:
                    stats["skipped_dup"] += 1

            elif rec["kind"] == "fix" and work_item is not None:
                prior_reject = last_reject_by_parent_item.get((rec["thread_id"], work_item))
                if prior_reject is not None:
                    dedup_key = f"t3_correction:{rec['subagent_id']}"
                    if dedup_key in idx.seen_dedup_keys:
                        stats["skipped_dup"] += 1
                        continue
                    idx.seen_dedup_keys.add(dedup_key)
                    ev = {
                        "dedup_key": dedup_key,
                        "event_kind": "agent_override",
                        "source_kind": "t3_delegate",
                        "source_id": rec["subagent_id"],
                        "occurred_at": rec["completed_at"] or rec["started_at"],
                        "work_item_id": work_item,
                        "bead_id": rec["bead_id"],
                        "pr_ref": rec["pr_ref"],
                        "head_sha": rec["head_sha"],
                        "producer_model": prior_reject.get("producer_model") or rec["model"],
                        "reviewer_model": prior_reject.get("reviewer_model"),
                        "verdict": None,
                        "override_kind": "fix_round",
                        "defect_class": None,
                        "escaped_from": None,
                        "findings_total": None,
                        "blocking_findings": None,
                        "round_num": None,
                        "classification": "real",
                        "classification_reason": None,
                        "meta": {"fix_model": rec["model"]},
                    }
                    events.append(ev)
                    stats["emitted_overrides"] += 1
                    _tally_event(stats, ev)
    except sqlite3.Error as exc:
        code = "locked" if ("locked" in str(exc).lower() or "busy" in str(exc).lower()) else "sqlite_error"
        stats["status"] = code
        stats["error"] = str(exc)
        return _finalize_stats(stats)
    finally:
        con.close()

    return _finalize_stats(stats)


def _ingest_rulings(
    rulings_path: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
) -> dict[str, Any]:
    stats = _new_source_stats(rulings_path)
    stats["merges_indexed"] = 0
    if not rulings_path.exists() or not rulings_path.is_file():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    merges_by_id: dict[str, dict[str, Any]] = {}
    try:
        fh = rulings_path.open("r", encoding="utf-8")
    except OSError as exc:
        stats["status"] = "error"
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    with fh:
        raw_rows: list[tuple[int, dict[str, Any]]] = []
        for line_no, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                stats["malformed"] += 1
                continue
            if not isinstance(o, dict):
                stats["malformed"] += 1
                continue
            raw_rows.append((line_no, o))

            kind = _clean_str(o.get("kind") or o.get("type")) or ""
            is_merge = kind == "merge" or bool(o.get("merge_commit"))
            if is_merge:
                repo = _clean_str(o.get("repo") or o.get("project"))
                pr_ref = normalize_pr_ref(repo, o.get("pr"))
                bead = _clean_str(o.get("bead") or o.get("bead_id"))
                head_sha = _clean_str(o.get("head") or o.get("head_sha") or o.get("pr_head_sha"))
                joined = idx.lookup(head_sha=head_sha, pr_ref=pr_ref, bead_id=bead) or {}
                prod = first_model(o.get("producer_identity"), o.get("producer_model"), joined.get("producer_model"))
                rev = first_model(o.get("reviewer"), o.get("reviewer_identity"), joined.get("reviewer_model"))
                m_cls, _ = classifier.classify(
                    source_kind="merge_ruling",
                    repo=repo,
                    pr_ref=pr_ref,
                    bead_id=bead,
                    producer_model=prod,
                    reviewer_model=rev,
                )
                if m_cls == "excluded":
                    continue
                stats["merges_indexed"] += 1
                entry = {
                    "pr_ref": next((p for p in (pr_ref, joined.get("pr_ref")) if is_repo_qualified(p)), None),
                    "bead_id": joined.get("bead_id") or bead,
                    "head_sha": head_sha or joined.get("head_sha"),
                    "producer_model": prod,
                    "reviewer_model": rev,
                }
                rid = _clean_str(o.get("id") or o.get("ruling_id"))
                if rid:
                    merges_by_id[rid] = entry
                if entry["pr_ref"]:
                    idx.merged_by_work_item[entry["pr_ref"]] = entry
                if entry["head_sha"]:
                    idx.merged_by_work_item[entry["head_sha"]] = entry

        for line_no, o in raw_rows:
            kind = _clean_str(o.get("kind") or o.get("type")) or ""
            escaped_from = _clean_str(o.get("escaped_from"))
            revert = _clean_str(o.get("revert"))
            corrects = _clean_str(o.get("corrects"))
            followup = _clean_str(o.get("followup"))
            follows_val = o.get("follows")
            follows_ref: str | None = None
            if isinstance(follows_val, str) and follows_val.strip():
                follows_ref = follows_val.strip()
            elif isinstance(follows_val, list):
                for item in follows_val:
                    if isinstance(item, str) and item.strip():
                        follows_ref = item.strip()
                        break

            override_kind: str | None = None
            target_ref: str | None = None
            if escaped_from:
                override_kind = "escaped_defect"
                target_ref = escaped_from
            elif revert:
                override_kind = "escaped_defect"
                target_ref = revert
            elif corrects:
                override_kind = "corrects"
                target_ref = corrects
            elif followup:
                override_kind = "followup_fix"
                target_ref = followup
            elif follows_ref and (kind == "merge" or bool(o.get("merge_commit"))):
                if follows_ref in merges_by_id:
                    override_kind = "followup_fix"
                    target_ref = follows_ref

            if not override_kind:
                continue

            rid = _clean_str(o.get("id") or o.get("ruling_id")) or f"line-{line_no}"
            dedup_key = f"ruling:{rid}:{override_kind}"
            if dedup_key in idx.seen_dedup_keys:
                stats["skipped_dup"] += 1
                continue
            idx.seen_dedup_keys.add(dedup_key)

            repo = _clean_str(o.get("repo") or o.get("project"))
            pr_ref = normalize_pr_ref(repo, o.get("pr"))
            bead = _clean_str(o.get("bead") or o.get("bead_id"))
            head_sha = _clean_str(o.get("head") or o.get("head_sha"))

            origin = None
            if target_ref:
                origin = (
                    merges_by_id.get(target_ref)
                    or idx.merged_by_work_item.get(target_ref)
                    or idx.lookup(head_sha=target_ref, pr_ref=target_ref, bead_id=target_ref)
                )
            if origin is None:
                origin = idx.lookup(head_sha=head_sha, pr_ref=pr_ref, bead_id=bead) or {}

            producer = first_model(o.get("producer_identity"), o.get("producer_model"), origin.get("producer_model"))
            reviewer = first_model(o.get("reviewer"), o.get("reviewer_identity"), origin.get("reviewer_model"))
            defect_class = normalize_defect_class(o.get("class") or o.get("defect_class"))
            occurred_at = _iso_from_epoch(o.get("ts") or o.get("timestamp") or o.get("at") or o.get("date"))
            cls, cls_reason = classifier.classify(
                source_kind="merge_ruling",
                repo=repo,
                pr_ref=pr_ref or origin.get("pr_ref"),
                bead_id=bead or origin.get("bead_id"),
                producer_model=producer,
                reviewer_model=reviewer,
            )

            ev = {
                "dedup_key": dedup_key,
                "event_kind": "agent_override",
                "source_kind": "merge_ruling",
                "source_id": rid,
                "occurred_at": occurred_at,
                "work_item_id": _pick_work_item(pr_ref or origin.get("pr_ref"), bead or origin.get("bead_id")),
                "bead_id": bead or origin.get("bead_id"),
                "pr_ref": pr_ref or origin.get("pr_ref"),
                "head_sha": head_sha or origin.get("head_sha"),
                "producer_model": producer,
                "reviewer_model": reviewer,
                "verdict": None,
                "override_kind": override_kind,
                "defect_class": defect_class,
                "escaped_from": target_ref if override_kind in ("escaped_defect", "followup_fix") else None,
                "findings_total": None,
                "blocking_findings": None,
                "round_num": None,
                "classification": cls,
                "classification_reason": cls_reason,
                "meta": {"ruling_kind": kind or None},
            }
            events.append(ev)
            _tally_event(stats, ev)

    return _finalize_stats(stats)


def collect_events(
    *,
    reviews_dir: str | pathlib.Path | None = None,
    intercore_db: str | pathlib.Path | None = None,
    dispatch_receipts: str | pathlib.Path | None = None,
    t3_db: str | pathlib.Path | None = None,
    rulings: str | pathlib.Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    filter_config: FilterConfig | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, dict[str, Any]]]:
    """Collect deduplicated, classified events from all configured read-only sources."""
    classifier = RowClassifier(filter_config)
    idx = _JoinIndex()
    events: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}

    # Pre-scan dispatch receipts so intercore routing_decisions inherit repo/token/duration signals
    if dispatch_receipts is not None:
        _prescan_dispatch_receipts(pathlib.Path(dispatch_receipts), idx)

    if reviews_dir is not None:
        sources["clavain_reviews"] = _ingest_reviews_dir(pathlib.Path(reviews_dir), idx, events, classifier)
    if intercore_db is not None:
        sources["intercore"] = _ingest_intercore(pathlib.Path(intercore_db), idx, events, classifier, timeout=timeout)
    if dispatch_receipts is not None:
        sources["dispatch_receipts"] = _ingest_dispatch_receipts(pathlib.Path(dispatch_receipts), idx, events, classifier)
    if t3_db is not None:
        sources["t3"] = _ingest_t3(pathlib.Path(t3_db), idx, events, classifier, timeout=timeout)
    if rulings is not None:
        sources["rulings"] = _ingest_rulings(pathlib.Path(rulings), idx, events, classifier)

    return events, sources, idx.merged_by_work_item


def build_manual_event(
    payload: dict[str, Any],
    *,
    filter_config: FilterConfig | None = None,
) -> dict[str, Any]:
    """Validate, normalize, and classify a single review_verdict or agent_override record."""
    if not isinstance(payload, dict):
        raise ValueError("event payload must be a JSON object")

    event_kind = _clean_str(payload.get("event_kind"))
    if event_kind not in {"review_verdict", "agent_override"}:
        raise ValueError("event_kind must be 'review_verdict' or 'agent_override'")

    source_kind = _clean_str(payload.get("source_kind")) or "manual"
    source_id = _clean_str(payload.get("source_id"))
    repo = _clean_str(payload.get("repo"))
    pr_ref = normalize_pr_ref(repo, payload.get("pr_ref") or payload.get("pr"))
    bead_id = _clean_str(payload.get("bead_id") or payload.get("bead"))
    head_sha = _clean_str(payload.get("head_sha"))
    occurred_at = _iso_from_epoch(payload.get("occurred_at")) or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    producer = first_model(payload.get("producer_model"), payload.get("producer_identity"))
    reviewer = first_model(payload.get("reviewer_model"), payload.get("reviewer_identity"))

    verdict: str | None = None
    override_kind: str | None = None
    if event_kind == "review_verdict":
        verdict = normalize_verdict(payload.get("verdict"))
    else:
        override_kind = _clean_str(payload.get("override_kind")) or "manual_override"

    defect_class = normalize_defect_class(payload.get("defect_class") or payload.get("class"))
    escaped_from = _clean_str(payload.get("escaped_from"))

    findings_total = payload.get("findings_total")
    blocking_findings = payload.get("blocking_findings")
    if isinstance(findings_total, bool) or not isinstance(findings_total, int):
        findings_total = None
    if isinstance(blocking_findings, bool) or not isinstance(blocking_findings, int):
        blocking_findings = None

    dedup_key = _clean_str(payload.get("dedup_key"))
    if not dedup_key:
        if source_id:
            dedup_key = f"{event_kind}:{source_kind}:{source_id}"
        else:
            fingerprint = f"{event_kind}|{source_kind}|{pr_ref}|{bead_id}|{head_sha}|{producer}|{reviewer}|{verdict}|{override_kind}|{escaped_from}"
            dedup_key = f"{event_kind}:{source_kind}:{_short_hash(fingerprint)}"
            source_id = _short_hash(fingerprint)

    cls = _clean_str(payload.get("classification"))
    cls_reason = _clean_str(payload.get("classification_reason"))
    if cls not in {"real", "excluded", "unclassified"}:
        classifier = RowClassifier(filter_config)
        cls, cls_reason = classifier.classify(
            source_kind=source_kind,
            repo=repo,
            pr_ref=pr_ref,
            bead_id=bead_id,
            producer_model=producer,
            reviewer_model=reviewer,
            raw_producer=_clean_str(payload.get("producer_model") or payload.get("producer_identity")),
            raw_reviewer=_clean_str(payload.get("reviewer_model") or payload.get("reviewer_identity")),
            verdict=verdict,
            workdir=_clean_str(payload.get("workdir")),
            project_dir=_clean_str(payload.get("project_dir")),
            duration_seconds=payload.get("duration_seconds") if isinstance(payload.get("duration_seconds"), (int, float)) else None,
            total_tokens=payload.get("total_tokens") if isinstance(payload.get("total_tokens"), int) else None,
            usage_status=_clean_str(payload.get("usage_status")),
            has_usage_telemetry=("total_tokens" in payload or "usage_status" in payload),
        )

    return {
        "dedup_key": dedup_key,
        "event_kind": event_kind,
        "source_kind": source_kind,
        "source_id": source_id or dedup_key,
        "occurred_at": occurred_at,
        "work_item_id": _pick_work_item(pr_ref, bead_id),
        "bead_id": bead_id,
        "pr_ref": pr_ref,
        "head_sha": head_sha,
        "producer_model": producer,
        "reviewer_model": reviewer,
        "verdict": verdict,
        "override_kind": override_kind,
        "defect_class": defect_class,
        "escaped_from": escaped_from,
        "findings_total": findings_total,
        "blocking_findings": blocking_findings,
        "round_num": payload.get("round_num") if isinstance(payload.get("round_num"), int) and not isinstance(payload.get("round_num"), bool) else None,
        "classification": cls,
        "classification_reason": cls_reason,
        "meta": payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
    }
