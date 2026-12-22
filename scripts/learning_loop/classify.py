"""Configurable 3-way row classifier: real | excluded | unclassified.

Separates definite synthetic/test-fixture rows (`excluded`) and ambiguous rows
lacking provenance (`unclassified`) from real reviews (`real`) across every source.

Public-repo safe: default rules are strictly generic structural patterns with zero
private repository, bead, project, or host names. Local environments can extend
or override patterns via a JSON FilterConfig file.
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from typing import Any

from .normalize import is_repo_qualified

MAX_FILTER_CONFIG_BYTES = 1024 * 1024

DEFAULT_SYNTHETIC_REPO_PATTERNS = (
    r"^[a-z]/[a-z]$",
    r"(?i)^(?:owner|example|test|foo|bar|dummy|mock|fixture)/",
)

DEFAULT_FIXTURE_MODEL_PATTERNS = (
    r"(?i)(?:^|[-_/:])(?:fixture|dummy|fake|mock|synthetic)(?:[-_/:]|$)",
    r"(?i)^(?:gpt|claude|gemini)-9-",
)

DEFAULT_SYNTHETIC_BEAD_PATTERNS = (
    r"(?i)^(?:bd-parent-|test-bead-|fixture-|integration-bead|flag-bead|env-bead|session-bead|child-bead)",
)

DEFAULT_TEMP_PATH_PATTERNS = (
    r"^/(?:private/)?(?:var/)?tmp(?:/|$)",
    r"^/(?:dev|run)/shm(?:/|$)",
    r"^/(?:private/)?var/folders/[^/]+/[^/]+/T(?:/|$)",
    r"(?i)(?:/|^)(?:bats-run[^/]*|pytest-of-[^/]*|pytest-\d+|pytmp[^/]*|\.tmp[-_a-z0-9]*|tmp[-_]?tests?[^/]*|tmp\.[A-Za-z0-9._-]+|[a-z0-9._-]+-iso-tmp)(?:/|$)",
)

DEFAULT_T3_SYNTHETIC_TITLE_PATTERNS = (
    r"(?i)\b(?:test[- ]fixture|dry[- ]run|synthetic)\b",
)

DEFAULT_T3_AMBIGUOUS_TITLE_PATTERNS = (
    r"(?i)\b(?:smoke|canary)\b",
)


@dataclasses.dataclass(frozen=True)
class FilterConfig:
    """Configurable classification rules and thresholds."""

    synthetic_repo_patterns: tuple[str, ...] = DEFAULT_SYNTHETIC_REPO_PATTERNS
    fixture_model_patterns: tuple[str, ...] = DEFAULT_FIXTURE_MODEL_PATTERNS
    synthetic_bead_patterns: tuple[str, ...] = DEFAULT_SYNTHETIC_BEAD_PATTERNS
    temp_path_patterns: tuple[str, ...] = DEFAULT_TEMP_PATH_PATTERNS
    t3_synthetic_title_patterns: tuple[str, ...] = DEFAULT_T3_SYNTHETIC_TITLE_PATTERNS
    t3_ambiguous_title_patterns: tuple[str, ...] = DEFAULT_T3_AMBIGUOUS_TITLE_PATTERNS
    fast_duration_seconds: float = 2.0
    tiny_stub_total_tokens: int = 200
    real_repo_allowlist: tuple[str, ...] = ()
    real_bead_allowlist: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FilterConfig":
        if not isinstance(data, dict):
            raise ValueError("filter config must be a JSON object")

        def _merge(default: tuple[str, ...], replace_key: str, extra_key: str) -> tuple[str, ...]:
            if replace_key in data:
                raw_base = data[replace_key]
                if not isinstance(raw_base, list):
                    raise ValueError(f"{replace_key} must be a list of regex strings")
                base = tuple(str(x) for x in raw_base)
            else:
                base = default
            raw_extra = data.get(extra_key, ())
            if not isinstance(raw_extra, (list, tuple)):
                raise ValueError(f"{extra_key} must be a list of regex strings")
            extra = tuple(str(x) for x in raw_extra)
            merged = base + extra
            for pat in merged:
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise ValueError(f"invalid regex pattern {pat!r}: {exc}") from exc
            return merged

        return cls(
            synthetic_repo_patterns=_merge(
                DEFAULT_SYNTHETIC_REPO_PATTERNS, "synthetic_repo_patterns", "extra_synthetic_repo_patterns"
            ),
            fixture_model_patterns=_merge(
                DEFAULT_FIXTURE_MODEL_PATTERNS, "fixture_model_patterns", "extra_fixture_model_patterns"
            ),
            synthetic_bead_patterns=_merge(
                DEFAULT_SYNTHETIC_BEAD_PATTERNS, "synthetic_bead_patterns", "extra_synthetic_bead_patterns"
            ),
            temp_path_patterns=_merge(
                DEFAULT_TEMP_PATH_PATTERNS, "temp_path_patterns", "extra_temp_path_patterns"
            ),
            t3_synthetic_title_patterns=_merge(
                DEFAULT_T3_SYNTHETIC_TITLE_PATTERNS, "t3_synthetic_title_patterns", "extra_t3_synthetic_title_patterns"
            ),
            t3_ambiguous_title_patterns=_merge(
                DEFAULT_T3_AMBIGUOUS_TITLE_PATTERNS, "t3_ambiguous_title_patterns", "extra_t3_ambiguous_title_patterns"
            ),
            fast_duration_seconds=float(data.get("fast_duration_seconds", 2.0)),
            tiny_stub_total_tokens=int(data.get("tiny_stub_total_tokens", 200)),
            real_repo_allowlist=tuple(str(x) for x in data.get("real_repo_allowlist", ())),
            real_bead_allowlist=tuple(str(x) for x in data.get("real_bead_allowlist", ())),
        )

    @classmethod
    def from_file(cls, path: str | pathlib.Path) -> "FilterConfig":
        p = pathlib.Path(path)
        size = p.stat().st_size
        if size > MAX_FILTER_CONFIG_BYTES:
            raise ValueError(f"filter config exceeds {MAX_FILTER_CONFIG_BYTES} bytes")
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))


class RowClassifier:
    """Compiled multi-signal row classifier returning (classification, reason)."""

    def __init__(self, config: FilterConfig | None = None) -> None:
        self.config = config or FilterConfig()
        self._repo_re = [re.compile(p) for p in self.config.synthetic_repo_patterns]
        self._model_re = [re.compile(p) for p in self.config.fixture_model_patterns]
        self._bead_re = [re.compile(p) for p in self.config.synthetic_bead_patterns]
        self._tmp_re = [re.compile(p) for p in self.config.temp_path_patterns]
        self._t3_syn_re = [re.compile(p) for p in self.config.t3_synthetic_title_patterns]
        self._t3_amb_re = [re.compile(p) for p in self.config.t3_ambiguous_title_patterns]
        self._real_repos = set(self.config.real_repo_allowlist)
        self._real_beads = set(self.config.real_bead_allowlist)

    def _matches_any(self, value: str | None, patterns: list[re.Pattern[str]]) -> bool:
        if not value:
            return False
        return any(rx.search(value) for rx in patterns)

    def _repo_from_pr_ref(self, pr_ref: str | None) -> str | None:
        if not is_repo_qualified(pr_ref):
            return None
        left = str(pr_ref).split("#", 1)[0].strip()
        return left if left else None

    def is_temp_path(self, path_val: str | None) -> bool:
        """True when a workspace/project path falls under a temporary or test-runner directory."""
        return self._matches_any(path_val, self._tmp_re)

    def is_synthetic_t3_title(self, title: str | None) -> bool:
        return self._matches_any(title, self._t3_syn_re)

    def is_ambiguous_t3_title(self, title: str | None) -> bool:
        return self._matches_any(title, self._t3_amb_re)

    def classify(
        self,
        *,
        source_kind: str,
        repo: str | None = None,
        pr_ref: str | None = None,
        bead_id: str | None = None,
        producer_model: str | None = None,
        reviewer_model: str | None = None,
        raw_producer: str | None = None,
        raw_reviewer: str | None = None,
        verdict: str | None = None,
        workdir: str | None = None,
        project_dir: str | None = None,
        extra_paths: list[str] | tuple[str, ...] | None = None,
        extra_repos: list[str] | tuple[str, ...] | None = None,
        extra_beads: list[str] | tuple[str, ...] | None = None,
        extra_models: list[str] | tuple[str, ...] | None = None,
        has_temp_workdir: bool = False,
        non_receipt_sidecar: bool = False,
        has_synthetic_t3_title: bool = False,
        has_ambiguous_t3_title: bool = False,
        duration_seconds: float | None = None,
        total_tokens: int | None = None,
        usage_status: str | None = None,
        has_usage_telemetry: bool = False,
        title: str | None = None,
    ) -> tuple[str, str | None]:
        """Classify a record as ('real', None), ('excluded', rule), or ('unclassified', reason).

        Rules and documented error risks:
        1. Explicit synthetic markers (excluded):
           - non_receipt_sidecar: non-receipt JSON sidecars.
           - synthetic_repo: repo matches placeholder/1-letter slug (e.g. o/r). Risk: near-zero.
           - fixture_model: model name matches fixture/mock/gpt-9 pattern. Risk: near-zero.
           - synthetic_bead: bead ID matches known test-fixture prefix. Risk: low; allowlistable.
           - temp_workdir: workspace/project_dir inside /tmp, /var/tmp, /dev/shm, pytest/bats temp dir.
             Risk: low (does NOT check output_path, only workspace/project_dir).
           - tiny_token_stub: 0 < total_tokens < 200 with no repo and no bead. Risk: very low.
           - instant_zero_token_pass_stub: PASS verdict, duration <= 2s, 0 tokens (usage unavailable),
             no repo and no bead. Risk: very low.
           - synthetic_t3_title: T3 delegate title contains dry-run/test-fixture/synthetic and no repo/bead.
        2. Ambiguous rows lacking provenance (unclassified, kept outside headline rates):
           - fast_no_provenance: duration <= 2s with no repo and no bead.
           - zero_token_no_provenance: usage telemetry present with 0 tokens and no repo and no bead.
           - ambiguous_t3_title: T3 delegate title mentions smoke/canary without PR/bead linkage.
        3. Genuine fast reviews WITH provenance (real repo or real bead) stay 'real'.
        """
        if non_receipt_sidecar:
            return "excluded", "non_receipt_sidecar"

        repos_to_check: list[str] = []
        for r in (repo, self._repo_from_pr_ref(pr_ref), *(extra_repos or ())):
            rs = (r or "").strip() if isinstance(r, str) else ""
            if rs and rs not in repos_to_check:
                repos_to_check.append(rs)

        beads_to_check: list[str] = []
        for b in (bead_id, *(extra_beads or ())):
            bs = (b or "").strip() if isinstance(b, str) else ""
            if bs and bs not in beads_to_check:
                beads_to_check.append(bs)

        # --- Tier 1: Definite synthetic markers (excluded) ---
        for r in repos_to_check:
            if r not in self._real_repos and self._matches_any(r, self._repo_re):
                return "excluded", "synthetic_repo"

        models_to_check = [
            producer_model,
            reviewer_model,
            raw_producer,
            raw_reviewer,
            *(extra_models or ()),
        ]
        for m in models_to_check:
            if self._matches_any(m, self._model_re):
                return "excluded", "fixture_model"

        for b in beads_to_check:
            if b not in self._real_beads and self._matches_any(b, self._bead_re):
                return "excluded", "synthetic_bead"

        if has_temp_workdir:
            return "excluded", "temp_workdir"
        for path_val in (workdir, project_dir, *(extra_paths or ())):
            if self._matches_any(path_val, self._tmp_re):
                return "excluded", "temp_workdir"

        has_provenance = bool(repos_to_check or beads_to_check)
        is_fast = duration_seconds is not None and duration_seconds <= self.config.fast_duration_seconds
        tok = total_tokens if (isinstance(total_tokens, int) and not isinstance(total_tokens, bool)) else None
        is_zero_tok = (tok == 0) or (has_usage_telemetry and tok is None and usage_status == "unavailable")
        is_tiny_tok = tok is not None and 0 < tok < self.config.tiny_stub_total_tokens

        if not has_provenance and is_tiny_tok:
            return "excluded", "tiny_token_stub"

        if not has_provenance and is_fast and is_zero_tok and verdict == "PASS":
            return "excluded", "instant_zero_token_pass_stub"

        if not has_provenance and (has_synthetic_t3_title or (source_kind == "t3_delegate" and title and self._matches_any(title, self._t3_syn_re))):
            return "excluded", "synthetic_t3_title"

        # --- Tier 2: Ambiguous / insufficient provenance (unclassified, outside headline rates) ---
        if not has_provenance and is_fast:
            return "unclassified", "fast_no_provenance"

        if not has_provenance and has_usage_telemetry and is_zero_tok:
            return "unclassified", "zero_token_no_provenance"

        if not has_provenance and (has_ambiguous_t3_title or (source_kind == "t3_delegate" and title and self._matches_any(title, self._t3_amb_re))):
            return "unclassified", "ambiguous_t3_title"

        # --- Tier 3: Real review (including genuine fast reviews with repo/bead provenance) ---
        return "real", None
