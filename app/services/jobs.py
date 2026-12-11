from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Job, JobItem, TgAccount


async def require_job_accounts(session: AsyncSession, account_ids: list[int]) -> None:
    if not account_ids:
        raise ValueError("所选范围内没有可用账号")
    if any(not 1 <= account_id <= 2**31 - 1 for account_id in account_ids):
        raise ValueError("账号 ID 超出有效范围")
    # Hold account rows through job creation so deletion can see the submitted references.
    found = await session.scalars(
        select(TgAccount.id).where(TgAccount.id.in_(account_ids)).order_by(TgAccount.id)
        .with_for_update(read=True, key_share=True)
    )
    missing = set(account_ids).difference(found)
    if missing:
        labels = "、".join(str(account_id) for account_id in sorted(missing))
        raise ValueError(f"账号不存在或已删除：{labels}。请刷新账号列表后重试。")


async def create_job(session: AsyncSession, job_type: str, params: dict[str, Any]) -> Job:
    job = Job(type=job_type, status="running", params_json=params, started_at=datetime.now(timezone.utc))
    session.add(job)
    await session.flush()
    return job


async def add_job_item(
    session: AsyncSession,
    job: Job,
    account_id: int | None,
    target_ref: str | None,
    status: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> bool:
    if account_id is not None:
        current = await session.scalar(
            select(TgAccount.id).where(TgAccount.id == account_id)
            .with_for_update(read=True, key_share=True)
        )
        if current is None:
            return False
    session.add(
        JobItem(
            job_id=job.id,
            account_id=account_id,
            target_ref=target_ref,
            status=status,
            result_json=result,
            error=error,
        )
    )
    return True


async def finish_job(session: AsyncSession, job: Job, status: str, error: str | None = None) -> None:
    job.status = status
    job.error = error
    job.finished_at = datetime.now(timezone.utc)
