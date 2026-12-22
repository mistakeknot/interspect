"""Deterministic normalization helpers for models, verdicts, work items, and defect classes.

Never invents a value: unknown or missing values return None (or 'UNKNOWN' for verdicts).
Standard library only.
"""

from __future__ import annotations

import re
from typing import Any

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

_VERDICT_BLOCK_STATUS_RE = re.compile(r"(?mi)^\s*STATUS\s*:\s*([A-Za-z0-9_ -]+?)\s*$")
_VERDICT_BLOCK_REVIEW_RE = re.compile(r"(?mi)^\s*REVIEW\s*:\s*([A-Za-z0-9_ -]+?)\s*$")
_VERDICT_BLOCK_SUMMARY_DISAGREED_RE = re.compile(
    r"(?mi)^\s*SUMMARY\s*:.*\bdisagreed\b"
)
_VERDICT_BLOCK_SUMMARY_RE = re.compile(
    r"(?mi)^\s*SUMMARY\s*:\s*(?:(?:Reviewer\s+verdict\s*:\s*)|(?:Validator\s+replay\s+))?"
    r"(PASS\s+WITH\s+NOTES|PASS[ _-]NOTES|PASS|BLOCK|REJECT|ACCEPT|APPROVE|FAIL|REVISE|"
    r"NEEDS[ _-](?:FIX(?:ES)?|ATTENTION)|NOT[\s_-]+CLEAN)\b"
)
_VERDICT_BLOCK_FINDINGS_RE = re.compile(
    r"(?mi)^\s*FINDINGS\s*:\s*(\d+)\s*(?:\(([^)]*)\))?"
)
_SEV_COUNT_RE = re.compile(r"(?i)\b(P0|P1|P2|P3|CRITICAL|HIGH|MEDIUM|LOW)\s*:\s*(\d+)")

_FREE_VERDICT_EXPLICIT_RE = re.compile(
    r"(?i)(?:\bverdict\b|\bdecision\b|\boutcome\b)\s*[:=\-*`\u2014 ]+\s*"
    r"(PASS\s+WITH\s+NOTES|PASS[ _-]NOTES|PASS|BLOCK|REJECTED|REJECT|ACCEPTED|ACCEPT|"
    r"APPROVED|APPROVE|REQUEST[_ -]CHANGES|NEEDS[ _-](?:FIX(?:ES)?|ATTENTION)|FAIL|FIX)\b"
)
_FREE_VERDICT_HEADLINE_RE = re.compile(
    r"(?mi)^\s*(?:#+\s*)?(?:\*\*|`)?"
    r"(PASS\s+WITH\s+NOTES|PASS[ _-]NOTES|PASS|BLOCK|REJECT|ACCEPT|APPROVE|"
    r"NEEDS[ _-](?:FIX(?:ES)?|ATTENTION)|FAIL|FIX)"
    r"(?:\*\*|`)?(?:\s*[:(\u2014\-]|\s*$)"
)

_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([1-9]\d*)")
_PR_SLUG_RE = re.compile(r"\b([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#([1-9]\d*)\b")
_PR_SHORT_RE = re.compile(r"\b([A-Za-z0-9._-]+)#([1-9]\d*)\b")
_PR_NUM_RE = re.compile(r"(?i)\bPR\s*#?([1-9]\d*)\b")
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


def normalize_model(value: Any) -> str | None:
    """Normalize a model identifier, stripping provider prefixes.

    Returns None when unknown, empty, or non-string. Never invents a model name.
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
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


def parse_verdict_block(text: Any) -> dict[str, Any]:
    """Parse a structured `--- VERDICT ---` block (or explicit verdict line).

    Returns a dict with keys: verdict, findings_total, blocking_findings.
    Never invents counts: unparseable findings stay None.
    """
    out: dict[str, Any] = {
        "verdict": "UNKNOWN",
        "findings_total": None,
        "blocking_findings": None,
    }
    if not isinstance(text, str) or not text.strip():
        return out

    # 1. Findings count from structured `FINDINGS: N (P0: a, P1: b, ...)` line
    fm = _VERDICT_BLOCK_FINDINGS_RE.search(text)
    if fm:
        out["findings_total"] = int(fm.group(1))
        detail = fm.group(2) or ""
        sev_matches = _SEV_COUNT_RE.findall(detail)
        if sev_matches:
            out["blocking_findings"] = sum(
                int(cnt) for sev, cnt in sev_matches if sev.upper() in _BLOCKING_SEVERITIES
            )
        elif out["findings_total"] == 0:
            out["blocking_findings"] = 0

    # 2. Highest-precedence verdict signal: explicit SUMMARY reviewer/validator verdict, then REVIEW, then STATUS
    # If SUMMARY explicitly notes a disagreement between first-line and trailing block, stay UNKNOWN.
    if _VERDICT_BLOCK_SUMMARY_DISAGREED_RE.search(text):
        return out

    sm = _VERDICT_BLOCK_SUMMARY_RE.search(text)
    if sm:
        out["verdict"] = normalize_verdict(sm.group(1))
        return out

    rm = _VERDICT_BLOCK_REVIEW_RE.search(text)
    if rm:
        v = normalize_verdict(rm.group(1))
        if v != "UNKNOWN":
            out["verdict"] = v
            return out

    stm = _VERDICT_BLOCK_STATUS_RE.search(text)
    if stm:
        status_tok = stm.group(1).strip().lower()
        if status_tok == "pass":
            out["verdict"] = "PASS"
            return out
        if status_tok in {"fail", "block", "reject"}:
            out["verdict"] = "BLOCK"
            return out
        # "warn" or "error" without REVIEW/SUMMARY is ambiguous (e.g. quota_exhausted or missing verdict)
        if status_tok in {"warn", "error"}:
            return out

    # 3. Fallback: explicit "Verdict: ..." or headline token in short prefix
    head = text[:2500]
    em = _FREE_VERDICT_EXPLICIT_RE.search(head)
    if em:
        out["verdict"] = normalize_verdict(em.group(1))
        return out

    hm = _FREE_VERDICT_HEADLINE_RE.search(head[:1200])
    if hm:
        out["verdict"] = normalize_verdict(hm.group(1))
        return out

    return out


def normalize_pr_ref(repo: Any = None, pr: Any = None) -> str | None:
    """Build a normalized PR reference (`owner/repo#N` or `repo#N`), or None."""
    pr_num: int | None = None
    if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0:
        pr_num = pr
    elif isinstance(pr, str):
        s = pr.strip()
        m_url = _PR_URL_RE.search(s)
        if m_url:
            return f"{m_url.group(1)}#{m_url.group(2)}"
        m_slug = _PR_SLUG_RE.search(s)
        if m_slug:
            return f"{m_slug.group(1)}#{m_slug.group(2)}"
        m_short = _PR_SHORT_RE.search(s)
        if m_short and not repo:
            return f"{m_short.group(1)}#{m_short.group(2)}"
        digits = s.lstrip("#")
        if digits.isdigit() and int(digits) > 0:
            pr_num = int(digits)
    if pr_num is None:
        return None
    if isinstance(repo, str) and repo.strip():
        return f"{repo.strip()}#{pr_num}"
    return f"#{pr_num}"


def is_repo_qualified(pr_ref: str | None) -> bool:
    """True when a PR reference names its repository; a bare `#N` exists in every one."""
    return bool(pr_ref) and not str(pr_ref).startswith("#")


def extract_work_refs(text: Any) -> dict[str, str | None]:
    """Deterministically extract pr_ref, bead_id, and head_sha from short header text."""
    result: dict[str, str | None] = {"pr_ref": None, "bead_id": None, "head_sha": None}
    if not isinstance(text, str) or not text:
        return result
    chunk = text[:2000]
    m = _PR_URL_RE.search(chunk)
    if m:
        result["pr_ref"] = f"{m.group(1)}#{m.group(2)}"
    else:
        m = _PR_SLUG_RE.search(chunk)
        if m:
            result["pr_ref"] = f"{m.group(1)}#{m.group(2)}"
        else:
            m = _PR_SHORT_RE.search(chunk)
            if m:
                result["pr_ref"] = f"{m.group(1)}#{m.group(2)}"
            else:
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
