"""Shared SOL pricing for inference."""

from decimal import Decimal

from core.models.schemas import InferenceRequest, PricingConfig


def quote(pricing: PricingConfig, completion_tokens: int) -> Decimal:
    """Return the base fee plus the token fee, in SOL."""
    if completion_tokens < 0:
        raise ValueError("Token count cannot be negative")
    return (
        Decimal(str(pricing.per_request))
        + Decimal(str(pricing.per_token)) * completion_tokens
    )


class NodeInferenceRequest(InferenceRequest):
    """Only the gateway-to-node payload carries the rates used at payment."""

    pricing_snapshot: PricingConfig | None = None


def inference_cost(
    request: InferenceRequest, pricing: PricingConfig, tokens_generated: int
) -> float:
    """Report the prepaid ceiling, or actual usage for direct, uncharged calls."""
    if (
        isinstance(request, NodeInferenceRequest)
        and request.pricing_snapshot is not None
    ):
        return float(quote(request.pricing_snapshot, request.max_tokens))
    return float(quote(pricing, tokens_generated))
