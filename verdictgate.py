#!/usr/bin/env python3
"""VerdictGate - Mutation Matrix Evaluator (public single-file build)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict, cast

# ---- from src/verdict_core.py ----
"""Shared constants, CSV input parsing and row-level verdict primitives.

Extracted verbatim from verdictgate.py (2026-11-28, behaviour-preserving split).
verdictgate.py re-exports every name below: the public module API is unchanged.
"""

SCORER_VERSION = "0.6.1"

SCHEMA_VERSION = "0.6"

TIER_ORDER = ("B0", "B1", "B2", "B3")

TIER_LABELS = {"B0": "Critical", "B1": "High", "B2": "Medium", "B3": "Low"}

TIER_SCOPE = {
    "B0": "payment, auth, credential, data-integrity paths",
    "B1": "core user journeys, primary CRUD, search, notifications",
    "B2": "secondary flows, edge cases",
    "B3": "cosmetic, copy, layout, non-critical polish",
}

class TierResult(TypedDict):
    label: str
    scope: str
    seeded: int
    caught: int
    caught_locator: int
    observed_only: int
    survived: int
    survived_healed: int
    masked: int
    unexercised: int
    equivalent: int
    mutation_score: float
    survival_rate: float
    gate: str | None
    gate_detail: str
    signals: list[str]
    survivors: list[dict[str, str | None]]
    not_expected: list[str]
    jev_score: float | None
    jev_strict: bool | None

GATE_RULES: dict[str, dict[str, int | bool | None]] = {
    "B0": {"survived_tolerance": 0, "score_target": 90, "observed_budget_pct": 10, "confirmatory_rerun": True,
           "mass_e_pct": None, "mass_observed_pct": None},  # None = presence-based signal (sweep-v1)
    "B1": {"survived_tolerance": 0, "score_target": 80, "observed_budget_pct": 20, "confirmatory_rerun": False,
           "mass_e_pct": None, "mass_observed_pct": None},  # None = presence-based signal (sweep-v1)
    "B2": {"score_target": 90, "small_n_threshold": 20,
           "mass_e_pct": 5, "mass_observed_pct": 10},  # provisional, provenance sweep-v1 synthetic
    "B3": {"trend_only": True},
}

OPRO_STATUS_MAP = {
    ("non_killing", "unrunnable"): ("Y", "unexercised"),
}

OPRO_PROVISIONAL = {
    ("killing", "killed"): ("Y", "fail"),
    ("non_killing", "survived"): ("Y", "pass"),
    ("timeout", "any"): ("Y", "unexercised"),
    ("inconclusive", "any"): ("Y", "unexercised"),
}

REQUIRED_COLUMNS = ("mutation_id", "behavior", "operator", "risk_tier", "expected", "suite_result")

NOOP_TOKENS = {"NOOP", "NO-OP"}

VALID_EXPECTED = {"Y", "N", "E"}

VALID_RESULT = {"pass", "fail", "unexercised"}

VALID_DECISIONS = {"open", "dismissed", "fixed"}

VALID_E_BASIS = {"code-review", "diff-analysis", "no-observable-path", "dead-code", "other"}

VALID_CATCH_BASIS = {"assertion", "locator", "other"}

VALID_PASS_BASIS = {"clean", "healed", "masked"}

E_REASON_MAX_LEN = 280

KNOWN_COLUMNS = REQUIRED_COLUMNS + ("catch_basis", "pass_basis", "observed", "decision", "e_reason", "e_assessor",
                                     "e_basis", "observed_by", "observed_run_ref",
                                     "observed_element", "run_ref", "n_reason", "n_assessor", "n_decided_at")

class InputError(Exception):
    pass

def parse_iso_utc(value: str, where: str) -> datetime:
    """Parse an ISO 8601 UTC timestamp (accepts a trailing Z). Input error otherwise."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InputError(f"{where}: not an ISO 8601 timestamp: {value!r} ({exc})") from exc
    if parsed.tzinfo is None:
        raise InputError(f"{where}: timestamp must carry a timezone (UTC expected): {value!r}")
    return parsed

def check_n_decision_times(rows: list[dict[str, str]], run_started_at: str | None) -> bool:
    """A held call must be decided before the run, not after it went green.

    Returns True when the check ran (a run time was supplied), False when it was
    skipped - the caller stamps the verdict so a skipped check is visible.
    """
    if run_started_at is None:
        return False
    run_time = parse_iso_utc(run_started_at, where="--run-started-at")
    for row in rows:
        decided = row.get("n_decided_at") or ""
        if not decided:
            continue
        if parse_iso_utc(decided, where=f"{row.get('mutation_id')} n_decided_at") > run_time:
            raise InputError(
                f"{row.get('mutation_id')}: n_decided_at {decided} is after the run start {run_started_at} - "
                "an out-of-scope call made after a green run is the bypass this field exists to block"
            )
    return True

PROFILE_KNOWN_KEYS = {"name", "version", "score_target", "observed_budget_pct",
                      "mass_e_pct", "mass_observed_pct", "small_n_threshold",
                      "b2_band_pct", "b2_small_n_max", "provisional",
                      "calibration_basis"}

def parse_requirements(path: str) -> dict[str, str]:
    """behavior_name -> risk_tier map. Verbatim keys: the linkage rule."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"cannot read requirements {path}: {exc}") from exc
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise InputError("empty requirements file")
    reader = csv.DictReader(lines)
    fieldnames = reader.fieldnames or []
    for col in ("behavior_name", "risk_tier"):
        if col not in fieldnames:
            raise InputError(f"requirements missing required column: {col}")
    mapping = {}
    for idx, raw in enumerate(reader, start=2):
        name = (raw.get("behavior_name") or "").strip()
        tier = (raw.get("risk_tier") or "").strip().upper()
        if not name:
            raise InputError(f"requirements line {idx}: behavior_name is empty")
        if name in mapping:
            raise InputError(f"requirements line {idx}: duplicate behavior_name '{name}'")
        if tier not in TIER_ORDER:
            raise InputError(
                f"requirements line {idx} ('{name}'): risk_tier must be one of {', '.join(TIER_ORDER)}"
            )
        mapping[name] = tier
    if not mapping:
        raise InputError("no requirement rows found")
    return mapping

def cross_check_tiers(rows: list[dict[str, str]], requirements: dict[str, str]) -> None:
    for r in rows:
        declared = requirements.get(r["behavior"])
        if declared is None:
            raise InputError(
                f"{r['mutation_id']}: behavior '{r['behavior']}' matches no requirements.csv "
                "behavior_name (verbatim linkage rule) — add it or fix the spelling"
            )
        if declared != r["risk_tier"]:
            raise InputError(
                f"{r['mutation_id']}: risk_tier {r['risk_tier']} does not match requirements "
                f"tier {declared} for behavior '{r['behavior']}' (tier laundering refused)"
            )

def parse_import_meta(path: str) -> dict[str, str]:
    """Read leading '# import: key=value' comment directives (importer provenance stamp)."""
    meta: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return meta
    for ln in text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if not s.startswith("#"):
            break
        if s.startswith("# import:"):
            body = s[len("# import:"):].strip()
            if "=" in body:
                key, value = body.split("=", 1)
                meta[key.strip().replace("-", "_")] = value.strip()
    return meta

def parse_behavior_alias(path: str) -> dict[str, str]:
    """target_symbol -> behavior_name map for the opro importer."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"cannot read behavior alias {path}: {exc}") from exc
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise InputError("empty behavior alias")
    reader = csv.DictReader(lines)
    fieldnames = reader.fieldnames or []
    for col in ("target_symbol", "behavior_name"):
        if col not in fieldnames:
            raise InputError(f"behavior alias missing required column: {col}")
    mapping = {}
    for idx, raw in enumerate(reader, start=2):
        sym = (raw.get("target_symbol") or "").strip()
        beh = (raw.get("behavior_name") or "").strip()
        if not sym or not beh:
            raise InputError(f"behavior alias line {idx}: target_symbol, behavior_name are required")
        if sym in mapping:
            raise InputError(f"behavior alias line {idx}: duplicate target_symbol '{sym}'")
        mapping[sym] = beh
    if not mapping:
        raise InputError("no behavior alias rows found")
    return mapping

def parse_behavior_map(path: str) -> dict[tuple[str, str], str]:
    """(file, mutant_id) -> behavior_name map for the Stryker importer."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"cannot read behavior map {path}: {exc}") from exc
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise InputError("empty behavior map")
    reader = csv.DictReader(lines)
    fieldnames = reader.fieldnames or []
    for col in ("file", "mutant_id", "behavior_name"):
        if col not in fieldnames:
            raise InputError(f"behavior map missing required column: {col}")
    mapping = {}
    for idx, raw in enumerate(reader, start=2):
        f = (raw.get("file") or "").strip().replace("\\", "/")
        mid = (raw.get("mutant_id") or "").strip()
        beh = (raw.get("behavior_name") or "").strip()
        if not f or not mid or not beh:
            raise InputError(f"behavior map line {idx}: file, mutant_id, behavior_name are required")
        key = (f, mid)
        if key in mapping:
            raise InputError(f"behavior map line {idx}: duplicate mapping for {f}:{mid}")
        mapping[key] = beh
    if not mapping:
        raise InputError("no behavior map rows found")
    return mapping

def parse_rows(path: str) -> list[dict[str, str]]:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc}") from exc
    phys = text.splitlines()
    # Template-marker guard: a CSV still carrying a pilot-template marker
    # phrase has no seeded runs behind it; scoring it produces a synthetic
    # evidence pack. Refuse BEFORE the seed, never post-hoc. The guard rejects
    # on EITHER phrase of the two-phrase marker pair ("pilot template" OR
    # "replace with actual run results"), so a stripped-marker copy cannot
    # pass silently. Scan raw physical lines only; quoted-comment false
    # positives narrow to the marker phrases, not bare words.
    for ln in phys:
        low = ln.lower()
        if "pilot template" in low or "replace with actual run results" in low:
            raise InputError(
                "template marker detected: this file carries a pilot-template "
                "marker phrase - seed first, then run "
                "(refuse pre-seed, never post-hoc)"
            )
    hdr_idx = next(
        (i for i, ln in enumerate(phys) if ln.strip() and not ln.lstrip().startswith("#")),
        None,
    )
    if hdr_idx is None:
        raise InputError("empty input")
    # Single csv pass over all lines: quoted multiline fields stay intact
    # (pre-filtering text would silently mangle an embedded '#' or blank line).
    reader = csv.DictReader(phys[hdr_idx:])
    fieldnames = reader.fieldnames or []
    missing = [c for c in REQUIRED_COLUMNS if c not in fieldnames]
    if missing:
        raise InputError(f"missing required column(s): {', '.join(missing)}")
    if len(set(fieldnames)) != len(fieldnames):
        raise InputError("duplicate column name(s) in header")
    if "" in fieldnames:
        raise InputError("empty column name in header (trailing comma?)")
    unknown = [c for c in fieldnames if c not in KNOWN_COLUMNS]
    if unknown:
        raise InputError(f"unknown column(s): {', '.join(unknown)}")
    rows = []
    seen = set()
    consumed = hdr_idx  # physical lines consumed before the current record
    for raw in reader:
        end = hdr_idx + reader.line_num
        start = consumed + 1
        while start <= end and (
            not phys[start - 1].strip() or phys[start - 1].lstrip().startswith("#")
        ):
            start += 1
        consumed = end
        if start > end or phys[start - 1].lstrip().startswith("#"):
            continue  # comment-only span
        vals = [v for v in raw.values() if v is not None]
        if all(v.strip() == "" for v in vals):
            continue  # whitespace-only row
        rowno = f"line {start}" if start == end else f"lines {start}-{end}"
        if None in raw:
            raise InputError(f"{rowno}: extra value(s) beyond declared columns")
        mid = (raw.get("mutation_id") or "").strip()
        if not mid:
            raise InputError(f"{rowno}: mutation_id is empty")
        if mid in seen:
            raise InputError(f"{rowno}: duplicate mutation_id '{mid}'")
        seen.add(mid)
        behavior = (raw.get("behavior") or "").strip()
        operator = (raw.get("operator") or "").strip()
        if not behavior or not operator:
            raise InputError(f"{rowno} ({mid}): behavior and operator are required")
        tier = (raw.get("risk_tier") or "").strip().upper()
        if tier not in TIER_ORDER:
            raise InputError(f"{rowno} ({mid}): risk_tier must be one of {', '.join(TIER_ORDER)}")
        expected = (raw.get("expected") or "").strip().upper()
        if expected in NOOP_TOKENS:
            raise InputError(
                f"{rowno} ({mid}): no-op mutant recorded. A mutant that changes nothing "
                "observable is a seeder defect: refuse it PRE-SEED (it stays out of N), "
                "never accept it post-hoc. Remove the row, re-seed, re-run."
            )
        if expected not in VALID_EXPECTED:
            raise InputError(f"{rowno} ({mid}): expected must be Y, N, or E (Equivalent: recorded, excluded from the denominator)")
        result = (raw.get("suite_result") or "").strip().lower()
        if result not in VALID_RESULT:
            raise InputError(f"{rowno} ({mid}): suite_result must be pass, fail, or unexercised")
        if result == "unexercised" and expected != "Y":
            raise InputError(
                f"{rowno} ({mid}): suite_result=unexercised requires expected=Y "
                "(a mutant that was never run cannot be out-of-scope or equivalent)"
            )
        decision = (raw.get("decision") or "").strip().lower()
        if decision and decision not in VALID_DECISIONS:
            raise InputError(f"{rowno} ({mid}): decision must be one of open, dismissed, fixed (or empty)")
        if result == "unexercised" and decision:
            raise InputError(
                f"{rowno} ({mid}): suite_result=unexercised cannot carry a decision "
                "(nothing to decide - the mutant was never executed)"
            )
        if expected == "E" and result == "fail":
            raise InputError(
                f"{rowno} ({mid}): contradictory row: expected=E claims no observable behavior change, "
                "but suite_result=fail means the suite observed it. Re-assess equivalence."
            )
        e_reason = (raw.get("e_reason") or "").strip()
        e_assessor = (raw.get("e_assessor") or "").strip()
        e_basis = (raw.get("e_basis") or "").strip().lower()
        obs_by = (raw.get("observed_by") or "").strip()
        obs_ref = (raw.get("observed_run_ref") or "").strip()
        obs_el = (raw.get("observed_element") or "").strip()
        if expected == "E":
            if not e_reason or not e_assessor or not e_basis:
                raise InputError(
                    f"{rowno} ({mid}): expected=E requires e_reason, e_assessor, and e_basis "
                    "(assessed equivalence must be justified, not asserted)"
                )
            if e_basis not in VALID_E_BASIS:
                raise InputError(
                    f"{rowno} ({mid}): e_basis must be one of {', '.join(sorted(VALID_E_BASIS))}"
                )
            if len(e_reason) > E_REASON_MAX_LEN:
                raise InputError(
                    f"{rowno} ({mid}): e_reason over {E_REASON_MAX_LEN} chars - shorten it, "
                    "detail belongs in the evidence pack, not the cell"
                )
        elif e_reason or e_assessor or e_basis:
            raise InputError(
                f"{rowno} ({mid}): e_reason/e_assessor/e_basis are only valid when expected=E"
            )
        n_reason = (raw.get("n_reason") or "").strip()
        n_assessor = (raw.get("n_assessor") or "").strip()
        n_decided_at = (raw.get("n_decided_at") or "").strip()
        if expected == "N":
            if not n_reason or not n_assessor or not n_decided_at:
                raise InputError(
                    f"{rowno} ({mid}): expected=N requires n_reason, n_assessor, and n_decided_at "
                    "(an out-of-scope call must be justified, not asserted)"
                )
            if len(n_reason) > E_REASON_MAX_LEN:
                raise InputError(
                    f"{rowno} ({mid}): n_reason over {E_REASON_MAX_LEN} chars - shorten it, "
                    "detail belongs in the evidence pack, not the cell"
                )
            parse_iso_utc(n_decided_at, where=f"{rowno} ({mid}) n_decided_at")
        elif n_reason or n_assessor or n_decided_at:
            raise InputError(
                f"{rowno} ({mid}): n_reason/n_assessor/n_decided_at are only valid when expected=N"
            )
        catch_basis = (raw.get("catch_basis") or "").strip().lower()
        pass_basis = (raw.get("pass_basis") or "").strip().lower()
        if catch_basis:
            if result != "fail":
                raise InputError(
                    f"{rowno} ({mid}): catch_basis is only valid when suite_result=fail "
                    "(there is no catch to describe on a pass or an unexercised row)"
                )
            if expected != "Y":
                raise InputError(
                    f"{rowno} ({mid}): catch_basis is only valid when expected=Y"
                )
            if catch_basis not in VALID_CATCH_BASIS:
                raise InputError(
                    f"{rowno} ({mid}): catch_basis must be one of "
                    f"{', '.join(sorted(VALID_CATCH_BASIS))} - an unknown value must never be "
                    "coerced, or a locator catch would be reported as an assertion catch"
                )
        if pass_basis:
            if result != "pass":
                raise InputError(
                    f"{rowno} ({mid}): pass_basis is only valid when suite_result=pass"
                )
            if expected != "Y":
                raise InputError(
                    f"{rowno} ({mid}): pass_basis is only valid when expected=Y"
                )
            if pass_basis not in VALID_PASS_BASIS:
                raise InputError(
                    f"{rowno} ({mid}): pass_basis must be one of "
                    f"{', '.join(sorted(VALID_PASS_BASIS))} - an unknown value must never be "
                    "coerced, or a masked pass would be reported as a clean one"
                )
        observed = (raw.get("observed") or "").strip()
        if observed:
            if not obs_by or not obs_ref or not obs_el:
                raise InputError(
                    f"{rowno} ({mid}): observed requires observed_by, observed_run_ref, and "
                    "observed_element (a passive-observation claim needs attribution, a run "
                    "reference, and the specific element that fired)"
                )
        elif obs_by or obs_ref or obs_el:
            raise InputError(
                f"{rowno} ({mid}): observed_by/observed_run_ref/observed_element are only valid "
                "when observed is non-empty"
            )
        if result == "unexercised" and observed:
            raise InputError(
                f"{rowno} ({mid}): suite_result=unexercised cannot carry observed evidence "
                "(the mutant was never executed)"
            )
        rows.append(
            {
                "mutation_id": mid,
                "behavior": behavior,
                "operator": operator,
                "risk_tier": tier,
                "expected": expected,
                "suite_result": result,
                "catch_basis": catch_basis,
                "pass_basis": pass_basis,
                "observed": observed,
                "decision": decision,
                "e_reason": e_reason,
                "e_assessor": e_assessor,
                "e_basis": e_basis,
                "n_reason": n_reason,
                "n_assessor": n_assessor,
                "n_decided_at": n_decided_at,
                "observed_by": obs_by,
                "observed_run_ref": obs_ref,
                "observed_element": obs_el,
            }
        )
    if not rows:
        raise InputError("no result rows found - fill the template before running")
    return rows

def row_verdict(row: dict[str, str]) -> str:
    if row["expected"] == "E":
        return "Equivalent"
    if row["expected"] == "N":
        return "n/a"
    if row["suite_result"] == "unexercised":
        return "Unexercised"
    if row["suite_result"] == "fail":
        if row.get("catch_basis") == "locator":
            return "Caught-by-locator"
        return "Caught"
    if row.get("pass_basis") == "masked":
        return "Masked"
    if row["observed"]:
        return "Observed-only"
    if row.get("pass_basis") == "healed":
        return "Survived-healed"
    return "Survived"

def pct(part: int, whole: int) -> float:
    return round(part * 100 / whole, 1) if whole else 0.0

# ---- from src/jev_eval/__init__.py ----
"""JevEval deterministic decision layer for verdictgate.

JevEval replaces naive "LLM-as-judge" with a deterministic decision engine
(Jev) that returns probability distributions over bounded questions (Noul,
Score, Choice), which deterministic code aggregates into an inspectable score.
"""

__all__ = [
    "JevDecision",
    "JevEvalError",
    "JevQuestion",
    "evaluate_jev",
]

__version__ = "0.1.0"

# ---- from src/jev_eval/client.py ----
"""JevEval deterministic decision client for verdictgate.

Implements the JevEval protocol ("Language tasks stay with the LLM;
decision points go to Jev"):

- **Noul** — "Is this proposition true?" → P(true) binary yes/no
- **Score** — "Where does this land on an ordered scale?" → probability
  distribution over ordered levels → normalized to [0, 1]
- **Choice** — "Which behavior occurred?" → probability distribution over
  named behaviors, each with credit 0–1. ``None`` option: if ≥50 % of
  probability lands on not-applicable options the question drops out.

``evaluate_jev`` returns a tuple ``(score: float, passes_strict: bool)`` where
``score`` is the weighted mean over applicable questions and ``passes_strict``
is ``True`` only when ``strict_mode`` is set and every applicable question
passes in its best possible way.

Same input → byte-identical output: no randomness, no timestamps, no network.
"""

class JevEvalError(Exception):
    """Raised when a JevEval decision structure is malformed."""

@dataclass(frozen=True)
class JevQuestion:
    """A single bounded question supplied to Jev."""

    type: str  # "noul" | "score" | "choice"
    weights: dict[str, float]  # value -> probability (sums to 1.0)
    question_weight: float = 1.0  # importance weight for aggregation
    # For Score questions: ordered level names. First = 0.0, last = 1.0.
    levels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.type not in ("noul", "score", "choice"):
            raise JevEvalError(f"unknown JevEval question type: {self.type!r}")
        total = round(sum(self.weights.values()), 10)
        if abs(total - 1.0) > 1e-9:
            raise JevEvalError(
                f"JevEval question weights must sum to 1.0, got {total}"
            )
        if self.type == "score" and not self.levels:
            raise JevEvalError("Score questions require ordered levels")
        if self.type == "score" and len(self.levels) < 2:
            raise JevEvalError("Score questions require at least 2 levels")
        if self.question_weight <= 0:
            raise JevEvalError("question_weight must be > 0")

    def is_none_option(self, key: str) -> bool:
        return key.lower() == "none"

@dataclass(frozen=True)
class JevDecision:
    """Complete JevEval decision packet returned by the judge."""

    questions: tuple[JevQuestion, ...]
    strict_mode: bool = False

    def __post_init__(self) -> None:
        # Allow empty questions: caller can pass () to indicate no evaluation
        pass

def _noul_value(q: JevQuestion) -> float:
    """Map Noul probabilities to [0, 1]."""
    # Noul is binary: P(true) for yes/no propositions.
    p_true = q.weights.get("true", q.weights.get("True", q.weights.get("yes", 0.0)))
    if p_true == 0.0:
        # fall back: any key containing "true" (case-insensitive)
        for key, val in q.weights.items():
            if key.lower() in {"true", "yes", "y"}:
                p_true = val
                break
    return p_true

def _score_value(q: JevQuestion) -> float:
    """Map Score probabilities to [0, 1] using JevEval formula.

    v = (sum of probability × position) / (number of levels - 1)
    """
    if not q.levels:
        return 0.0
    n_levels = len(q.levels)
    denom = n_levels - 1
    weighted = 0.0
    for idx, level_name in enumerate(q.levels):
        p = q.weights.get(level_name, 0.0)
        weighted += p * idx
    return weighted / denom

def _choice_value(q: JevQuestion) -> tuple[float, bool]:
    """Map Choice probabilities to [0, 1] with applicability flag.

    Returns (value, applicable) where applicable is False if ≥50 % of
    probability lands on "None" / not-applicable options (question drops out).
    """
    none_prob = sum(
        p for key, p in q.weights.items() if q.is_none_option(key)
    )
    if none_prob >= 0.5:
        return 0.0, False
    # Credit-weighted average over remaining behaviors.
    # Each behavior key maps to credit 0–1 via its key string or implicit order.
    # Simple default: behavior credit = normalized position if not specified.
    total_credit = 0.0
    total_prob = 0.0
    for key, p in q.weights.items():
        if q.is_none_option(key):
            continue
        # Default credit mapping: treat behavior name as credit proxy.
        # Callers can override via weights semantics; here we use 1.0 for
        # any non-None behavior (Jeu returns probabilities, credit is derived
        # from the question's own rubric; default to 1.0 for pass behaviors).
        credit = 1.0
        total_credit += credit * p
        total_prob += p
    if total_prob == 0:
        return 0.0, False
    return total_credit / total_prob, True

def evaluate_jev(decision: JevDecision, strict_mode: bool | None = None) -> tuple[float, bool]:
    """Aggregate JevEval questions into (score, passes_strict).

    ``score`` = weighted mean over applicable questions, mapped to [0, 1].
    ``passes_strict`` = True only when strict_mode is set and every applicable
    question passes in its best possible way (Noul: P(true) == 1.0; Score: v == 1.0;
    Choice: credit == 1.0 with applicable == True).
    If ``strict_mode`` is omitted, it falls back to the decision's ``strict_mode``
    attribute (used by callers who want zero-tolerance enforcement).
    """
    effective_strict = strict_mode if strict_mode is not None else decision.strict_mode
    applicable_questions = 0
    weighted_sum = 0.0
    weight_total = 0.0
    all_best_pass = True

    for q in decision.questions:
        if q.type == "noul":
            v = _noul_value(q)
            best_pass = v >= 1.0 - 1e-9
        elif q.type == "score":
            v = _score_value(q)
            best_pass = v >= 1.0 - 1e-9
        elif q.type == "choice":
            v, applicable = _choice_value(q)
            if not applicable:
                continue
            best_pass = v >= 1.0 - 1e-9
        else:  # pragma: no cover - guarded by __post_init__
            raise JevEvalError(f"unknown question type: {q.type}")

        applicable_questions += 1
        weighted_sum += q.question_weight * v
        weight_total += q.question_weight
        if not best_pass:
            all_best_pass = False

    if weight_total == 0:
        return 0.0, False

    score = weighted_sum / weight_total
    passes_strict = effective_strict and applicable_questions > 0 and all_best_pass
    return score, passes_strict

# ---- from src/verdict_render.py ----
"""Markdown renderers for verdict and extract evidence packs.

Extracted verbatim from verdictgate.py (2026-11-28, behaviour-preserving split).
"""

def render_md(verdict: dict[str, Any], input_name: str) -> str:
    t = verdict["tiers"]
    lines = []
    lines.append(f"# Verdict - {input_name}")
    lines.append("")
    lines.append(
        f"verdictgate v{SCORER_VERSION} · deterministic: same input → same verdict · gates are per-tier, never blended"
    )
    config_line = (
        f"config: B2 band {verdict['b2_band_pct']}% at N>=20, B2 small-N max {verdict['b2_small_n_max']} survivor(s), "
        f"fail-on-unexercised={'on' if verdict['unexercised_policy_applied'] else 'off'}, "
        f"requirements-cross-check={'on' if verdict.get('requirements_checked') else 'off — tiers unverified'}, "
        f"strict-scope={'on' if verdict.get('strict_scope') else 'off'}, "
        f"profile={verdict.get('profile', {}).get('name') or 'none'}"
    )
    if "n_timestamps_checked" in verdict:
        config_line += (
            f", n-timestamps={'on (decided before the run)' if verdict['n_timestamps_checked'] else 'off - run time not supplied'}"
        )
    import_meta: dict[str, str] = verdict.get("import") or {}
    if import_meta.get("no_coverage"):
        config_line += f", import-no-coverage={import_meta['no_coverage']}"
    if import_meta.get("unrunnable"):
        config_line += f", import-unrunnable={import_meta['unrunnable']}"
    lines.append(config_line)
    lines.append("")
    lines.append("## Per-tier results")
    lines.append("")
    lines.append("| Tier | Seeded | Caught | Observed-only | Survived | Unexercised | Mutation score | Survival rate | Gate |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for tier in TIER_ORDER:
        d = t[tier]
        lines.append(
            f"| {tier} {d['label']} | {d['seeded']} | {d['caught']} | {d['observed_only']} | {d['survived']} "
            f"| {d['unexercised']} | {d['mutation_score']}% | {d['survival_rate']}% | {d['gate']} |"
        )
    if any(t[tier]["caught_locator"] or t[tier]["survived_healed"] or t[tier]["masked"] for tier in TIER_ORDER):
        lines.append("")
        lines.append("## Catch and pass basis")
        lines.append("")
        lines.append("| Tier | Caught-by-locator | Survived-healed | Masked |")
        lines.append("|---|---|---|---|")
        for tier in TIER_ORDER:
            d = t[tier]
            lines.append(f"| {tier} {d['label']} | {d['caught_locator']} | {d['survived_healed']} | {d['masked']} |")
        lines.append("")
        lines.append(
            "Caught-by-locator counts as caught: the element was not resolved, so nothing about the "
            "assertion was tested. Survived-healed and masked both count as survived - the mutant was "
            "present and the suite was green - and masked additionally names the cause."
        )
    lines.append("")
    lines.append("## Gate verdicts")
    lines.append("")
    for tier in TIER_ORDER:
        d = t[tier]
        lines.append(f"**{tier} {d['label']} - {d['gate']}** ({d['gate_detail']})")
        for sig in d["signals"]:
            lines.append(f"- Signal: {sig}")
        lines.append("")
    lines.append("## Fix first")
    lines.append("")
    if verdict["fix_first"]:
        for i, item in enumerate(verdict["fix_first"], start=1):
            lines.append(f"{i}. **{item}**")
    else:
        lines.append("None - no survivors recorded.")
    lines.append("")
    if verdict["not_expected_rows"]:
        lines.append("## Not expected (out of scope)")
        lines.append("")
        for r in verdict["not_expected_rows"]:
            lines.append(f"- {r['mutation_id']} ({r['risk_tier']}) - {r['reason']}")
        lines.append("")
    if verdict["equivalent_rows"]:
        lines.append("## Equivalent (recorded, excluded from the denominator)")
        lines.append("")
        for r in verdict["equivalent_rows"]:
            lines.append(f"- {r['mutation_id']} ({r['risk_tier']}) - {r['reason']} [{r['e_basis']}]")
        lines.append("")
    if verdict["observed_rows"]:
        lines.append("## Observed-only (green with noted anomaly — review queue, not alarm)")
        lines.append("")
        for r in verdict["observed_rows"]:
            tag = "" if r["context"] == "observed-only" else " [on Caught row — note, not verdict]"
            lines.append(f"- {r['mutation_id']} ({r['risk_tier']}) - element: {r['observed_element']} "
                         f"(by {r['observed_by']}, ref {r['observed_run_ref']}){tag}")
        lines.append("")
    if verdict["unexercised_rows"]:
        lines.append("## Unexercised (coverage gap - not counted)")
        lines.append("")
        for r in verdict["unexercised_rows"]:
            lines.append(f"- {r['mutation_id']} ({r['risk_tier']}) - {r['behavior']} "
                         f"({r['operator']}) - {r['reason']}")
        lines.append("")
    signal_count = sum(len(t[tier]["signals"]) for tier in TIER_ORDER)
    assessor_note = "signed comment required - signals fired" if signal_count else "none required - no signals fired"
    lines.append("## Sign-off (evidence pack)")
    lines.append("")
    lines.append("| Role | Name | Decision | Date |")
    lines.append("|---|---|---|---|")
    lines.append("| Reviewer of record | | | |")
    lines.append(f"| Independent Assessor | | {assessor_note} | |")
    lines.append("| Engineering owner | | | |")
    lines.append("")
    lines.append(
        "Attach: this file, the .json twin, the raw results.csv, and run logs/screenshots for every "
        "seeded mutant (lineage, not belief). Anyone with the same CSV and scorer version "
        "reproduces this verdict exactly."
    )
    lines.append("")
    return "\n".join(lines)

def render_extract_md(extract_result: dict[str, Any], input_name: str) -> str:
    """Lightweight markdown renderer for extract mode — no gate enforcement."""
    t = extract_result["tiers"]
    totals = extract_result["totals"]
    lines = []
    lines.append(f"# Extract - {input_name}")
    lines.append("")
    lines.append(
        f"verdictgate v{SCORER_VERSION} · deterministic: same input → same verdict · "
        "extract mode: no gate enforcement, no exit-code gating"
    )
    lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.append("| Rows | Seeded | Caught | Observed-only | Survived | Unexercised | Equivalent |")
    lines.append("|---|---|---|---|---|---|---|")
    lines.append(
        f"| {totals['rows']} | {totals['seeded']} | {totals['caught']} | "
        f"{totals['observed_only']} | {totals['survived']} | {totals['unexercised']} | "
        f"{totals['equivalent']} |"
    )
    lines.append("")
    lines.append("## Per-tier rows")
    lines.append("")
    for tier in TIER_ORDER:
        d = t[tier]
        lines.append(f"### {tier} {d['label']}")
        lines.append("")
        lines.append(f"Scope: {d['scope']}")
        lines.append("")
        lines.append("| Rows | Seeded | Caught | Observed-only | Survived | Unexercised | Equivalent |")
        lines.append("|---|---|---|---|---|---|---|")
        lines.append(
            f"| {len(d['rows'])} | {d['seeded']} | {d['caught']} | {d['observed_only']} | "
            f"{d['survived']} | {d['unexercised']} | {d['equivalent']} |"
        )
        lines.append("")
        if d["rows"]:
            lines.append("| Mutation ID | Behavior | Operator | Expected | Suite result | Verdict | Decision |")
            lines.append("|---|---|---|---|---|---|---|")
            for r in d["rows"]:
                lines.append(
                    f"| {r['mutation_id']} | {r['behavior']} | {r['operator']} | "
                    f"{r['expected']} | {r['suite_result']} | {r['verdict']} | "
                    f"{r['decision'] or '-'} |"
                )
        lines.append("")
    lines.append("## Evidence pack notes")
    lines.append("")
    lines.append("- This extract contains per-row verdicts only; no gate rules are applied.")
    lines.append("- Use `verdictgate verdict` for full gate enforcement with exit codes.")
    lines.append("- Same CSV + same scorer version reproduces this extract exactly.")
    lines.append("")
    return "\n".join(lines)

# ---- from src/importers/builtin.py ----
"""Built-in (v1) importers: OrangePro dynamic proof and Stryker JSON.

Extracted verbatim from verdictgate.py (2026-11-28, behaviour-preserving split).
The pinned v2 importers live in src/importers/v2/ and are a separate line.
"""

STRIKER_SUPPORTED_SCHEMA = "1.0"

STRIKER_STATUS_MAP = {
    "Killed": ("Y", "fail"),
    "Timeout": ("Y", "fail"),
    "Survived": ("Y", "pass"),
    "NoCoverage": ("Y", "unexercised"),
}

STRIKER_EXCLUDE_DEFAULT = "Pending,Ignored,RuntimeError"

def import_opro(args: argparse.Namespace) -> int:
    import hashlib
    srcdir = Path(args.srcdir) if args.srcdir else None
    if srcdir is None or not srcdir.is_dir():
        print("verdictgate: import error: --from <dir> is required for opro", file=sys.stderr)
        return 2
    graph_path = srcdir / "graph.json"
    report_path = srcdir / "report-data.json"
    proof_path = srcdir / "proof-attempts.json"
    for pth in (graph_path, report_path, proof_path):
        if not pth.is_file():
            print(f"verdictgate: import error: missing artifact {pth.name} in {srcdir}", file=sys.stderr)
            return 2
    try:
        graph = json.loads(graph_path.read_text(encoding="utf-8"))
        report_data = json.loads(report_path.read_text(encoding="utf-8"))
        proof = json.loads(proof_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"verdictgate: import error: cannot read artifact: {exc}", file=sys.stderr)
        return 2
    if not isinstance(graph, dict) or not isinstance(report_data, dict) or not isinstance(proof, dict):
        print("verdictgate: import error: artifacts must be JSON objects", file=sys.stderr)
        return 2

    if str(proof.get("schema_version", "")) != "orangepro.proof_attempts.v2":
        print(f"verdictgate: import error: unsupported proof schema "
              f"{proof.get('schema_version')!r} (supported: orangepro.proof_attempts.v2)", file=sys.stderr)
        return 2
    ai = proof.get("artifact_identity") or {}
    if not isinstance(ai, dict):
        print("verdictgate: import error: proof artifact_identity missing", file=sys.stderr)
        return 2
    if graph.get("schema_version") != ai.get("graph_schema_version"):
        print(f"verdictgate: import error: graph schema {graph.get('schema_version')!r} != "
              f"artifact_identity {ai.get('graph_schema_version')!r}", file=sys.stderr)
        return 2
    pf = ai.get("run_fingerprint")
    rd_run = report_data.get("run") or {}
    rd_fp = None
    for e in rd_run.get("fingerprints", []) or []:
        if e.get("k") == "Run":
            rd_fp = e.get("v")
    if pf is not None and rd_fp is not None:
        pf_norm = pf.split(":", 1)[-1] if ":" in pf else pf
        rd_norm = rd_fp.split(":", 1)[-1] if ":" in rd_fp else rd_fp
        # proof fingerprint is the full 64-hex sha256; report-data stores a truncated 16-hex prefix
        if not pf_norm.startswith(rd_norm):
            print("verdictgate: import error: run fingerprint mismatch between proof and report-data", file=sys.stderr)
            return 2
    if (ai.get("git_commit") is not None and (report_data.get("repo") or {}).get("commit") is not None
            and ai.get("git_commit") != report_data["repo"].get("commit")):
        print("verdictgate: import error: git_commit mismatch between proof and report-data", file=sys.stderr)
        return 2

    if args.no_coverage not in ("unexercised", "survived"):
        print("verdictgate: import error: --no-coverage must be unexercised or survived", file=sys.stderr)
        return 2
    try:
        requirements = parse_requirements(args.requirements)
    except InputError as exc:
        print(f"verdictgate: import error: {exc}", file=sys.stderr)
        return 2
    alias = None
    if args.behavior_alias:
        try:
            alias = parse_behavior_alias(args.behavior_alias)
        except InputError as exc:
            print(f"verdictgate: import error: {exc}", file=sys.stderr)
            return 2

    attempts = proof.get("attempts") or []
    skipped = proof.get("skipped") or []
    if not isinstance(attempts, list) or not isinstance(skipped, list):
        print("verdictgate: import error: attempts/skipped must be arrays", file=sys.stderr)
        return 2
    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for a in attempts:
        if not isinstance(a, dict):
            print("verdictgate: import error: malformed attempt record", file=sys.stderr)
            return 2
        sym = (a.get("target_symbol") or "").strip()
        cls = (a.get("classification") or "").strip()
        status = (a.get("mutant_status") or "").strip()
        if not sym or not cls or not status:
            print("verdictgate: import error: attempt missing target_symbol/classification/mutant_status", file=sys.stderr)
            return 2
        key = (cls, status)
        if key not in OPRO_STATUS_MAP and not (args.allow_provisional_statuses and key in OPRO_PROVISIONAL):
            print(f"verdictgate: import error: unobserved status combo {cls!r}/{status!r} "
                  f"(mutant {sym}); pass --allow-provisional-statuses to use the provisional mapping",
                  file=sys.stderr)
            return 2
        by_symbol.setdefault(sym, []).append(a)

    rows = []
    symbols_summary = []
    counts: dict[str, int] = {}
    excluded = []
    for sym in sorted(by_symbol):
        atts = by_symbol[sym]
        tests = sorted({(a.get("test_path") or "").strip() for a in atts if (a.get("test_path") or "").strip()})
        reasons = sorted({(a.get("reason") or "").strip() for a in atts if (a.get("reason") or "").strip()})
        has_proven = (args.allow_provisional_statuses
                      and any((a.get("classification") or "").strip() == "killing" for a in atts))
        has_runnable_nonkilling = (args.allow_provisional_statuses
                                  and any((a.get("classification") or "").strip() == "non_killing"
                                          and (a.get("mutant_status") or "").strip() not in ("unrunnable",)
                                          for a in atts))
        all_unrunnable = all((a.get("mutant_status") or "").strip() == "unrunnable" for a in atts)

        if has_proven:
            expected, result = "Y", "fail"
            verdict = "Caught"
            counts["killing"] = counts.get("killing", 0) + 1
        elif has_runnable_nonkilling:
            expected, result = "Y", "pass"
            verdict = "Survived"
            counts["non_killing_runnable"] = counts.get("non_killing_runnable", 0) + 1
        elif all_unrunnable:
            if args.no_coverage == "survived":
                expected, result = "Y", "pass"
                verdict = "Survived"
            else:
                expected, result = "Y", "unexercised"
                verdict = "Unexercised"
            counts["unrunnable"] = counts.get("unrunnable", 0) + 1
        else:
            expected, result = "N", "pass"
            verdict = "n/a"
            counts["excluded"] = counts.get("excluded", 0) + 1

        if alias is not None and sym not in alias:
            if args.unmapped == "skip":
                excluded.append({"target_symbol": sym, "reason": "unmapped (--unmapped skip)"})
                continue
            print(f"verdictgate: import error: symbol {sym} is not in the behavior alias map "
                  "(add it, or pass --unmapped skip)", file=sys.stderr)
            return 2

        behavior = alias.get(sym, sym) if alias else sym
        if behavior not in requirements:
            print(f"verdictgate: import error: behavior '{behavior}' (symbol {sym}) "
                  "matches no requirements.csv behavior_name (verbatim linkage rule)", file=sys.stderr)
            return 2
        tier = requirements[behavior]

        ordinal = sorted(by_symbol).index(sym) + 1
        rows.append({
            "mutation_id": f"P{ordinal}",
            "behavior": behavior,
            "operator": "opro:dynamic_proof",
            "risk_tier": tier,
            "expected": expected,
            "suite_result": result,
            "observed": "", "decision": "",
        })
        symbols_summary.append({
            "target_symbol": sym, "verdict": verdict, "attempts": len(atts),
            "tests": tests, "reasons": reasons,
        })

    for s in skipped:
        if not isinstance(s, dict):
            continue
        sym = (s.get("target_symbol") or "").strip()
        if not sym:
            continue
        if alias is not None and sym not in alias:
            if args.unmapped == "skip":
                excluded.append({"target_symbol": sym, "reason": "unmapped skipped entry"})
                continue
            print(f"verdictgate: import error: skipped symbol {sym} is not in the behavior alias map", file=sys.stderr)
            return 2
        if alias is not None and sym not in alias:
            if args.unmapped == "skip":
                excluded.append({"target_symbol": sym, "reason": "unmapped skipped entry"})
                continue
            print(f"verdictgate: import error: skipped symbol {sym} is not in the behavior alias map", file=sys.stderr)
            return 2
        behavior = alias.get(sym, sym) if alias else sym
        if behavior not in requirements:
            print(f"verdictgate: import error: behavior '{behavior}' (skipped symbol {sym}) "
                  "matches no requirements.csv behavior_name", file=sys.stderr)
            return 2
        tier = requirements[behavior]
        ordinal = (sorted(by_symbol).index(sym) + 1) if sym in by_symbol else (len(by_symbol) + len(excluded) + 1)
        rows.append({
            "mutation_id": f"P{ordinal}",
            "behavior": behavior, "operator": "opro:dynamic_proof",
            "risk_tier": tier, "expected": "N", "suite_result": "pass",
            "observed": "", "decision": "",
        })
        counts["skipped"] = counts.get("skipped", 0) + 1
        symbols_summary.append({"target_symbol": sym, "verdict": "n/a",
                                "attempts": 0, "tests": [], "reasons": ["skipped"]})
        excluded.append({"target_symbol": sym, "reason": "skipped (not attempted)"})

    if not rows and not excluded:
        print("verdictgate: import error: no rows to import", file=sys.stderr)
        return 2

    if args.no_coverage == "survived":
        unrunnable_rows = [r for r in rows if r["suite_result"] == "unexercised"]
        if unrunnable_rows:
            print("verdictgate: warning: --no-coverage survived maps unrunnable to Survived "
                  "(inflates survival rate; opt-in only)", file=sys.stderr)

    fw = ai.get("tool_version") or "unknown"
    proof_sha = hashlib.sha256(proof_path.read_bytes()).hexdigest()
    header = ["mutation_id", "behavior", "operator", "risk_tier", "expected", "suite_result", "observed", "decision"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=header, lineterminator="\n")
    buf.write("# import: framework=OrangePro\n")
    buf.write(f"# import: framework-version={fw}\n")
    buf.write("# import: schema-version=orangepro.proof_attempts.v2\n")
    buf.write(f"# import: report_sha256={proof_sha}\n")
    buf.write(f"# import: run-fingerprint={ai.get('run_fingerprint','')}\n")
    buf.write(f"# import: unrunnable={args.no_coverage}\n")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(buf.getvalue(), encoding="utf-8")

    provisional_used = bool(args.allow_provisional_statuses) and any(
        ((a.get("classification") or "").strip(), (a.get("mutant_status") or "").strip()) in OPRO_PROVISIONAL
        for a in attempts
    )
    summary = {
        "source": {"framework": "OrangePro", "tool_version": fw,
                   "proof_schema": "orangepro.proof_attempts.v2",
                   "graph_schema": graph.get("schema_version"),
                   "run_fingerprint": ai.get("run_fingerprint"),
                   "git_commit": ai.get("git_commit"),
                   "git_dirty": ai.get("git_dirty")},
        "counts": {"attempts": len(attempts), "symbols": len(by_symbol),
                   "skipped": len(skipped), "unmapped": 0,
                   "by_mutant_status": dict(sorted(counts.items()))},
        "aggregation": {"unit": "target_symbol",
                        "order": ["Caught", "Survived", "Unexercised", "excluded"]},
        "symbols": symbols_summary,
        "excluded": excluded,
        "unrunnable_policy": args.no_coverage,
        "provisional_statuses_used": provisional_used,
    }
    summary_path = out_path.with_name(out_path.stem + ".import.json")
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                            encoding="utf-8")

    print(f"imported {len(rows)} row(s) from {srcdir} -> {out_path}", file=sys.stderr)
    print(f"import summary: {summary_path}", file=sys.stderr)
    return 0

def import_stryker(args: argparse.Namespace) -> int:
    import hashlib
    report_path = Path(args.report)
    try:
        raw = report_path.read_bytes()
        report = json.loads(raw.decode("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"verdictgate: import error: cannot read report: {exc}", file=sys.stderr)
        return 2
    if not isinstance(report, dict):
        print("verdictgate: import error: report is not a JSON object", file=sys.stderr)
        return 2
    schema = str(report.get("schemaVersion", ""))
    if schema != STRIKER_SUPPORTED_SCHEMA:
        print(f"verdictgate: import error: unsupported Stryker schemaVersion {schema!r} "
              f"(supported: {STRIKER_SUPPORTED_SCHEMA})", file=sys.stderr)
        return 2
    files = report.get("files")
    if not isinstance(files, dict) or not files:
        print("verdictgate: import error: report has no files/mutants", file=sys.stderr)
        return 2

    if args.no_coverage not in ("unexercised", "survived"):
        print("verdictgate: import error: --no-coverage must be unexercised or survived", file=sys.stderr)
        return 2
    exclude = {s.strip() for s in args.exclude_status.split(",") if s.strip()}
    collide = exclude & set(STRIKER_STATUS_MAP)
    if collide:
        print(f"verdictgate: import error: --exclude-status cannot name mapped status(es): "
              f"{', '.join(sorted(collide))}", file=sys.stderr)
        return 2

    try:
        requirements = parse_requirements(args.requirements)
        behavior_map = parse_behavior_map(args.behavior_map)
    except InputError as exc:
        print(f"verdictgate: import error: {exc}", file=sys.stderr)
        return 2

    report_keys = set()
    for fk, fentry in files.items():
        if not isinstance(fentry, dict):
            print(f"verdictgate: import error: malformed file entry {fk!r}", file=sys.stderr)
            return 2
        for m in fentry.get("mutants") or []:
            if isinstance(m, dict):
                mid = str(m.get("id", "")).strip()
                if mid:
                    report_keys.add((fk.replace("\\", "/"), mid))
    for key in behavior_map:
        if key not in report_keys:
            print(f"verdictgate: import error: behavior map references mutant "
                  f"{key[0]}:{key[1]} not present in the report", file=sys.stderr)
            return 2

    framework = report.get("framework") or {}
    fw_name = framework.get("name") or "unknown"
    fw_version = framework.get("version") or "unknown"

    counts: dict[str, int] = {}
    excluded = []
    rows = []
    unmapped_count = 0
    for file_ordinal, fk in enumerate(sorted(files.keys()), start=1):
        fentry = files[fk]
        if not isinstance(fentry, dict):
            print(f"verdictgate: import error: malformed file entry {fk!r}", file=sys.stderr)
            return 2
        mutants = fentry.get("mutants") or []
        norm_fk = fk.replace("\\", "/")
        def _id_key(m: dict[str, Any]) -> tuple[int, str | int]:
            mid = m.get("id")
            if mid is None:
                return (1, "")
            try:
                return (0, int(mid))
            except (TypeError, ValueError):
                return (1, str(mid))
        for m in sorted(mutants, key=_id_key):
            mid = str(m.get("id", "")).strip()
            mutator = (m.get("mutatorName") or "").strip()
            status = (m.get("status") or "").strip()
            if not mid or not mutator or not status:
                print(f"verdictgate: import error: malformed mutant in {fk}: "
                      "id, mutatorName, status required", file=sys.stderr)
                return 2
            counts[status] = counts.get(status, 0) + 1
            behavior = behavior_map.get((norm_fk, mid))
            if behavior is None:
                if args.unmapped == "skip":
                    unmapped_count += 1
                    excluded.append({"file": norm_fk, "mutant_id": mid, "status": status,
                                     "reason": "unmapped (--unmapped skip)"})
                    continue
                print(f"verdictgate: import error: mutant {norm_fk}:{mid} is not in the behavior map "
                      "(add it, or pass --unmapped skip)", file=sys.stderr)
                return 2
            if behavior not in requirements:
                print(f"verdictgate: import error: behavior '{behavior}' (mutant {norm_fk}:{mid}) "
                      "matches no requirements.csv behavior_name (verbatim linkage rule)", file=sys.stderr)
                return 2
            tier = requirements[behavior]
            mutation_id = f"S{file_ordinal}-{mid}"
            if status in STRIKER_STATUS_MAP:
                expected, result = STRIKER_STATUS_MAP[status]
                if status == "NoCoverage" and args.no_coverage == "survived":
                    expected, result = "Y", "pass"
                rows.append({
                    "mutation_id": mutation_id, "behavior": behavior, "operator": mutator,
                    "risk_tier": tier, "expected": expected, "suite_result": result,
                    "observed": "", "decision": "",
                })
            elif status in exclude:
                # out of scope from scoring; still a row, so provenance survives to the verdict
                rows.append({
                    "mutation_id": mutation_id, "behavior": behavior, "operator": mutator,
                    "risk_tier": tier, "expected": "N", "suite_result": "pass",
                    "observed": "", "decision": "",
                })
                excluded.append({"file": norm_fk, "mutant_id": mid, "status": status,
                                 "reason": "excluded by status policy"})
            else:
                print(f"verdictgate: import error: unknown Stryker status {status!r} "
                      f"(mutant {norm_fk}:{mid}); add a mapping or an --exclude-status entry",
                      file=sys.stderr)
                return 2

    if not rows and not excluded:
        print("verdictgate: import error: no mutants to import", file=sys.stderr)
        return 2

    counts["unmapped"] = unmapped_count
    report_sha = hashlib.sha256(raw).hexdigest()

    if args.no_coverage == "survived":
        print("verdictgate: warning: --no-coverage survived maps NoCoverage to Survived "
              "(inflates survival rate; opt-in only)", file=sys.stderr)

    header = ["mutation_id", "behavior", "operator", "risk_tier", "expected",
              "suite_result", "observed", "decision"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=header, lineterminator="\n")
    buf.write(f"# import: framework={fw_name}\n")
    buf.write(f"# import: framework-version={fw_version}\n")
    buf.write(f"# import: schema-version={schema}\n")
    buf.write(f"# import: report_sha256={report_sha}\n")
    buf.write(f"# import: no-coverage={args.no_coverage}\n")
    writer.writeheader()
    for r in rows:
        writer.writerow(r)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(buf.getvalue(), encoding="utf-8")

    summary = {
        "source": {"framework": fw_name, "version": fw_version,
                   "schemaVersion": schema, "report_sha256": report_sha},
        "counts": dict(sorted(counts.items())),
        "excluded": excluded,
        "no_coverage_policy": args.no_coverage,
    }
    summary_path = out_path.with_name(out_path.stem + ".import.json")
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
                            encoding="utf-8")

    written = len(rows)
    print(f"imported {written} mutant(s) from {report_path.name} -> {out_path}", file=sys.stderr)
    print(f"import summary: {summary_path}", file=sys.stderr)
    return 0

# ---- from verdictgate.py ----
"""VerdictGate - Mutation Matrix Evaluator: per-risk-tier verdict calculator.

Static, deterministic, metadata-only. Reads recorded mutation results (CSV),
applies per-risk-tier gate rules (mirroring the per-risk-tier framework v0.3),
and emits an audit-ready evidence pack: <stem>.verdict.md + <stem>.verdict.json.

Same input -> byte-identical output. Every verdict is stamped with
SCORER_VERSION; any rule change must bump it and update the golden files
in examples/.

Exit codes: 0 = all exercised gates pass, 1 = any gate failed, 2 = input error.
Python stdlib only. MIT license.
"""

__all__ = [
    "E_REASON_MAX_LEN",
    "GATE_RULES",
    "InputError",
    "KNOWN_COLUMNS",
    "NOOP_TOKENS",
    "OPRO_PROVISIONAL",
    "OPRO_STATUS_MAP",
    "PROFILE_KNOWN_KEYS",
    "REQUIRED_COLUMNS",
    "SCHEMA_VERSION",
    "SCORER_VERSION",
    "STRIKER_EXCLUDE_DEFAULT",
    "STRIKER_STATUS_MAP",
    "STRIKER_SUPPORTED_SCHEMA",
    "TIER_LABELS",
    "TIER_ORDER",
    "TIER_SCOPE",
    "TierResult",
    "VALID_CATCH_BASIS",
    "VALID_DECISIONS",
    "VALID_E_BASIS",
    "VALID_EXPECTED",
    "VALID_PASS_BASIS",
    "VALID_RESULT",
    "build_verdict",
    "cross_check_tiers",
    "evaluate_jev",
    "import_opro",
    "import_stryker",
    "load_profile",
    "parse_behavior_alias",
    "parse_behavior_map",
    "parse_import_meta",
    "parse_requirements",
    "parse_rows",
    "pct",
    "render_extract_md",
    "render_md",
    "row_verdict",
]

def load_profile(name_or_path: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Return (profile_dict, sha256_hex, resolved_name) or (None, None, None) if no profile."""
    if not name_or_path:
        return None, None, None
    # resolve path
    p = Path(name_or_path)
    if not p.is_absolute() and ("/" in name_or_path or name_or_path.endswith(".json")):
        p = Path(name_or_path)
    if not p.exists():
        # NAME -> profiles/<name>.json, then profiles/vendors/<name>.json
        # (vendor registry; lesson from DoD-verification 2026-11-10: bare
        # vendor names resolved nothing though profiles/vendors/<name>.json
        # existed, so --profile orangepro was exit 2 while
        # --profile vendors/orangepro.json worked).
        base = Path(__file__).resolve().parent / "profiles"
        cand = name_or_path if name_or_path.endswith(".json") else name_or_path + ".json"
        for candidate in (base / cand, base / "vendors" / cand):
            if candidate.exists():
                p = candidate
                break
    if not p.exists():
        raise InputError(f"profile not found: {name_or_path}")
    try:
        raw = p.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InputError(f"profile parse error: {exc}") from exc
    if not isinstance(data, dict):
        raise InputError("profile must be a JSON object")
    unknown = set(data) - PROFILE_KNOWN_KEYS
    if unknown:
        raise InputError(f"profile: unknown keys {sorted(unknown)}")
    # validate ranges
    for key in ("score_target", "observed_budget_pct", "mass_e_pct", "mass_observed_pct"):
        if key in data and data[key] is not None:
            v = data[key]
            if not isinstance(v, dict):
                raise InputError(f"profile.{key} must be an object")
            for tier, val in v.items():
                if tier not in TIER_ORDER:
                    raise InputError(f"profile.{key}: unknown tier {tier}")
                if not isinstance(val, int) or isinstance(val, bool) or not (0 <= val <= 100):
                    raise InputError(f"profile.{key}.{tier} must be int 0..100")
    if "small_n_threshold" in data and data["small_n_threshold"] is not None:
        v = data["small_n_threshold"]
        if not isinstance(v, int) or isinstance(v, bool) or not (1 <= v <= 100):
            raise InputError("profile.small_n_threshold must be int 1..100")
    for key in ("b2_band_pct",):
        if key in data and data[key] is not None:
            v = data[key]
            if not isinstance(v, int) or isinstance(v, bool) or not (0 <= v <= 100):
                raise InputError(f"profile.{key} must be int 0..100")
    v = data.get("b2_small_n_max")
    if v is not None and (not isinstance(v, int) or isinstance(v, bool) or not (0 <= v <= 19)):
        raise InputError("profile.b2_small_n_max must be int 0..19")
    v = data.get("version")
    if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
        raise InputError("profile.version must be int")
    v = data.get("provisional")
    if v is not None and not isinstance(v, bool):
        raise InputError("profile.provisional must be bool")
    import hashlib
    sha = hashlib.sha256(raw).hexdigest()
    resolved_name = data.get("name") if isinstance(data.get("name"), str) else p.stem
    return data, sha, resolved_name

def apply_profile(
    profile: dict[str, Any] | None,
    rules_base: dict[str, dict[str, int | bool | None]],
) -> tuple[dict[str, dict[str, int | bool | None]], int | None, int | None]:
    """Return (rules_merged, profile_b2_band_default, profile_b2_small_n_default)."""
    import copy
    rules = copy.deepcopy(rules_base)
    if not profile:
        return rules, None, None
    # score_target / observed_budget_pct per tier
    for key, rule_key in (("score_target", "score_target"), ("observed_budget_pct", "observed_budget_pct")):
        if profile.get(key):
            for tier, val in profile[key].items():
                if tier in rules and rule_key in rules[tier]:
                    rules[tier][rule_key] = val
    # mass_e_pct / mass_observed_pct
    for key in ("mass_e_pct", "mass_observed_pct"):
        if profile.get(key):
            for tier, val in profile[key].items():
                if tier in rules and key in rules[tier]:
                    rules[tier][key] = val
    # small_n_threshold (B2)
    if profile.get("small_n_threshold") is not None:
        rules["B2"]["small_n_threshold"] = profile["small_n_threshold"]
    b2_band_default = profile.get("b2_band_pct", None)
    b2_small_n_default = profile.get("b2_small_n_max", None)
    return rules, b2_band_default, b2_small_n_default

def build_verdict(
    rows: list[dict[str, str]],
    b2_band_pct: int,
    b2_small_n_max: int,
    fail_on_unexercised: bool = False,
    rules: dict[str, dict[str, int | bool | None]] | None = None,
    profile_name: str | None = None,
    profile_sha: str | None = None,
    jev_decision: JevDecision | None = None,
) -> dict[str, Any]:
    if rules is None:
        rules = GATE_RULES
    enriched: list[dict[str, str]] = []
    for r in rows:
        e: dict[str, str] = dict(r)
        e["verdict"] = row_verdict(r)
        enriched.append(e)

    tiers: dict[str, TierResult] = {}
    any_fail: bool = False
    fix_first: list[str] = []
    for tier in TIER_ORDER:
        t_rows = [e for e in enriched if e["risk_tier"] == tier]
        seeded = [e for e in t_rows if e["verdict"] not in ("n/a", "Equivalent", "Unexercised")]
        unexercised = [e for e in t_rows if e["verdict"] == "Unexercised"]
        caught = [e for e in seeded if e["verdict"] == "Caught"]
        caught_loc = [e for e in seeded if e["verdict"] == "Caught-by-locator"]
        observed = [e for e in seeded if e["verdict"] == "Observed-only"]
        survivors = [e for e in seeded if e["verdict"] == "Survived"]
        surv_healed = [e for e in seeded if e["verdict"] == "Survived-healed"]
        masked = [e for e in seeded if e["verdict"] == "Masked"]
        d: TierResult = {
            "label": TIER_LABELS[tier],
            "scope": TIER_SCOPE[tier],
            "seeded": len(seeded),
            "caught": len(caught) + len(caught_loc),
            "caught_locator": len(caught_loc),
            "observed_only": len(observed),
            "survived": len(survivors) + len(surv_healed) + len(masked),
            "survived_healed": len(surv_healed),
            "masked": len(masked),
            "unexercised": len(unexercised),
            "equivalent": len([e for e in t_rows if e["verdict"] == "Equivalent"]),
            "mutation_score": pct(len(caught) + len(caught_loc), len(seeded)),
            "survival_rate": pct(len(survivors) + len(surv_healed) + len(masked), len(seeded)),
            "gate": None,
            "gate_detail": "",
            "signals": [],
            "jev_score": None,
            "jev_strict": None,
            "survivors": [
                {
                    "mutation_id": s["mutation_id"],
                    "behavior": s["behavior"],
                    "operator": s["operator"],
                    "decision": s["decision"] or None,
                }
                for s in survivors + surv_healed + masked
            ],
            "not_expected": [e["mutation_id"] for e in t_rows if e["verdict"] == "n/a"],
        }
        if d["unexercised"]:
            d["signals"].append(
                f"{d['unexercised']} mutant(s) never executed by the suite (no coverage) - "
                "coverage gap, review; excluded from the mutation-score denominator"
            )
        if d["caught_locator"]:
            d["signals"].append(
                f"{d['caught_locator']} catch(es) by locator resolution failure "
                "(Caught-by-locator): counted, but excluded from any assertion-strength statement"
            )
        if d["survived_healed"]:
            d["signals"].append(
                f"{d['survived_healed']} pass(es) reported after a locator repair (Survived-healed) - "
                "counted as survived; the behaviour itself was not re-verified"
            )
        if d["masked"]:
            d["signals"].append(
                f"{d['masked']} masked pass(es): the suite reported success while the mutant was "
                "present (pass_basis=masked). A masked pass IS a survivor - the mutant was present "
                "and the suite was green - so it counts in the survival rate and the tier's "
                "zero-tolerance applies"
            )
        if d["seeded"] == 0:
            d["gate"] = "NOT EXERCISED"
            d["gate_detail"] = "no executed seeded mutants (expected=Y) in this tier"
            if d["unexercised"]:
                d["gate_detail"] += f"; {d['unexercised']} unexercised"
            if fail_on_unexercised and tier in ("B0", "B1"):
                d["gate_detail"] += "; --fail-on-unexercised treats this as a release blocker"
                any_fail = True
                fix_first.append(
                    f"{tier} · NOT EXERCISED - no executed seeded mutants recorded; "
                    "--fail-on-unexercised treats this as a release blocker"
                )
        elif tier == "B3":
            d["gate"] = "TREND-ONLY"
            d["gate_detail"] = "never blocks; alerts on regression vs rolling-3-run baseline"
            if d["survived"]:
                d["signals"].append(
                    f"{d['survived']} survivor(s) recorded - trend-only alert; compare against the rolling-3-run baseline"
                )
            e3 = len([e for e in t_rows if e["verdict"] == "Equivalent"])
            if e3 or d["observed_only"]:
                d["signals"].append(
                    f"informational: {e3} equivalent + {d['observed_only']} observed-only in {tier} (trend-only tier)"
                )
        else:
            rule = rules[tier]
            ok = True
            if tier in ("B0", "B1"):
                if d["survived"] > 0:
                    ok = False
                    d["gate_detail"] = f"zero-tolerance violated: {d['survived']} survivor(s) in {tier}"
                else:
                    d["gate_detail"] = f"zero-tolerance held (survived 0 of {d['seeded']})"
                if rule["confirmatory_rerun"]:
                    d["signals"].append(
                        "B0 sign-off additionally requires a confirmatory re-run (two consecutive passing runs)"
                    )
                if d["mutation_score"] < cast(int, rule["score_target"]):
                    d["signals"].append(
                        f"mutation score {d['mutation_score']}% below target {cast(int, rule['score_target'])}% - mandatory signed Assessor comment"
                    )
                obs_rate = pct(d["observed_only"], d["seeded"])
                if d["survived"] == 0 and obs_rate > cast(int, rule["observed_budget_pct"]):
                    d["signals"].append(
                        f"observed-only {obs_rate}% exceeds budget {rule['observed_budget_pct']}% at survived=0 - signed comment required"
                    )
                equiv_here = [e for e in t_rows if e["verdict"] == "Equivalent"]
                if equiv_here:
                    d["signals"].append(
                        f"{len(equiv_here)} equivalent row(s) recorded in {tier} - review exclusions "
                        "(e_reason/e_basis), not counted in gates"
                    )
                if d["observed_only"]:
                    d["signals"].append(
                        f"{d['observed_only']} observed-only row(s) in {tier} - review observed_element "
                        "evidence (presence review, not budget)"
                    )
                # JevEval integration for B0/B1: deterministic strict-mode judge
                # (zero-tolerance via Noul questions, strict_mode=True).
                # Skipped when the decision packet carries no questions (dormant).
                if jev_decision is not None and jev_decision.questions and jev_decision.strict_mode:
                    jev_score, jev_pass = evaluate_jev(jev_decision)
                    if not jev_pass:
                        d["signals"].append(
                            f"JevEval judge (strict_mode=True) score {jev_score:.2f} - "
                            "judge did not pass all questions"
                        )
                    d["jev_score"] = jev_score
                    d["jev_strict"] = True
            elif tier == "B2":
                threshold = cast(int, rules["B2"]["small_n_threshold"])
                if d["seeded"] >= threshold:
                    if d["survived"] * 100 > b2_band_pct * d["seeded"]:
                        ok = False
                        d["gate_detail"] = (
                            f"band violated: {d['survived']} survivor(s) = {d['survival_rate']}% > {b2_band_pct}% of {d['seeded']} seeded"
                        )
                    else:
                        d["gate_detail"] = f"band held ({d['survival_rate']}% <= {b2_band_pct}%)"
                else:
                    if d["survived"] > b2_small_n_max:
                        ok = False
                        d["gate_detail"] = (
                            f"small-N floor violated: {d['survived']} survivor(s) > max {b2_small_n_max} at N={d['seeded']} (< {threshold})"
                        )
                    else:
                        d["gate_detail"] = f"small-N floor held (max {b2_small_n_max} at N={d['seeded']} < {threshold})"
                missing_decision = [s for s in survivors if not s["decision"]]
                # Declared B2 rule (mirrors README + framework v0.3): every recorded
                # survivor carries an enumerated decision (open/dismissed/fixed).
                # Boundary-locked in selfcheck (b2a-b2f matrix).
                if missing_decision:
                    ok = False
                    ids = ", ".join(s["mutation_id"] for s in missing_decision)
                    d["gate_detail"] += f"; survivor(s) without recorded decision: {ids}"
                if any(s["decision"] == "dismissed" for s in survivors):
                    d["signals"].append(
                        "B2 survivor(s) dismissed without fix - mandatory signed Assessor comment "
                        "confirming dismissal rationale is documented outside this CSV"
                    )
                e_count = len([e for e in t_rows if e["verdict"] == "Equivalent"])
                e_rate = pct(e_count, d["seeded"] + e_count)
                if e_rate > cast(int, rule["mass_e_pct"]):
                    d["signals"].append(
                        f"mass-equivalent {e_rate}% of originally-recorded mutants ({e_count} of "
                        f"{d['seeded'] + e_count}) marked E in {tier} - mandatory signed Assessor comment, "
                        "review e_reason/e_basis distribution"
                    )
                obs_rate_all = pct(d["observed_only"], d["seeded"])
                if obs_rate_all > cast(int, rule["mass_observed_pct"]):
                    d["signals"].append(
                        f"mass-observed {obs_rate_all}% of seeded mutants in {tier} rely on observed-only "
                        f"evidence ({d['observed_only']} of {d['seeded']}) - review observed_element "
                        "distribution for genuine passive coverage vs blanket-flagging"
                    )
                if d["mutation_score"] < cast(int, rules["B2"]["score_target"]):
                    d["signals"].append(
                        f"mutation score {d['mutation_score']}% below target {rules['B2']['score_target']}% - mandatory signed Assessor comment"
                    )
                # JevEval integration for B2: deterministic judge score overrides/augments mutation score.
                # Skipped when the decision packet carries no questions (dormant).
                if jev_decision is not None and jev_decision.questions:
                    jev_score, jev_pass = evaluate_jev(jev_decision)
                    if not jev_pass:
                        d["signals"].append(
                            f"JevEval judge (strict_mode={jev_decision.strict_mode}) score "
                            f"{jev_score:.2f} - judge did not pass all questions"
                        )
                    d["jev_score"] = jev_score
                    d["jev_strict"] = jev_decision.strict_mode
            d["gate"] = "PASS" if ok else "FAIL"
            if not ok:
                any_fail = True
        if fail_on_unexercised and tier in ("B0", "B1") and d["unexercised"] and d["seeded"] > 0:
            any_fail = True
            fix_first.append(
                f"{tier} · {d['unexercised']} unexercised mutant(s) - "
                "--fail-on-unexercised treats coverage gaps as release blockers"
            )
        tiers[tier] = d

    for tier in TIER_ORDER:
        for s in tiers[tier]["survivors"]:
            dec = s["decision"] or "NO RECORDED DECISION"
            fix_first.append(
                f"{tier} · {s['mutation_id']} · {s['behavior']} ({s['operator']}) - SURVIVED, decision: {dec}"
            )

    not_expected_rows = [
        {"mutation_id": e["mutation_id"], "risk_tier": e["risk_tier"], "reason": "expected=N"}
        for e in enriched
        if e["verdict"] == "n/a"
    ]

    equivalent_rows = [
        {"mutation_id": e["mutation_id"], "risk_tier": e["risk_tier"],
         "reason": "expected=E (no observable behavior change)",
         "e_basis": e["e_basis"], "e_reason": e["e_reason"]}
        for e in enriched
        if e["verdict"] == "Equivalent"
    ]

    observed_rows = [
        {"mutation_id": e["mutation_id"], "risk_tier": e["risk_tier"],
         "observed_element": e["observed_element"], "observed_by": e["observed_by"],
         "observed_run_ref": e["observed_run_ref"],
         "context": "observed-only" if e["verdict"] == "Observed-only" else "on-caught-row"}
        for e in enriched
        if e["observed"] and e["verdict"] in ("Observed-only", "Caught")
    ]

    unexercised_rows = [
        {"mutation_id": e["mutation_id"], "behavior": e["behavior"],
         "operator": e["operator"], "risk_tier": e["risk_tier"],
         "reason": "no coverage: never executed by any test"}
        for e in enriched
        if e["verdict"] == "Unexercised"
    ]

    totals = {
        "rows": len(enriched),
        "seeded": sum(tiers[t]["seeded"] for t in TIER_ORDER),
        "caught": sum(tiers[t]["caught"] for t in TIER_ORDER),
        "observed_only": sum(tiers[t]["observed_only"] for t in TIER_ORDER),
        "survived": sum(tiers[t]["survived"] for t in TIER_ORDER),
        "unexercised": sum(tiers[t]["unexercised"] for t in TIER_ORDER),
        "equivalent": sum(tiers[t]["equivalent"] for t in TIER_ORDER),
    }

    verdict = {
        "scorer_version": SCORER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "deterministic": True,
        "profile": {"name": profile_name, "sha256": profile_sha},
        "b2_band_pct": b2_band_pct,
        "b2_small_n_max": b2_small_n_max,
        "totals": totals,
        "note": "gates and scores are per-tier by design; no global percentage is computed",
        "tiers": tiers,
        "fix_first": fix_first,
        "not_expected_rows": not_expected_rows,
        "equivalent_rows": equivalent_rows,
        "observed_rows": observed_rows,
        "unexercised_rows": unexercised_rows,
        "unexercised_policy_applied": fail_on_unexercised,
        "gate_summary": "FAIL" if any_fail else "PASS",
        "exit_code": 1 if any_fail else 0,
    }
    return verdict

def extract_cmd(args: argparse.Namespace) -> int:
    """Extract verdict/evidence pack from CSV without gate enforcement.

    Use-case: CI artifact generation, PR comment payload.
    Depends on parse_rows (shared with `verdict` subcommand).
    Uses plain dicts (no pydantic dependency) to keep verdictgate.py
    stdlib-only.
    """
    try:
        rows = parse_rows(args.results)
    except InputError as exc:
        print(f"verdictgate: input error: {exc}", file=sys.stderr)
        return 2

    # Enrich rows with verdicts (no gate enforcement)
    enriched = []
    for r in rows:
        e = dict(r)
        e["verdict"] = row_verdict(r)
        enriched.append(e)

    totals = {
        "rows": len(enriched),
        "seeded": sum(1 for e in enriched if e["verdict"] not in ("n/a", "Equivalent", "Unexercised")),
        "caught": sum(1 for e in enriched if e["verdict"] == "Caught"),
        "observed_only": sum(1 for e in enriched if e["verdict"] == "Observed-only"),
        "survived": sum(1 for e in enriched if e["verdict"] == "Survived"),
        "unexercised": sum(1 for e in enriched if e["verdict"] == "Unexercised"),
        "equivalent": sum(1 for e in enriched if e["verdict"] == "Equivalent"),
    }

    tiers: dict[str, dict[str, Any]] = {}
    for tier in TIER_ORDER:
        t_rows = [e for e in enriched if e["risk_tier"] == tier]
        tiers[tier] = {
            "label": TIER_LABELS[tier],
            "scope": TIER_SCOPE[tier],
            "rows": t_rows,
            "seeded": len([e for e in t_rows if e["verdict"] not in ("n/a", "Equivalent", "Unexercised")]),
            "caught": len([e for e in t_rows if e["verdict"] == "Caught"]),
            "observed_only": len([e for e in t_rows if e["verdict"] == "Observed-only"]),
            "survived": len([e for e in t_rows if e["verdict"] == "Survived"]),
            "unexercised": len([e for e in t_rows if e["verdict"] == "Unexercised"]),
            "equivalent": len([e for e in t_rows if e["verdict"] == "Equivalent"]),
            "not_expected": [e["mutation_id"] for e in t_rows if e["verdict"] == "n/a"],
        }

    extract_result = {
        "scorer_version": SCORER_VERSION,
        "deterministic": True,
        "mode": "extract",
        "totals": totals,
        "tiers": tiers,
        "rows": enriched,
    }

    json_text = json.dumps(extract_result, indent=2, ensure_ascii=False) + "\n"
    md_text = render_extract_md(extract_result, Path(args.results).name)

    if args.json:
        print(json_text, end="")
        return 0
    if args.md:
        print(md_text, end="")
        return 0

    output_path = Path(args.output) if args.output else None
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json_text, encoding="utf-8")
        print(
            f"verdictgate: extracted {len(rows)} row(s) -> {output_path}",
            file=sys.stderr,
        )
    else:
        out_dir = Path(args.out_dir) if args.out_dir else Path(args.results).parent
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(args.results).stem
        md_path = out_dir / f"{stem}.extract.md"
        json_path = out_dir / f"{stem}.extract.json"
        md_path.write_text(md_text, encoding="utf-8")
        json_path.write_text(json_text, encoding="utf-8")
        print(
            f"verdictgate: extracted {len(rows)} row(s) -> "
            f"{md_path} + {json_path}",
            file=sys.stderr,
        )
    return 0

def lint_cmd(args: argparse.Namespace) -> int:
    """Lint a mutation matrix template for consistency with GATE_RULES.

    Checks: required columns, column types, tier consistency with GATE_RULES
    (B0/B1 zero-tolerance, B2 band, B3 trend-only).
    Exit codes: 0 = valid, 1 = validation errors, 2 = input error.
    """
    try:
        text = Path(args.template).read_text(encoding="utf-8-sig")
    except OSError as exc:
        print(f"verdictgate: input error: cannot read {args.template}: {exc}", file=sys.stderr)
        return 2

    text_lower = text.lower()
    lines = text.splitlines()
    errors: list[str] = []

    # Find markdown tables (lines starting with '|')
    table_lines: list[list[str]] = []
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            table_lines.append(cells)

    if not table_lines:
        print(f"verdictgate: lint: no markdown tables found in {args.template}", file=sys.stderr)
        return 2

    # Check that at least one table has a mutation_id-like column
    header_found = False
    for cells in table_lines:
        if cells and cells[0].lower().replace(" ", "_") in ("mutation_id",):
            header_found = True
            break

    if not header_found:
        errors.append("no table with 'mutation_id' / 'Mutation ID' header column found")

    # GATE_RULES consistency check — search entire file text, not just tables
    # B0/B1: zero-tolerance (survived_tolerance=0)
    if "zero-tolerance" not in text_lower and "zero tolerance" not in text_lower:
        errors.append("template does not mention B0/B1 zero-tolerance rule")

    # B2: band-based (small_n_threshold, b2_band_pct)
    if "band" not in text_lower and "small.n" not in text_lower and "small_n" not in text_lower:
        errors.append("template does not mention B2 band rule")

    # B3: trend-only
    if "trend" not in text_lower:
        errors.append("template does not mention B3 trend-only rule")

    # Check that table cells use valid tier values (if risk_tier column exists)
    for cells in table_lines:
        if cells and cells[0].lower().replace(" ", "_") == "risk_tier":
            for cell in cells[1:]:
                tier_val = cell.strip()
                if tier_val and tier_val not in TIER_ORDER:
                    errors.append(
                        f"invalid risk_tier '{tier_val}' — must be one of "
                        f"{', '.join(TIER_ORDER)}"
                    )
            break

    if errors:
        print(f"verdictgate: lint: {args.template} — {len(errors)} error(s)")
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(f"verdictgate: lint: {args.template} — PASS")
    return 0

def main() -> int:
    ap = argparse.ArgumentParser(
        prog="verdictgate",
        description="Mutation Matrix Evaluator: per-risk-tier verdict calculator (static, deterministic).",
    )
    subparsers = ap.add_subparsers(dest="command", help="subcommands")

    # Main verdict command (default)
    verdict_parser = subparsers.add_parser("verdict", help="Run verdict on mutation results CSV")
    verdict_parser.add_argument("results", help="recorded mutation results CSV")
    verdict_parser.add_argument("--out-dir", default=None, help="output directory (default: alongside the input)")
    verdict_parser.add_argument("--b2-band-pct", type=int, default=None, help="B2 survived band in percent at N>=20 (default: 5 or profile)")
    verdict_parser.add_argument("--b2-small-n-max", type=int, default=None, help="B2 max survivors below the small-N threshold (default: 1 or profile)")
    verdict_parser.add_argument("--fail-on-unexercised", action="store_true",
                                help="treat unexercised B0/B1 tiers as release blockers (default: off)")
    verdict_parser.add_argument("--requirements", default=None, metavar="REQUIREMENTS_CSV",
                                help="cross-check behavior tiers against requirements.csv (tier-laundering guard; default: off, tiers unverified)")
    verdict_parser.add_argument("--profile", default=None, metavar="NAME_OR_PATH",
                                help="named threshold bundle (profiles/<name>.json) or path to a custom profile JSON")
    verdict_parser.add_argument("--run-started-at", default=None, metavar="ISO8601",
                                help="time the run started; enables the n_decided_at <= run time check on held rows (default: off, stamped)")
    verdict_parser.add_argument("--strict-scope", action="store_true",
                                help="refuse to run without --requirements, and without --run-started-at when held (N) rows are present (default: off, stamped)")
    verdict_parser.add_argument("--json", action="store_true", help="print verdict JSON to stdout, write no files")
    verdict_parser.add_argument("--md", action="store_true", help="print verdict markdown to stdout, write no files")

    # RMT subcommand
    rmt_parser = subparsers.add_parser("rmt", help="RMT-lite mutation generation")
    rmt_parser.add_argument("input", help="input test file or directory")
    rmt_parser.add_argument("--tier", default="B2", choices=["B0", "B1", "B2", "B3"], help="risk tier for mutation depth (B3 yields no mutants by design: trend-only tier, nothing seeded)")
    rmt_parser.add_argument("--format", choices=["json", "summary", "csv"], default="summary", help="output format (stdout)")
    rmt_parser.add_argument("--exclude", default="node_modules", help="comma-separated directories to exclude from recursive scan")

    extract_parser = subparsers.add_parser("extract", help="Extract verdict/evidence pack from CSV without gate enforcement")
    extract_parser.add_argument("results", help="recorded mutation results CSV")
    extract_parser.add_argument("--out-dir", default=None, help="output directory (default: alongside the input)")
    extract_parser.add_argument("--output", default=None, help="output file path (default: write to out-dir twin files)")
    extract_parser.add_argument("--json", action="store_true", help="print verdict JSON to stdout, write no files")
    extract_parser.add_argument("--md", action="store_true", help="print verdict markdown to stdout, write no files")

    lint_parser = subparsers.add_parser("lint", help="Lint a mutation matrix template for consistency with GATE_RULES")
    lint_parser.add_argument("template", help="template markdown file to lint")

    import_parser = subparsers.add_parser("import", help="Import a vendor mutation report into results.csv")
    import_parser.add_argument("format", choices=["stryker", "opro"], help="report format")
    import_parser.add_argument("report", nargs="?", help="report JSON path (Stryker only)")
    import_parser.add_argument("--behavior-map", default=None, metavar="MAP.csv",
                               help="mutant_id -> behavior_name map (Stryker only)")
    import_parser.add_argument("--from", dest="srcdir", metavar="DIR",
                               help="directory holding graph.json/report-data.json/proof-attempts.json (opro only)")
    import_parser.add_argument("--behavior-alias", default=None, metavar="MAP.csv",
                               help="target_symbol -> behavior_name map (optional; opro only)")
    import_parser.add_argument("--allow-provisional-statuses", action="store_true",
                               help="enable the provisional Caught/Survived mapping (spec-only; default off)")
    import_parser.add_argument("--requirements", required=True, metavar="REQUIREMENTS_CSV",
                               help="behavior_name -> risk_tier sidecar (required; verbatim linkage)")
    import_parser.add_argument("--out", required=True, metavar="RESULTS.csv", help="output results CSV")
    import_parser.add_argument("--unmapped", choices=["error", "skip"], default="error",
                               help="policy for mutants absent from the map (default: error)")
    import_parser.add_argument("--no-coverage", choices=["unexercised", "survived"], default="unexercised",
                               help="NoCoverage mapping (default: unexercised; survived is opt-in)")
    import_parser.add_argument("--exclude-status", default=STRIKER_EXCLUDE_DEFAULT,
                               help=f"comma-separated statuses mapped to expected=N (default: {STRIKER_EXCLUDE_DEFAULT})")

    # Backward-compat shim (pre-subcommand CLI, broke in 08b158b): a bare
    # `verdictgate.py results.csv ...` must still route to `verdict`.
    # argparse rejects an unknown subcommand at parse time, so the old
    # post-parse default never fires — insert before parsing instead.
    if (
        len(sys.argv) > 1
        and sys.argv[1] not in ("verdict", "rmt", "import", "extract", "lint", "-h", "--help")
        and not sys.argv[1].startswith("-")
    ):
        sys.argv.insert(1, "verdict")

    args = ap.parse_args()

    if not hasattr(args, 'command') or args.command is None:
        # No-arg invocation: default to verdict (then fails on missing results).
        args.command = "verdict"

    if args.command == "extract":
        return extract_cmd(args)
    if args.command == "lint":
        return lint_cmd(args)
    if args.command == "verdict":
        # load profile (if any)
        try:
            profile, profile_sha, profile_name = load_profile(args.profile)
        except InputError as exc:
            print(f"verdictgate: input error: {exc}", file=sys.stderr)
            return 2
        rules, prof_band_default, prof_small_default = apply_profile(profile, GATE_RULES)

        # JevEval integration: create default JevDecision (strict_mode=True for B0/B1,
        # strict_mode=False for B2/B3 will be set per-tier inside build_verdict via the
        # passed decision). Default here is strict_mode=True; build_verdict adjusts.
        jev_decision = JevDecision(questions=(), strict_mode=True)

        # resolve b2_band_pct with precedence CLI > profile > default
        if args.b2_band_pct is None:
            args.b2_band_pct = prof_band_default if prof_band_default is not None else 5
        if args.b2_small_n_max is None:
            args.b2_small_n_max = prof_small_default if prof_small_default is not None else 1

        if not 0 <= args.b2_band_pct <= 100:
            ap.error("--b2-band-pct must be 0..100")
        small_n_cap = cast(int, rules["B2"]["small_n_threshold"]) - 1
        if not 0 <= args.b2_small_n_max <= small_n_cap:
            ap.error(f"--b2-small-n-max must be 0..{small_n_cap} (at the small-N threshold the floor is vacuous)")

        try:
            rows = parse_rows(args.results)
            has_n = any(row.get("expected") == "N" for row in rows)
            if args.strict_scope and not args.requirements:
                raise InputError(
                    "strict scope needs --requirements: scope truth lives in requirements.csv, not in the CSV"
                )
            if args.strict_scope and has_n and not args.run_started_at:
                raise InputError(
                    "strict scope needs --run-started-at when held (N) rows are present: "
                    "an n_decided_at that is never checked against the run is just a field"
                )
            if args.requirements:
                cross_check_tiers(rows, parse_requirements(args.requirements))
            n_times_checked = check_n_decision_times(rows, args.run_started_at)
        except InputError as exc:
            print(f"verdictgate: input error: {exc}", file=sys.stderr)
            return 2

        verdict = build_verdict(rows, args.b2_band_pct, args.b2_small_n_max, args.fail_on_unexercised,
                               rules=rules, profile_name=profile_name, profile_sha=profile_sha,
                               jev_decision=jev_decision)
        verdict["requirements_checked"] = bool(args.requirements)
        verdict["strict_scope"] = bool(args.strict_scope)
        if any(row.get("expected") == "N" for row in rows):
            verdict["n_timestamps_checked"] = n_times_checked
        import_meta = parse_import_meta(args.results)
        if import_meta:
            verdict["import"] = import_meta
        input_name = Path(args.results).name
        md_text = render_md(verdict, input_name)
        json_text = json.dumps(verdict, indent=2, ensure_ascii=False) + "\n"

        if args.json:
            print(json_text, end="")
            return cast(int, verdict["exit_code"])
        if args.md:
            print(md_text, end="")
            return cast(int, verdict["exit_code"])

        out_dir = Path(args.out_dir) if args.out_dir else Path(args.results).parent
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(args.results).stem
        (out_dir / f"{stem}.verdict.md").write_text(md_text, encoding="utf-8")
        (out_dir / f"{stem}.verdict.json").write_text(json_text, encoding="utf-8")

        summary = " · ".join(f"{tier} {verdict['tiers'][tier]['gate']}" for tier in TIER_ORDER)
        print(f"{summary} - {verdict['gate_summary']} (exit {verdict['exit_code']})", file=sys.stderr)
        print(f"evidence pack: {out_dir / (stem + '.verdict.md')}", file=sys.stderr)
        return cast(int, verdict["exit_code"])

    # RMT subcommand (single implementation lives in rmt.py — see PRECONDITION in AGENTS.md)
    elif args.command == "rmt":
        from rmt import run_rmt
        return run_rmt(args)

    elif args.command == "import":
        if args.format == "stryker":
            return import_stryker(args)
        if args.format == "opro":
            return import_opro(args)
        ap.error(f"Unknown import format: {args.format}")
    else:
        ap.error(f"Unknown command: {args.command}")

if __name__ == "__main__":
    sys.exit(main())

if __name__ == "__main__":
    sys.exit(main())
