from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.bot import handlers
from app.config import settings
from app.db.models import (
    AccountSecurity,
    Admin,
    AllowedTarget,
    AuditLog,
    Job,
    JobItem,
    LoginEmailProtectionEvent,
    LoginEmailWhitelist,
    PrivacySettings,
    RateLimit,
    ServiceMessage,
    SpamCheck,
    TempMailMessage,
    TgAccount,
    TgSession,
)
from app.services.account_deletion import _without_account_reference
from app.services.crypto import encrypt_text
from app.tg.client_pool import ClientPool
from app.webapp import server


def _account(account_id: int) -> TgAccount:
    return TgAccount(
        id=account_id,
        phone_encrypted=f"encrypted-{account_id}",
        phone_masked=f"+44****{account_id:04d}",
        status="active",
        login_email_window_hours=0,
    )


def _seed_account_graph(session: Session, account_id: int, job_id: int) -> None:
    session.add(_account(account_id))
    session.add(Job(id=job_id, type="send", params_json={"accounts": [account_id]}))
    session.flush()
    session.add(TgSession(account_id=account_id, session_encrypted=f"session-{account_id}"))
    session.add(AccountSecurity(account_id=account_id, has_2fa=True))
    session.add(PrivacySettings(account_id=account_id, rules_json={"phone": "nobody"}))
    session.add(SpamCheck(account_id=account_id, status_detected="ok"))
    session.add(LoginEmailWhitelist(account_id=account_id))
    service_message = ServiceMessage(
        account_id=account_id,
        source_user_id=777000,
        message_id=account_id,
        text_hash=f"hash-{account_id}",
        text="login code",
        received_at=datetime.now(UTC),
    )
    session.add(service_message)
    session.flush()
    event = LoginEmailProtectionEvent(
        account_id=account_id,
        service_message_id=service_message.id,
        status="waiting_window",
        target_email_encrypted=encrypt_text(f"account{account_id}@example.test"),
    )
    session.add(event)
    session.add(JobItem(job_id=job_id, account_id=account_id, status="pending"))
    session.add(
        AuditLog(
            action="account_test",
            entity_type="account",
            entity_id=str(account_id),
            payload_json={"account_id": account_id},
        )
    )
    session.add(TempMailMessage(
        id=f"mail-{account_id}", recipient=f"account{account_id}@example.test",
        sender="telegram@example.test", domain="example.test",
    ))
    session.flush()

    for index, target in enumerate((encrypt_text("shared@example.test"), "unreadable-token"), 1):
        related_message = ServiceMessage(
            account_id=account_id, source_user_id=777000, message_id=account_id * 100 + index,
            text_hash="hash", received_at=datetime.now(UTC),
        )
        session.add(related_message)
        session.flush()
        session.add(LoginEmailProtectionEvent(
            account_id=account_id, service_message_id=related_message.id,
            parent_event_id=event.id, status="merged", target_email_encrypted=target,
        ))


def _admin_headers(user_id: int) -> dict[str, str]:
    fields = {"auth_date": str(int(datetime.now(UTC).timestamp())), "user": json.dumps({"id": user_id})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", settings.bot_token.encode(), hashlib.sha256)
    fields["hash"] = hmac.digest(secret, check.encode(), hashlib.sha256).hex()
    return {"X-Telegram-Init-Data": urlencode(fields)}


@pytest.mark.parametrize("entrypoint", ["mini_app", "bot"])
def test_account_deletion_with_migrated_postgres(postgres_sessions, entrypoint) -> None:
    async def exercise():
        async with postgres_sessions() as sessions:
            async with sessions.begin() as session:
                session.add(Admin(telegram_user_id=90123))
                await session.run_sync(_seed_account_graph, 11, 101)
                await session.run_sync(_seed_account_graph, 22, 202)
                job = await session.get(Job, 101)
                job.params_json = {"accounts": [11, 22], "payload": {"account_ids": ["11", 22]}}
                session.add_all([JobItem(job_id=101, account_id=11), JobItem(job_id=101, account_id=22)])
                session.add(Job(id=303, type="send", params_json={"accounts": ["11", 22], "text": "\u0000"}))
                session.add(AuditLog(action="shared_action", payload_json={"accounts": [11, 22]}))
                session.add(TempMailMessage(
                    id="shared", recipient="shared@example.test", sender="telegram@example.test", domain="example.test",
                ))

            pool = ClientPool(sessions, SimpleNamespace())
            if entrypoint == "mini_app":
                app = await server.create_webapp(sessions, pool)
                async with TestClient(TestServer(app)) as client:
                    route = "/mini-app/api/accounts/11"
                    assert (await client.delete(route)).status == 401
                    assert (await client.delete(route, headers=_admin_headers(90124))).status == 403
                    headers = _admin_headers(90123)
                    await pool.begin_account_deletion(11)
                    try:
                        assert (await client.delete(route, headers=headers)).status == 409
                    finally:
                        await pool.end_account_deletion(11)
                    response = await client.delete(route, headers=headers)
                    assert response.status == 200, await response.text()
                    assert (await response.json())["ok"] is True
                    assert (await client.delete(route, headers=headers)).status == 404
            else:
                callback = SimpleNamespace(
                    data="acct_delete:confirm:11:1",
                    from_user=SimpleNamespace(id=90123),
                    answer=AsyncMock(),
                    message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
                )
                for stage in ("ask", "verify"):
                    callback.data = f"acct_delete:{stage}:11:1"
                    await handlers.account_delete_callback(callback, sessions, pool)
                    async with sessions() as session:
                        assert await session.get(TgAccount, 11) is not None
                callback.data = "acct_delete:confirm:11:1"
                await handlers.account_delete_callback(callback, sessions, pool)
                assert "账号 #11 已从系统永久删除" in callback.message.edit_text.call_args.args[0]
                await handlers.account_delete_callback(callback, sessions, pool)
                assert "账号不存在或已被删除" in callback.message.answer.call_args.args[0]

            async with sessions() as session:
                assert await session.get(TgAccount, 11) is None
                assert await session.get(TgAccount, 22) is not None
                for model, expected in (
                    (TgSession, 1), (AccountSecurity, 1), (PrivacySettings, 1), (SpamCheck, 1),
                    (LoginEmailWhitelist, 1), (ServiceMessage, 3), (LoginEmailProtectionEvent, 3),
                    (JobItem, 2),
                ):
                    result = await session.execute(
                        select(model.account_id, func.count()).group_by(model.account_id)
                    )
                    assert dict(result.all()) == {22: expected}
                assert (await session.get(Job, 101)).params_json == {
                    "accounts": [22], "payload": {"account_ids": [22]}
                }
                assert (await session.get(Job, 202)).params_json == {"accounts": [22]}
                assert (await session.get(Job, 303)).params_json == {"accounts": [22], "text": "\u0000"}
                assert (await session.scalars(select(JobItem.account_id).where(JobItem.job_id == 101))).all() == [22]
                assert set(await session.scalars(select(TempMailMessage.recipient))) == {
                    "account22@example.test", "shared@example.test",
                }
                assert (await session.scalar(select(AuditLog).where(AuditLog.action == "shared_action"))).payload_json == {
                    "accounts": [22],
                }
                assert set(await session.scalars(select(AuditLog.entity_id).where(AuditLog.entity_type == "account"))) == {"22"}
                audits = await session.scalars(select(AuditLog).where(AuditLog.action == "account_deleted"))
                audit = audits.one()
                assert audit.admin_id is not None
                assert audit.entity_id is None
                assert audit.payload_json == {"removed": True}
            assert not pool._deleting_account_ids

    asyncio.run(exercise())


def test_delete_rolls_back_and_can_retry_after_database_failure(postgres_sessions, caplog, monkeypatch) -> None:
    async def exercise():
        async with postgres_sessions() as sessions:
            async with sessions.begin() as session:
                session.add(Admin(telegram_user_id=90123))
                await session.run_sync(_seed_account_graph, 11, 101)
                await session.execute(text("""
                    CREATE FUNCTION reject_delete_audit() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                        RAISE EXCEPTION 'test audit failure';
                    END;
                    $$
                """))
                await session.execute(text("""
                    CREATE TRIGGER reject_delete_audit BEFORE INSERT ON audit_logs
                    FOR EACH ROW WHEN (NEW.action = 'account_deleted')
                    EXECUTE FUNCTION reject_delete_audit()
                """))

            pool = ClientPool(sessions, SimpleNamespace())
            callback = SimpleNamespace(
                data="acct_delete:confirm:11:1", from_user=SimpleNamespace(id=90123),
                answer=AsyncMock(), message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            )
            await handlers.account_delete_callback(callback, sessions, pool)
            assert "暂时无法确认删除结果" in callback.message.edit_text.call_args.args[0]
            assert "test audit failure" in caplog.text
            assert not pool._deleting_account_ids
            async with sessions.begin() as session:
                assert await session.get(TgAccount, 11) is not None
                assert await session.get(AccountSecurity, 11) is not None
                assert (await session.get(Job, 101)).params_json == {"accounts": [11]}
                await session.execute(text("DROP TRIGGER reject_delete_audit ON audit_logs"))

            monkeypatch.setattr(handlers, "accounts_text_and_rows", AsyncMock(side_effect=RuntimeError("test list refresh failure")))
            await handlers.account_delete_callback(callback, sessions, pool)
            assert "已从系统永久删除" in callback.message.answer.call_args.args[0]
            assert "账号列表暂时无法刷新" in callback.message.answer.call_args.args[0]
            async with sessions() as session:
                assert await session.get(TgAccount, 11) is None

    asyncio.run(exercise())


def test_batch_keeps_working_when_account_is_deleted_during_rpc(postgres_sessions, monkeypatch) -> None:
    async def exercise():
        async with postgres_sessions() as sessions:
            async with sessions.begin() as session:
                session.add_all([
                    _account(11), _account(22), Admin(telegram_user_id=90123),
                    AllowedTarget(target_type="group", target_ref="@test"),
                    RateLimit(scope="batch", max_actions=10, per_seconds=1, jitter_min=0, jitter_max=0),
                ])
            entered = asyncio.Event()
            release = asyncio.Event()

            async def run(pool, job_type, account_id, target, data):
                if account_id == 11:
                    entered.set()
                    await release.wait()
                return {"message_id": account_id}

            monkeypatch.setattr(server, "run_batch_call", run)
            app = await server.create_webapp(sessions, ClientPool(sessions, SimpleNamespace()))
            headers = _admin_headers(90123)
            payload = {"type": "send", "target": "@test", "text": "test", "account_ids": [11, 22]}
            async with TestClient(TestServer(app)) as client:
                try:
                    request = asyncio.create_task(client.post(
                        "/mini-app/api/batch/run", headers=headers, json=payload
                    ))
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    response = await client.delete("/mini-app/api/accounts/11", headers=headers)
                    assert response.status == 200, await response.text()
                    release.set()
                    response = await asyncio.wait_for(request, timeout=5)
                    assert response.status == 200, await response.text()
                    job_id = (await response.json())["job_id"]
                    async with sessions() as session:
                        job = await session.get(Job, job_id)
                        assert job.status == "finished"
                        assert job.params_json["accounts"] == [22]
                        items = await session.scalars(select(JobItem.account_id).where(JobItem.job_id == job_id))
                        assert items.all() == [22]
                    response = await client.post("/mini-app/api/batch/run", headers=headers, json=payload)
                    assert response.status == 400
                    assert "账号不存在或已删除" in await response.text()
                finally:
                    release.set()

    asyncio.run(exercise())


def test_reference_scrubber_does_not_touch_other_accounts() -> None:
    payload = {
        "accounts": [11, 22, "11", "33"],
        "account_id": 11,
        "nested": {"account_id": 22, "account_ids": [11, 22]},
        "unrelated_number": 11,
    }

    assert _without_account_reference(payload, 11) == {
        "accounts": [22, "33"],
        "nested": {"account_id": 22, "account_ids": [22]},
        "unrelated_number": 11,
    }


def test_deletion_fence_cancels_only_target_account_tasks_and_connection() -> None:
    class ScalarRows:
        def all(self):
            return [91]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalars(self, statement):
            return ScalarRows()

    target_client = SimpleNamespace(disconnect=AsyncMock())
    other_client = SimpleNamespace(disconnect=AsyncMock())
    pool = ClientPool.__new__(ClientPool)
    pool._client_locks = {}
    pool._client_session_ids = {11: 1, 22: 2}
    pool._deleting_account_ids = set()
    pool._service_message_locks = {11: asyncio.Lock(), 22: asyncio.Lock()}
    pool.clients = {11: target_client, 22: other_client}
    pool.sessionmaker = lambda: FakeSession()
    pool.login_email_protector = SimpleNamespace(cancel_account_tasks=AsyncMock())

    async def exercise() -> None:
        target_task = asyncio.create_task(asyncio.Event().wait(), name="login-email-window-91")
        other_task = asyncio.create_task(asyncio.Event().wait(), name="login-email-window-92")
        pool._protection_tasks = {target_task, other_task}
        await pool.begin_account_deletion(11)

        assert target_task.cancelled()
        assert not other_task.cancelled()
        assert 11 in pool._deleting_account_ids
        assert 11 not in pool.clients and 22 in pool.clients
        assert 11 not in pool._service_message_locks and 22 in pool._service_message_locks
        target_client.disconnect.assert_awaited_once()
        other_client.disconnect.assert_not_awaited()
        pool.login_email_protector.cancel_account_tasks.assert_awaited_once_with(11, {91})

        with pytest.raises(ValueError, match="正在删除"):
            await pool.get_client(11)
        await pool.end_account_deletion(11)
        other_task.cancel()
        await asyncio.gather(other_task, return_exceptions=True)

    asyncio.run(exercise())
