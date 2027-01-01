"""Auto-reply loop shield and bot automation settings defaults."""

from __future__ import annotations

from typing import Any

AUTOMATION_SETTINGS_KEY = "bot_automation_settings"

DEFAULT_AUTOMATION_SETTINGS: dict[str, Any] = {
    "legacy_cam_bot_enabled": False,
    "coexistence_auto_takeover": True,
    "auto_reply_shield_enabled": True,
    "instant_reply_threshold_seconds": 3,
    "max_auto_replies_per_contact_per_hour": 6,
    "custom_auto_reply_phrases": [],
    "default_reopen_template_id": None,
    "default_reopen_template_parameters": [],
}

DEFAULT_AUTO_REPLY_PHRASES: tuple[str, ...] = (
    "thank you for contacting",
    "thanks for reaching out",
    "thank you for messaging",
    "thanks for messaging",
    "currently unavailable",
    "out of office",
    "away message",
    "auto-reply",
    "auto reply",
    "automated message",
    "automated reply",
    "automated response",
    "we will get back to you",
    "we'll get back to you",
    "our team will get back to you",
    "outside business hours",
    "office hours are",
    "we are currently closed",
    "not available right now",
    "unavailable right now",
    "currently away",
    "leave a message",
    "this is an automated",
    "will reply as soon as possible",
)


def _normalize_text(value: str) -> str:
    cleaned = str(value or "").replace("\u2019", "'").replace("\u2018", "'")
    return " ".join(cleaned.casefold().split())


def detect_automated_reply(
    text: str,
    *,
    message_type: str,
    seconds_since_last_outbound: float | None,
    settings_cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    """Detect likely third-party WhatsApp auto-responders to prevent bot reply loops."""
    cfg = settings_cfg if isinstance(settings_cfg, dict) else DEFAULT_AUTOMATION_SETTINGS
    if not cfg.get("auto_reply_shield_enabled", True):
        return False, None

    # Never suppress deliberate human button or list selections.
    if str(message_type or "").strip().lower() in {"button", "interactive"}:
        return False, None

    raw_text = str(text or "")
    normalized = _normalize_text(raw_text)
    if normalized:
        custom_phrases = cfg.get("custom_auto_reply_phrases") or []
        phrases: list[tuple[str, str]] = [
            (phrase, _normalize_text(phrase)) for phrase in DEFAULT_AUTO_REPLY_PHRASES
        ]
        for custom in custom_phrases:
            raw_phrase = str(custom or "").strip()
            norm_phrase = _normalize_text(raw_phrase)
            if norm_phrase:
                phrases.append((raw_phrase, norm_phrase))

        for original_phrase, norm_phrase in phrases:
            if norm_phrase and norm_phrase in normalized:
                return True, f"matched_phrase:{original_phrase}"

    if seconds_since_last_outbound is not None:
        try:
            threshold = float(cfg.get("instant_reply_threshold_seconds", 3))
        except (TypeError, ValueError):
            threshold = 3.0
        if (
            threshold > 0
            and -2.0 <= seconds_since_last_outbound <= threshold
            and len(raw_text.strip()) >= 15
        ):
            return True, f"instant_reply_{round(max(0.0, seconds_since_last_outbound), 1)}s"

    return False, None
