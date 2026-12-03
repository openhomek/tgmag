import asyncio
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message
from aiohttp import web

from app.bot.auth import AdminOnlyMiddleware
from app.config import settings
from app.services.security_health import SecurityHealthCheck, SecurityHealthReport
from app.webapp.auth import validate_init_data
from app.webapp.server import api_account_login_email, error_middleware, security_health_payload


def signed_init_data(auth_date: int) -> str:
    values = {
        "auth_date": str(auth_date),
        "query_id": "test-query",
        "user": json.dumps(
            {"id": settings.admin_ids[0], "first_name": "Test"}, separators=(",", ":")
        ),
    }
    check = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


def test_valid_init_data_is_accepted() -> None:
    user = validate_init_data(signed_init_data(int(time.time())))
    assert user.id == settings.admin_ids[0]


@pytest.mark.parametrize("offset", [-settings.mini_app_auth_max_age_seconds - 1, 61])
def test_stale_or_future_init_data_is_rejected(offset: int) -> None:
    with pytest.raises(web.HTTPUnauthorized):
        validate_init_data(signed_init_data(int(time.time()) + offset))


def test_bot_does_not_run_admin_commands_in_groups() -> None:
    message = Message.model_validate({
        "message_id": 1,
        "date": 0,
        "chat": {"id": -10, "type": "group"},
        "from": {"id": settings.admin_ids[0], "is_bot": False, "first_name": "Test"},
        "text": "/export_session",
    })
    handler = AsyncMock()
    asyncio.run(AdminOnlyMiddleware()(handler, message, {}))
    handler.assert_not_awaited()


def test_web_login_email_confirmation_requires_a_matching_pending_request(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.webapp import server

    monkeypatch.setattr(server, "authenticated", AsyncMock(return_value=SimpleNamespace(id=2)))
    client_pool = SimpleNamespace(get_client=AsyncMock(), login_email_protector=object())
    request = SimpleNamespace(
        app={"client_pool": client_pool, "pending_login_email": {}},
        match_info={"account_id": "7"},
        json=AsyncMock(return_value={"action": "confirm", "code": "123456"}),
    )
    with pytest.raises(web.HTTPConflict):
        asyncio.run(api_account_login_email(request))
    client_pool.get_client.assert_not_awaited()


def test_mini_app_escapes_dynamic_html() -> None:
    source = Path("app/webapp/static/app.js").read_text(encoding="utf-8")
    assert "function escapeHtml" in source
    assert "${target.target_ref}" not in source
    assert "${account.name ||" not in source


def test_mini_app_reads_telegram_auth_at_request_time() -> None:
    source = Path("app/webapp/static/app.js").read_text(encoding="utf-8")
    assert "function telegramInitData" in source
    assert "const initData = tg?.initData" not in source
    assert "sessionStorage.setItem(INIT_DATA_SESSION_KEY" in source
    assert "waitForTelegramInitData(timeoutMs = 10000)" in source


def test_mini_app_value_errors_become_bad_requests() -> None:
    request = type("Request", (), {"method": "POST", "path": "/mini-app/api/test"})()

    async def invalid_handler(_request):
        raise ValueError("invalid input")

    with pytest.raises(web.HTTPBadRequest) as captured:
        asyncio.run(error_middleware(request, invalid_handler))
    assert captured.value.text == "invalid input"


def test_mini_app_security_health_never_reports_partial_chain_available() -> None:
    report = SecurityHealthReport(
        checks=(
            SecurityHealthCheck("数据库", "pass", "正常"),
            SecurityHealthCheck("实时监听", "fail", "后台任务已退出", "重新开启监听"),
        ),
        checked_at=datetime.now(UTC),
    )

    payload = security_health_payload(report)

    assert payload["available"] is False
    assert "不可用" in payload["summary"]
    assert payload["checks"][1]["fix"] == "重新开启监听"
