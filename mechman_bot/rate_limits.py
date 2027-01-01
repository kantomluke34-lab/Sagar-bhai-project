"""Official Meta WhatsApp Cloud API rate-limit policy constants and helpers.

Reference: Meta WhatsApp Cloud API Documentation (v26.0 / 2025-2026)
- Throughput: 80 MPS default (20 MPS coexistence; auto-upgrade to 1,000 MPS). Error 130429 / 131057.
- Pair rate limit: 1 message every 6 seconds per (sender, recipient) pair. Error 131056.
- Portfolio messaging limits (24h rolling unique business-initiated recipients):
  TIER_250 (250), TIER_2K (2,000), TIER_10K (10,000), TIER_100K (100,000), TIER_UNLIMITED.
- Per-user marketing frequency cap: Error 131049 (and 131066); cool down >= 24h per user.
- WABA Graph API management rate limit: Error 80007.
"""

from __future__ import annotations

from typing import Any

RATE_LIMIT_SETTINGS_KEY = "waba_rate_limits"

META_MIN_PAIR_GAP_SECONDS = 6.0
META_DEFAULT_MPS = 80
META_COEXISTENCE_MPS = 20
META_UPGRADED_MPS = 1000

MARKETING_CAP_CODES = frozenset({131049, 131066})
TRANSIENT_UPGRADE_CODES = frozenset({131057})

META_PORTFOLIO_TIER_LIMITS: dict[str, int | None] = {
    "TIER_50": 50,
    "TIER_250": 250,
    "TIER_1K": 1_000,
    "TIER_2K": 2_000,
    "TIER_10K": 10_000,
    "TIER_100K": 100_000,
    "TIER_UNLIMITED": None,
}

DEFAULT_RATE_LIMIT_SETTINGS: dict[str, Any] = {
    "auto_sync_portfolio_tier": True,
    "detected_portfolio_tier": None,
    "portfolio_tier_safety_pct": 90,
    "manual_24h_recipient_cap": 0,
    "sender_gap_seconds": 1.0,
    "pair_gap_seconds": META_MIN_PAIR_GAP_SECONDS,
    "campaign_delay_seconds": 10.0,
    "max_messages_per_minute": 30,
    "marketing_cap_cooldown_hours": 24,
    "enforce_cap_on_all_templates": True,
}


def normalize_portfolio_tier(raw: str | None) -> str | None:
    if not raw:
        return None
    normalized = str(raw).strip().upper()
    if normalized in META_PORTFOLIO_TIER_LIMITS:
        return normalized
    if normalized == "UNLIMITED":
        return "TIER_UNLIMITED"
    return None


def tier_raw_limit(tier: str | None) -> int | None:
    normalized = normalize_portfolio_tier(tier)
    if not normalized:
        return None
    return META_PORTFOLIO_TIER_LIMITS.get(normalized)


def effective_24h_recipient_cap(
    config: dict[str, Any], *, env_fallback_cap: int = 0
) -> tuple[int, str]:
    """Return (effective_cap, source_label) where 0 means unlimited/disabled."""
    manual = int(config.get("manual_24h_recipient_cap") or 0)
    if manual > 0:
        return manual, "manual_override"

    if config.get("auto_sync_portfolio_tier", True):
        tier = normalize_portfolio_tier(config.get("detected_portfolio_tier"))
        if tier == "TIER_UNLIMITED":
            if env_fallback_cap > 0:
                return env_fallback_cap, "env_fallback"
            return 0, "meta_tier_unlimited"
        raw = tier_raw_limit(tier)
        if raw is not None:
            safety_pct = max(50, min(100, int(config.get("portfolio_tier_safety_pct") or 90)))
            safe_cap = max(1, int(raw * safety_pct / 100))
            return safe_cap, f"meta_{tier.lower()}_{safety_pct}pct"

    if env_fallback_cap > 0:
        return env_fallback_cap, "env_fallback"
    return 0, "unconfigured"


META_COEXISTENCE_SAFE_MPM = META_COEXISTENCE_MPS * 50  # 1,000/min safe ceiling under 20 MPS
META_COEXISTENCE_MIN_SENDER_GAP = 1.0 / float(META_COEXISTENCE_MPS)


def effective_max_messages_per_minute(
    config: dict[str, Any], *, connection_mode: str | None = None
) -> int:
    """Return effective max messages/minute, clamped below 20 MPS for Coexistence numbers."""
    configured = int(config.get("max_messages_per_minute") or 0)
    if str(connection_mode or "").lower() == "coexistence":
        if configured <= 0:
            return META_COEXISTENCE_SAFE_MPM
        return min(configured, META_COEXISTENCE_SAFE_MPM)
    return configured


def effective_sender_gap(
    config: dict[str, Any], *, connection_mode: str | None = None
) -> float:
    """Compute minimum gap between consecutive outbound sends on this phone number."""
    is_coexistence = str(connection_mode or "").lower() == "coexistence"
    min_gap = META_COEXISTENCE_MIN_SENDER_GAP if is_coexistence else 0.05
    configured_gap = max(min_gap, float(config.get("sender_gap_seconds") or 1.0))
    max_per_min = effective_max_messages_per_minute(config, connection_mode=connection_mode)
    if max_per_min > 0:
        burst_gap = 60.0 / float(max_per_min)
        return max(configured_gap, burst_gap, min_gap)
    return configured_gap


def effective_pair_gap(config: dict[str, Any]) -> float:
    """Meta enforces a minimum 6-second pair rate limit (error 131056)."""
    return max(META_MIN_PAIR_GAP_SECONDS, float(config.get("pair_gap_seconds") or META_MIN_PAIR_GAP_SECONDS))


def effective_campaign_delay(config: dict[str, Any], requested_delay: float | None = None) -> float:
    floor = max(META_MIN_PAIR_GAP_SECONDS, float(config.get("campaign_delay_seconds") or 10.0))
    if requested_delay is None:
        return floor
    return max(floor, float(requested_delay))
