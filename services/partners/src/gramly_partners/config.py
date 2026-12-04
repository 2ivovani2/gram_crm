from datetime import datetime
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from gramly_gateways.settings import GatewaySettings
from pydantic import Field, field_validator, model_validator
from pydantic_settings import SettingsConfigDict

DEFAULT_OWNER_ICONS = {
    "program": "5294292545239527664", "cabinet": "5294021945120010334",
    "faq": "5294306091566379769", "back": "5294197175490717996",
    "success": "5294535408460246701", "warning": "5294421050661024240",
}


class Settings(GatewaySettings):
    model_config = SettingsConfigDict(env_prefix="PARTNERS_", extra="ignore")

    database_url: str = Field(default="postgresql+asyncpg://partners:partners@127.0.0.1:5432/gramly_partners", repr=False)
    database_pool_size: int = Field(default=4, ge=1, le=8)
    database_max_overflow: int = Field(default=0, ge=0, le=0)
    interface_bot_token: str = Field(default="", repr=False)
    interface_bot_username: str = ""
    # Null origins in historical rows always resolve to this fixed predecessor.
    retired_interface_bot_id: int = Field(default=0, ge=0)
    retired_interface_bot_token: str = Field(default="", repr=False)
    retired_interface_webhook_secret: str = Field(default="", repr=False)

    @property
    def interface_bot_id(self) -> int:
        prefix = self.interface_bot_token.partition(":")[0]
        return int(prefix) if prefix.isdecimal() else 0

    @property
    def legacy_interface_bot_id(self) -> int:
        return self.retired_interface_bot_id or self.interface_bot_id

    interface_webhook_secret: str = Field(default="", repr=False)
    token_encryption_keys: str = Field(default="", repr=False)
    pilot_owner_ids: list[int] = Field(default_factory=list)
    public_registration_enabled: bool = False
    owner_ui_enabled: bool = True
    circles_admin_enabled: bool = False
    circles_enabled: bool = False
    circles_direct_sales: bool = False
    circles_direct_checkout_enabled: bool = False
    circles_reactivation_enabled: bool = False
    circles_checkout_enabled: bool = False
    circles_stars_checkout_enabled: bool = False
    circles_stars_offers_enabled: bool = True
    circles_random_enabled: bool = False
    circles_trial_enabled: bool = False
    circles_trial_paused: bool = False
    circles_conversion_enabled: bool = False
    circles_analytics_enabled: bool = False
    circles_tasks_enabled: bool = False
    circles_campaigns_enabled: bool = False
    circles_promotions_enabled: bool = False
    circles_referrals_enabled: bool = False
    circles_referrals_started_at: datetime | None = None
    circles_referral_admin_id: int | None = Field(default=None, gt=0)
    circles_referral_stars_usd_rate: Decimal = Field(default=Decimal("0.013"), gt=0, le=1)
    circles_sticker_file_id: str = ""
    circles_digest_sticker_file_id: str = ""
    # Legacy configuration compatibility; Telegram identities never grant staff access.
    super_admin_telegram_id: int | None = Field(default=None, gt=0)
    super_admin_sso_username: str = ""
    super_admin_sso_groups: list[str] = Field(default_factory=list)
    default_ledger_mode: Literal["test", "live"] = "test"
    payment_environment: Literal["test", "live"] = "test"
    stars_enabled: bool = False
    crypto_pay_enabled: bool = False
    crypto_pay_api_token: str = Field(default="", repr=False)
    crypto_pay_api_base_url: str = "https://testnet-pay.crypt.bot"
    payment_support_username: str = ""
    payment_terms_url: str = ""
    legal_documents_enabled: bool = False
    payment_invoice_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    payment_poll_seconds: int = Field(default=30, ge=5, le=300)
    public_webhook_base_url: str = "https://partners.gramly.tech"
    mini_app_url: str = "https://partners.gramly.tech/"
    telegram_api_base_url: str = "https://api.telegram.org"
    telegram_test_environment: bool = False
    max_webhook_body_bytes: int = Field(default=1_048_576, ge=1024, le=1_048_576)
    lease_seconds: int = Field(default=60, ge=15, le=300)
    worker_batch_size: int = Field(default=10, ge=1, le=50)
    worker_concurrency: int = Field(default=2, ge=1, le=4)
    max_attempts: int = Field(default=8, ge=1, le=20)
    worker_poll_seconds: float = Field(default=0.5, ge=0.1, le=5)
    mini_app_auth_max_age_seconds: int = Field(default=300, ge=30, le=3600)
    mini_app_session_seconds: int = Field(default=43200, ge=300, le=86400)
    mini_app_cookie_secure: bool = True
    admin_origin: str = "https://hello-admin.gramly.tech"
    admin_proxy_secret: str = Field(default="", repr=False)
    admin_groups: list[str] = Field(default_factory=lambda: [
        "gramly-owners", "authentik Admins", "Business", "Product", "gramly-hello-admin",
    ])
    admin_group: str = ""
    # Only network-restricted SSO proxies may inject identity headers.
    trusted_proxy_cidrs: list[str] = Field(default_factory=list)
    media_max_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=20 * 1024 * 1024)
    media_upload_concurrency: int = Field(default=2, ge=1, le=4)
    s3_endpoint_url: str = ""
    s3_region_name: str = "auto"
    s3_bucket_name: str = "gramly-partners"
    s3_access_key_id: str = Field(default="", repr=False)
    s3_secret_access_key: str = Field(default="", repr=False)
    s3_addressing_style: str = "path"
    require_synchronous_commit: bool = False
    hello_bot_username: str = "gramlyHelloBot"
    view_bot_username: str = ""
    # Verified semantic IDs from AdaptiveIcons; missing icons remain plain text.
    owner_premium_emoji: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_OWNER_ICONS))
    required_channel_id: int = 0
    required_channel_title: str = "GRAMLY | Новости"
    required_channel_url: str = ""
    hello_pressure_url: str = ""
    hello_registry_url: str = ""
    hello_registry_secret: str = Field(default="", repr=False)

    def owner_allowed(self, telegram_id: int | None) -> bool:
        return telegram_id is not None and telegram_id > 0 and (
            self.public_registration_enabled or telegram_id in self.pilot_owner_ids)

    @field_validator("owner_premium_emoji")
    @classmethod
    def valid_owner_icons(cls, values: dict[str, str]) -> dict[str, str]:
        if any(not value.isdecimal() or not 1 <= len(value) <= 32 for value in values.values()):
            raise ValueError("owner icons must be verified custom emoji IDs")
        return values

    @field_validator("pilot_owner_ids")
    @classmethod
    def positive_owners(cls, values: list[int]) -> list[int]:
        if any(value <= 0 for value in values):
            raise ValueError("pilot owner IDs must be positive")
        return sorted(set(values))

    @model_validator(mode="after")
    def payment_transport(self):
        if self.circles_referrals_enabled and (
                self.circles_referrals_started_at is None or self.circles_referrals_started_at.tzinfo is None
                or not self.circles_referral_admin_id):
            raise ValueError("Referral activation requires an aware launch epoch and verified operator ID")
        if self.retired_interface_bot_id:
            old_prefix = self.retired_interface_bot_token.partition(":")[0]
            if (not self.circles_enabled or not old_prefix.isdecimal()
                    or int(old_prefix) != self.retired_interface_bot_id
                    or len(self.retired_interface_webhook_secret) < 32):
                raise ValueError("Configure the original Circles bot and its webhook secret together")
        if self.gateways_enabled and (self.gateway_test != (self.payment_environment == "test")
                or self.gateway_test != self.telegram_test_environment):
            raise ValueError("Hosted payment environment must match Telegram transport")
        if self.stars_enabled or self.circles_stars_checkout_enabled:
            if self.worker_concurrency < 2:
                raise ValueError("Stars requires reserved urgent worker capacity")
            if self.telegram_test_environment != (self.payment_environment == "test"):
                raise ValueError("Stars payment environment must match Telegram transport")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
