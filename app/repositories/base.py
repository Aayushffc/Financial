"""Generic base repository providing common async SQLAlchemy CRUD helpers."""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base


class BaseRepository[ModelT: Base]:
    """Base repository encapsulating common async session operations."""

    model: type[ModelT]

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, entity_id: uuid.UUID) -> ModelT | None:
        """Fetch a single entity by primary key ``id``."""
        stmt = select(self.model).where(self.model.id == entity_id)  # type: ignore[attr-defined]
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def add(self, instance: ModelT) -> ModelT:
        """Stage a new model instance in the session and flush."""
        self.session.add(instance)
        await self.session.flush()
        return instance

    async def delete(self, instance: ModelT) -> None:
        """Mark an existing instance for deletion and flush."""
        await self.session.delete(instance)
        await self.session.flush()

    async def flush(self) -> None:
        """Flush pending session changes to the database."""
        await self.session.flush()

    async def refresh(
        self,
        instance: ModelT,
        *,
        attribute_names: Sequence[str] | None = None,
    ) -> ModelT:
        """Reload attributes on an instance after flush/update."""
        await self.session.refresh(instance, attribute_names=attribute_names)
        return instance
