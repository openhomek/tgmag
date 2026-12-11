from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from telethon import TelegramClient, events, functions, types
from telethon.errors import AuthKeyDuplicatedError, UnauthorizedError
from telethon.sessions import StringSession

from app.config import settings
from app.db.models import LoginEmailProtectionEvent, ServiceMessage, TgAccount, TgSession
from app.services.account_deletion import AccountDeletionInProgress
from app.services.crypto import decrypt_text
from app.services.login_email_protection import (
    LoginEmailProtector,
    LoginEmailWindowNotice,
    is_login_email_protection_alert,
)

logger = logging.getLogger(__name__)
REALTIME_SERVICE_SOURCE_IDS = {777000}
CONNECT_TIMEOUT_SECONDS = 20
PROBE_TIMEOUT_SECONDS = 10
MONITOR_CONNECTION_LIMIT = 4


def is_plain_service_text(message: types.Message) -> bool:
    return message.fwd_from is None and (
        message.media is None
        or isinstance(message.media, (types.MessageMediaEmpty, types.MessageMediaWebPage))
    )


class ClientPool:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], bot: Bot):
        self.sessionmaker = sessionmaker
        self.bot = bot
        self.clients: dict[int, TelegramClient] = {}
        self._client_session_ids: dict[int, int] = {}
        self._client_locks: dict[int, asyncio.Lock] = {}
        self.monitor_enabled = True
        self._monitor_task: asyncio.Task[None] | None = None
        self.login_email_protector = LoginEmailProtector(
            sessionmaker, bot, get_client=self.get_client
        )
        self._protection_tasks: set[asyncio.Task[None]] = set()
        self._deleting_account_ids: set[int] = set()
        self._service_message_locks: dict[int, asyncio.Lock] = {}
        self._login_email_health_lock = asyncio.Lock()
        self.login_email_health_checked_at: datetime | None = None
        self.login_email_health_error: str | None = None

    @property
    def connected_account_ids(self) -> set[int]:
        return {account_id for account_id, client in self.clients.items() if client.is_connected()}

    @property
    def service_monitor_running(self) -> bool:
        """Report the task's real state instead of trusting the enabled flag alone."""
        task = self._monitor_task
        return bool(self.monitor_enabled and task is not None and not task.done())

    async def start_service_monitor(self) -> None:
        self.monitor_enabled = True
        await self.connect_all_active()
        if settings.login_email_protection_enabled:
            await self.check_login_email_health()
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(
                self._monitor_loop(),
                name="telegram-service-monitor",
            )
        await self.restore_pending_protection_windows()

    async def restore_pending_protection_windows(self) -> None:
        async with self.sessionmaker() as session:
            events_to_restore = list(
                (
                    await session.scalars(
                        select(LoginEmailProtectionEvent)
                        .where(
                            LoginEmailProtectionEvent.status.in_(
                                {"waiting_window", "waiting_email"}
                            ),
                            LoginEmailProtectionEvent.parent_event_id.is_(None),
                        )
                        .order_by(LoginEmailProtectionEvent.window_ends_at)
                    )
                ).all()
            )
        for event in events_to_restore:
            if event.status == "waiting_window" and self.login_email_protector.has_window_waiter(
                event.id
            ):
                continue
            if (
                event.status == "waiting_email"
                and self.login_email_protector.has_change_in_progress(event.account_id)
            ):
                continue
            try:
                client = await self.get_client(event.account_id)
            except Exception:
                logger.exception(
                    "Failed to restore login email window %s for account %s",
                    event.id,
                    event.account_id,
                )
                continue
            if event.status == "waiting_email":
                coroutine = self.login_email_protector.resume_waiting_email(event.id, client)
                task_name = f"login-email-resume-{event.id}"
            else:
                coroutine = self.login_email_protector.wait_for_window(event.id, client)
                task_name = f"login-email-window-{event.id}"
            task = asyncio.create_task(coroutine, name=task_name)
            self._track_protection_task(task)

    async def stop_service_monitor(self) -> None:
        self.monitor_enabled = False
        task, self._monitor_task = self._monitor_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        protection_tasks = list(self._protection_tasks)
        for protection_task in protection_tasks:
            protection_task.cancel()
        if protection_tasks:
            await asyncio.gather(*protection_tasks, return_exceptions=True)
        await self.disconnect_all()

    async def _monitor_loop(self) -> None:
        while self.monitor_enabled:
            await asyncio.sleep(max(30, settings.service_monitor_interval_seconds))
            if not self.monitor_enabled:
                break
            try:
                await self.connect_all_active(probe=True)
                await self.restore_pending_protection_windows()
            except Exception:
                logger.exception("Periodic Telegram client reconnect failed")

    async def connect_all_active(self, *, probe: bool = False) -> None:
        async with self.sessionmaker() as session:
            rows = await session.scalars(
                select(TgSession.account_id)
                .where(TgSession.is_active.is_(True))
                .order_by(TgSession.account_id)
            )
            account_ids = list(rows.all())
        slots = asyncio.Semaphore(MONITOR_CONNECTION_LIMIT)

        async def connect(account_id: int) -> None:
            async with slots:
                try:
                    await self.get_client(account_id, probe=probe)
                except Exception:
                    logger.exception("Failed to connect account %s", account_id)

        await asyncio.gather(*(connect(account_id) for account_id in account_ids))

    async def disconnect_all(self) -> None:
        for account_id in list(self.clients):
            await self.drop(account_id)

    async def check_login_email_health(self) -> bool:
        """Validate the configured IMAP mailbox and retain the real runtime result."""
        async with self._login_email_health_lock:
            self.login_email_health_checked_at = datetime.now(UTC)
            try:
                await self.login_email_protector.reader.validate_connection()
            except Exception as exc:
                self.login_email_health_error = f"{type(exc).__name__}: {str(exc)[:500]}"
                logger.exception("Login email protection Gmail health check failed")
                return False
            self.login_email_health_error = None
            return True

    def _track_protection_task(self, task: asyncio.Task[None]) -> None:
        self._protection_tasks.add(task)
        task.add_done_callback(self._protection_task_done)

    def _protection_task_done(self, task: asyncio.Task[None]) -> None:
        self._protection_tasks.discard(task)
        if task.cancelled():
            return
        exception = task.exception()
        if exception is not None:
            logger.error(
                "Unhandled login email protection task failure",
                exc_info=(type(exception), exception, exception.__traceback__),
            )

    async def drop(self, account_id: int) -> None:
        async with self._client_locks.setdefault(account_id, asyncio.Lock()):
            await self._drop_client(account_id)

    async def _drop_client(self, account_id: int) -> None:
        client = self.clients.pop(account_id, None)
        self._client_session_ids.pop(account_id, None)
        if client:
            await self._disconnect_client(account_id, client)

    @staticmethod
    async def _disconnect_client(account_id: int, client: TelegramClient) -> None:
        try:
            await client.disconnect()
        except Exception:
            logger.exception("Failed to disconnect account %s", account_id)

    async def begin_account_deletion(self, account_id: int) -> None:
        """Fence the account from reconnects, disconnect it, and cancel its protection workers."""
        async with self._client_locks.setdefault(account_id, asyncio.Lock()):
            if account_id in self._deleting_account_ids:
                raise AccountDeletionInProgress("账号正在删除，请勿重复操作")
            self._deleting_account_ids.add(account_id)
        try:
            # Disconnect first so an in-flight update cannot create a new protection
            # event after we take the snapshot of tasks to cancel.
            await self.drop(account_id)
            async with self.sessionmaker() as session:
                event_ids = set(
                    (
                        await session.scalars(
                            select(LoginEmailProtectionEvent.id).where(
                                LoginEmailProtectionEvent.account_id == account_id
                            )
                        )
                    ).all()
                )
            correlated_tasks = {
                task
                for task in self._protection_tasks
                if not task.done()
                and any(task.get_name().endswith(f"-{event_id}") for event_id in event_ids)
            }
            for task in correlated_tasks:
                task.cancel()
            if correlated_tasks:
                await asyncio.gather(*correlated_tasks, return_exceptions=True)
            await self.login_email_protector.cancel_account_tasks(account_id, event_ids)
            self._service_message_locks.pop(account_id, None)
        except (Exception, asyncio.CancelledError):
            await self.end_account_deletion(account_id)
            raise

    async def end_account_deletion(self, account_id: int) -> None:
        self._deleting_account_ids.discard(account_id)

    async def retry_login_email_protection(self, event_id: int, domain: str) -> None:
        async with self.sessionmaker() as session:
            event = await session.get(LoginEmailProtectionEvent, event_id)
            if event is None:
                raise ValueError("保护事件不存在")
            account_id = event.account_id
        client = await self.get_client(account_id)

        async def run() -> None:
            try:
                await self.login_email_protector.retry(event_id, domain, client)
            except Exception:
                logger.exception(
                    "Manual login email protection retry failed for event %s", event_id
                )

        task = asyncio.create_task(run(), name=f"login-email-protection-retry-{event_id}")
        self._track_protection_task(task)

    async def get_client(self, account_id: int, *, probe: bool = False) -> TelegramClient:
        async with self._client_locks.setdefault(account_id, asyncio.Lock()):
            if account_id in self._deleting_account_ids:
                raise ValueError(f"账号 {account_id} 正在删除")
            async with self.sessionmaker() as session:
                tg_session = await session.scalar(
                    select(TgSession)
                    .where(TgSession.account_id == account_id, TgSession.is_active.is_(True))
                    .order_by(TgSession.id.desc())
                    .limit(1)
                )
            if tg_session is None:
                await self._drop_client(account_id)
                raise ValueError(f"账号 {account_id} 没有可用 session")
            existing = self.clients.get(account_id)
            if (
                existing is not None
                and self._client_session_ids.get(account_id) == tg_session.id
                and existing.is_connected()
            ):
                if not probe:
                    return existing
                try:
                    async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                        await existing(functions.updates.GetStateRequest(), flood_sleep_threshold=0)
                except (TimeoutError, OSError):
                    logger.warning("Telegram connection stopped responding for account %s", account_id)
                except (AuthKeyDuplicatedError, UnauthorizedError) as exc:
                    await self._drop_client(account_id)
                    await self._mark_session_invalid(account_id, tg_session.id, str(exc))
                    raise ValueError(f"账号 {account_id} session 已失效，请重新登录") from exc
                else:
                    return existing
            await self._drop_client(account_id)
            client = TelegramClient(
                StringSession(decrypt_text(tg_session.session_encrypted)),
                settings.tg_api_id,
                settings.tg_api_hash,
            )
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    await client.connect()
                    user = await client.get_me()
                if user is None:
                    await self._mark_session_invalid(
                        account_id, tg_session.id, "session 未授权或已失效"
                    )
                    raise ValueError(f"账号 {account_id} session 已失效，请重新登录")
                client.add_event_handler(
                    lambda event: self._handle_service_message(account_id, event),
                    events.NewMessage(incoming=True, from_users=REALTIME_SERVICE_SOURCE_IDS),
                )
                self.clients[account_id] = client
                self._client_session_ids[account_id] = tg_session.id
                await self.catch_up_recent_login_alerts(account_id, client)
            except AuthKeyDuplicatedError as exc:
                if self.clients.get(account_id) is client:
                    await self._drop_client(account_id)
                else:
                    await self._disconnect_client(account_id, client)
                await self._mark_session_invalid(account_id, tg_session.id, str(exc))
                raise ValueError(f"账号 {account_id} session 授权密钥已失效，请重新登录") from exc
            except (Exception, asyncio.CancelledError):
                if self.clients.get(account_id) is client:
                    await self._drop_client(account_id)
                else:
                    await self._disconnect_client(account_id, client)
                raise
            return client

    async def _mark_session_invalid(self, account_id: int, session_id: int, error: str) -> None:
        async with self.sessionmaker() as session:
            account = await session.get(TgAccount, account_id, with_for_update=True)
            result = await session.execute(
                update(TgSession)
                .where(
                    TgSession.id == session_id,
                    TgSession.account_id == account_id,
                    TgSession.is_active.is_(True),
                )
                .values(is_active=False, rotated_at=datetime.now(UTC))
            )
            if account is not None and result.rowcount:
                account.status = "session_invalid"
                account.last_error = error[:2000]
            await session.commit()

    async def catch_up_recent_login_alerts(
        self,
        account_id: int,
        client: TelegramClient,
    ) -> None:
        catchup_seconds = settings.login_email_catchup_seconds
        if (
            not self.monitor_enabled
            or not settings.login_email_protection_enabled
            or not catchup_seconds
        ):
            return
        cutoff = datetime.now(UTC) - timedelta(seconds=catchup_seconds)
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                messages = await client.get_messages(777000, limit=10)
        except Exception:
            logger.exception("Failed to catch up recent 777000 messages for account %s", account_id)
            return
        for message in reversed(messages):
            if message.out or message.sender_id != 777000:
                continue
            text = message.message or ""
            received_at = message.date or datetime.now(UTC)
            if received_at.tzinfo is None:
                received_at = received_at.replace(tzinfo=UTC)
            plain_text = is_plain_service_text(message)
            if received_at < cutoff or not is_login_email_protection_alert(text, plain_text=plain_text):
                continue
            await self._ingest_service_message(
                account_id,
                777000,
                int(message.id),
                text,
                received_at,
                client,
                plain_text=plain_text,
            )

    def _schedule_login_email_window(
        self,
        notice: LoginEmailWindowNotice,
        client: TelegramClient,
    ) -> None:
        if not notice.starts_new_window:
            return
        task = asyncio.create_task(
            self.login_email_protector.wait_for_window(notice.event_id, client),
            name=f"login-email-window-{notice.event_id}",
        )
        self._track_protection_task(task)

    @staticmethod
    def _window_notice_text(notice: LoginEmailWindowNotice) -> str:
        deadline = notice.window_ends_at
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        hours = notice.window_hours
        if notice.starts_new_window and hours == 0:
            return (
                "⚡ 已触发即时登录邮箱保护\n"
                f"当前累计：{notice.alert_count} 次\n"
                "系统正在立即换绑登录邮箱并等待验证邮件。"
            )
        if not notice.starts_new_window and deadline <= datetime.now(UTC):
            return (
                "🔄 登录邮箱保护正在处理\n"
                f"当前累计：{notice.alert_count} 次\n"
                "这条新提醒已合并，本次不会重复换绑或重复发码。"
            )
        heading = (
            f"🕗 已开启 {hours} 小时登录邮箱保护窗口"
            if notice.starts_new_window
            else "🕗 当前处于登录邮箱保护窗口"
        )
        return (
            f"{heading}\n"
            f"截止时间：{deadline.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
            f"当前累计：{notice.alert_count} 次\n"
            "窗口内仅转发提醒，不换绑且不顺延；到期后自动换绑并发送汇总。"
        )

    async def _is_post_session_login_alert(
        self,
        account_id: int,
        text: str,
        received_at: datetime,
        *,
        plain_text: bool = True,
    ) -> bool:
        """Only protect login alerts created after the active session was admitted."""
        if not is_login_email_protection_alert(text, plain_text=plain_text):
            return False
        async with self.sessionmaker() as session:
            session_created_at = await session.scalar(
                select(TgSession.created_at)
                .where(TgSession.account_id == account_id, TgSession.is_active.is_(True))
                .order_by(TgSession.id.desc())
                .limit(1)
            )
        if session_created_at is None:
            logger.warning(
                "Ignoring login alert for account %s because no active session baseline exists",
                account_id,
            )
            return False
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=UTC)
        if session_created_at.tzinfo is None:
            session_created_at = session_created_at.replace(tzinfo=UTC)
        return received_at > session_created_at

    async def _ingest_service_message(
        self,
        account_id: int,
        source_user_id: int,
        message_id: int,
        text: str,
        received_at: datetime,
        client: TelegramClient,
        *,
        plain_text: bool = True,
    ) -> None:
        lock = self._service_message_locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            async with self.sessionmaker() as session:
                record = await session.scalar(
                    select(ServiceMessage).where(
                        ServiceMessage.account_id == account_id,
                        ServiceMessage.source_user_id == source_user_id,
                        ServiceMessage.message_id == message_id,
                    )
                )
                created = record is None
                if record is None:
                    record = ServiceMessage(
                        account_id=account_id,
                        source_user_id=source_user_id,
                        message_id=message_id,
                        text_hash=text_hash,
                        text=text,
                        text_preview=text[:1000],
                        received_at=received_at,
                        notified_at=datetime.now(UTC),
                    )
                    session.add(record)
                    await session.flush()
                elif text and (
                    record.text != text
                    or record.text_preview != text[:1000]
                    or record.text_hash != text_hash
                ):
                    record.text = text
                    record.text_preview = text[:1000]
                    record.text_hash = text_hash
                await session.commit()
                service_message_id = record.id

        # The alert used to create/import the current Session predates that
        # Session and is only the enrollment baseline. Protect strictly newer
        # alerts, including existing rows saved by a manual history pull.
        window_notice = None
        if source_user_id == 777000 and await self._is_post_session_login_alert(
            account_id, text, received_at, plain_text=plain_text
        ):
            try:
                window_notice = await self.login_email_protector.record_alert(
                    account_id, service_message_id
                )
                if window_notice is not None:
                    self._schedule_login_email_window(window_notice, client)
            except Exception:
                logger.exception(
                    "Failed to record login email protection window for account %s",
                    account_id,
                )
        elif source_user_id == 777000 and is_login_email_protection_alert(text, plain_text=plain_text):
            logger.info(
                "Stored baseline login alert without protection for account %s, message %s",
                account_id,
                message_id,
            )
        if not created:
            return
        notification_text = (
            f"服务消息\n账号ID: {account_id}\n来源: {source_user_id}\n"
            f"消息ID: {message_id}\n内容:\n{text[:3500]}"
        )
        if window_notice is not None:
            notification_text += f"\n\n{self._window_notice_text(window_notice)}"
        for admin_id in settings.admin_ids:
            try:
                await self.bot.send_message(admin_id, notification_text)
            except TelegramAPIError:
                logger.warning(
                    "Failed to notify admin %s for service message %s",
                    admin_id,
                    message_id,
                    exc_info=True,
                )
            except Exception:
                logger.exception("Unexpected notify failure for admin %s", admin_id)

    async def _handle_service_message(
        self, account_id: int, event: events.NewMessage.Event
    ) -> None:
        if not self.monitor_enabled or account_id in self._deleting_account_ids:
            return
        if not event.is_private:
            return
        source_user_id = int(event.sender_id or 0)
        if source_user_id <= 0:
            return
        if source_user_id == settings.bot_user_id:
            return
        if source_user_id not in REALTIME_SERVICE_SOURCE_IDS:
            return
        text = event.raw_text or ""
        if not text.strip():
            return
        received_at = event.message.date or datetime.now(UTC)
        client = self.clients.get(account_id)
        if client is None:
            logger.error("Received a service message for untracked account %s", account_id)
            return
        await self._ingest_service_message(
            account_id,
            source_user_id,
            int(event.message.id),
            text,
            received_at,
            client,
            plain_text=is_plain_service_text(event.message),
        )
