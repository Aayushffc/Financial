"""Shared pytest configuration and fixtures."""

from collections.abc import AsyncGenerator

import pytest


@pytest.fixture
async def sample_async_fixture() -> AsyncGenerator[None]:
    """Placeholder async fixture to verify pytest-asyncio setup.

    Replace or expand with database session and httpx AsyncClient fixtures
    once `app.db.session` and `app.main` are implemented.
    """
    yield
