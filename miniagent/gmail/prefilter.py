"""The regex prefilter: what is skipped before any model call.

Two kinds of mail are noise for triage:

* one-time codes (2FA, password resets, login codes) — never logged, never
  stored, never sent to the model,
* ads and bulk marketing — ignored.

Both checks are deliberately conservative. A missed skip costs one model call;
a wrong skip can hide a real deadline. For the code check the matched digits
are never returned, only the reason.
"""

from __future__ import annotations

import re

__all__ = ["skip_reason", "is_otp", "is_ad"]

_OTP_SUBJECT = re.compile(
    r"\b(?:otp|password reset|security code|verification code|"
    r"one[- ]time (?:code|password|pin)|login code|sign[- ]in code|"
    r"verify your (?:email|account|identity)|passcode)\b",
    re.IGNORECASE,
)
_OTP_BODY = re.compile(
    r"(?:\b(?:code|otp|pin|passcode|password)\b[^.\n]{0,40}?\b\d{4,8}\b|"
    r"\b\d{4,8}\b[^.\n]{0,40}?\b(?:is your|as your)\b[^.\n]{0,20}?"
    r"\b(?:code|otp|pin|passcode|verification code)\b|"
    r"\b(?:enter|use|type)\b[^.\n]{0,30}?\b\d{4,8}\b[^.\n]{0,30}?"
    r"\b(?:to|for)\b[^.\n]{0,20}?\b(?:verify|confirm|sign in|log in)\b)",
    re.IGNORECASE,
)

_TRANSACTIONAL = re.compile(
    r"\b(?:order|receipt|invoice|payment|paid|booking|reservation|"
    r"appointment|confirm(?:ation|ed)?|shipped|shipping|delivery|deliver|"
    r"due|deadline|rsvp|invitation|invite|bill|statement|refund|ticket|"
    r"schedule|enroll|enrol|registration|sign[- ]?up|field trip|"
    r"permission|birthday)\b",
    re.IGNORECASE,
)
_PROMO = re.compile(
    r"\b(?:sale|save \d+%?|\d+% off|deal|offer|discount|coupon|promo|"
    r"limited time|shop now|buy now|clearance|deal of the day|"
    r"free shipping)\b",
    re.IGNORECASE,
)


def is_otp(subject: str, body: str) -> bool:
    """Does this look like a one-time code message?"""
    if _OTP_SUBJECT.search(subject or ""):
        return True
    return bool(_OTP_BODY.search(body or ""))


def is_ad(subject: str, body: str, headers: dict[str, str] | None = None) -> bool:
    """Bulk mail with promo signals and nothing transactional in it."""
    head = headers or {}
    bulk = bool(
        head.get("list-unsubscribe")
        or head.get("list-id")
        or str(head.get("precedence") or "").strip().lower()
        in {"bulk", "list", "junk"}
    )
    if not bulk:
        return False
    haystack = f"{subject or ''}\n{body or ''}"
    if _TRANSACTIONAL.search(haystack):
        return False
    return bool(_PROMO.search(haystack))


def skip_reason(subject: str, body: str,
                headers: dict[str, str] | None = None) -> str | None:
    """`\"otp\"`, `\"ad\"`, or `None` to send it to triage."""
    if is_otp(subject, body):
        return "otp"
    if is_ad(subject, body, headers):
        return "ad"
    return None
