from datetime import datetime

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class GatewaySettings(BaseSettings):
    gateways_enabled: bool = False
    gateway_rotation_epoch: datetime | None = None
    gateway_test: bool = True
    gateway_methods: list[str] = Field(default_factory=list)
    gateway_cispay_preferred: bool = False
    gateway_cispay_shop_id: str = ""
    gateway_cispay_api_key: str = Field(default="", repr=False)
    gateway_bigpay_api_key: str = Field(default="", repr=False)
    gateway_relay_url: str = ""
    gateway_relay_secret: str = Field(default="", repr=False)

    @field_validator("gateway_rotation_epoch")
    @classmethod
    def aware_epoch(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("gateway rotation epoch must include timezone")
        return value

    @field_validator("gateway_methods")
    @classmethod
    def known_methods(cls, value: list[str]) -> list[str]:
        if any(method not in {"sbp", "card", "stripe", "cashcrypto"} for method in value):
            raise ValueError("unknown hosted payment method")
        return list(dict.fromkeys(value))
