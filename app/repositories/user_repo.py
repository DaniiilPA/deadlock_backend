import uuid
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.models import User
from typing import Sequence

class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_email(self, email: str, include_deleted: bool = False) -> User | None:
        stmt = select(User).where(User.email == email)
        if not include_deleted:
            stmt = stmt.where(User.deleted_at.is_(None))
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_active_by_id(self, user_id: uuid.UUID) -> User | None:
        stmt = select(User).where(
            User.id == user_id,
            User.deleted_at.is_(None),
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    def add(self, user: User) -> None:
        self._session.add(user)

    async def list_all_active(
        self, *, limit: int = 50, offset: int = 0
    ) -> Sequence[User]:
        stmt = (
            select(User)
            .where(User.deleted_at.is_(None))
            .order_by(User.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        return (await self._session.scalars(stmt)).all()

    async def list_active_admin_ids(self, *, for_update: bool = False) -> list[uuid.UUID]:
        stmt = (
            select(User.id)
            .where(
                User.deleted_at.is_(None),
                User.roles.any("admin"),
            )
            .order_by(User.id.asc())
        )
        if for_update:
            stmt = stmt.with_for_update()
        return list((await self._session.scalars(stmt)).all())
