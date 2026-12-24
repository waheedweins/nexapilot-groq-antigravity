"""Output guardrails and PII redaction for NexaPilot AI responses."""

import re
from typing import Any

from app.logging_config import get_logger

logger = get_logger(__name__)

# Regular expression patterns for PII and sensitive information
PII_PATTERNS: dict[str, re.Pattern[str]] = {
    # Email addresses
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    # Phone numbers (Pakistani local/intl mobile, E.164 with '+', or formatted groups)
    "phone": re.compile(
        r"(?<!\w)(?:\+92|0)3\d{2}[-\s]?\d{7}\b"
        r"|(?<!\w)\+[1-9]\d{6,14}\b"
        r"|(?<!\w)\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"
    ),
    # Credit Card candidates (verified via Luhn check before redacting)
    "credit_card": re.compile(r"\b(?:\d[ -]?){13,16}\b"),
    # IPv4 addresses (valid 0-255 octets only)
    "ip_address": re.compile(
        r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}"
        r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
    ),
    # Secrets / Tokens / API Keys (OpenAI, Groq, Tavily, GitHub, AWS, Bearer tokens)
    "api_key": re.compile(
        r"\b(?:"
        r"sk-(?:proj-)?[a-zA-Z0-9_-]{20,}"
        r"|gsk_[a-zA-Z0-9]{20,}"
        r"|tvly-[a-zA-Z0-9_-]{20,}"
        r"|gh[pousr]_[a-zA-Z0-9]{36}"
        r"|AKIA[0-9A-Z]{16}"
        r"|bearer\s+[a-zA-Z0-9_.-]+"
        r")\b",
        re.IGNORECASE,
    ),
    # Database & broker URIs (including SQLAlchemy +driver suffixes like postgresql+asyncpg://)
    "db_uri": re.compile(
        r"\b(?:postgres(?:ql)?(?:\+\w+)?|mysql(?:\+\w+)?|mongodb(?:\+srv)?|"
        r"rediss?|amqps?|sqlite(?:\+\w+)?):\/\/[^\s]+",
        re.IGNORECASE,
    ),
}


def _is_valid_luhn(candidate: str) -> bool:
    """Returns True if the digits in candidate pass the Luhn checksum."""
    digits = [int(ch) for ch in candidate if ch.isdigit()]
    if not (13 <= len(digits) <= 19):
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, digit in enumerate(digits):
        if idx % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        checksum += digit
    return checksum % 10 == 0


def sanitize_agent_output(text: str, mask_char: str = "[REDACTED]") -> str:
    """Scans agent-generated text for PII, API keys, and sensitive data,
    redacting matches before returning to the client.
    """
    if not isinstance(text, str):
        return text

    sanitized_text = text
    detected_violations: list[str] = []

    for pii_type, pattern in PII_PATTERNS.items():
        if pii_type == "credit_card":
            matched_cc = False

            def _replace_cc(match: re.Match[str], _mask: str = mask_char) -> str:
                nonlocal matched_cc
                if _is_valid_luhn(match.group(0)):
                    matched_cc = True
                    return f"<CREDIT_CARD_{_mask}>"
                return match.group(0)

            sanitized_text = pattern.sub(_replace_cc, sanitized_text)
            if matched_cc:
                detected_violations.append(pii_type)
            continue

        if pattern.search(sanitized_text):
            detected_violations.append(pii_type)
            sanitized_text = pattern.sub(f"<{pii_type.upper()}_{mask_char}>", sanitized_text)

    if detected_violations:
        logger.warning(
            "sensitive_data_redacted_in_output",
            violations=detected_violations,
        )

    return sanitized_text


def walk_and_sanitize(data: Any) -> Any:
    """Recursively traverses dictionaries, lists, tuples, or strings in the
    response payload and sanitizes any text fields.
    """
    if isinstance(data, str):
        return sanitize_agent_output(data)
    if isinstance(data, dict):
        return {k: walk_and_sanitize(v) for k, v in data.items()}
    if isinstance(data, list):
        return [walk_and_sanitize(item) for item in data]
    if isinstance(data, tuple):
        return tuple(walk_and_sanitize(item) for item in data)
    return data
