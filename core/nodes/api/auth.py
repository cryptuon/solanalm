"""Authentication shared by the node operator HTTP and WebSocket interfaces."""

import asyncio
import secrets

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect

from core.config.settings import NodeOperatorConfig

AUTH_TIMEOUT_SECONDS = 5


class OperatorAuth:
    def __init__(self):
        secret = NodeOperatorConfig().node_admin_token
        self._token = secret.get_secret_value() if secret else None
        self.enabled = bool(self._token and not any(c.isspace() for c in self._token))

    def matches(self, token: object) -> bool:
        return bool(
            self.enabled
            and isinstance(token, str)
            and token
            and secrets.compare_digest(token.encode(), self._token.encode())
        )

    async def require_http(self, request: Request) -> None:
        headers = request.headers.getlist("authorization")
        token = None
        if len(headers) == 1:
            parts = headers[0].split(" ")
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1]
        if not self.matches(token):
            raise HTTPException(
                status_code=401,
                detail="Operator authentication required",
                headers={"WWW-Authenticate": "Bearer"},
            )

    async def authenticate_websocket(self, websocket: WebSocket) -> bool:
        # Accept the transport only; never register or broadcast until authenticated.
        await websocket.accept()
        if self.enabled:
            try:
                message = await asyncio.wait_for(
                    websocket.receive_json(),
                    timeout=AUTH_TIMEOUT_SECONDS,
                )
                if (
                    isinstance(message, dict)
                    and message.get("type") == "auth"
                    and self.matches(message.get("token"))
                ):
                    return True
            except WebSocketDisconnect:
                return False
            except (TimeoutError, ValueError, RuntimeError, KeyError):
                pass
        await websocket.close(code=1008, reason="Operator authentication required")
        return False
