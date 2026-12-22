"""Deterministic normalization helpers for models, verdicts, work items, timestamps, and defect classes.

Never invents a value: unknown or missing values return None (or 'UNKNOWN' for verdicts).
Standard library only.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any

MAX_PR_NUMBER = 999_999_999
MAX_PR_STR_LEN = 256
MAX_TS_STR_LEN = 64
MAX_VERDICT_SCAN_CHARS = 200_000

_PROVIDER_PREFIX_RE = re.compile(
    r"^(?:claude-code|anthropic|claude|codex|openai|google|antigravity|gemini|cursor|t3)[/:]",
    re.IGNORECASE,
)

_UNKNOWN_TOKENS = frozenset({
    "",
    "unknown",
    "none",
    "null",
    "nil",
    "n/a",
    "na",
    "unset",
    "unspecified",
    "-",
    "other-model",
    "identity",
    "model",
    "producer",
    "reviewer",
    "claude",
    "anthropic",
    "openai",
    "google",
    "codex",
})

_VERDICT_MAP = {
    # Accepted / pass
    "PASS": "PASS",
    "APPROVE": "PASS",
    "APPROVED": "PASS",
    "ACCEPT": "PASS",
    "ACCEPTED": "PASS",
    "CLEAN": "PASS",
    "OK": "PASS",
    # Pass with notes
    "PASS WITH NOTES": "PASS_WITH_NOTES",
    "PASS-NOTES": "PASS_WITH_NOTES",
    "PASS_WITH_NOTES": "PASS_WITH_NOTES",
    "PASS WITH MINOR NOTES": "PASS_WITH_NOTES",
    "APPROVE-WITH-CHANGES": "PASS_WITH_NOTES",
    "APPROVE_WITH_CHANGES": "PASS_WITH_NOTES",
    "APPROVE WITH NOTES": "PASS_WITH_NOTES",
    "WARN": "PASS_WITH_NOTES",
    # Reject / block
    "BLOCK": "BLOCK",
    "BLOCKED": "BLOCK",
    "REJECT": "BLOCK",
    "REJECTED": "BLOCK",
    "FAIL": "BLOCK",
    "FAILED": "BLOCK",
    "REVISE": "BLOCK",
    "REQUEST_CHANGES": "BLOCK",
    "REQUEST-CHANGES": "BLOCK",
    "REQUEST CHANGES": "BLOCK",
    "NEEDS_FIX": "BLOCK",
    "NEEDS-FIX": "BLOCK",
    "NEEDS_FIXES": "BLOCK",
    "NEEDS-FIXES": "BLOCK",
    "NEEDS_ATTENTION": "BLOCK",
    "NEEDS-ATTENTION": "BLOCK",
    "NOT CLEAN": "BLOCK",
    "NOT-CLEAN": "BLOCK",
    "NOT_CLEAN": "BLOCK",
    "FIX": "BLOCK",
}

# "NEEDS FIX", "NEEDS-FIX" and "NEEDS_FIX" are one verdict.
_VERDICT_MAP_SPACED = {re.sub(r"[ _-]+", " ", k): v for k, v in _VERDICT_MAP.items()}

_DEFECT_CLASS_MAP = {
    "operational-slip": "operational-slip",
    "operational_slip": "operational-slip",
    "ops-slip": "operational-slip",
    "process-slip": "operational-slip",
    "process_slip": "operational-slip",
    "semantic-drift": "semantic-drift",
    "semantic_drift": "semantic-drift",
    "semantic-drift-behind-green-tests": "semantic-drift",
}

_BLOCKING_SEVERITIES = frozenset({"P0", "P1", "CRITICAL", "HIGH", "BLOCKER", "BLOCKING"})

# Non-repository label prefixes that must never be mistaken for a repo name in "PR#12".
_NON_REPO_PR_PREFIXES = frozenset({
    "pr",
    "pull",
    "issue",
    "mr",
    "cr",
    "cl",
    "bug",
    "ticket",
    "item",
    "round",
    "attempt",
    "run",
})

# Longest tokens first so multi-word verdicts beat single-word prefixes.
_STRUCTURED_VERDICT_TOKEN_PAT = (
    r"PASS[ _-]+WITH[ _-]+MINOR[ _-]+NOTES"
    r"|PASS[ _-]+WITH[ _-]+NOTES"
    r"|PASS[ _-]+NOTES"
    r"|APPROVE[ _-]+WITH[ _-]+(?:CHANGES|NOTES)"
    r"|REQUEST[ _-]+CHANGES"
    r"|NEEDS[ _-]+(?:FIX(?:ES)?|ATTENTION)"
    r"|NOT[ _-]+CLEAN"
    r"|APPROVED|APPROVE|ACCEPTED|ACCEPT"
    r"|BLOCKED|BLOCK|REJECTED|REJECT|FAILED|FAIL|REVISE|FIX"
    r"|PASS|CLEAN|OK|WARN"
)

# Free-text headline / explicit-line tokens exclude bare OK/WARN/CLEAN prose false positives.
_FREE_VERDICT_TOKEN_PAT = (
    r"PASS[ _-]+WITH[ _-]+MINOR[ _-]+NOTES"
    r"|PASS[ _-]+WITH[ _-]+NOTES"
    r"|PASS[ _-]+NOTES"
    r"|APPROVE[ _-]+WITH[ _-]+(?:CHANGES|NOTES)"
    r"|REQUEST[ _-]+CHANGES"
    r"|NEEDS[ _-]+(?:FIX(?:ES)?|ATTENTION)"
    r"|NOT[ _-]+CLEAN"
    r"|APPROVED|APPROVE|ACCEPTED|ACCEPT"
    r"|BLOCKED|BLOCK|REJECTED|REJECT|FAILED|FAIL|REVISE|FIX"
    r"|PASS"
)

_VERDICT_BLOCK_OPEN_RE = re.compile(r"(?i)^\s*-{3,}\s*VERDICT\s*-{3,}\s*$")
_VERDICT_BLOCK_CLOSE_RE = re.compile(r"^\s*-{3,}\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")

_EXEC_STATUS_LINE_RE = re.compile(r"(?i)^\s*(?:STATUS|EXIT|STATE|EXECUTION_STATUS)\s*:")
_VERDICT_BLOCK_REVIEW_RE = re.compile(
    rf"(?i)^\s*REVIEW\s*:\s*(?:\*\*|`)?({_STRUCTURED_VERDICT_TOKEN_PAT})(?:\*\*|`)?(?:\s*$|\s*[.:;!,(\u2014\-])"
)
_VERDICT_BLOCK_SUMMARY_DISAGREED_RE = re.compile(r"(?i)^\s*SUMMARY\s*:.*\bdisagreed\b")
_VERDICT_BLOCK_SUMMARY_RE = re.compile(
    rf"(?i)^\s*SUMMARY\s*:\s*(?:(?:Final\s+)?(?:Reviewer\s+)?verdict\s*:\s*|(?:Validator\s+replay\s+))?"
    rf"(?:\*\*|`)?({_STRUCTURED_VERDICT_TOKEN_PAT})(?:\*\*|`)?(?:\s*$|\s*[.:;!,(\u2014\-])"
)
_VERDICT_BLOCK_FINDINGS_RE = re.compile(
    r"(?i)^\s*FINDINGS\s*:\s*(\d{1,9})(?!\d)\s*(?:\(([^)]*)\))?"
)
_SEV_COUNT_RE = re.compile(r"(?i)\b(P0|P1|P2|P3|CRITICAL|HIGH|MEDIUM|LOW)\s*:\s*(\d{1,9})(?!\d)")

_FINAL_VERDICT_LINE_RE = re.compile(
    rf"(?i)^\s*(?:#+\s*)?(?:[-*]\s+)?(?:\*\*|`)?"
    rf"final\s+(?:(?:reviewer|review|overall)\s+)?(?:verdict|decision|outcome)"
    rf"(?:\*\*|`)?\s*[:=\u2014\-]+\s*(?:\*\*|`)?\s*({_STRUCTURED_VERDICT_TOKEN_PAT})(?:\*\*|`)?"
    rf"(?:\s*$|\s*[.:;!,(\u2014\-])"
)
_EXPLICIT_VERDICT_LINE_RE = re.compile(
    rf"(?i)^\s*(?:#+\s*)?(?:[-*]\s+)?(?:\*\*|`)?"
    rf"(?:(?:reviewer|review|overall)\s+)?(?:verdict|decision|outcome)"
    rf"(?:\*\*|`)?\s*[:=\u2014\-]+\s*(?:\*\*|`)?\s*({_STRUCTURED_VERDICT_TOKEN_PAT})(?:\*\*|`)?"
    rf"(?:\s*$|\s*[.:;!,(\u2014\-])"
)
_FINAL_VERDICT_HEADING_RE = re.compile(
    r"(?i)^\s*#+\s*final\s+(?:(?:reviewer|review|overall)\s+)?(?:verdict|decision|outcome)\s*$"
)
_VERDICT_HEADING_RE = re.compile(
    r"(?i)^\s*#+\s*(?:(?:reviewer|review|overall)\s+)?(?:verdict|decision|outcome)\s*$"
)
_STANDALONE_HEADLINE_RE = re.compile(
    rf"(?i)^\s*(?:#+\s*)?(?:\*\*|`)?({_FREE_VERDICT_TOKEN_PAT})(?:\*\*|`)?(?:\s*[.!]?\s*$)"
)
_HEADLINE_WITH_DETAIL_RE = re.compile(
    rf"(?i)^\s*(?:#+\s*)?(?:\*\*|`)?({_FREE_VERDICT_TOKEN_PAT})(?:\*\*|`)?\s*([:(\u2014\-])"
)
_EMPHASIZED_STANDALONE_RE = re.compile(
    rf"(?i)^\s*(?:#+\s*|\*\*|`)({_FREE_VERDICT_TOKEN_PAT})(?:\*\*|`)?\s*[.!]?\s*$"
)

# Bounded PR numbers (1..999,999,999) prevent int() DoS on absurd digit strings.
_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9]\d{0,8})(?!\d)")
_PR_SLUG_RE = re.compile(r"\b([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#([1-9]\d{0,8})(?!\d)\b")
_PR_SHORT_RE = re.compile(r"\b([A-Za-z0-9._-]+)#([1-9]\d{0,8})(?!\d)\b")
_PR_NUM_RE = re.compile(r"(?i)\bPR\s*#?([1-9]\d{0,8})(?!\d)\b")
_BARE_PR_DIGITS_RE = re.compile(r"^#?([1-9]\d{0,8})$")
_SHA40_RE = re.compile(r"\b([0-9a-f]{40})\b")
# Unlabelled IDs need a digit in the suffix, so "pre-merge" and "re-check" are not
# taken for work items. An ID made only of letters counts when it is labelled.
_BEAD_LABELLED_RE = re.compile(
    r"(?i:\bbeads?(?:[ _-]?id)?\s*[=:]\s*)[`\"']?([a-z]{2,4}-[a-z0-9]{3,8}(?:\.[0-9]+)*)\b"
)
_BEAD_ID_RE = re.compile(
    r"\b((?!(?:gpt|pr|sha|utf|iso|cve|rfc)-)[a-z]{2,4}-(?=[a-z]*[0-9])[a-z0-9]{4,8}(?:\.[0-9]+)*)\b"
)
_PRODUCER_IN_HEADER_RE = re.compile(
    r"(?i)\bproducer(?:[_\s]+(?:model|identity))?\s*[:=\-]\s*"
    r"([A-Za-z0-9._:/-]{3,80})"
)


def parse_timestamp(value: Any) -> tuple[dt.datetime | None, bool]:
    """Parse an ISO-8601 string or positive epoch number into (datetime|None, is_valid).

    None or empty string returns (None, True) (absent, not malformed).
    Malformed strings, booleans, non-finite floats, or out-of-range epochs return (None, False).
    Timezone-aware datetimes are normalized to UTC.
    """
    if value is None:
        return None, True
    if isinstance(value, bool):
        return None, False
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0 or value >= 32503680000:
            return None, False
        try:
            return dt.datetime.fromtimestamp(value, dt.timezone.utc), True
        except (OSError, OverflowError, ValueError):
            return None, False
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None, True
        if len(s) > MAX_TS_STR_LEN:
            return None, False
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(s)
        except ValueError:
            return None, False
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(dt.timezone.utc)
        return parsed, True
    return None, False


def format_timestamp(value: dt.datetime | None) -> str | None:
    """Format a parsed datetime into canonical UTC ISO-8601 (preserving naive if unzoned)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        u = value.astimezone(dt.timezone.utc)
        if u.microsecond:
            return u.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return u.strftime("%Y-%m-%dT%H:%M:%SZ")
    if value.microsecond:
        return value.isoformat(timespec="microseconds")
    return value.isoformat(timespec="seconds")


def normalize_timestamp(value: Any) -> tuple[str | None, bool]:
    """Normalize an epoch or ISO timestamp string to canonical UTC ISO-8601."""
    parsed, valid = parse_timestamp(value)
    if not valid:
        return None, False
    return format_timestamp(parsed), True


def compute_duration_seconds(started_at: Any, ended_at: Any) -> tuple[float | None, bool]:
    """Compute non-negative elapsed seconds between two timestamps.

    Returns (seconds|None, is_valid). Mixed timezone-aware and naive timestamps
    or unparseable timestamp strings return (None, False) without raising.
    """
    t1, ok1 = parse_timestamp(started_at)
    t2, ok2 = parse_timestamp(ended_at)
    if not ok1 or not ok2:
        return None, False
    if t1 is None or t2 is None:
        return None, True
    if (t1.tzinfo is None) != (t2.tzinfo is None):
        return None, False
    delta = (t2 - t1).total_seconds()
    if not math.isfinite(delta):
        return None, False
    return (delta if delta >= 0 else None), True


def normalize_model(value: Any) -> str | None:
    """Normalize a model identifier, stripping provider prefixes.

    Returns None when unknown, empty, or non-string. Never invents a model name.
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or len(s) > 128:
        return None
    # Strip stacked provider prefixes (e.g. "anthropic/claude-opus-5-5", "codex:gpt-6.1-sol").
    for _ in range(3):
        updated = _PROVIDER_PREFIX_RE.sub("", s, count=1).strip()
        if updated == s:
            break
        s = updated
    # Strip trailing ":role" suffix when left-hand side is a versioned model name (e.g. "claude-sonnet-5-5:role").
    if ":" in s:
        left = s.split(":", 1)[0].strip()
        if left and any(ch.isdigit() for ch in left):
            s = left
    low = s.lower()
    if low in _UNKNOWN_TOKENS:
        return None
    # Reject obvious placeholder or non-model text containing spaces/newlines.
    if any(ch.isspace() for ch in s):
        return None
    return low


def first_model(*values: Any) -> str | None:
    """Return the first non-None normalized model from candidate values."""
    for v in values:
        m = normalize_model(v)
        if m is not None:
            return m
    return None


def normalize_verdict(value: Any) -> str:
    """Normalize a verdict string to PASS, PASS_WITH_NOTES, BLOCK, or UNKNOWN.

    Missing, empty, or unrecognized values ALWAYS map to 'UNKNOWN'.
    """
    if not isinstance(value, str):
        return "UNKNOWN"
    raw = " ".join(value.strip().upper().split())
    if not raw or raw in {"UNKNOWN", "NONE", "NULL", "N/A", "NA", "ERROR", "TIMEOUT"}:
        return "UNKNOWN"
    # Strip trailing punctuation such as "PASS WITH NOTES."
    spaced = re.sub(r"[ _-]+", " ", raw.rstrip(".:;!,)")).strip()
    return _VERDICT_MAP_SPACED.get(spaced, "UNKNOWN")


def normalize_defect_class(value: Any) -> str | None:
    """Normalize a post-merge defect class to operational-slip, semantic-drift, or None."""
    if not isinstance(value, str):
        return None
    low = value.strip().lower()
    if not low or low in _UNKNOWN_TOKENS:
        return None
    return _DEFECT_CLASS_MAP.get(low)


def count_blocking_findings(findings: Any) -> tuple[int | None, int | None]:
    """Return (findings_total, blocking_findings) from a structured findings list.

    Returns (None, None) if findings is not a list (unknown, not coerced to 0).
    """
    if not isinstance(findings, list):
        return None, None
    total = len(findings)
    blocking = 0
    for item in findings:
        if not isinstance(item, dict):
            continue
        sev = item.get("severity") or item.get("level") or item.get("priority")
        if isinstance(sev, str) and sev.strip().upper() in _BLOCKING_SEVERITIES:
            blocking += 1
    return total, blocking


def _strip_quoted_and_code_lines(text: str) -> list[str]:
    """Return lines outside fenced code blocks and markdown blockquotes (`>`)."""
    lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if m:
            tok = m.group(1)
            if fence_char is None:
                fence_char = tok[0]
                fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len:
                fence_char = None
                fence_len = 0
            continue
        if fence_char is not None:
            continue
        if line.lstrip().startswith(">"):
            continue
        lines.append(line)
    return lines


def _extract_findings_from_lines(lines: list[str]) -> tuple[int | None, int | None]:
    """Extract (findings_total, blocking_findings) from FINDINGS lines (last match wins)."""
    findings_total: int | None = None
    blocking_findings: int | None = None
    for line in lines:
        fm = _VERDICT_BLOCK_FINDINGS_RE.match(line)
        if not fm:
            continue
        findings_total = int(fm.group(1))
        detail = fm.group(2) or ""
        sev_matches = _SEV_COUNT_RE.findall(detail)
        if sev_matches:
            blocking_findings = sum(
                int(cnt) for sev, cnt in sev_matches if sev.upper() in _BLOCKING_SEVERITIES
            )
        elif findings_total == 0:
            blocking_findings = 0
        else:
            blocking_findings = None
    return findings_total, blocking_findings


def _match_headline_token(line: str, *, allow_mixed_case_detail: bool) -> str | None:
    """Match a standalone verdict headline token on a single non-quoted line."""
    m = _STANDALONE_HEADLINE_RE.match(line)
    if m:
        v = normalize_verdict(m.group(1))
        return v if v != "UNKNOWN" else None
    m2 = _HEADLINE_WITH_DETAIL_RE.match(line)
    if m2:
        raw_tok = m2.group(1)
        delim = m2.group(2)
        # Avoid false positives like "Fix: optional cleanup" in review notes unless
        # multi-word, uppercase, or explicitly allowed on line 1.
        is_multiword = bool(re.search(r"[ _-]", raw_tok))
        if is_multiword or raw_tok.isupper() or (allow_mixed_case_detail and delim != ":"):
            v = normalize_verdict(raw_tok)
            return v if v != "UNKNOWN" else None
    return None


def parse_verdict_block(text: Any) -> dict[str, Any]:
    """Parse a structured `--- VERDICT ---` block or reviewer verdict text.

    Invariants:
    - Execution status lines (`STATUS: pass`, `STATUS: fail`, ...) never count as a verdict.
    - Quoted history (markdown blockquotes, fenced code blocks, mid-sentence prose quoting
      earlier verdicts) never counts as a verdict.
    - Two conflicting candidate verdicts with no clear winner return `UNKNOWN`, never `PASS`.
    - Never invents counts: unparseable findings stay None.
    """
    out: dict[str, Any] = {
        "verdict": "UNKNOWN",
        "findings_total": None,
        "blocking_findings": None,
    }
    if not isinstance(text, str) or not text.strip():
        return out

    if len(text) > MAX_VERDICT_SCAN_CHARS:
        half = MAX_VERDICT_SCAN_CHARS // 2
        scan = text[:half] + "\n" + text[-half:]
    else:
        scan = text

    lines = _strip_quoted_and_code_lines(scan)

    # Partition lines into structured `--- VERDICT ---` blocks vs body lines.
    block_lines: list[str] = []
    body_lines: list[str] = []
    in_block = False
    for line in lines:
        if not in_block and _VERDICT_BLOCK_OPEN_RE.match(line):
            in_block = True
            continue
        if in_block and _VERDICT_BLOCK_CLOSE_RE.match(line):
            in_block = False
            continue
        if in_block:
            block_lines.append(line)
        else:
            body_lines.append(line)

    # 1. Findings counts: prefer structured block, fall back to body lines.
    ft, bf = _extract_findings_from_lines(block_lines)
    if ft is None:
        ft, bf = _extract_findings_from_lines(body_lines)
    out["findings_total"] = ft
    out["blocking_findings"] = bf

    # 2. Structured fields (`SUMMARY:`, `REVIEW:`) in verdict blocks or bare structured blocks.
    block_candidates: set[str] = set()
    final_candidates: set[str] = set()
    explicit_candidates: set[str] = set()
    structured_line_indices: set[int] = set()

    def _inspect_structured(src_lines: list[str], *, track_indices: bool) -> bool:
        for idx, line in enumerate(src_lines):
            if _EXEC_STATUS_LINE_RE.match(line):
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            if _VERDICT_BLOCK_FINDINGS_RE.match(line):
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            if _VERDICT_BLOCK_SUMMARY_DISAGREED_RE.match(line):
                return True
            sm = _VERDICT_BLOCK_SUMMARY_RE.match(line)
            if sm:
                v = normalize_verdict(sm.group(1))
                if v != "UNKNOWN":
                    block_candidates.add(v)
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            if re.match(r"(?i)^\s*SUMMARY\s*:", line):
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            rm = _VERDICT_BLOCK_REVIEW_RE.match(line)
            if rm:
                v = normalize_verdict(rm.group(1))
                if v != "UNKNOWN":
                    block_candidates.add(v)
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            fm = _FINAL_VERDICT_LINE_RE.match(line)
            if fm:
                v = normalize_verdict(fm.group(1))
                if v != "UNKNOWN":
                    final_candidates.add(v)
                if track_indices:
                    structured_line_indices.add(idx)
                continue
            em = _EXPLICIT_VERDICT_LINE_RE.match(line)
            if em:
                v = normalize_verdict(em.group(1))
                if v != "UNKNOWN":
                    explicit_candidates.add(v)
                if track_indices:
                    structured_line_indices.add(idx)
                continue
        return False

    if _inspect_structured(block_lines, track_indices=False):
        return out
    if _inspect_structured(body_lines, track_indices=True):
        return out

    # 3. Heading + next non-empty line (`## Final Verdict\nBLOCK`, `## Verdict\nFIX`).
    heading_consumed: set[int] = set()
    for idx, line in enumerate(body_lines):
        if idx in structured_line_indices:
            continue
        is_final_h = bool(_FINAL_VERDICT_HEADING_RE.match(line))
        is_plain_h = (not is_final_h) and bool(_VERDICT_HEADING_RE.match(line))
        if not (is_final_h or is_plain_h):
            continue
        for nxt in range(idx + 1, len(body_lines)):
            if not body_lines[nxt].strip():
                continue
            if nxt not in structured_line_indices:
                hv = _match_headline_token(body_lines[nxt], allow_mixed_case_detail=True)
                if hv is not None:
                    (final_candidates if is_final_h else explicit_candidates).add(hv)
                    heading_consumed.add(nxt)
            break

    # 4. Standalone headline verdict lines in body (first non-empty, last non-empty, or emphasized heading/bold).
    non_empty_body = [
        (idx, line)
        for idx, line in enumerate(body_lines)
        if line.strip() and idx not in structured_line_indices and idx not in heading_consumed
    ]
    headline_candidates: set[str] = set()
    if non_empty_body:
        first_idx, first_line = non_empty_body[0]
        hv = _match_headline_token(first_line, allow_mixed_case_detail=True)
        if hv is not None:
            headline_candidates.add(hv)
        last_idx, last_line = non_empty_body[-1]
        if last_idx != first_idx:
            hv_last = _match_headline_token(last_line, allow_mixed_case_detail=False)
            if hv_last is not None:
                headline_candidates.add(hv_last)
        for idx, line in non_empty_body[1:-1]:
            m_emp = _EMPHASIZED_STANDALONE_RE.match(line)
            if m_emp:
                v = normalize_verdict(m_emp.group(1))
                if v != "UNKNOWN":
                    headline_candidates.add(v)

    # 5. Reconcile candidates: any unresolved conflict stays UNKNOWN, never PASS.
    all_candidates = block_candidates | final_candidates | explicit_candidates | headline_candidates
    if len(all_candidates) == 1:
        out["verdict"] = next(iter(all_candidates))
    return out


def parse_pr_ref_strict(repo: Any = None, pr: Any = None) -> tuple[str | None, bool]:
    """Parse (repo, pr) into (normalized_pr_ref | None, is_valid).

    Returns (None, True) when pr is absent/empty.
    Returns (None, False) for malformed, negative, oversized, or unparseable pr inputs.
    Non-repository labels such as 'PR#12' normalize to bare '#12' (or '<repo>#12' if repo is given),
    never to 'PR#12'.
    """
    repo_s: str | None = None
    if repo is not None:
        if not isinstance(repo, str):
            return None, False
        cand = repo.strip()
        if cand:
            if len(cand) > MAX_PR_STR_LEN or any(ch.isspace() or ord(ch) < 32 for ch in cand):
                return None, False
            if cand.lower() not in _NON_REPO_PR_PREFIXES:
                repo_s = cand

    if pr is None:
        return None, True
    if isinstance(pr, bool):
        return None, False
    if isinstance(pr, int):
        if 1 <= pr <= MAX_PR_NUMBER:
            return (f"{repo_s}#{pr}" if repo_s else f"#{pr}"), True
        return None, False
    if not isinstance(pr, str):
        return None, False

    s = pr.strip()
    if not s:
        return None, True
    if len(s) > MAX_PR_STR_LEN:
        return None, False

    m_url = _PR_URL_RE.search(s)
    if m_url:
        return f"{m_url.group(1)}#{m_url.group(2)}", True

    m_slug = _PR_SLUG_RE.search(s)
    if m_slug:
        return f"{m_slug.group(1)}#{m_slug.group(2)}", True

    # Check explicit "PR #12" / "PR#12" BEFORE short "repo#12" so "PR" is never treated as a repo.
    m_pr = _PR_NUM_RE.fullmatch(s)
    if m_pr:
        num = m_pr.group(1)
        return (f"{repo_s}#{num}" if repo_s else f"#{num}"), True

    for m_short in _PR_SHORT_RE.finditer(s):
        short_repo, num = m_short.group(1), m_short.group(2)
        if short_repo.lower() in _NON_REPO_PR_PREFIXES:
            continue
        if repo_s and (repo_s == short_repo or repo_s.endswith(f"/{short_repo}")):
            return f"{repo_s}#{num}", True
        if not repo_s:
            return f"{short_repo}#{num}", True
        return f"{short_repo}#{num}", True

    m_bare = _BARE_PR_DIGITS_RE.fullmatch(s)
    if m_bare:
        num = m_bare.group(1)
        return (f"{repo_s}#{num}" if repo_s else f"#{num}"), True

    m_pr_any = _PR_NUM_RE.search(s)
    if m_pr_any:
        num = m_pr_any.group(1)
        return (f"{repo_s}#{num}" if repo_s else f"#{num}"), True

    return None, False


def normalize_pr_ref(repo: Any = None, pr: Any = None) -> str | None:
    """Build a normalized PR reference (`owner/repo#N`, `repo#N`, or `#N`), or None."""
    ref, _valid = parse_pr_ref_strict(repo, pr)
    return ref


def is_repo_qualified(pr_ref: str | None) -> bool:
    """True when a PR reference names a real repository (never bare `#N` or `PR#N`)."""
    if not isinstance(pr_ref, str) or "#" not in pr_ref:
        return False
    left, right = pr_ref.split("#", 1)
    left = left.strip()
    right = right.strip()
    if not left or left.lower() in _NON_REPO_PR_PREFIXES:
        return False
    return bool(re.fullmatch(r"[1-9]\d{0,8}", right))


def extract_qualified_pr_refs(text: Any) -> list[str]:
    """Extract all unique repo-qualified PR refs from short header text in appearance order."""
    if not isinstance(text, str) or not text:
        return []
    chunk = text[:2000]
    found: list[str] = []
    seen: set[str] = set()

    def _add(ref: str) -> None:
        if ref not in seen:
            seen.add(ref)
            found.append(ref)

    for m in _PR_URL_RE.finditer(chunk):
        _add(f"{m.group(1)}#{m.group(2)}")
    for m in _PR_SLUG_RE.finditer(chunk):
        _add(f"{m.group(1)}#{m.group(2)}")
    if not found:
        for m in _PR_SHORT_RE.finditer(chunk):
            if m.group(1).lower() in _NON_REPO_PR_PREFIXES:
                continue
            _add(f"{m.group(1)}#{m.group(2)}")
    return found


def extract_work_refs(text: Any) -> dict[str, str | None]:
    """Deterministically extract pr_ref, bead_id, and head_sha from short header text."""
    result: dict[str, str | None] = {"pr_ref": None, "bead_id": None, "head_sha": None}
    if not isinstance(text, str) or not text:
        return result
    chunk = text[:2000]
    qualified = extract_qualified_pr_refs(chunk)
    if len(qualified) == 1:
        result["pr_ref"] = qualified[0]
    elif not qualified:
        m = _PR_NUM_RE.search(chunk)
        if m:
            result["pr_ref"] = f"#{m.group(1)}"
    bm = _BEAD_LABELLED_RE.search(chunk) or _BEAD_ID_RE.search(chunk)
    if bm:
        result["bead_id"] = bm.group(1)
    sm = _SHA40_RE.search(chunk)
    if sm:
        result["head_sha"] = sm.group(1)
    return result


def extract_explicit_producer(text: Any) -> str | None:
    """Extract an explicitly labelled producer model from a short structured header."""
    if not isinstance(text, str) or not text:
        return None
    m = _PRODUCER_IN_HEADER_RE.search(text[:2500])
    if not m:
        return None
    candidate = m.group(1).rstrip(".,;:)")
    return normalize_model(candidate)
