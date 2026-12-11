from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cryptography.fernet import InvalidToken
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    AccountSecurity,
    Admin,
    AuditLog,
    Job,
    JobItem,
    LoginEmailProtectionEvent,
    LoginEmailWhitelist,
    PrivacySettings,
    ServiceMessage,
    SpamCheck,
    TempMailMessage,
    TgAccount,
    TgSession,
)
from app.services.audit import audit
from app.services.crypto import decrypt_text
from app.services.pagination import ACCOUNT_CAPACITY_LOCK_ID

if TYPE_CHECKING:
    from app.tg.client_pool import ClientPool

logger = logging.getLogger(__name__)


class AccountNotFound(ValueError):
    pass


class AccountDeletionInProgress(ValueError):
    pass


@dataclass(frozen=True)
class AccountDeletionResult:
    account_id: int
    phone_masked: str
    deleted_rows: int


def account_owned_delete_statements(account_id: int) -> tuple[Any, ...]:
    """Build narrowly scoped statements in foreign-key-safe deletion order."""
    return (
        delete(LoginEmailProtectionEvent).where(
            LoginEmailProtectionEvent.account_id == account_id
        ),
        delete(LoginEmailWhitelist).where(LoginEmailWhitelist.account_id == account_id),
        delete(ServiceMessage).where(ServiceMessage.account_id == account_id),
        delete(SpamCheck).where(SpamCheck.account_id == account_id),
        delete(PrivacySettings).where(PrivacySettings.account_id == account_id),
        delete(AccountSecurity).where(AccountSecurity.account_id == account_id),
        delete(TgSession).where(TgSession.account_id == account_id),
        delete(JobItem).where(JobItem.account_id == account_id),
        delete(AuditLog).where(
            AuditLog.entity_type == "account",
            AuditLog.entity_id == str(account_id),
        ),
        delete(TgAccount).where(TgAccount.id == account_id),
    )


def _without_account_reference(value: Any, account_id: int, key: str | None = None) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for child_key, child_value in value.items():
            if child_key == "account_id" and str(child_value) == str(account_id):
                continue
            cleaned[child_key] = _without_account_reference(child_value, account_id, child_key)
        return cleaned
    if isinstance(value, list):
        values = value
        if key in {"accounts", "account_ids"}:
            values = [item for item in value if str(item) != str(account_id)]
        return [_without_account_reference(item, account_id) for item in values]
    return value


async def delete_managed_account(
    sessionmaker: async_sessionmaker[AsyncSession],
    client_pool: ClientPool,
    account_id: int,
    admin_user_id: int,
) -> AccountDeletionResult:
    if not 1 <= account_id <= 2**31 - 1:
        raise AccountNotFound("账号不存在或已被删除")
    await client_pool.begin_account_deletion(account_id)
    try:
        async with sessionmaker.begin() as session:
            admin = await session.scalar(select(Admin).where(Admin.telegram_user_id == admin_user_id))
            return await delete_account_records(session, account_id, admin)
    finally:
        await client_pool.end_account_deletion(account_id)


async def account_mail_recipients(session: AsyncSession, account_id: int) -> set[str]:
    event = LoginEmailProtectionEvent
    encrypted_targets = await session.scalars(
        select(event.target_email_encrypted).where(
            event.account_id == account_id, event.target_email_encrypted.is_not(None)
        )
    )
    recipients: set[str] = set()
    for encrypted_target in encrypted_targets:
        try:
            if recipient := decrypt_text(encrypted_target):
                recipients.add(recipient.lower())
        except (InvalidToken, ValueError):
            logger.warning("Could not decrypt a temp-mail target for account %s", account_id)
    if not recipients:
        return recipients

    others = await session.stream_scalars(
        select(event.target_email_encrypted).where(
            event.account_id != account_id, event.target_email_encrypted.is_not(None)
        ).execution_options(yield_per=500)
    )
    try:
        async for encrypted_target in others:
            try:
                if recipient := decrypt_text(encrypted_target):
                    recipients.discard(recipient.lower())
            except (InvalidToken, ValueError):
                continue
            if not recipients:
                break
    finally:
        await others.close()
    return recipients


async def delete_account_records(
    session: AsyncSession,
    account_id: int,
    admin: Admin | None,
) -> AccountDeletionResult:
    """Remove one account and every active database record that identifies it."""
    await session.execute(text(f"SELECT pg_advisory_xact_lock({ACCOUNT_CAPACITY_LOCK_ID})"))
    account = await session.get(TgAccount, account_id, with_for_update=True)
    if account is None:
        raise AccountNotFound("账号不存在或已被删除")
    phone_masked = account.phone_masked

    target_emails = await account_mail_recipients(session, account_id)

    # A batch may be queued or interrupted with account references only in
    # its JSON payload. Read each job directly so JSON never participates in DISTINCT.
    jobs = await session.stream_scalars(select(Job).execution_options(yield_per=500))
    try:
        async for job in jobs:
            cleaned = _without_account_reference(job.params_json, account_id)
            if cleaned != job.params_json:
                job.params_json = cleaned
    finally:
        await jobs.close()

    audit_rows = await session.stream_scalars(select(AuditLog).execution_options(yield_per=500))
    try:
        async for row in audit_rows:
            if row.entity_type == "account" and row.entity_id == str(account_id):
                continue
            cleaned = _without_account_reference(row.payload_json, account_id)
            if cleaned != row.payload_json:
                row.payload_json = cleaned
    finally:
        await audit_rows.close()

    deleted_rows = 0
    for statement in account_owned_delete_statements(account_id):
        result = await session.execute(statement)
        deleted_rows += max(int(result.rowcount or 0), 0)

    if target_emails:
        result = await session.execute(
            delete(TempMailMessage).where(TempMailMessage.recipient.in_(target_emails))
        )
        deleted_rows += max(int(result.rowcount or 0), 0)

    # Preserve only the fact that an administrator performed a deletion. This entry
    # intentionally contains no account id, phone, username, Session, or other link
    # back to the removed account.
    await audit(
        session,
        admin,
        "account_deleted",
        "system",
        payload={"removed": True},
    )
    await session.flush()
    return AccountDeletionResult(account_id, phone_masked, deleted_rows)
