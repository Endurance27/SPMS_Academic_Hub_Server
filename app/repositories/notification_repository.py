import uuid

from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.models.supporting import NotificationRead
from app.models.user import User
from app.repositories.base import BaseRepository


class NotificationRepository(BaseRepository[Notification]):
    def __init__(self, db: AsyncSession):
        super().__init__(Notification, db)

    async def _inbox(self, user_id: uuid.UUID, unread_only: bool):
        """Apply identical visibility to lists, counts and read receipts."""
        user = await self.db.get(User, user_id)
        if not user:
            return select(Notification, NotificationRead.read_at).where(False)
        broadcast = and_(
            Notification.recipient_id.is_(None),
            or_(
                Notification.audience_role.is_not(None),
                Notification.audience_department_id.is_not(None),
            ),
            or_(
                Notification.audience_role.is_(None), Notification.audience_role == user.role.value
            ),
            or_(
                Notification.audience_department_id.is_(None),
                Notification.audience_department_id == user.department_id,
            ),
        )
        query = (
            select(Notification, NotificationRead.read_at)
            .outerjoin(
                NotificationRead,
                and_(
                    NotificationRead.notification_id == Notification.id,
                    NotificationRead.user_id == user_id,
                ),
            )
            .where(or_(Notification.recipient_id == user_id, broadcast))
        )
        return query.where(NotificationRead.id.is_(None)) if unread_only else query

    async def get_user_notifications(
        self, user_id: uuid.UUID, unread_only: bool = False, skip: int = 0, limit: int = 50
    ) -> tuple[list, int]:
        query = await self._inbox(user_id, unread_only)
        total = await self.db.scalar(select(func.count()).select_from(query.subquery()))
        rows = await self.db.execute(
            query.order_by(Notification.created_at.desc(), Notification.id)
            .offset(skip)
            .limit(limit)
        )
        notifications = []
        for item, read_at in rows:
            item.is_read = read_at is not None
            item.read_at = read_at
            notifications.append(item)
        return notifications, total

    async def mark_as_read(
        self, notification_ids: list[uuid.UUID] | None, user_id: uuid.UUID
    ) -> None:
        query = await self._inbox(user_id, True)
        if notification_ids is not None:
            query = query.where(Notification.id.in_(notification_ids))
        values = query.with_only_columns(func.gen_random_uuid(), Notification.id, literal(user_id))
        await self.db.execute(
            insert(NotificationRead)
            .from_select(["id", "notification_id", "user_id"], values)
            .on_conflict_do_nothing()
        )

    async def get_unread_count(self, user_id: uuid.UUID) -> int:
        query = await self._inbox(user_id, True)
        return await self.db.scalar(select(func.count()).select_from(query.subquery()))
