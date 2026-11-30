"""Ingestion-time content protection: PII masking and malware signatures.

Two independent concerns live here because both run over the extracted text or
raw bytes before anything is embedded or stored:

* :func:`redact_pii` masks common PII with an equal-length mask so chunk offsets
  (and therefore citations) stay valid.
* :func:`contains_malware_signature` rejects known test payloads that a magic-
  byte check alone would not catch.
"""
from __future__ import annotations

import re

# The EICAR test string: harmless, and universally used to prove a scanner runs.
EICAR_SIGNATURE = (
    b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
)

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Order matters: cards before phone numbers so digit runs are attributed once.
    ("credit_card", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("phone", re.compile(r"(?<!\d)(?:\+?\d{1,3}[ .-]?)?(?:\(\d{2,4}\)[ .-]?)?\d{3,4}[ .-]?\d{3,4}(?!\d)")),
)


def redact_pii(text: str) -> tuple[str, int]:
    """Mask PII in ``text`` without changing its length.

    Returns the masked text and the number of matches. Length preservation is
    deliberate: chunk ``char_start``/``char_end`` and citation spans are computed
    against the returned text, so callers need no remapping.
    """
    if not text:
        return text, 0
    masked = text
    matches = 0
    for _label, pattern in _PII_PATTERNS:
        def _mask(match: re.Match[str]) -> str:
            return "*" * (match.end() - match.start())

        masked, count = pattern.subn(_mask, masked)
        matches += count
    return masked, matches


def contains_malware_signature(data: bytes) -> bool:
    """True when ``data`` contains a known malicious test payload."""
    return EICAR_SIGNATURE in data
