import json

from django import template

register = template.Library()


@register.filter
def to_json(value):
    """Render a JSON-serializable value as pretty-printed JSON text."""
    try:
        return json.dumps(value, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)


@register.filter
def mins2(value):
    """Minutes with exactly 2 decimals (int/float from JSON is normalized)."""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return str(value)


@register.filter
def secs1(value):
    """Seconds with exactly 1 decimal (v2 ROI agent/tool/wait fields)."""
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return str(value)


@register.filter
def is_negative(value):
    """True when the value is a negative number — the sign-aware rendering
    hook for time-saved values (warning semantics, never success color).
    Non-numeric or missing values are not negative."""
    try:
        return float(value) < 0
    except (TypeError, ValueError):
        return False


@register.filter
def is_number(value):
    """True when the value is a real number — the ROI template's missing-key
    guard (sentinel-ops-v9, m26). Django resolves a missing dict key to the
    empty string (string_if_invalid), and '' passes ``is not None`` — this
    filter is the guard that separates missing/null from a real value while
    still rendering 0 as a number (0.0 is a measurement; '' is not). bool
    is excluded: Python's bool subclasses int, and a JSON true is never a
    measurement. Numeric STRINGS are not numbers here — the ROI wire carries
    JSON numbers only (Sentinel's RoiReport dump), and treating "30" as a
    value would re-open the blank-cell class the guard exists to close."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@register.filter
def pct(value):
    """Render a 0.0-1.0 confidence as a percentage, e.g. 0.92 -> '92.0'."""
    try:
        return f"{float(value) * 100:.1f}"
    except (TypeError, ValueError):
        return ""


@register.filter
def conf_class(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "confidence-low"
    if v >= 0.8:
        return "confidence-high"
    if v >= 0.5:
        return "confidence-medium"
    return "confidence-low"


# approval-expiry-settlement D4/D5 — the non-executed outcomes tell the
# lifecycle story on the card INSTEAD of a savings headline. The savings
# number keeps its formula (audit trail intact); the presentation suppresses
# the headline so no phantom minutes are celebrated.
OUTCOME_LABELS = {
    "expired": "approval expired \u2014 not executed",
    "rejected": "rejected \u2014 not executed",
    "manual_review": "manual review \u2014 not executed",
    "not_executed": "not executed",
}


@register.filter
def outcome_label(value):
    """The outcome's card wording. An unknown outcome renders its raw value
    — a future lifecycle is never a blank cell. A MISSING outcome never
    reaches this filter: the template's legacy branch (no outcome key ==
    executed, D4's legacy rule) owns the headline instead."""
    return OUTCOME_LABELS.get(value, value)
