"""Hosted checkouts only: no card data, payouts or product-ledger ownership."""
from .client import (
    DESCRIPTION,
    GatewayError,
    Gateways,
    candidates,
    minor,
    signature_valid,
)

__all__ = ["DESCRIPTION", "GatewayError", "Gateways", "candidates", "minor", "signature_valid"]
