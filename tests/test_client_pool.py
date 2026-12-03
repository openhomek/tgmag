import asyncio

import pytest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.config import settings
from app.services.login_email_protection import LoginEmailWindowNotice
from app.tg import client_pool
from app.tg.client_pool import ClientPool


class FakeSession:
    def __init__(self, record):
        self.record = record
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def scalar(self, statement):
        return self.record

    async def commit(self):
        self.committed = True


class FakeSessionmaker:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        return self.session


@pytest.mark.parametrize("text", ["Login code: 97588.", "Κωδικός σύνδεσης: 97588."])
@pytest.mark.parametrize("source", [777000, 123456])
def test_existing_service_row_still_reaches_protector(monkeypatch, text, source) -> None:
    record = SimpleNamespace(
        id=73,
        text=text,
        text_preview=text,
        text_hash="outdated",
    )
    session = FakeSession(record)
    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(session)
    pool.bot = SimpleNamespace(send_message=AsyncMock())
    deadline = datetime.now(UTC) + timedelta(hours=24)
    notice = LoginEmailWindowNotice(91, deadline, 24, 1, True)
    pool.login_email_protector = SimpleNamespace(
        record_alert=AsyncMock(return_value=notice),
        wait_for_window=AsyncMock(),
    )
    pool._service_message_locks = {}
    pool._protection_tasks = set()
    pool._is_post_session_login_alert = AsyncMock(return_value=True)

    client = object()

    async def exercise() -> None:
        await pool._ingest_service_message(
            account_id=4,
            source_user_id=source,
            message_id=99,
            text=text,
            received_at=datetime.now(UTC),
            client=client,
        )
        await asyncio.sleep(0)

    asyncio.run(exercise())

    if source != 777000:
        pool.login_email_protector.record_alert.assert_not_awaited()
        return
    pool.login_email_protector.record_alert.assert_awaited_once_with(4, 73)
    pool.login_email_protector.wait_for_window.assert_awaited_once_with(91, client)
    assert "已开启 24 小时登录邮箱保护窗口" in pool._window_notice_text(notice)
    pool.bot.send_message.assert_not_awaited()
    assert session.committed is True


def test_initial_manual_login_alert_is_stored_without_protection() -> None:
    text = "Login code: 97588. Do not give this code to anyone."
    record = SimpleNamespace(
        id=74,
        text=text,
        text_preview=text,
        text_hash="current",
    )
    session = FakeSession(record)
    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(session)
    pool.bot = SimpleNamespace(send_message=AsyncMock())
    pool.login_email_protector = SimpleNamespace(record_alert=AsyncMock())
    pool._service_message_locks = {}
    pool._protection_tasks = set()
    pool._is_post_session_login_alert = AsyncMock(return_value=False)

    async def exercise() -> None:
        await pool._ingest_service_message(
            account_id=4,
            source_user_id=777000,
            message_id=100,
            text=text,
            received_at=datetime.now(UTC),
            client=object(),
        )
        await asyncio.sleep(0)

    asyncio.run(exercise())

    pool.login_email_protector.record_alert.assert_not_awaited()
    pool.bot.send_message.assert_not_awaited()
    assert session.committed is True


def test_each_login_notification_includes_current_window_status(monkeypatch) -> None:
    text = "Login code: 97588. Do not give this code to anyone."
    deadline = datetime.now(UTC) + timedelta(hours=24)
    notice = LoginEmailWindowNotice(91, deadline, 24, 3, False)

    class Session:
        record = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalar(self, statement):
            return None

        def add(self, record):
            self.record = record

        async def flush(self):
            self.record.id = 73

        async def commit(self):
            return None

    session = Session()
    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(session)
    pool.bot = SimpleNamespace(send_message=AsyncMock())
    pool.login_email_protector = SimpleNamespace(
        record_alert=AsyncMock(return_value=notice),
    )
    pool._service_message_locks = {}
    pool._protection_tasks = set()
    pool._is_post_session_login_alert = AsyncMock(return_value=True)
    monkeypatch.setattr(settings, "admin_ids", [123])

    asyncio.run(
        pool._ingest_service_message(
            account_id=4,
            source_user_id=777000,
            message_id=101,
            text=text,
            received_at=datetime.now(UTC),
            client=object(),
        )
    )

    sent_text = pool.bot.send_message.await_args.args[1]
    assert text in sent_text
    assert "当前处于登录邮箱保护窗口" in sent_text
    assert "当前累计：3 次" in sent_text
    assert "截止时间：" in sent_text
    assert "不换绑且不顺延" in sent_text


def test_alert_during_immediate_change_is_merged_without_duplicate_request() -> None:
    notice = LoginEmailWindowNotice(91, datetime.now(UTC), 0, 2, False)

    text = ClientPool._window_notice_text(notice)

    assert "正在处理" in text
    assert "当前累计：2 次" in text
    assert "不会重复换绑或重复发码" in text


@pytest.mark.parametrize("text", ["登录验证码：97588。", "Inlogcode: 97588.", "Κωδικός σύνδεσης: 97588."])
def test_only_login_alerts_after_active_session_are_protected(text) -> None:
    baseline = datetime.now(UTC)
    session = FakeSession(baseline)
    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(session)

    assert (
        asyncio.run(pool._is_post_session_login_alert(8, text, baseline - timedelta(seconds=1)))
        is False
    )
    assert asyncio.run(pool._is_post_session_login_alert(8, text, baseline)) is False
    assert (
        asyncio.run(pool._is_post_session_login_alert(8, text, baseline + timedelta(seconds=1)))
        is True
    )
    assert not asyncio.run(
        pool._is_post_session_login_alert(
            8, text, baseline + timedelta(seconds=1), plain_text=False
        )
    )


def test_reconnect_catches_up_only_fresh_login_alerts(monkeypatch) -> None:
    monkeypatch.setattr(settings, "login_email_protection_enabled", True)
    monkeypatch.setattr(settings, "login_email_catchup_seconds", 180)
    now = datetime.now(UTC)
    def service_message(id, message, date, **overrides):
        fields = dict(out=False, sender_id=777000, media=None, fwd_from=None)
        return SimpleNamespace(id=id, message=message, date=date, **(fields | overrides))

    fresh = service_message(3, "Κωδικός σύνδεσης: 97588.", now - timedelta(seconds=30))
    old = service_message(2, "Login-code: 12345", now - timedelta(minutes=10))
    unrelated = service_message(1, "Two-Step Verification changed", now)
    outgoing = service_message(4, "Κωδικός σύνδεσης: 97588.", now, out=True)
    caption = service_message(5, "Κωδικός σύνδεσης: 97588.", now, media=object())
    forwarded = service_message(6, "Κωδικός σύνδεσης: 97588.", now, fwd_from=object())
    different_sender = service_message(7, "Κωδικός σύνδεσης: 97588.", now, sender_id=444000)
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[
        different_sender, forwarded, caption, outgoing, fresh, old, unrelated,
    ]))
    pool = ClientPool.__new__(ClientPool)
    pool.monitor_enabled = True
    pool._ingest_service_message = AsyncMock()

    asyncio.run(pool.catch_up_recent_login_alerts(8, client))

    pool._ingest_service_message.assert_awaited_once()
    assert pool._ingest_service_message.await_args.args[:4] == (8, 777000, 3, fresh.message)


def test_gmail_health_check_records_failure_and_recovery() -> None:
    reader = SimpleNamespace(
        validate_connection=AsyncMock(side_effect=RuntimeError("login failed"))
    )
    pool = ClientPool.__new__(ClientPool)
    pool.login_email_protector = SimpleNamespace(reader=reader)
    pool._login_email_health_lock = asyncio.Lock()
    pool.login_email_health_checked_at = None
    pool.login_email_health_error = None

    async def exercise() -> None:
        assert await pool.check_login_email_health() is False
        assert pool.login_email_health_checked_at is not None
        assert "login failed" in (pool.login_email_health_error or "")

        reader.validate_connection.side_effect = None
        assert await pool.check_login_email_health() is True
        assert pool.login_email_health_error is None

    asyncio.run(exercise())


def test_connected_account_ids_excludes_disconnected_clients() -> None:
    pool = ClientPool.__new__(ClientPool)
    pool.clients = {
        1: SimpleNamespace(is_connected=lambda: True),
        2: SimpleNamespace(is_connected=lambda: False),
    }
    assert pool.connected_account_ids == {1}


@pytest.mark.parametrize("rotation", [False, True])
def test_monitor_replaces_an_unresponsive_or_rotated_client(monkeypatch, rotation) -> None:
    old_client = AsyncMock(side_effect=TimeoutError)
    old_client.is_connected = lambda: True
    new_client = SimpleNamespace(
        connect=AsyncMock(),
        get_me=AsyncMock(return_value=object()),
        add_event_handler=lambda *args: None,
    )
    active_session = SimpleNamespace(id=2 if rotation else 1, session_encrypted="encrypted")
    pool = ClientPool(FakeSessionmaker(FakeSession(active_session)), SimpleNamespace())
    pool.clients[4] = old_client
    pool._client_session_ids[4] = 1
    pool.catch_up_recent_login_alerts = AsyncMock()
    monkeypatch.setattr(client_pool, "decrypt_text", lambda value: "")
    monkeypatch.setattr(client_pool, "TelegramClient", lambda *args: new_client)

    assert asyncio.run(pool.get_client(4, probe=True)) is new_client
    old_client.disconnect.assert_awaited_once()
    new_client.connect.assert_awaited_once()
    pool.catch_up_recent_login_alerts.assert_awaited_once_with(4, new_client)
    assert pool._client_session_ids == {4: active_session.id}
    assert old_client.await_count == (0 if rotation else 1)


def test_monitor_runtime_state_requires_a_live_task() -> None:
    pool = ClientPool.__new__(ClientPool)
    pool.monitor_enabled = True
    pool._monitor_task = SimpleNamespace(done=lambda: False)
    assert pool.service_monitor_running is True

    pool._monitor_task = SimpleNamespace(done=lambda: True)
    assert pool.service_monitor_running is False


def test_pending_aggregation_windows_are_restored_after_restart() -> None:
    pending = SimpleNamespace(id=91, account_id=4, status="waiting_window")

    class ScalarResult:
        def all(self):
            return [pending]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalars(self, statement):
            return ScalarResult()

    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(Session())
    pool._protection_tasks = set()
    pool.get_client = AsyncMock(return_value="client")
    pool.login_email_protector = SimpleNamespace(
        has_window_waiter=lambda event_id: False,
        has_change_in_progress=lambda account_id: False,
        wait_for_window=AsyncMock(),
    )

    async def exercise() -> None:
        await pool.restore_pending_protection_windows()
        await asyncio.sleep(0)

    asyncio.run(exercise())

    pool.get_client.assert_awaited_once_with(4)
    pool.login_email_protector.wait_for_window.assert_awaited_once_with(91, "client")


def test_waiting_email_is_resumed_without_sending_another_code() -> None:
    pending = SimpleNamespace(id=92, account_id=4, status="waiting_email")

    class ScalarResult:
        def all(self):
            return [pending]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def scalars(self, statement):
            return ScalarResult()

    pool = ClientPool.__new__(ClientPool)
    pool.sessionmaker = FakeSessionmaker(Session())
    pool._protection_tasks = set()
    pool.get_client = AsyncMock(return_value="client")
    pool.login_email_protector = SimpleNamespace(
        has_window_waiter=lambda event_id: False,
        has_change_in_progress=lambda account_id: False,
        resume_waiting_email=AsyncMock(),
    )

    async def exercise() -> None:
        await pool.restore_pending_protection_windows()
        await asyncio.sleep(0)

    asyncio.run(exercise())

    pool.get_client.assert_awaited_once_with(4)
    pool.login_email_protector.resume_waiting_email.assert_awaited_once_with(92, "client")
