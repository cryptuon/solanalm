"""Shared serving path for public inference endpoints."""

import logging

from fastapi import HTTPException

from core.models.schemas import InferenceRequest, InferenceResponse
from core.payments.exceptions import InvalidWalletAddressError
from core.payments.solana_client import SolanaPaymentClient
from core.registry.node_registry import NetworkNode, NodeRegistry, NodeError

logger = logging.getLogger(__name__)


async def charge(
    request: InferenceRequest, node: NetworkNode, payment_client: SolanaPaymentClient
) -> None:
    await payment_client.process_payment(
        from_wallet=request.wallet_address,
        to_wallet=node.wallet_address,
        amount=node.pricing.per_request,
        metadata={"request_id": request.request_id},
    )


async def serve(
    request: InferenceRequest,
    node_registry: NodeRegistry | None,
    payment_client: SolanaPaymentClient | None,
) -> InferenceResponse:
    if not node_registry or not payment_client:
        raise HTTPException(status_code=503, detail="Service not available")

    try:
        node = await node_registry.find_best_node(
            model=request.model, node_type="inference"
        )
        if not node:
            node = await node_registry.find_best_node(
                model=request.model, node_type="proxy"
            )
        if not node:
            raise HTTPException(
                status_code=503, detail="No available nodes for requested model"
            )

        await charge(request, node, payment_client)
    except HTTPException:
        raise
    except InvalidWalletAddressError as exc:
        logger.exception("Invalid payment address")
        raise HTTPException(status_code=400, detail="Invalid payment address") from exc
    except Exception as exc:
        logger.exception("Failed to prepare inference request")
        raise HTTPException(status_code=500, detail="Inference request failed") from exc

    try:
        result = await node.process_inference(request)
        response = InferenceResponse.model_validate(result)
    except Exception as exc:
        if isinstance(exc, NodeError):
            logger.warning("Inference failed on node %s: %s", node.node_id, exc.detail)
        else:
            logger.exception("Inference failed on node %s", node.node_id)
        await node_registry.update_node_metrics(
            node.node_id, request_count=1, success=False
        )
        if isinstance(exc, NodeError):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        raise HTTPException(status_code=502, detail="Inference node failed") from exc

    await node_registry.update_node_metrics(
        node.node_id, request_count=1, success=True, latency=response.processing_time
    )
    return response
