from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from app.config import settings
from app.db.models import TempMailMessage
from app.webapp import server


def test_temp_mail_webhook_is_authenticated_and_idempotent_in_postgres(postgres_sessions, monkeypatch) -> None:
    async def exercise():
        async with postgres_sessions() as sessions:
            monkeypatch.setattr(settings, "temp_mail_webhook_secret", "test-webhook-secret-01234567890123")
            monkeypatch.setattr(server, "get_domain_backends", AsyncMock(return_value={
                "cloudflare.example": "cloudflare", "gmail.example": "gmail",
            }))
            app = await server.create_webapp(sessions, None)
            route = "/webhooks/temp-mail"
            payload = {
                "id": "same-message-id", "from": "sender@example.test",
                "to": ["one@cloudflare.example", "two@cloudflare.example", "filtered@gmail.example"],
            }
            async with TestClient(TestServer(app)) as client:
                assert (await client.post(route, json=payload)).status == 401
                headers = {"X-Temp-Mail-Secret": settings.temp_mail_webhook_secret}
                response = await client.post(route, json=payload, headers=headers)
                assert (response.status, (await response.json())["stored"]) == (200, 2)
                response = await client.post(route, json=payload, headers=headers)
                assert (response.status, (await response.json())["stored"]) == (200, 0)

            async with sessions() as session:
                recipients = await session.scalars(select(TempMailMessage.recipient))
                assert set(recipients) == {"one@cloudflare.example", "two@cloudflare.example"}

    asyncio.run(exercise())
