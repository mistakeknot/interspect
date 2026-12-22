"""Read-only ingest of existing review verdicts, agent overrides, merges, and producer runs.

Prefers already-existing structured records over manual logging or prompts:
1. Clavain review receipts directory (`reviews/**/*.json`)
2. Intercore SQLite database (`review_events` and `routing_decisions`, opened `mode=ro`)
3. Clavain dispatch receipts JSONL (`dispatch-receipts.jsonl`)
4. T3 SQLite database (`orchestration_v2_projection_subagents`, opened `mode=ro`)
5. Merge and correction rulings JSONL (`rulings.jsonl`)

Every row is classified via RowClassifier into 'real', 'excluded', or 'unclassified'.
Nothing is dropped silently: excluded, unclassified, and malformed counts are preserved
per source and per rule/reason. No model calls; never copies prompts, message prose, or secrets.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import pathlib
import re
import sqlite3
from collections import Counter, defaultdict
from typing import Any

from .classify import FilterConfig, RowClassifier
from .normalize import (
    compute_duration_seconds,
    count_blocking_findings,
    extract_explicit_producer,
    extract_qualified_pr_refs,
    extract_work_refs,
    first_model,
    format_timestamp,
    is_repo_qualified,
    normalize_defect_class,
    normalize_model,
    normalize_pr_ref,
    normalize_timestamp,
    normalize_verdict,
    parse_pr_ref_strict,
    parse_timestamp,
    parse_verdict_block,
)
from .store import (
    DEFAULT_TIMEOUT,
    REAL_VERDICTS,
    StoreError,
    combine_merges,
    merge_name_candidates,
    open_readonly,
    reconcile_review_events,
)

REVIEW_ROLES = frozenset({"cross-lab-review", "plan-review", "validation"})

MAX_LINE_BYTES = 1024 * 1024
MAX_JSON_FILE_BYTES = 4 * 1024 * 1024

_T3_REVIEW_RE = re.compile(r"(?i)\b(?:review(?:er)?|fix[- ]?check|audit)\b")
_T3_FIX_RE = re.compile(r"(?i)\b(?:fix(?:er|es|ed|ing)?|correction|rework|escalat\w*)\b")
_T3_IMPL_RE = re.compile(r"(?i)\b(?:impl(?:ement(?:ation|er)?)?|build(?:er)?|author)\b")
_SHA40_EXACT_RE = re.compile(r"^[0-9a-f]{40}$")
_BARE_PR_REF_RE = re.compile(r"(?i)^(?:pr\s*)?#?[1-9]\d*$")


@dataclasses.dataclass
class CollectBundle:
    """Complete read-only ingest bundle matching what LearningLoopStore persists."""

    events: list[dict[str, Any]]
    sources: dict[str, Any]
    merges: dict[str, dict[str, Any]]
    producer_runs: list[dict[str, Any]]
    malformed: list[dict[str, Any]]


def _duration_seconds(started_at: Any, ended_at: Any) -> float | None:
    dur, _ok = compute_duration_seconds(started_at, ended_at)
    return dur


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
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def _short_hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _pick_work_item(pr_ref: str | None, bead_id: str | None) -> str | None:
    """Prefer a repo-qualified PR ref, then bead. A bare PR number names no work item."""
    return pr_ref if is_repo_qualified(pr_ref) else bead_id


def _bounded_nonneg_int(val: Any, *, max_val: int = 1_000_000_000) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and 0 <= val <= max_val:
        return val
    return None


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str):
        s = value.strip()
        return s if s else None
    return None


def _collect_workspace_paths(d: dict[str, Any]) -> list[str]:
    """Collect workspace/project directory fields (never output_path)."""
    out: list[str] = []
    for key in ("workdir_realpath", "workdir_git", "workdir", "project_dir", "projectDir", "workspacePath", "cwd"):
        val = _clean_str(d.get(key))
        if val and val not in out:
            out.append(val)
    return out


def _review_dedup_key(dispatch_id: str | None, fallback: str) -> str:
    """Logical review identity: one dispatch_id maps to one logical review across attempts."""
    if dispatch_id:
        return f"review_dispatch:{dispatch_id}"
    return fallback


def _parse_verdict_value(verdict_raw: Any, findings_raw: Any = None) -> tuple[str, int | None, int | None]:
    """Parse verdict from either a direct token or structured/free-text verdict block."""
    if isinstance(verdict_raw, str):
        simple = normalize_verdict(verdict_raw)
        if simple != "UNKNOWN":
            ft, bf = count_blocking_findings(findings_raw)
            return simple, ft, bf
        if "--- VERDICT ---" in verdict_raw or "\n" in verdict_raw or ":" in verdict_raw:
            vp = parse_verdict_block(verdict_raw)
            ft, bf = vp["findings_total"], vp["blocking_findings"]
            if ft is None:
                ft, bf = count_blocking_findings(findings_raw)
            return vp["verdict"], ft, bf
    ft, bf = count_blocking_findings(findings_raw)
    return normalize_verdict(verdict_raw), ft, bf


def _repo_from_event(ev: dict[str, Any]) -> str | None:
    repo = _clean_str(ev.get("repo"))
    if repo:
        return repo
    pr_ref = ev.get("pr_ref")
    if is_repo_qualified(pr_ref):
        return str(pr_ref).split("#", 1)[0].strip() or None
    meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
    prov = meta.get("_prov") if isinstance(meta.get("_prov"), dict) else {}
    repos = prov.get("repos")
    if isinstance(repos, list) and len(repos) == 1 and isinstance(repos[0], str):
        return repos[0]
    return None


def _build_prov_dict(
    *,
    classifier: RowClassifier,
    verdict: str,
    attempt_id: str | None = None,
    reviewer_executed: str | None = None,
    reviewer_dispatched: str | None = None,
    reviewer_selected: str | None = None,
    producer_executed: str | None = None,
    producer_explicit: str | None = None,
    producer_selected: str | None = None,
    pr_ref: str | None = None,
    bead_id: str | None = None,
    head_sha: str | None = None,
    round_num: int | None = None,
    findings_total: int | None = None,
    blocking_findings: int | None = None,
    repos: list[str] | None = None,
    beads: list[str] | None = None,
    raw_models: list[str] | None = None,
    workspace_paths: list[str] | None = None,
    non_receipt_sidecar: bool = False,
    title: str | None = None,
    source_kind: str = "",
    duration_seconds: float | None = None,
    total_tokens: int | None = None,
    usage_status: str | None = None,
    has_usage_telemetry: bool = False,
) -> dict[str, Any]:
    rev_cands: dict[str, list[str]] = {}
    if reviewer_executed:
        rev_cands["executed"] = [reviewer_executed]
    if reviewer_dispatched:
        rev_cands["dispatched"] = [reviewer_dispatched]
    if reviewer_selected:
        rev_cands["selected"] = [reviewer_selected]

    prod_cands: dict[str, list[str]] = {}
    if producer_executed:
        prod_cands["executed"] = [producer_executed]
    if producer_explicit:
        prod_cands["explicit"] = [producer_explicit]
    if producer_selected:
        prod_cands["selected"] = [producer_selected]

    repo_set = {r.strip() for r in (repos or ()) if isinstance(r, str) and r.strip()}
    if is_repo_qualified(pr_ref):
        repo_set.add(str(pr_ref).split("#", 1)[0].strip())

    bead_set = {b.strip() for b in (beads or ()) if isinstance(b, str) and b.strip()}
    if bead_id:
        bead_set.add(bead_id)

    raw_model_set = {m.strip() for m in (raw_models or ()) if isinstance(m, str) and m.strip()}
    has_temp_workdir = any(classifier.is_temp_path(p) for p in (workspace_paths or ()))
    has_syn_t3 = bool(source_kind == "t3_delegate" and title and classifier.is_synthetic_t3_title(title))
    has_amb_t3 = bool(source_kind == "t3_delegate" and title and classifier.is_ambiguous_t3_title(title))

    return {
        "verdict_values": [verdict] if verdict in REAL_VERDICTS else [],
        "attempt_id": attempt_id,
        "reviewer_candidates": rev_cands,
        "producer_candidates": prod_cands,
        "pr_refs": [pr_ref] if pr_ref else [],
        "beads_attr": [bead_id] if bead_id else [],
        "head_shas": [head_sha] if head_sha else [],
        "round_nums": [round_num] if isinstance(round_num, int) and not isinstance(round_num, bool) else [],
        "findings_totals": [findings_total] if isinstance(findings_total, int) and not isinstance(findings_total, bool) else [],
        "blocking_findings_vals": [blocking_findings] if isinstance(blocking_findings, int) and not isinstance(blocking_findings, bool) else [],
        "repos": sorted(repo_set),
        "beads": sorted(bead_set),
        "raw_models": sorted(raw_model_set),
        "has_temp_workdir": has_temp_workdir,
        "non_receipt_sidecar": non_receipt_sidecar,
        "has_synthetic_t3_title": has_syn_t3,
        "has_ambiguous_t3_title": has_amb_t3,
        "sticky_excluded": [],
        "legacy_unverified": False,
        "duration_seconds": duration_seconds,
        "total_tokens": total_tokens,
        "usage_status": usage_status,
        "has_usage_telemetry": has_usage_telemetry,
    }


def _add_unique_ref(bucket: list[dict[str, Any]], item: dict[str, Any]) -> None:
    if not any(existing is item for existing in bucket):
        bucket.append(item)


class _JoinIndex:
    """In-memory read-only lookup index built during ingest to join rulings and receipts."""

    def __init__(self, classifier: RowClassifier | None = None) -> None:
        self.classifier = classifier or RowClassifier()
        self.seen_dedup_keys: set[str] = set()
        self._kept_by_key: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self._kept_by_dispatch: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self._by_head_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._by_pr_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._by_bead_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.full_refs_by_short: dict[str, set[str]] = defaultdict(set)
        self.full_repos_by_short: dict[str, set[str]] = defaultdict(set)
        self.merged_by_work_item: dict[str, dict[str, Any]] = {}
        self.seed_merges: dict[str, dict[str, Any]] = {}

    def seed_existing_reviews(self, events: list[dict[str, Any]]) -> None:
        """Index previously stored real reviews for lookup only (never blocks DB reconciliation)."""
        for ev in events:
            if ev.get("event_kind") == "review_verdict" and ev.get("classification") == "real":
                self._index(ev)

    def seed_existing_merges(self, merges: dict[str, dict[str, Any]]) -> None:
        """Record previously stored real merges for cross-ingest origin lookup."""
        for k, m in merges.items():
            if m.get("classification", "real") == "real":
                self.seed_merges[k] = m
                self._register_repo_name(m.get("repo"))
                pr_ref = m.get("pr_ref")
                if is_repo_qualified(pr_ref) and "/" in str(pr_ref):
                    self.full_refs_by_short[str(pr_ref).split("/", 1)[1]].add(str(pr_ref))

    def _register_repo_name(self, repo: str | None) -> None:
        if isinstance(repo, str) and "/" in repo:
            self.full_repos_by_short[repo.split("/", 1)[1]].add(repo)

    def register_review(
        self,
        ev: dict[str, Any],
        dispatch_id: str | None = None,
        *,
        stats: dict[str, Any],
    ) -> bool:
        """Register a review; False means it reconciles into one already kept.

        Uses the same commutative reconciliation as LearningLoopStore so provenance,
        verdicts, and reviewer identity converge identically in any import order.
        """
        kept = self._kept_by_key.get(ev["dedup_key"])
        if kept is None and dispatch_id:
            kept = self._kept_by_dispatch.get(dispatch_id)
        if kept is not None:
            self._reconcile_kept(kept[0], kept[1], ev)
            return False
        if ev["dedup_key"] in self.seen_dedup_keys:
            return False
        self.seen_dedup_keys.add(ev["dedup_key"])
        self._kept_by_key[ev["dedup_key"]] = (ev, stats)
        if dispatch_id:
            self._kept_by_dispatch[dispatch_id] = (ev, stats)
        self._index(ev)
        return True

    def _reconcile_kept(self, kept: dict[str, Any], stats: dict[str, Any], ev: dict[str, Any]) -> None:
        _tally_event(stats, kept, -1)
        merged = reconcile_review_events(kept, ev, self.classifier)
        kept.clear()
        kept.update(merged)
        _tally_event(stats, kept, +1)
        self._index(kept)

    def _index(self, ev: dict[str, Any]) -> None:
        if ev.get("classification") != "real":
            return
        repo = _repo_from_event(ev)
        self._register_repo_name(repo)
        sha = ev.get("head_sha")
        if sha:
            _add_unique_ref(self._by_head_sha[sha], ev)
        pr_ref = ev.get("pr_ref")
        if is_repo_qualified(pr_ref):
            _add_unique_ref(self._by_pr_ref[pr_ref], ev)
            if "/" in pr_ref:
                self.full_refs_by_short[pr_ref.split("/", 1)[1]].add(pr_ref)
        bead = ev.get("bead_id")
        if bead:
            _add_unique_ref(self._by_bead_id[bead], ev)

    def repos_match(self, repo_a: str | None, repo_b: str | None) -> bool:
        if not repo_a or not repo_b:
            return False
        if repo_a == repo_b:
            return True
        if "/" in repo_a and "/" not in repo_b:
            return repo_a.split("/", 1)[1] == repo_b and not (self.full_repos_by_short.get(repo_b, set()) - {repo_a})
        if "/" in repo_b and "/" not in repo_a:
            return repo_b.split("/", 1)[1] == repo_a and not (self.full_repos_by_short.get(repo_a, set()) - {repo_b})
        return False

    def _distinct_repo_groups(self, repos: list[str]) -> int:
        unique = sorted(set(repos))
        if len(unique) <= 1:
            return len(unique)
        # Collapse unambiguous short+full pair (e.g. "app" and "org/app") into 1 group.
        groups: list[str] = []
        for r in unique:
            if not any(self.repos_match(r, g) for g in groups):
                groups.append(r)
        return len(groups)

    def summarize_candidates(
        self,
        cands: list[dict[str, Any]],
        *,
        prefer_passing: bool = False,
        require_single_repo: bool = False,
    ) -> dict[str, Any] | None:
        real_cands = [c for c in cands if c.get("classification", "real") == "real"]
        if not real_cands:
            return None
        repos = [r for r in (_repo_from_event(c) for c in real_cands) if r]
        if require_single_repo and self._distinct_repo_groups(repos) > 1:
            return None

        prods = sorted({n for c in real_cands for n in merge_name_candidates(c, "producer_model")})
        rev_pool = real_cands
        if prefer_passing:
            passing = [c for c in real_cands if c.get("verdict") in ("PASS", "PASS_WITH_NOTES")]
            if passing:
                rev_pool = passing
        revs = sorted({n for c in rev_pool for n in merge_name_candidates(c, "reviewer_model")})

        pr_refs = sorted({c["pr_ref"] for c in real_cands if is_repo_qualified(c.get("pr_ref"))})
        beads = sorted({c["bead_id"] for c in real_cands if c.get("bead_id")})
        shas = sorted({c["head_sha"] for c in real_cands if c.get("head_sha")})
        verdicts = sorted({c["verdict"] for c in real_cands if c.get("verdict") in REAL_VERDICTS})

        full_prs = [p for p in pr_refs if "/" in p.split("#", 1)[0]]
        eff_pr = full_prs[0] if len(full_prs) == 1 else (pr_refs[0] if len(pr_refs) == 1 else None)
        full_repos = sorted({r for r in repos if "/" in r})
        eff_repo = full_repos[0] if len(full_repos) == 1 else (repos[0] if len(set(repos)) == 1 else None)

        return {
            "repo": eff_repo,
            "producer_model": prods[0] if len(prods) == 1 else None,
            "reviewer_model": revs[0] if len(revs) == 1 else None,
            "pr_ref": eff_pr,
            "bead_id": beads[0] if len(beads) == 1 else None,
            "head_sha": shas[0] if len(shas) == 1 else None,
            "verdict": verdicts[0] if len(verdicts) == 1 else None,
        }

    def lookup(
        self,
        *,
        repo: str | None = None,
        head_sha: str | None = None,
        pr_ref: str | None = None,
        bead_id: str | None = None,
        prefer_passing: bool = False,
    ) -> dict[str, Any] | None:
        eff_repo = _clean_str(repo) or (str(pr_ref).split("#", 1)[0].strip() if is_repo_qualified(pr_ref) else None)

        # 1. Repository-qualified PR reference (highest precision).
        if is_repo_qualified(pr_ref):
            pr_matches = [
                e for e in self._by_pr_ref.get(str(pr_ref), ())
                if e.get("classification") == "real" and e.get("pr_ref") == pr_ref
            ]
            if not pr_matches:
                short = str(pr_ref).split("/", 1)[1] if "/" in str(pr_ref) else str(pr_ref)
                full_refs = self.full_refs_by_short.get(short, set())
                if "/" in str(pr_ref):
                    if not (full_refs - {str(pr_ref)}):
                        pr_matches = [
                            e for e in self._by_pr_ref.get(short, ())
                            if e.get("classification") == "real" and e.get("pr_ref") == short
                        ]
                elif len(full_refs) == 1:
                    only_full = next(iter(full_refs))
                    pr_matches = [
                        e for e in self._by_pr_ref.get(only_full, ())
                        if e.get("classification") == "real" and e.get("pr_ref") == only_full
                    ]
            if pr_matches:
                if head_sha:
                    sha_narrow = [e for e in pr_matches if e.get("head_sha") == head_sha]
                    if sha_narrow:
                        pr_matches = sha_narrow
                return self.summarize_candidates(pr_matches, prefer_passing=prefer_passing, require_single_repo=True)

        # 2. Head SHA: must match repository if known, and stays ambiguous if shared across repos.
        if head_sha:
            sha_matches = [
                e for e in self._by_head_sha.get(head_sha, ())
                if e.get("classification") == "real" and e.get("head_sha") == head_sha
            ]
            if eff_repo:
                sha_matches = [
                    e for e in sha_matches
                    if self.repos_match(_repo_from_event(e), eff_repo)
                ]
            if sha_matches:
                return self.summarize_candidates(sha_matches, prefer_passing=prefer_passing, require_single_repo=True)

        # 3. Bead ID (filtered against incompatible explicit repos).
        if bead_id:
            bead_matches = [
                e for e in self._by_bead_id.get(bead_id, ())
                if e.get("classification") == "real" and e.get("bead_id") == bead_id
            ]
            if eff_repo:
                bead_matches = [
                    e for e in bead_matches
                    if _repo_from_event(e) is None or self.repos_match(_repo_from_event(e), eff_repo)
                ]
            if bead_matches:
                return self.summarize_candidates(bead_matches, prefer_passing=prefer_passing, require_single_repo=False)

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
        "malformed_by_reason": Counter(),
    }


def _finalize_stats(stats: dict[str, Any]) -> dict[str, Any]:
    stats["excluded_by_rule"] = dict(sorted(stats["excluded_by_rule"].items()))
    stats["unclassified_by_reason"] = dict(sorted(stats["unclassified_by_reason"].items()))
    stats["malformed_by_reason"] = dict(sorted(stats["malformed_by_reason"].items()))
    return stats


def _bump(counts: dict[str, Any], key: str, step: int) -> None:
    counts[key] = counts.get(key, 0) + step
    if not counts[key]:
        del counts[key]


def _tally_event(stats: dict[str, Any], ev: dict[str, Any], step: int = 1) -> None:
    """Count an event in its source; step=-1 takes it back out."""
    stats["emitted"] += step
    cls = ev.get("classification") or "unclassified"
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


def _record_malformed(
    stats: dict[str, Any],
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
    source_kind: str,
    reason: str,
    fingerprint: str,
) -> None:
    stats["malformed"] += 1
    _bump(stats["malformed_by_reason"], reason, 1)
    mkey = f"{source_kind}:{reason}:{_short_hash(fingerprint)}"
    if mkey not in seen_malformed:
        seen_malformed.add(mkey)
        malformed_list.append({
            "malformed_key": mkey,
            "source_kind": source_kind,
            "reason": reason,
        })


def _ingest_reviews_dir(
    reviews_dir: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
) -> dict[str, Any]:
    stats = _new_source_stats(reviews_dir)
    if not reviews_dir.exists() or not reviews_dir.is_dir():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    for path in sorted(reviews_dir.rglob("*.json")):
        rel_id = str(path.relative_to(reviews_dir))
        try:
            if path.stat().st_size > MAX_JSON_FILE_BYTES:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "oversized_file", rel_id)
                continue
            raw_bytes = path.read_bytes()
        except OSError:
            _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "io_error", rel_id)
            continue

        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "invalid_utf8", f"{rel_id}:{_short_hash_bytes(raw_bytes[:256])}")
            continue

        try:
            d = json.loads(text)
        except ValueError:
            _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "invalid_json", f"{rel_id}:{_short_hash_bytes(raw_bytes[:256])}")
            continue
        if not isinstance(d, dict):
            _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "non_object_json", rel_id)
            continue

        try:
            kind = _clean_str(d.get("kind"))
            repo = _clean_str(d.get("repo"))
            pr_val = d.get("pr")
            verdict_raw = d.get("verdict")
            workspace_paths = _collect_workspace_paths(d)

            is_sidecar_name = path.name.endswith(".dispositions.json")
            is_receipt = (not is_sidecar_name) and (
                kind == "cross-lab-review-receipt"
                or (repo is not None and pr_val is not None and verdict_raw is not None)
            )
            if not is_receipt:
                pr_ref, _ = parse_pr_ref_strict(repo, pr_val)
                occ, _ = normalize_timestamp(d.get("created_at") or d.get("decided_at"))
                dedup_key = f"review_sidecar:{_short_hash(rel_id)}"
                if dedup_key in idx.seen_dedup_keys:
                    stats["skipped_dup"] += 1
                    continue
                idx.seen_dedup_keys.add(dedup_key)
                prov = _build_prov_dict(
                    classifier=classifier,
                    verdict="UNKNOWN",
                    pr_ref=pr_ref,
                    bead_id=_clean_str(d.get("bead_id") or d.get("bead")),
                    head_sha=_clean_str(d.get("head_sha") or d.get("head")),
                    repos=[repo] if repo else [],
                    workspace_paths=workspace_paths,
                    non_receipt_sidecar=True,
                )
                ev = {
                    "dedup_key": dedup_key,
                    "event_kind": "review_verdict",
                    "source_kind": "clavain_review_receipt",
                    "source_id": path.name,
                    "occurred_at": occ,
                    "work_item_id": None,
                    "bead_id": _clean_str(d.get("bead_id") or d.get("bead")),
                    "pr_ref": pr_ref,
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
                    "meta": {"kind": kind, "_prov": prov},
                }
                events.append(ev)
                _tally_event(stats, ev)
                continue

            pr_ref, pr_ok = parse_pr_ref_strict(repo, pr_val)
            if not pr_ok:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "invalid_pr", f"{rel_id}:{str(pr_val)[:64]}")
                continue

            occurred_at, ts_ok = normalize_timestamp(d.get("created_at"))
            if not ts_ok:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "invalid_timestamp", f"{rel_id}:{str(d.get('created_at'))[:64]}")
                continue

            dispatch_id = _clean_str(d.get("dispatch_id"))
            attempt_id = _clean_str(d.get("attempt_id"))
            bead_id = _clean_str(d.get("bead_id")) or _clean_str(d.get("bead"))
            head_sha = _clean_str(d.get("head_sha"))
            raw_prod = _clean_str(d.get("observed_producer") or d.get("producer_identity") or d.get("producer_model"))
            raw_rev = _clean_str(d.get("observed_model") or d.get("executed_model") or d.get("reviewer_identity") or d.get("reviewer_model"))
            prod_exec = first_model(d.get("observed_producer"), d.get("executed_producer"))
            prod_expl = first_model(d.get("producer_identity"), d.get("producer_model"))
            producer = prod_exec or prod_expl
            rev_exec = first_model(d.get("observed_model"), d.get("executed_model"), d.get("reviewer_identity"), d.get("reviewer_model"))
            reviewer = rev_exec

            verdict, findings_total, blocking_findings = _parse_verdict_value(verdict_raw, d.get("findings"))
            if findings_total is None:
                ft_val = _bounded_nonneg_int(d.get("findings_total"))
                if ft_val is not None:
                    findings_total = ft_val
                    if findings_total == 0:
                        blocking_findings = 0

            round_num = _bounded_nonneg_int(d.get("sequence"))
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
                extra_paths=workspace_paths,
            )

            prov = _build_prov_dict(
                classifier=classifier,
                verdict=verdict,
                attempt_id=attempt_id,
                reviewer_executed=rev_exec,
                producer_executed=prod_exec,
                producer_explicit=prod_expl,
                pr_ref=pr_ref,
                bead_id=bead_id,
                head_sha=head_sha,
                round_num=round_num,
                findings_total=findings_total,
                blocking_findings=blocking_findings,
                repos=[repo] if repo else [],
                beads=[bead_id] if bead_id else [],
                raw_models=[m for m in (raw_prod, raw_rev) if m],
                workspace_paths=workspace_paths,
                source_kind="clavain_review_receipt",
            )

            fallback = f"review_receipt:{_short_hash(f'{pr_ref}|{head_sha}|{occurred_at}|{reviewer}|{rel_id}')}"
            dedup_key = _review_dedup_key(dispatch_id, fallback)
            meta: dict[str, Any] = {"role": _clean_str(d.get("role")), "_prov": prov}
            if attempt_id:
                meta["attempt_id"] = attempt_id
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
                "round_num": round_num,
                "classification": cls,
                "classification_reason": cls_reason,
                "meta": meta,
            }
            if idx.register_review(ev, dispatch_id=dispatch_id, stats=stats):
                events.append(ev)
                _tally_event(stats, ev)
            else:
                stats["skipped_dup"] += 1
        except (ValueError, TypeError, OverflowError):
            _record_malformed(stats, malformed_list, seen_malformed, "clavain_review_receipt", "record_parse_error", rel_id)

    return _finalize_stats(stats)


def _ingest_intercore(
    intercore_db: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    classifier: RowClassifier,
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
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
                try:
                    dedup_key = f"intercore_review_event:{rid}"
                    if dedup_key in idx.seen_dedup_keys:
                        stats["skipped_dup"] += 1
                        continue

                    agents_obj: dict[str, Any] = {}
                    if agents_json is not None and str(agents_json).strip():
                        try:
                            parsed_agents = json.loads(agents_json)
                        except (ValueError, TypeError):
                            _record_malformed(stats, malformed_list, seen_malformed, "intercore_review_event", "invalid_json", f"re:{rid}")
                            continue
                        if not isinstance(parsed_agents, dict):
                            _record_malformed(stats, malformed_list, seen_malformed, "intercore_review_event", "non_object_json", f"re:{rid}")
                            continue
                        agents_obj = parsed_agents

                    occurred_at, ts_ok = normalize_timestamp(created_at)
                    if not ts_ok:
                        _record_malformed(stats, malformed_list, seen_malformed, "intercore_review_event", "invalid_timestamp", f"re:{rid}")
                        continue

                    idx.seen_dedup_keys.add(dedup_key)
                    producer_model = first_model(agents_obj.get("producer"), agents_obj.get("producer_model"))
                    reviewer_model = first_model(agents_obj.get("reviewer"), agents_obj.get("reviewer_model"))

                    res_low = (resolution or "").strip().lower()
                    is_override = ev_type == "execution_defect" or res_low in {"dismissed", "overridden", "override", "rejected"}
                    # The resolution says what became of one finding ("accepted" means
                    # the finding stands), so it is not a verdict on the work.
                    verdict = None if is_override else "UNKNOWN"
                    pdir = _clean_str(proj_dir)
                    cls, cls_reason = classifier.classify(
                        source_kind="intercore_review_event",
                        producer_model=producer_model,
                        reviewer_model=reviewer_model,
                        verdict=verdict,
                        project_dir=pdir,
                    )
                    ev = {
                        "dedup_key": dedup_key,
                        "event_kind": "agent_override" if is_override else "review_verdict",
                        "source_kind": "intercore_review_event",
                        "source_id": str(rid),
                        "occurred_at": occurred_at,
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
                except (ValueError, TypeError, OverflowError):
                    _record_malformed(stats, malformed_list, seen_malformed, "intercore_review_event", "record_parse_error", f"re:{rid}")

        if "routing_decisions" in tables:
            sql = (
                "SELECT id, dispatch_id, bead_id, project_dir, agent, selected_model, context_json, decided_at "
                "FROM routing_decisions "
                "WHERE agent IN ('cross-lab-review', 'plan-review', 'validation') "
                "ORDER BY id"
            )
            for row in con.execute(sql):
                row_id, dispatch_id, bead_id, proj_dir, agent, selected_model, context_json, decided_at = row
                try:
                    ctx: dict[str, Any] = {}
                    if context_json is not None and str(context_json).strip():
                        try:
                            parsed = json.loads(context_json)
                        except (ValueError, TypeError):
                            _record_malformed(stats, malformed_list, seen_malformed, "intercore_routing_decision", "invalid_json", f"rd:{row_id}")
                            continue
                        if not isinstance(parsed, dict):
                            _record_malformed(stats, malformed_list, seen_malformed, "intercore_routing_decision", "non_object_json", f"rd:{row_id}")
                            continue
                        ctx = parsed

                    # Skip non-terminal launch/preflight rows so they never shadow the terminal verdict row.
                    state_val = _clean_str(ctx.get("state"))
                    if ctx.get("terminal") is False or (state_val and state_val.lower() in {"started", "preflight", "queued", "running"}):
                        continue

                    occurred_at, ts_ok = normalize_timestamp(decided_at)
                    if not ts_ok:
                        _record_malformed(stats, malformed_list, seen_malformed, "intercore_routing_decision", "invalid_timestamp", f"rd:{row_id}")
                        continue

                    did = _clean_str(dispatch_id) or _clean_str(ctx.get("dispatch_id"))
                    aid = _clean_str(ctx.get("attempt_id"))
                    bead = _clean_str(bead_id) or _clean_str(ctx.get("bead_id"))
                    res = ctx.get("result") if isinstance(ctx.get("result"), dict) else {}

                    repo = _clean_str(ctx.get("repository") or ctx.get("repo"))
                    pr_val = ctx.get("pr_number") if ctx.get("pr_number") is not None else ctx.get("pr")
                    pr_ref, pr_ok = parse_pr_ref_strict(repo, pr_val)
                    if not pr_ok:
                        _record_malformed(stats, malformed_list, seen_malformed, "intercore_routing_decision", "invalid_pr", f"rd:{row_id}")
                        continue

                    verdict_raw = res.get("verdict_class") or res.get("verdict")
                    verdict, findings_total, blocking_findings = _parse_verdict_value(verdict_raw, res.get("findings"))

                    raw_prod = _clean_str(ctx.get("producer_identity") or ctx.get("producer_model") or res.get("producer_identity"))
                    raw_exec_rev = _clean_str(
                        res.get("observed_model") or res.get("executed_model") or ctx.get("observed_model") or ctx.get("executed_model")
                    )
                    raw_sel_rev = _clean_str(selected_model or ctx.get("selected_model"))
                    rev_exec = first_model(res.get("observed_model"), res.get("executed_model"), ctx.get("observed_model"), ctx.get("executed_model"))
                    rev_sel = first_model(selected_model, ctx.get("selected_model"))
                    reviewer = rev_exec or rev_sel

                    prod_expl = first_model(ctx.get("producer_identity"), ctx.get("producer_model"), res.get("producer_identity"))
                    producer = prod_expl
                    head_sha = _clean_str(ctx.get("head_sha"))

                    workspace_paths = _collect_workspace_paths(ctx)
                    pdir = _clean_str(proj_dir)
                    if pdir and pdir not in workspace_paths:
                        workspace_paths.append(pdir)

                    cls, cls_reason = classifier.classify(
                        source_kind="intercore_routing_decision",
                        repo=repo,
                        pr_ref=pr_ref,
                        bead_id=bead,
                        producer_model=producer,
                        reviewer_model=reviewer,
                        raw_producer=raw_prod,
                        raw_reviewer=raw_exec_rev or raw_sel_rev,
                        verdict=verdict,
                        extra_paths=workspace_paths,
                    )

                    prov = _build_prov_dict(
                        classifier=classifier,
                        verdict=verdict,
                        attempt_id=aid,
                        reviewer_executed=rev_exec,
                        reviewer_selected=rev_sel,
                        producer_explicit=prod_expl,
                        pr_ref=pr_ref,
                        bead_id=bead,
                        head_sha=head_sha,
                        findings_total=findings_total,
                        blocking_findings=blocking_findings,
                        repos=[repo] if repo else [],
                        beads=[bead] if bead else [],
                        raw_models=[m for m in (raw_prod, raw_exec_rev, raw_sel_rev) if m],
                        workspace_paths=workspace_paths,
                        source_kind="intercore_routing_decision",
                    )

                    dedup_key = _review_dedup_key(did, f"routing_decision:{row_id}")
                    meta: dict[str, Any] = {"role": _clean_str(agent), "_prov": prov}
                    if aid:
                        meta["attempt_id"] = aid
                    ev = {
                        "dedup_key": dedup_key,
                        "event_kind": "review_verdict",
                        "source_kind": "intercore_routing_decision",
                        "source_id": str(row_id),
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
                        "findings_total": findings_total,
                        "blocking_findings": blocking_findings,
                        "round_num": None,
                        "classification": cls,
                        "classification_reason": cls_reason,
                        "meta": meta,
                    }
                    if idx.register_review(ev, dispatch_id=did, stats=stats):
                        events.append(ev)
                        stats["emitted_routing_decisions"] += 1
                        _tally_event(stats, ev)
                    else:
                        stats["skipped_dup"] += 1
                except (ValueError, TypeError, OverflowError):
                    _record_malformed(stats, malformed_list, seen_malformed, "intercore_routing_decision", "record_parse_error", f"rd:{row_id}")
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
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
) -> dict[str, Any]:
    stats = _new_source_stats(receipts_path)
    if not receipts_path.exists() or not receipts_path.is_file():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    try:
        fh = receipts_path.open("rb")
    except OSError as exc:
        stats["status"] = "error"
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    with fh:
        for line_no, raw_bytes in enumerate(fh, 1):
            stripped = raw_bytes.strip()
            if not stripped:
                continue
            if len(stripped) > MAX_LINE_BYTES:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "oversized_line", f"line:{line_no}:{_short_hash_bytes(stripped[:256])}")
                continue
            try:
                raw = stripped.decode("utf-8")
            except UnicodeDecodeError:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "invalid_utf8", f"line:{line_no}:{_short_hash_bytes(stripped[:256])}")
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "invalid_json", f"line:{line_no}:{_short_hash(raw[:256])}")
                continue
            if not isinstance(d, dict):
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "non_object_json", f"line:{line_no}")
                continue

            try:
                role = _clean_str(d.get("role"))
                if role not in REVIEW_ROLES:
                    continue

                dur_s, dur_ok = compute_duration_seconds(d.get("started_at"), d.get("ended_at"))
                if not dur_ok:
                    _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "invalid_timestamp", f"line:{line_no}:{_short_hash(raw[:256])}")
                    continue

                occurred_at, ts_ok = normalize_timestamp(d.get("ended_at") or d.get("started_at"))
                if not ts_ok:
                    _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "invalid_timestamp", f"line:{line_no}:{_short_hash(raw[:256])}")
                    continue

                repo = _clean_str(d.get("repository") or d.get("repo"))
                pr_raw = d.get("pr_number") if d.get("pr_number") is not None else d.get("pr")
                pr_ref, pr_ok = parse_pr_ref_strict(repo, pr_raw)
                if not pr_ok:
                    _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "invalid_pr", f"line:{line_no}:{_short_hash(raw[:256])}")
                    continue

                outcome = _clean_str(d.get("outcome"))
                verdict_raw = d.get("verdict_class") or d.get("verdict")
                verdict, findings_total, blocking_findings = _parse_verdict_value(verdict_raw)

                did = _clean_str(d.get("dispatch_id"))
                aid = _clean_str(d.get("attempt_id"))
                bead = _clean_str(d.get("bead_id"))
                head_sha = _clean_str(d.get("head_sha"))
                raw_prod = _clean_str(d.get("observed_producer") or d.get("producer_identity") or d.get("producer_model"))
                raw_obs_rev = _clean_str(d.get("observed_model") or d.get("executed_model"))
                raw_disp_rev = _clean_str(d.get("model"))
                rev_exec = first_model(d.get("observed_model"), d.get("executed_model"))
                rev_disp = first_model(d.get("model"))
                reviewer = rev_exec or rev_disp
                prod_exec = first_model(d.get("observed_producer"), d.get("executed_producer"))
                prod_expl = first_model(d.get("producer_identity"), d.get("producer_model"))
                producer = prod_exec or prod_expl

                tot_tok, has_usage = _total_tokens_from_receipt(d)
                workspace_paths = _collect_workspace_paths(d)
                usage_status = _clean_str(d.get("usage_status"))

                cls, cls_reason = classifier.classify(
                    source_kind="clavain_dispatch_receipt",
                    repo=repo,
                    pr_ref=pr_ref,
                    bead_id=bead,
                    producer_model=producer,
                    reviewer_model=reviewer,
                    raw_producer=raw_prod,
                    raw_reviewer=raw_obs_rev or raw_disp_rev,
                    extra_models=[m for m in (raw_obs_rev, raw_disp_rev) if m],
                    verdict=verdict,
                    extra_paths=workspace_paths,
                    duration_seconds=dur_s,
                    total_tokens=tot_tok,
                    usage_status=usage_status,
                    has_usage_telemetry=has_usage,
                )

                prov = _build_prov_dict(
                    classifier=classifier,
                    verdict=verdict,
                    attempt_id=aid,
                    reviewer_executed=rev_exec,
                    reviewer_dispatched=rev_disp,
                    producer_executed=prod_exec,
                    producer_explicit=prod_expl,
                    pr_ref=pr_ref,
                    bead_id=bead,
                    head_sha=head_sha,
                    findings_total=findings_total,
                    blocking_findings=blocking_findings,
                    repos=[repo] if repo else [],
                    beads=[bead] if bead else [],
                    raw_models=[m for m in (raw_prod, raw_obs_rev, raw_disp_rev) if m],
                    workspace_paths=workspace_paths,
                    source_kind="clavain_dispatch_receipt",
                    duration_seconds=dur_s,
                    total_tokens=tot_tok,
                    usage_status=usage_status,
                    has_usage_telemetry=has_usage,
                )

                dedup_key = _review_dedup_key(did, f"dispatch_receipt:{line_no}:{_short_hash(raw[:256])}")
                meta: dict[str, Any] = {"role": role, "outcome": outcome, "_prov": prov}
                if aid:
                    meta["attempt_id"] = aid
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
                    "findings_total": findings_total,
                    "blocking_findings": blocking_findings,
                    "round_num": None,
                    "classification": cls,
                    "classification_reason": cls_reason,
                    "meta": meta,
                }
                if idx.register_review(ev, dispatch_id=did, stats=stats):
                    events.append(ev)
                    _tally_event(stats, ev)
                else:
                    stats["skipped_dup"] += 1
            except (ValueError, TypeError, OverflowError):
                _record_malformed(stats, malformed_list, seen_malformed, "clavain_dispatch_receipt", "record_parse_error", f"line:{line_no}:{_short_hash(raw[:256])}")

    return _finalize_stats(stats)


def _classify_t3_title(title: str) -> str:
    if _T3_REVIEW_RE.search(title):
        return "review"
    if _T3_FIX_RE.search(title):
        return "fix"
    if _T3_IMPL_RE.search(title):
        return "impl"
    return "other"


def _resolve_t3_pr_ref(title: str, prompt: str) -> str | None:
    """Resolve PR reference from T3 title + prompt, preferring unique repo-qualified refs."""
    refs_title = extract_work_refs(title)
    refs_prompt = extract_work_refs(prompt)
    title_ref = refs_title["pr_ref"]
    prompt_qualified = extract_qualified_pr_refs(prompt)

    if title_ref and is_repo_qualified(title_ref):
        if "/" in title_ref.split("#", 1)[0]:
            return title_ref
        # Upgrade short `app#12` to `org/app#12` when prompt names one unique full ref.
        suffix = f"/{title_ref}"
        full_matches = [r for r in prompt_qualified if r.endswith(suffix)]
        if len(full_matches) == 1:
            return full_matches[0]
        return title_ref

    if title_ref and title_ref.startswith("#"):
        # Title named a bare `#12` (or `PR#12`). Look for a unique repo-qualified `#12` in prompt.
        num_suffix = title_ref
        matching = [r for r in prompt_qualified if r.endswith(num_suffix)]
        if len(matching) == 1:
            return matching[0]
        if len(matching) > 1:
            # Ambiguous across multiple repos in the same prompt -> keep unqualified.
            return title_ref
        return title_ref

    return refs_prompt["pr_ref"]


def _ingest_t3(
    t3_db: pathlib.Path,
    idx: _JoinIndex,
    events: list[dict[str, Any]],
    producer_runs: list[dict[str, Any]],
    classifier: RowClassifier,
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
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
            except (ValueError, TypeError):
                _record_malformed(stats, malformed_list, seen_malformed, "t3_delegate", "invalid_json", f"sub:{sid}")
                continue
            if not isinstance(o, dict):
                _record_malformed(stats, malformed_list, seen_malformed, "t3_delegate", "non_object_json", f"sub:{sid}")
                continue

            try:
                dur_s, dur_ok = compute_duration_seconds(started_at, completed_at)
                start_dt, s_ok = parse_timestamp(started_at)
                comp_dt, c_ok = parse_timestamp(completed_at)
                if not (dur_ok and s_ok and c_ok):
                    _record_malformed(stats, malformed_list, seen_malformed, "t3_delegate", "invalid_timestamp", f"sub:{sid}")
                    continue

                title = str(o.get("title") or "")
                kind = _classify_t3_title(title)
                ms = o.get("modelSelection") if isinstance(o.get("modelSelection"), dict) else {}
                raw_exec = _clean_str(o.get("executedModel") or o.get("executed_model") or o.get("observedModel") or o.get("observed_model"))
                raw_disp = _clean_str(o.get("model"))
                raw_sel = _clean_str(ms.get("model"))
                model_exec = first_model(o.get("executedModel"), o.get("executed_model"), o.get("observedModel"), o.get("observed_model"))
                model_disp = first_model(o.get("model"))
                model_sel = first_model(ms.get("model"))
                model = model_exec or model_disp or model_sel
                raw_model = raw_exec or raw_disp or raw_sel
                prompt = o.get("prompt") if isinstance(o.get("prompt"), str) else ""
                res = o.get("result") if isinstance(o.get("result"), str) else ""

                refs_title = extract_work_refs(title)
                refs_prompt = extract_work_refs(prompt)
                pr_ref = _resolve_t3_pr_ref(title, prompt)
                bead_id = refs_title["bead_id"] or refs_prompt["bead_id"]
                head_sha = refs_title["head_sha"] or refs_prompt["head_sha"]
                workspace_paths = _collect_workspace_paths(o)

                rec = {
                    "subagent_id": str(sid),
                    "thread_id": str(tid),
                    "status": str(status or "").strip().lower(),
                    "started_at": format_timestamp(start_dt),
                    "completed_at": format_timestamp(comp_dt),
                    "started_dt": start_dt,
                    "completed_dt": comp_dt,
                    "duration_seconds": dur_s,
                    "kind": kind,
                    "title": title,
                    "raw_model": raw_model,
                    "raw_models": [m for m in (raw_exec, raw_disp, raw_sel) if m],
                    "model_exec": model_exec,
                    "model_disp": model_disp,
                    "model_sel": model_sel,
                    "model": model,
                    "pr_ref": pr_ref,
                    "bead_id": bead_id,
                    "head_sha": head_sha,
                    "workspace_paths": workspace_paths,
                    "explicit_producer": extract_explicit_producer(prompt),
                    "verdict_info": parse_verdict_block(res) if kind == "review" else None,
                }
                parsed_rows.append(rec)
                by_parent.setdefault(rec["thread_id"], []).append(rec)
            except (ValueError, TypeError, OverflowError):
                _record_malformed(stats, malformed_list, seen_malformed, "t3_delegate", "record_parse_error", f"sub:{sid}")

        last_reject_by_parent_item: dict[tuple[str, str], dict[str, Any]] = {}
        seen_run_keys: set[str] = set()
        for rec in parsed_rows:
            if rec["status"] != "completed":
                continue
            work_item = _pick_work_item(rec["pr_ref"], rec["bead_id"])
            parent_siblings = by_parent.get(rec["thread_id"], [])

            if rec["kind"] in ("impl", "fix") and work_item is not None:
                p_cls, _ = classifier.classify(
                    source_kind="t3_delegate",
                    pr_ref=rec["pr_ref"],
                    bead_id=rec["bead_id"],
                    producer_model=rec["model"],
                    raw_producer=rec["raw_model"],
                    extra_paths=rec["workspace_paths"],
                    duration_seconds=rec["duration_seconds"],
                    title=rec["title"],
                )
                rkey = f"t3_producer:{rec['subagent_id']}"
                if p_cls == "real" and rkey not in seen_run_keys:
                    seen_run_keys.add(rkey)
                    producer_runs.append({
                        "run_key": rkey,
                        "source_kind": "t3_delegate",
                        "work_item_id": work_item,
                        "pr_ref": rec["pr_ref"],
                        "bead_id": rec["bead_id"],
                        "head_sha": rec["head_sha"],
                        "producer_model": rec["model"],
                        "started_at": rec["started_at"],
                        "completed_at": rec["completed_at"] or rec["started_at"],
                        "classification": "real",
                    })

            if rec["kind"] == "review":
                producer = rec["explicit_producer"]
                prod_tier = "explicit" if producer else None
                if producer is None and work_item is not None and rec["started_dt"] is not None:
                    prior: list[tuple[dt.datetime, dt.datetime, str, dict[str, Any]]] = []
                    for s in parent_siblings:
                        if s["status"] != "completed":
                            continue
                        if s["kind"] not in ("impl", "fix"):
                            continue
                        if _pick_work_item(s["pr_ref"], s["bead_id"]) != work_item:
                            continue
                        s_end = s["completed_dt"] or s["started_dt"]
                        s_start = s["started_dt"] or s["completed_dt"]
                        if s_end is None or s_start is None:
                            continue
                        if (s_end.tzinfo is None) != (rec["started_dt"].tzinfo is None):
                            continue
                        if s_end <= rec["started_dt"]:
                            prior.append((s_end, s_start, s["subagent_id"], s))
                    if prior:
                        prior.sort(key=lambda t: (t[0], t[1], t[2]))
                        latest_end = prior[-1][0]
                        latest_siblings = [t[3] for t in prior if t[0] == latest_end]
                        latest_models = {s["model"] for s in latest_siblings}
                        if len(latest_models) == 1:
                            producer = next(iter(latest_models))
                            if producer is not None:
                                if all(s["model_exec"] == producer for s in latest_siblings):
                                    prod_tier = "executed"
                                elif all(s["model_disp"] == producer for s in latest_siblings):
                                    prod_tier = "explicit"
                                else:
                                    prod_tier = "selected"

                vinfo = rec["verdict_info"] or {"verdict": "UNKNOWN", "findings_total": None, "blocking_findings": None}
                cls, cls_reason = classifier.classify(
                    source_kind="t3_delegate",
                    pr_ref=rec["pr_ref"],
                    bead_id=rec["bead_id"],
                    producer_model=producer,
                    reviewer_model=rec["model"],
                    raw_reviewer=rec["raw_model"],
                    extra_models=rec["raw_models"],
                    extra_paths=rec["workspace_paths"],
                    verdict=vinfo["verdict"],
                    duration_seconds=rec["duration_seconds"],
                    title=rec["title"],
                )
                prov = _build_prov_dict(
                    classifier=classifier,
                    verdict=vinfo["verdict"],
                    reviewer_executed=rec["model_exec"],
                    reviewer_dispatched=rec["model_disp"],
                    reviewer_selected=rec["model_sel"],
                    producer_executed=producer if prod_tier == "executed" else None,
                    producer_explicit=producer if prod_tier == "explicit" else None,
                    producer_selected=producer if prod_tier == "selected" else None,
                    pr_ref=rec["pr_ref"],
                    bead_id=rec["bead_id"],
                    head_sha=rec["head_sha"],
                    findings_total=vinfo["findings_total"],
                    blocking_findings=vinfo["blocking_findings"],
                    raw_models=rec["raw_models"],
                    workspace_paths=rec["workspace_paths"],
                    title=rec["title"],
                    source_kind="t3_delegate",
                    duration_seconds=rec["duration_seconds"],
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
                    "meta": {"role": "t3-review", "_prov": prov},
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
                    ov_cls, ov_reason = classifier.classify(
                        source_kind="t3_delegate",
                        pr_ref=rec["pr_ref"],
                        bead_id=rec["bead_id"],
                        producer_model=prior_reject.get("producer_model"),
                        reviewer_model=prior_reject.get("reviewer_model"),
                        extra_paths=rec["workspace_paths"],
                        duration_seconds=rec["duration_seconds"],
                        title=rec["title"],
                    )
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
                        "producer_model": prior_reject.get("producer_model"),
                        "reviewer_model": prior_reject.get("reviewer_model"),
                        "verdict": None,
                        "override_kind": "fix_round",
                        "defect_class": None,
                        "escaped_from": None,
                        "findings_total": None,
                        "blocking_findings": None,
                        "round_num": None,
                        "classification": ov_cls,
                        "classification_reason": ov_reason,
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
    malformed_list: list[dict[str, Any]],
    seen_malformed: set[str],
) -> dict[str, Any]:
    stats = _new_source_stats(rulings_path)
    stats["merges_indexed"] = 0
    if not rulings_path.exists() or not rulings_path.is_file():
        stats["status"] = "missing"
        return _finalize_stats(stats)

    merges_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    merges_by_pr: dict[str, list[dict[str, Any]]] = defaultdict(list)
    merges_by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    merges_by_bead: dict[str, list[dict[str, Any]]] = defaultdict(list)
    merge_full_refs_by_short: dict[str, set[str]] = defaultdict(set)

    def _index_merge_entry(entry: dict[str, Any]) -> None:
        idx._register_repo_name(entry.get("repo"))
        rid = entry.get("ruling_id")
        if rid:
            _add_unique_ref(merges_by_id[rid], entry)
        pr_ref = entry.get("pr_ref")
        if is_repo_qualified(pr_ref):
            _add_unique_ref(merges_by_pr[pr_ref], entry)
            if "/" in pr_ref:
                merge_full_refs_by_short[pr_ref.split("/", 1)[1]].add(pr_ref)
                idx.full_refs_by_short[pr_ref.split("/", 1)[1]].add(pr_ref)
        sha = entry.get("head_sha")
        if sha:
            _add_unique_ref(merges_by_sha[sha], entry)
        bead = entry.get("bead_id")
        if bead:
            _add_unique_ref(merges_by_bead[bead], entry)

    for seeded in idx.seed_merges.values():
        _index_merge_entry(seeded)

    def _resolve_merge_origin(target_ref: str, context_repo: str | None) -> dict[str, Any] | None:
        # 1. Exact ruling ID.
        if target_ref in merges_by_id:
            return idx.summarize_candidates(merges_by_id[target_ref], require_single_repo=True)

        # 2. Bare PR number ("#12", "PR#12") is never joinable across repos.
        if _BARE_PR_REF_RE.fullmatch(target_ref):
            return None

        # 3. Repository-qualified PR reference.
        if is_repo_qualified(target_ref):
            cands = list(merges_by_pr.get(target_ref, ()))
            if not cands:
                short = target_ref.split("/", 1)[1] if "/" in target_ref else target_ref
                full_refs = merge_full_refs_by_short.get(short, set()) | idx.full_refs_by_short.get(short, set())
                if "/" in target_ref:
                    if not (full_refs - {target_ref}):
                        cands = list(merges_by_pr.get(short, ()))
                elif len(full_refs) == 1:
                    cands = list(merges_by_pr.get(next(iter(full_refs)), ()))
            if cands:
                return idx.summarize_candidates(cands, require_single_repo=True)
            return idx.lookup(pr_ref=target_ref, prefer_passing=True)

        # 4. 40-char commit SHA: MUST be repository-qualified if multiple repos share it.
        if _SHA40_EXACT_RE.fullmatch(target_ref):
            m_cands = list(merges_by_sha.get(target_ref, ()))
            if context_repo:
                m_cands = [m for m in m_cands if idx.repos_match(m.get("repo"), context_repo)]
                if m_cands:
                    return idx.summarize_candidates(m_cands, require_single_repo=True)
                return idx.lookup(repo=context_repo, head_sha=target_ref, prefer_passing=True)
            # Without context_repo, verify merges + reviews combined do not span multiple repos.
            r_cands = [
                e for e in idx._by_head_sha.get(target_ref, ())
                if e.get("classification") == "real" and e.get("head_sha") == target_ref
            ]
            combined_repos = [
                r for r in (
                    [m.get("repo") for m in m_cands]
                    + [_repo_from_event(e) for e in r_cands]
                )
                if r
            ]
            if idx._distinct_repo_groups(combined_repos) > 1:
                return None
            if m_cands:
                return idx.summarize_candidates(m_cands, require_single_repo=True)
            return idx.lookup(head_sha=target_ref, prefer_passing=True)

        # 5. Bead ID (filtered against incompatible repos).
        if target_ref in merges_by_bead:
            b_cands = list(merges_by_bead[target_ref])
            if context_repo:
                b_cands = [m for m in b_cands if m.get("repo") is None or idx.repos_match(m.get("repo"), context_repo)]
            if b_cands:
                return idx.summarize_candidates(b_cands, require_single_repo=False)
        return idx.lookup(repo=context_repo, bead_id=target_ref, prefer_passing=True)

    try:
        fh = rulings_path.open("rb")
    except OSError as exc:
        stats["status"] = "error"
        stats["error"] = str(exc)
        return _finalize_stats(stats)

    with fh:
        raw_rows: list[tuple[int, dict[str, Any], str | None, str | None, str | None]] = []
        for line_no, raw_bytes in enumerate(fh, 1):
            stripped = raw_bytes.strip()
            if not stripped:
                continue
            if len(stripped) > MAX_LINE_BYTES:
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "oversized_line", f"line:{line_no}:{_short_hash_bytes(stripped[:256])}")
                continue
            try:
                raw = stripped.decode("utf-8")
            except UnicodeDecodeError:
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "invalid_utf8", f"line:{line_no}:{_short_hash_bytes(stripped[:256])}")
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "invalid_json", f"line:{line_no}:{_short_hash(raw[:256])}")
                continue
            if not isinstance(o, dict):
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "non_object_json", f"line:{line_no}")
                continue

            try:
                repo = _clean_str(o.get("repo") or o.get("project"))
                pr_ref, pr_ok = parse_pr_ref_strict(repo, o.get("pr"))
                if not pr_ok:
                    _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "invalid_pr", f"line:{line_no}:{_short_hash(raw[:256])}")
                    continue
                occ, ts_ok = normalize_timestamp(o.get("ts") or o.get("timestamp") or o.get("at") or o.get("date"))
                if not ts_ok:
                    _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "invalid_timestamp", f"line:{line_no}:{_short_hash(raw[:256])}")
                    continue
            except (ValueError, TypeError, OverflowError):
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "record_parse_error", f"line:{line_no}")
                continue

            raw_rows.append((line_no, o, repo, pr_ref, occ))

            try:
                kind = _clean_str(o.get("kind") or o.get("type")) or ""
                is_merge = kind == "merge" or bool(o.get("merge_commit"))
                if is_merge:
                    bead = _clean_str(o.get("bead") or o.get("bead_id"))
                    head_sha = _clean_str(o.get("head") or o.get("head_sha") or o.get("pr_head_sha"))
                    workspace_paths = _collect_workspace_paths(o)
                    joined = idx.lookup(repo=repo, head_sha=head_sha, pr_ref=pr_ref, bead_id=bead, prefer_passing=True) or {}
                    prod = first_model(o.get("producer_identity"), o.get("producer_model"), joined.get("producer_model"))
                    rev = first_model(o.get("reviewer"), o.get("reviewer_identity"), joined.get("reviewer_model"))
                    eff_pr = next((p for p in (pr_ref, joined.get("pr_ref")) if is_repo_qualified(p)), None)
                    eff_repo = repo or (eff_pr.split("#", 1)[0] if eff_pr else None) or joined.get("repo")
                    m_cls, m_reason = classifier.classify(
                        source_kind="merge_ruling",
                        repo=eff_repo,
                        pr_ref=eff_pr or pr_ref,
                        bead_id=bead or joined.get("bead_id"),
                        producer_model=prod,
                        reviewer_model=rev,
                        extra_paths=workspace_paths,
                    )
                    if m_cls != "real":
                        continue
                    stats["merges_indexed"] += 1
                    rid = _clean_str(o.get("id") or o.get("ruling_id"))
                    eff_bead = bead or joined.get("bead_id")
                    eff_sha = head_sha or joined.get("head_sha")
                    if eff_pr:
                        merge_key = eff_pr
                    elif eff_repo and eff_sha:
                        merge_key = f"sha:{eff_repo}@{eff_sha}"
                    elif eff_bead:
                        merge_key = f"bead:{eff_bead}"
                    elif eff_sha:
                        merge_key = f"sha:{eff_sha}"
                    else:
                        merge_key = f"ruling:{rid or f'line-{line_no}'}"

                    entry = {
                        "ruling_id": rid,
                        "repo": eff_repo,
                        "pr_ref": eff_pr,
                        "bead_id": eff_bead,
                        "head_sha": eff_sha,
                        "producer_model": prod,
                        "reviewer_model": rev,
                        "occurred_at": occ,
                        "classification": m_cls,
                        "classification_reason": m_reason,
                        "meta": {},
                    }
                    _index_merge_entry(entry)
                    prev_m = idx.merged_by_work_item.get(merge_key)
                    idx.merged_by_work_item[merge_key] = entry if prev_m is None else combine_merges(prev_m, entry)
            except (ValueError, TypeError, OverflowError):
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "record_parse_error", f"merge-line:{line_no}")

        for line_no, o, repo, pr_ref, occurred_at in raw_rows:
            try:
                kind = _clean_str(o.get("kind") or o.get("type")) or ""
                is_merge = kind == "merge" or bool(o.get("merge_commit"))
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
                elif follows_ref and is_merge:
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

                bead = _clean_str(o.get("bead") or o.get("bead_id"))
                head_sha = _clean_str(o.get("head") or o.get("head_sha") or o.get("pr_head_sha"))
                workspace_paths = _collect_workspace_paths(o)

                # Resolve the ORIGINAL merge/review from target_ref using repo-qualified evidence.
                origin = _resolve_merge_origin(target_ref, repo) if target_ref else None
                origin_d = origin or {}

                # Corrective merges / separate fix PRs NEVER charge the fix author/reviewer;
                # attribution comes strictly from the resolved origin (or stays None if unknown/ambiguous).
                is_separate_fix = (
                    is_merge
                    or (is_repo_qualified(pr_ref) and pr_ref != origin_d.get("pr_ref") and pr_ref != target_ref)
                    or (head_sha is not None and head_sha != origin_d.get("head_sha") and head_sha != target_ref)
                )
                if is_separate_fix:
                    producer = first_model(origin_d.get("producer_model"))
                    reviewer = first_model(origin_d.get("reviewer_model"))
                else:
                    producer = first_model(origin_d.get("producer_model"), o.get("producer_identity"), o.get("producer_model"))
                    reviewer = first_model(origin_d.get("reviewer_model"), o.get("reviewer"), o.get("reviewer_identity"))

                defect_class = normalize_defect_class(o.get("class") or o.get("defect_class"))
                eff_pr = pr_ref if is_repo_qualified(pr_ref) else origin_d.get("pr_ref")
                eff_bead = bead or origin_d.get("bead_id")
                eff_repo = repo or origin_d.get("repo") or (eff_pr.split("#", 1)[0] if is_repo_qualified(eff_pr) else None)
                cls, cls_reason = classifier.classify(
                    source_kind="merge_ruling",
                    repo=eff_repo,
                    pr_ref=eff_pr,
                    bead_id=eff_bead,
                    producer_model=producer,
                    reviewer_model=reviewer,
                    extra_paths=workspace_paths,
                )

                ev = {
                    "dedup_key": dedup_key,
                    "event_kind": "agent_override",
                    "source_kind": "merge_ruling",
                    "source_id": rid,
                    "occurred_at": occurred_at,
                    "work_item_id": _pick_work_item(eff_pr, eff_bead),
                    "bead_id": eff_bead,
                    "pr_ref": eff_pr,
                    "head_sha": head_sha or origin_d.get("head_sha"),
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
            except (ValueError, TypeError, OverflowError):
                _record_malformed(stats, malformed_list, seen_malformed, "merge_ruling", "record_parse_error", f"ov-line:{line_no}")

    return _finalize_stats(stats)


def collect_bundle(
    *,
    reviews_dir: str | pathlib.Path | None = None,
    intercore_db: str | pathlib.Path | None = None,
    dispatch_receipts: str | pathlib.Path | None = None,
    t3_db: str | pathlib.Path | None = None,
    rulings: str | pathlib.Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    filter_config: FilterConfig | None = None,
    seed_reviews: list[dict[str, Any]] | None = None,
    seed_merges: dict[str, dict[str, Any]] | None = None,
) -> CollectBundle:
    """Collect deduplicated, reconciled events, merges, producer runs, and malformed markers."""
    classifier = RowClassifier(filter_config)
    idx = _JoinIndex(classifier)
    if seed_reviews:
        idx.seed_existing_reviews(seed_reviews)
    if seed_merges:
        idx.seed_existing_merges(seed_merges)

    events: list[dict[str, Any]] = []
    producer_runs: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    seen_malformed: set[str] = set()
    sources: dict[str, Any] = {}

    if reviews_dir is not None:
        sources["clavain_reviews"] = _ingest_reviews_dir(
            pathlib.Path(reviews_dir), idx, events, classifier, malformed, seen_malformed
        )
    if intercore_db is not None:
        sources["intercore"] = _ingest_intercore(
            pathlib.Path(intercore_db), idx, events, classifier, malformed, seen_malformed, timeout=timeout
        )
    if dispatch_receipts is not None:
        sources["dispatch_receipts"] = _ingest_dispatch_receipts(
            pathlib.Path(dispatch_receipts), idx, events, classifier, malformed, seen_malformed
        )
    if t3_db is not None:
        sources["t3"] = _ingest_t3(
            pathlib.Path(t3_db), idx, events, producer_runs, classifier, malformed, seen_malformed, timeout=timeout
        )
    if rulings is not None:
        sources["rulings"] = _ingest_rulings(
            pathlib.Path(rulings), idx, events, classifier, malformed, seen_malformed
        )

    # Finalize stats again in place because a later source may have reconciled an earlier kept event.
    for st in sources.values():
        if isinstance(st, dict) and "excluded_by_rule" in st:
            st["excluded_by_rule"] = dict(sorted(st["excluded_by_rule"].items()))
            st["unclassified_by_reason"] = dict(sorted(st["unclassified_by_reason"].items()))
            st["malformed_by_reason"] = dict(sorted(st["malformed_by_reason"].items()))

    return CollectBundle(
        events=events,
        sources=sources,
        merges=idx.merged_by_work_item,
        producer_runs=producer_runs,
        malformed=malformed,
    )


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
    bundle = collect_bundle(
        reviews_dir=reviews_dir,
        intercore_db=intercore_db,
        dispatch_receipts=dispatch_receipts,
        t3_db=t3_db,
        rulings=rulings,
        timeout=timeout,
        filter_config=filter_config,
    )
    return bundle.events, bundle.sources, bundle.merges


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
    pr_raw = payload.get("pr_ref") if payload.get("pr_ref") is not None else payload.get("pr")
    pr_ref, pr_ok = parse_pr_ref_strict(repo, pr_raw)
    if not pr_ok:
        raise ValueError(f"invalid pr_ref: {str(pr_raw)[:64]}")

    bead_id = _clean_str(payload.get("bead_id") or payload.get("bead"))
    head_sha = _clean_str(payload.get("head_sha"))
    occ_raw = payload.get("occurred_at")
    occurred_at, ts_ok = normalize_timestamp(occ_raw)
    if not ts_ok:
        raise ValueError(f"invalid occurred_at timestamp: {str(occ_raw)[:64]}")
    if occurred_at is None:
        occurred_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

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

    findings_total = _bounded_nonneg_int(payload.get("findings_total"))
    blocking_findings = _bounded_nonneg_int(payload.get("blocking_findings"))
    round_num = _bounded_nonneg_int(payload.get("round_num"))

    dedup_key = _clean_str(payload.get("dedup_key"))
    if not dedup_key:
        if source_id:
            dedup_key = f"{event_kind}:{source_kind}:{source_id}"
        else:
            fingerprint = f"{event_kind}|{source_kind}|{pr_ref}|{bead_id}|{head_sha}|{producer}|{reviewer}|{verdict}|{override_kind}|{escaped_from}"
            dedup_key = f"{event_kind}:{source_kind}:{_short_hash(fingerprint)}"
            source_id = _short_hash(fingerprint)

    workspace_paths = _collect_workspace_paths(payload)
    classifier = RowClassifier(filter_config)
    cls = _clean_str(payload.get("classification"))
    cls_reason = _clean_str(payload.get("classification_reason"))
    if cls not in {"real", "excluded", "unclassified"}:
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
            extra_paths=workspace_paths,
            duration_seconds=payload.get("duration_seconds") if isinstance(payload.get("duration_seconds"), (int, float)) else None,
            total_tokens=payload.get("total_tokens") if isinstance(payload.get("total_tokens"), int) and not isinstance(payload.get("total_tokens"), bool) else None,
            usage_status=_clean_str(payload.get("usage_status")),
            has_usage_telemetry=("total_tokens" in payload or "usage_status" in payload),
        )

    meta = dict(payload.get("meta")) if isinstance(payload.get("meta"), dict) else {}
    if event_kind == "review_verdict" and "_prov" not in meta:
        meta["_prov"] = _build_prov_dict(
            classifier=classifier,
            verdict=verdict or "UNKNOWN",
            reviewer_executed=reviewer,
            producer_explicit=producer,
            pr_ref=pr_ref,
            bead_id=bead_id,
            head_sha=head_sha,
            round_num=round_num,
            findings_total=findings_total,
            blocking_findings=blocking_findings,
            repos=[repo] if repo else [],
            beads=[bead_id] if bead_id else [],
            raw_models=[m for m in (_clean_str(payload.get("producer_model") or payload.get("producer_identity")), _clean_str(payload.get("reviewer_model") or payload.get("reviewer_identity"))) if m],
            workspace_paths=workspace_paths,
            source_kind=source_kind,
            duration_seconds=payload.get("duration_seconds") if isinstance(payload.get("duration_seconds"), (int, float)) else None,
            total_tokens=payload.get("total_tokens") if isinstance(payload.get("total_tokens"), int) and not isinstance(payload.get("total_tokens"), bool) else None,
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
        "round_num": round_num,
        "classification": cls,
        "classification_reason": cls_reason,
        "meta": meta,
    }
