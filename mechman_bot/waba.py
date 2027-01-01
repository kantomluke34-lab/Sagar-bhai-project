"""Official Meta WhatsApp Cloud API client."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .rate_limits import (
    MARKETING_CAP_CODES,
    TRANSIENT_UPGRADE_CODES,
    effective_24h_recipient_cap,
    effective_campaign_delay,
    effective_pair_gap,
    effective_sender_gap,
    normalize_portfolio_tier,
)
from .send_pacing import SendPacing

LOGGER = logging.getLogger(__name__)
SENDER_THROTTLE_CODES = frozenset({4, 17, 32, 613, 80007, 80008, 130429, 131048, 131057})
CAMPAIGN_MIN_SEND_DELAY = 10
CAMPAIGN_RETRY_SEND_DELAY = CAMPAIGN_MIN_SEND_DELAY
CAMPAIGN_PACING_WAIT = 25
INTERACTIVE_PACING_WAIT = 8
SEND_REQUEST_TIMEOUT = 40


class WABAError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        http_status: int | None = None,
        outcome_unknown: bool = False,
        retry_after: int = 0,
        cooldown_active: bool = False,
        pacing_active: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.http_status = http_status
        self.outcome_unknown = outcome_unknown
        self.retry_after = retry_after
        self.cooldown_active = cooldown_active
        self.pacing_active = pacing_active

    @property
    def is_throttle(self) -> bool:
        return not self.pacing_active and self.code not in {131026, 131049, 131050, 131056, 131066} and (
            self.http_status == 429 or self.code in SENDER_THROTTLE_CODES
        )


def _retry_after_seconds(value: str) -> int:
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            return max(0, int((deadline - datetime.now(UTC)).total_seconds()) + 1)
        except (ValueError, TypeError, OverflowError):
            return 0


def _response_error(response: httpx.Response, prefix: str = "Meta API") -> WABAError:
    try:
        error = response.json().get("error", {})
    except (ValueError, AttributeError):
        error = {}
    details = error.get("error_data", {}).get("details")
    message = (
        details or error.get("message") or f"Request failed with status {response.status_code}"
    )
    return WABAError(
        f"{prefix} {response.status_code}: {message}",
        code=error.get("code"),
        subcode=error.get("error_subcode"),
        http_status=response.status_code,
        outcome_unknown=response.status_code >= 500,
        retry_after=_retry_after_seconds(response.headers.get("Retry-After", "")),
    )


class WABAClient:
    def __init__(self, settings: Settings, *, pacing: SendPacing | None = None) -> None:
        self.settings = settings
        self.base_url = f"https://graph.facebook.com/{settings.meta_api_version}"
        self._pacing = pacing
        self._on_throttle: Callable[[str, int], Awaitable[None]] | None = None
        self._is_throttled: Callable[[], Awaitable[bool]] | None = None
        self._rate_limit_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self._on_tier_detected: Callable[[str], Awaitable[None]] | None = None
        self._rate_limit_cache: tuple[float, dict[str, Any]] | None = None
        self._connection_provider: Callable[[], Awaitable[dict[str, Any] | None]] | None = None
        self._connection_cache: tuple[float, dict[str, Any] | None] | None = None
        self._client: httpx.AsyncClient | None = None

    def set_connection_provider(
        self, provider: Callable[[], Awaitable[dict[str, Any] | None]]
    ) -> None:
        self._connection_provider = provider
        self._connection_cache = None

    def invalidate_connection_cache(self) -> None:
        self._connection_cache = None

    async def _resolve_connection(self) -> dict[str, Any]:
        """Resolve active WABA credentials from encrypted DB connection or .env fallback."""
        db_conn: dict[str, Any] | None = None
        if self._connection_provider is not None:
            now = asyncio.get_running_loop().time()
            if self._connection_cache and now - self._connection_cache[0] < 10.0:
                db_conn = self._connection_cache[1]
            else:
                try:
                    db_conn = await self._connection_provider()
                except Exception:
                    LOGGER.exception("Could not read active WABA connection from database")
                    db_conn = self._connection_cache[1] if self._connection_cache else None
                self._connection_cache = (now, db_conn)
        if db_conn is not None:
            is_live = db_conn.get("status") not in {"disconnected", "offboarded"}
            return {
                "access_token": str(db_conn["access_token"]) if is_live and db_conn.get("access_token") else "",
                "waba_id": str(db_conn.get("waba_id") or self.settings.meta_waba_id),
                "phone_number_id": str(
                    db_conn.get("phone_number_id") or self.settings.meta_phone_number_id
                ),
                "business_id": str(db_conn.get("business_id") or self.settings.meta_business_id),
                "connection_mode": str(db_conn.get("connection_mode") or "coexistence"),
                "source": "database",
            }
        return {
            "access_token": self.settings.meta_access_token,
            "waba_id": self.settings.meta_waba_id,
            "phone_number_id": self.settings.meta_phone_number_id,
            "business_id": self.settings.meta_business_id,
            "connection_mode": "cloud_api_only",
            "source": "env",
        }

    async def active_connection_info(self) -> dict[str, Any]:
        """Return non-secret active connection identity."""
        resolved = await self._resolve_connection()
        return {
            "configured": bool(resolved["access_token"] and resolved["phone_number_id"]),
            "waba_id": resolved["waba_id"],
            "phone_number_id": resolved["phone_number_id"],
            "business_id": resolved["business_id"],
            "connection_mode": resolved["connection_mode"],
            "source": resolved["source"],
        }

    def set_rate_limit_hooks(
        self,
        provider: Callable[[], Awaitable[dict[str, Any]]],
        on_tier_detected: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._rate_limit_provider = provider
        self._on_tier_detected = on_tier_detected
        self._rate_limit_cache = None

    def invalidate_rate_limit_cache(self) -> None:
        self._rate_limit_cache = None

    async def _rate_limit_config(self) -> dict[str, Any] | None:
        if self._rate_limit_provider is None:
            return None
        now = asyncio.get_running_loop().time()
        if self._rate_limit_cache and now - self._rate_limit_cache[0] < 15.0:
            return self._rate_limit_cache[1]
        try:
            config = await self._rate_limit_provider()
        except Exception:
            LOGGER.exception("Could not read dynamic WhatsApp rate-limit configuration")
            return self._rate_limit_cache[1] if self._rate_limit_cache else None
        self._rate_limit_cache = (now, config)
        return config

    def _http_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def set_throttle_hooks(
        self,
        on_throttle: Callable[[str, int], Awaitable[None]],
        is_throttled: Callable[[], Awaitable[bool]],
    ) -> None:
        self._on_throttle = on_throttle
        self._is_throttled = is_throttled

    async def _ensure_sender_ready(self) -> None:
        if self._is_throttled and await self._is_throttled():
            raise WABAError(
                "Meta temporarily limited this sender. Try again after the cooldown.",
                http_status=429,
                cooldown_active=True,
            )

    async def _wait_for_send_slot(
        self,
        phone: str,
        campaign_delay: float | None,
        *,
        business_initiated: bool = False,
        is_marketing: bool = False,
        rate_config: dict[str, Any] | None = None,
        connection_mode: str | None = None,
    ) -> str | None:
        if self._pacing is None:
            await self._ensure_sender_ready()
            return None
        loop = asyncio.get_running_loop()
        wait_budget = CAMPAIGN_PACING_WAIT if campaign_delay is not None else INTERACTIVE_PACING_WAIT
        deadline = loop.time() + wait_budget
        reserve_kwargs: dict[str, Any] = {}
        if rate_config is not None:
            cap_limit, _ = effective_24h_recipient_cap(
                rate_config, env_fallback_cap=self.settings.campaign_rolling_recipient_limit
            )
            enforce_all = bool(rate_config.get("enforce_cap_on_all_templates", True))
            reserve_kwargs = {
                "business_initiated": business_initiated and enforce_all,
                "is_marketing": is_marketing,
                "sender_gap_seconds": effective_sender_gap(
                    rate_config, connection_mode=connection_mode
                ),
                "pair_gap_seconds": effective_pair_gap(rate_config),
                "recipient_limit_override": cap_limit,
            }
        elif (business_initiated and campaign_delay is None) or is_marketing:
            reserve_kwargs = {
                "business_initiated": business_initiated,
                "is_marketing": is_marketing,
            }
        while True:
            await self._ensure_sender_ready()
            wait_seconds, token, budget_blocked = await self._pacing.reserve(
                phone, campaign_delay, **reserve_kwargs
            )
            if budget_blocked:
                detail = (
                    "This recipient recently hit Meta's marketing frequency cap (131049) and is cooling down."
                    if is_marketing and campaign_delay is None and not business_initiated
                    else "The local campaign recipient cap or recipient marketing cooldown is active. This send will wait."
                )
                raise WABAError(
                    detail,
                    http_status=429,
                    pacing_active=True,
                    retry_after=max(1, int(wait_seconds) + 1),
                )
            if not wait_seconds:
                return token
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise WABAError(
                    "WhatsApp send is waiting for a safe sending slot.",
                    http_status=429,
                    pacing_active=True,
                    retry_after=max(1, int(wait_seconds) + 1),
                )
            await asyncio.sleep(min(wait_seconds, remaining, 1.0))

    async def _send_message(
        self,
        phone: str,
        payload: dict[str, Any],
        *,
        campaign_delay: float | None = None,
        before_send: Callable[[], Awaitable[bool]] | None = None,
        business_initiated: bool = False,
        is_marketing: bool = False,
    ) -> str | None:
        conn = await self._resolve_connection()
        if not conn["access_token"]:
            raise WABAError("META_ACCESS_TOKEN is not configured")
        rate_config = await self._rate_limit_config()
        if campaign_delay is not None:
            campaign_delay = (
                effective_campaign_delay(rate_config, campaign_delay)
                if rate_config is not None
                else max(CAMPAIGN_MIN_SEND_DELAY, campaign_delay)
            )
        try:
            async with asyncio.timeout(
                CAMPAIGN_PACING_WAIT + 5 if campaign_delay is not None else INTERACTIVE_PACING_WAIT + 5
            ):
                lease = await self._wait_for_send_slot(
                    phone,
                    campaign_delay,
                    business_initiated=business_initiated,
                    is_marketing=is_marketing,
                    rate_config=rate_config,
                    connection_mode=conn["connection_mode"],
                )
        except TimeoutError as exc:
            raise WABAError(
                "WhatsApp send is waiting for a safe sending slot.",
                http_status=429,
                pacing_active=True,
                retry_after=1,
            ) from exc
        submitted = False
        try:
            try:
                async with asyncio.timeout(10):
                    await self._ensure_sender_ready()
                    if before_send is not None and not await before_send():
                        return None
                    if (
                        self._pacing is not None
                        and lease is not None
                        and not await self._pacing.begin_campaign_attempt(lease, phone)
                    ):
                        raise WABAError(
                            "WhatsApp could not finish reserving this send.",
                            http_status=429,
                            pacing_active=True,
                            retry_after=1,
                        )
            except TimeoutError as exc:
                raise WABAError(
                    "WhatsApp could not finish reserving this send.",
                    http_status=429,
                    pacing_active=True,
                    retry_after=1,
                ) from exc
            try:
                async with asyncio.timeout(SEND_REQUEST_TIMEOUT):
                    submitted = True
                    response = await self._post(
                        f"{conn['phone_number_id']}/messages",
                        payload,
                        access_token=conn["access_token"],
                    )
            except TimeoutError as exc:
                raise WABAError("Meta send timed out", outcome_unknown=True) from exc
            except WABAError as exc:
                if exc.code == 131056:
                    try:
                        async with asyncio.timeout(5):
                            await self.record_pair_throttle(phone, exc.retry_after)
                    except Exception:
                        LOGGER.exception("Could not persist the recipient-specific WhatsApp cooldown")
                elif exc.code in MARKETING_CAP_CODES:
                    try:
                        async with asyncio.timeout(5):
                            cooldown_hours = int((rate_config or {}).get("marketing_cap_cooldown_hours") or 24)
                            await self.record_marketing_cap(phone, cooldown_hours=cooldown_hours)
                    except Exception:
                        LOGGER.exception("Could not persist recipient marketing frequency cap cooldown")
                raise
            return str(response.get("messages", [{}])[0].get("id", ""))
        finally:
            if self._pacing is not None and lease is not None and campaign_delay is not None:
                try:
                    async with asyncio.timeout(5):
                        await self._pacing.finish_campaign(lease, campaign_delay if submitted else 0)
                except Exception:
                    LOGGER.exception("Could not release the WhatsApp campaign pacing lease")

    async def record_pair_throttle(
        self, phone: str, retry_after: int = 0, *, occurred_at: datetime | None = None
    ) -> None:
        if self._pacing is not None:
            await self._pacing.defer_recipient(phone, retry_after, occurred_at=occurred_at)

    async def record_marketing_cap(
        self, phone: str, cooldown_hours: int = 24, *, occurred_at: datetime | None = None
    ) -> None:
        if self._pacing is not None and hasattr(self._pacing, "defer_recipient_marketing"):
            await self._pacing.defer_recipient_marketing(
                phone, cooldown_hours=cooldown_hours, occurred_at=occurred_at
            )

    @property
    def configured(self) -> bool:
        return self.settings.waba_configured

    def validate_signature(
        self,
        body: bytes,
        signature: str | None,
        *,
        col_signature: str | None = None,
    ) -> bool:
        if self.settings.meta_app_secret and signature and signature.startswith("sha256="):
            expected = hmac.new(
                self.settings.meta_app_secret.encode(), body, hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(signature.removeprefix("sha256="), expected):
                return True
        if (
            self.settings.col_hub_webhook_secret
            and col_signature
            and col_signature.startswith("sha256=")
        ):
            expected_col = hmac.new(
                self.settings.col_hub_webhook_secret.encode(), body, hashlib.sha256
            ).hexdigest()
            if hmac.compare_digest(col_signature.removeprefix("sha256="), expected_col):
                return True
        return False

    async def exchange_embedded_signup_code(self, code: str) -> str:
        """Exchange an Embedded Signup OAuth code for a per-client Business Token."""
        app_id = self.settings.meta_tech_provider_app_id or self.settings.meta_app_id
        if not app_id or not self.settings.meta_app_secret:
            raise WABAError("Tech Provider App ID and App Secret must be configured on the server")
        try:
            client = self._http_client()
            response = await client.post(
                f"{self.base_url}/oauth/access_token",
                data={
                    "client_id": app_id,
                    "client_secret": self.settings.meta_app_secret,
                    "code": code.strip(),
                },
            )
        except httpx.RequestError as exc:
            raise WABAError("Could not reach Meta OAuth token endpoint") from exc
        if response.is_error:
            raise _response_error(response, prefix="Meta OAuth")
        token = str(response.json().get("access_token") or "").strip()
        if not token:
            raise WABAError("Meta OAuth response did not include an access_token")
        return token

    async def subscribe_waba_app(self, waba_id: str, access_token: str) -> dict[str, Any]:
        """Subscribe the Tech Provider app to receive webhooks for an onboarded WABA."""
        return await self._post(f"{waba_id}/subscribed_apps", {}, access_token=access_token)

    async def trigger_coexistence_sync(
        self, phone_number_id: str, sync_type: str, access_token: str | None = None
    ) -> dict[str, Any]:
        """Trigger Meta Coexistence smb_app_data sync ('smb_app_state_sync' or 'history')."""
        if sync_type not in {"smb_app_state_sync", "history"}:
            raise ValueError("sync_type must be 'smb_app_state_sync' or 'history'")
        return await self._post(
            f"{phone_number_id}/smb_app_data",
            {"messaging_product": "whatsapp", "sync_type": sync_type},
            access_token=access_token,
        )

    async def _post(
        self, path: str, payload: dict[str, Any], *, access_token: str | None = None
    ) -> dict[str, Any]:
        token = access_token or (await self._resolve_connection())["access_token"]
        if not token:
            raise WABAError("META_ACCESS_TOKEN is not configured")
        try:
            client = self._http_client()
            response = await client.post(
                f"{self.base_url}/{path.lstrip('/')}",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
        except httpx.RequestError as exc:
            raise WABAError(
                "Meta API request could not be completed", outcome_unknown=True
            ) from exc
        if response.is_error:
            error = _response_error(response)
            if error.code in TRANSIENT_UPGRADE_CODES:
                error.retry_after = max(error.retry_after, 60)
            if error.is_throttle and self._on_throttle:
                await self._on_throttle(str(error), error.retry_after)
                error.cooldown_active = True
            raise error
        return response.json()

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        token = access_token or (await self._resolve_connection())["access_token"]
        if not token:
            raise WABAError("META_ACCESS_TOKEN is not configured")
        try:
            client = self._http_client()
            response = await client.get(
                f"{self.base_url}/{path.lstrip('/')}",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
        except httpx.RequestError as exc:
            raise WABAError("Meta API request could not be completed") from exc
        if response.is_error:
            raise _response_error(response)
        return response.json()

    async def fetch_pricing_analytics(
        self, start: datetime, end: datetime, granularity: str = "DAILY"
    ) -> dict[str, Any]:
        """Fetch official WABA message volume and cost metrics from Meta Graph API."""
        conn = await self._resolve_connection()
        if not conn["waba_id"]:
            raise WABAError("META_WABA_ID is not configured")
        start_ts = int(start.timestamp())
        end_ts = max(start_ts + 3600, int(end.timestamp()))
        fields = (
            f"pricing_analytics.start({start_ts}).end({end_ts})"
            f".granularity({granularity})"
            ".metric_types([VOLUME,COST])"
            ".dimensions([PRICING_CATEGORY,PRICING_TYPE])"
        )
        payload = await self._get(
            conn["waba_id"], {"fields": fields}, access_token=conn["access_token"]
        )
        analytics = payload.get("pricing_analytics") or {}
        series = analytics.get("data") or []
        points = series[0].get("data_points", []) if series and isinstance(series[0], dict) else []
        total_volume = 0
        billable_volume = 0
        total_cost = 0.0
        by_category: dict[str, dict[str, float | int]] = {}
        for point in points:
            if not isinstance(point, dict):
                continue
            volume = int(point.get("volume") or 0)
            cost = float(point.get("cost") or 0.0)
            category = str(point.get("pricing_category") or "unknown").lower()
            pricing_type = str(point.get("pricing_type") or "").upper()
            total_volume += volume
            total_cost += cost
            if pricing_type not in {"FREE_CUSTOMER_SERVICE", "FREE_ENTRY_POINT"} and (
                cost > 0 or category in {"marketing", "utility", "authentication"}
            ):
                billable_volume += volume
            bucket = by_category.setdefault(category, {"volume": 0, "cost": 0.0})
            bucket["volume"] = int(bucket["volume"]) + volume
            bucket["cost"] = round(float(bucket["cost"]) + cost, 4)
        return {
            "window_start": datetime.fromtimestamp(start_ts, UTC).isoformat(),
            "window_end": datetime.fromtimestamp(end_ts, UTC).isoformat(),
            "total_volume": total_volume,
            "billable_volume": billable_volume,
            "total_cost": round(total_cost, 4),
            "by_category": by_category,
        }

    async def fetch_extended_credits(self) -> dict[str, Any] | None:
        """Query Meta Business Portfolio extended credit lines if the account uses credit-line billing."""
        conn = await self._resolve_connection()
        business_id = conn["business_id"]
        if not business_id or not conn["access_token"]:
            return None
        try:
            payload = await self._get(
                f"{business_id}/extendedcredits",
                {"fields": "id,credit_type,balance,credit_available,max_balance,currency"},
                access_token=conn["access_token"],
            )
        except WABAError:
            # Prepaid UPI / self-serve accounts do not expose extended credit lines.
            return None
        rows = payload.get("data") or []
        if not rows or not isinstance(rows[0], dict):
            return None
        credit = rows[0]

        def _money(raw: Any) -> float | None:
            if raw is None:
                return None
            if isinstance(raw, dict):
                raw = raw.get("amount") or raw.get("amount_in_hundredths")
                if raw is None:
                    return None
            try:
                return round(float(raw), 4)
            except (TypeError, ValueError):
                return None

        available = _money(credit.get("credit_available"))
        balance = _money(credit.get("balance"))
        max_balance = _money(credit.get("max_balance"))
        if available is None and max_balance is not None and balance is not None:
            available = round(max(0.0, max_balance - balance), 4)
        if available is None:
            return None
        currency = str(
            credit.get("currency")
            or (credit.get("credit_available") or {}).get("currency")
            if isinstance(credit.get("credit_available"), dict)
            else credit.get("currency") or "INR"
        )
        return {
            "credit_id": str(credit.get("id") or ""),
            "credit_type": str(credit.get("credit_type") or ""),
            "credit_available": available,
            "balance": balance,
            "max_balance": max_balance,
            "currency": currency,
        }

    async def account_health(self) -> dict[str, Any]:
        """Return live sender health and the business-wide 24-hour messaging tier."""
        conn = await self._resolve_connection()
        if not conn["waba_id"] or not conn["phone_number_id"]:
            raise WABAError("WABA and phone number IDs are not configured")
        account = await self._get(
            conn["waba_id"],
            {"fields": "status,whatsapp_business_manager_messaging_limit"},
            access_token=conn["access_token"],
        )
        phone = await self._get(
            conn["phone_number_id"],
            {"fields": "display_phone_number,verified_name,quality_rating,name_status,status"},
            access_token=conn["access_token"],
        )
        tier = account.get("whatsapp_business_manager_messaging_limit")
        normalized_tier = normalize_portfolio_tier(tier)
        if normalized_tier and self._on_tier_detected:
            try:
                await self._on_tier_detected(normalized_tier)
            except Exception:
                LOGGER.exception("Could not persist detected Meta portfolio messaging tier")
        return {
            "waba_status": account.get("status"),
            "messaging_limit_tier": tier,
            "display_phone_number": phone.get("display_phone_number"),
            "verified_name": phone.get("verified_name"),
            "quality_rating": phone.get("quality_rating"),
            "name_status": phone.get("name_status"),
            "phone_status": phone.get("status"),
        }

    async def send_text(
        self,
        phone: str,
        message: str,
        *,
        before_send: Callable[[], Awaitable[bool]] | None = None,
    ) -> str | None:
        return await self._send_message(
            phone,
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": phone,
                "type": "text",
                "text": {"preview_url": False, "body": message},
            },
            before_send=before_send,
        )

    async def send_reply_buttons(
        self, phone: str, message: str, buttons: list[dict[str, str]]
    ) -> str:
        if not 1 <= len(buttons) <= 3:
            raise WABAError("WhatsApp reply messages require 1-3 buttons")
        return await self._send_message(
            phone,
            {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": phone,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": message},
                    "action": {
                        "buttons": [
                            {
                                "type": "reply",
                                "reply": {"id": button["payload"], "title": button["title"]},
                            }
                            for button in buttons
                        ]
                    },
                },
            },
        ) or ""

    async def send_template(
        self,
        phone: str,
        name: str,
        language: str,
        parameters: list[str] | None = None,
        *,
        header_type: str | None = None,
        header_media_id: str | None = None,
        header_filename: str | None = None,
        quick_reply_payloads: list[str] | None = None,
        callback_data: str | None = None,
        campaign_delay: float | None = None,
        before_send: Callable[[], Awaitable[bool]] | None = None,
        template_category: str | None = None,
        business_initiated: bool | None = None,
    ) -> str | None:
        components: list[dict[str, Any]] = []
        normalized_header = str(header_type or "").upper()
        if normalized_header in {"IMAGE", "VIDEO", "DOCUMENT"}:
            if not header_media_id:
                raise WABAError(f"{normalized_header.title()} template requires uploaded media")
            media_value: dict[str, str] = {"id": header_media_id}
            if normalized_header == "DOCUMENT" and header_filename:
                media_value["filename"] = header_filename
            components.append(
                {
                    "type": "header",
                    "parameters": [
                        {"type": normalized_header.lower(), normalized_header.lower(): media_value}
                    ],
                }
            )
        if parameters:
            components.append(
                {
                    "type": "body",
                    "parameters": [{"type": "text", "text": value} for value in parameters],
                }
            )
        for index, payload in enumerate(quick_reply_payloads or []):
            components.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(index),
                    "parameters": [{"type": "payload", "payload": payload}],
                }
            )
        is_marketing = str(template_category or "").upper() == "MARKETING"
        is_business_initiated = (
            business_initiated
            if business_initiated is not None
            else (campaign_delay is not None or bool(template_category))
        )
        return await self._send_message(
            phone,
            {
                "messaging_product": "whatsapp",
                "to": phone,
                "type": "template",
                **({"biz_opaque_callback_data": callback_data} if callback_data else {}),
                "template": {
                    "name": name,
                    "language": {"code": language},
                    **({"components": components} if components else {}),
                },
            },
            campaign_delay=campaign_delay,
            before_send=before_send,
            business_initiated=is_business_initiated,
            is_marketing=is_marketing,
        )

    async def upload_media(self, path: Path, mime_type: str) -> str:
        conn = await self._resolve_connection()
        if not conn["access_token"]:
            raise WABAError("META_ACCESS_TOKEN is not configured")
        if not path.is_file():
            raise WABAError("Campaign media file is missing")
        async with httpx.AsyncClient(timeout=90) as client:
            with path.open("rb") as handle:
                response = await client.post(
                    f"{self.base_url}/{conn['phone_number_id']}/media",
                    headers={"Authorization": f"Bearer {conn['access_token']}"},
                    data={"messaging_product": "whatsapp", "type": mime_type},
                    files={"file": (path.name, handle, mime_type)},
                )
        if response.is_error:
            raise WABAError(f"Meta media upload {response.status_code}: {response.text}")
        media_id = str(response.json().get("id", ""))
        if not media_id:
            raise WABAError("Meta media upload did not return an id")
        return media_id

    async def upload_template_header_sample(
        self, content: bytes, mime_type: str, filename: str
    ) -> str:
        """Upload a sample file used only during Meta template review."""
        conn = await self._resolve_connection()
        if not conn["access_token"]:
            raise WABAError("META_ACCESS_TOKEN is not configured")
        app_id = self.settings.meta_app_id or self.settings.meta_tech_provider_app_id
        if not app_id:
            raise WABAError("META_APP_ID is not configured")
        async with httpx.AsyncClient(timeout=90) as client:
            start = await client.post(
                f"{self.base_url}/{app_id}/uploads",
                headers={"Authorization": f"Bearer {conn['access_token']}"},
                params={
                    "file_length": str(len(content)),
                    "file_type": mime_type,
                    "file_name": Path(filename).name[:255],
                },
            )
            if start.is_error:
                raise WABAError(f"Meta template sample upload {start.status_code}: {start.text}")
            upload_id = str(start.json().get("id", ""))
            if not upload_id:
                raise WABAError("Meta template sample upload did not return an upload id")
            upload = await client.post(
                f"{self.base_url}/{upload_id}",
                headers={
                    "Authorization": f"Bearer {conn['access_token']}",
                    "file_offset": "0",
                    "Content-Type": "application/octet-stream",
                },
                content=content,
            )
        if upload.is_error:
            raise WABAError(f"Meta template sample upload {upload.status_code}: {upload.text}")
        handle = str(upload.json().get("h", ""))
        if not handle:
            raise WABAError("Meta template sample upload did not return a file handle")
        return handle

    async def submit_template(self, template: dict[str, Any]) -> dict[str, Any]:
        conn = await self._resolve_connection()
        if not conn["waba_id"]:
            raise WABAError("META_WABA_ID is not configured")
        components: list[dict[str, Any]] = []
        header_format = str(template.get("header_format") or "NONE").upper()
        if header_format == "NONE" and template.get("header"):
            header_format = "TEXT"
        if header_format == "TEXT":
            components.append({"type": "HEADER", "format": "TEXT", "text": template["header"]})
        elif header_format in {"IMAGE", "VIDEO", "DOCUMENT"}:
            handle = str(template.get("header_sample_handle") or "")
            if not handle:
                raise WABAError("Media header requires a sample file before submission")
            components.append(
                {
                    "type": "HEADER",
                    "format": header_format,
                    "example": {"header_handle": [handle]},
                }
            )
        body_component: dict[str, Any] = {"type": "BODY", "text": template["body"]}
        if template.get("variables"):
            body_component["example"] = {"body_text": [template["variables"]]}
        components.append(body_component)
        if template.get("footer"):
            components.append({"type": "FOOTER", "text": template["footer"]})
        if template.get("buttons"):
            components.append({"type": "BUTTONS", "buttons": template["buttons"]})
        return await self._post(
            f"{conn['waba_id']}/message_templates",
            {
                "name": template["name"],
                "language": template["language"],
                "category": template["category"],
                "components": components,
                "allow_category_change": True,
            },
            access_token=conn["access_token"],
        )

    async def list_meta_templates(self) -> list[dict[str, Any]]:
        return await self._read_template_pages()

    async def _read_template_pages(self, **filters: Any) -> list[dict[str, Any]]:
        conn = await self._resolve_connection()
        if not conn["waba_id"]:
            raise WABAError("META_WABA_ID is not configured")
        path = f"{conn['waba_id']}/message_templates"
        params = {
            "fields": "id,name,status,language,category,rejected_reason,components",
            "limit": 250,
            **filters,
        }
        items = []
        seen = set()
        while True:
            response = await self._get(path, params, access_token=conn["access_token"])
            items.extend(response.get("data", []))
            paging = response.get("paging") or {}
            if not paging.get("next"):
                return items
            cursor = (paging.get("cursors") or {}).get("after")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise WABAError("Meta returned an invalid template page cursor")
            seen.add(cursor)
            params = {**params, "after": cursor}

    async def find_meta_template(self, name: str, language: str) -> dict[str, Any] | None:
        items = await self._read_template_pages(name=name)
        return next(
            (
                item
                for item in items
                if item.get("name") == name and item.get("language") == language
            ),
            None,
        )
