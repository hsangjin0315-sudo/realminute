"""Supported spoken languages and the persisted, order-independent selection."""

LANGUAGE_NAMES = {
    "ko": "Korean", "mn": "Mongolian (Cyrillic script)", "uz": "Uzbek",
    "en": "English", "ru": "Russian", "kk": "Kazakh", "ky": "Kyrgyz",
    "tg": "Tajik", "zh": "Chinese", "ja": "Japanese", "vi": "Vietnamese",
    "th": "Thai", "id": "Indonesian", "lo": "Lao", "km": "Khmer",
    "tr": "Turkish", "ar": "Arabic", "es": "Spanish", "fr": "French",
    "de": "German",
}


def clean_meeting_language(value: object) -> str | None:
    """Validate API input; canonicalize combinations without losing languages."""
    if value is None or value == "":
        return "ko"
    if not isinstance(value, str) or len(value) > 100:
        return None
    codes = {part.strip() for part in value.strip().lower().replace(",", "-").replace("+", "-").split("-")}
    if not codes or not codes.issubset(LANGUAGE_NAMES):
        return None
    return "-".join(code for code in LANGUAGE_NAMES if code in codes)


def normalize_meeting_language(value: object) -> str:
    """Keep the historical Korean default for absent or invalid saved values."""
    return clean_meeting_language(value) or "ko"
