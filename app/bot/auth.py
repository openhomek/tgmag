from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy import select

from app.config import settings
from app.db.models import Admin


class AdminOnlyMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message):
            user = event.from_user
            message = event
        elif isinstance(event, CallbackQuery):
            user = event.from_user
            message = event.message
        else:
            return await handler(event, data)
        if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE or user is None:
            if isinstance(event, CallbackQuery):
                await event.answer("请在 Bot 私聊中操作。", show_alert=True)
            return None
        sessionmaker = data["sessionmaker"]
        async with sessionmaker() as session:
            admin = await session.scalar(
                select(Admin).where(
                    Admin.telegram_user_id == user.id,
                )
            )
            allowed = admin.is_active if admin is not None else user.id in settings.admin_ids
            if not allowed:
                if isinstance(event, CallbackQuery):
                    await event.answer("未授权。", show_alert=True)
                else:
                    await event.answer("未授权。")
                return None
            data["admin"] = admin if admin and admin.is_active else None
        return await handler(event, data)
