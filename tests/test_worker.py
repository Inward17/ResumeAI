"""Unit tests for standalone worker entrypoint (Issue #216)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import worker


async def test_worker_exits_when_mongodb_unreachable():
    with patch.object(worker, "ping_database", new=AsyncMock(return_value=False)):
        with pytest.raises(SystemExit, match="Cannot reach MongoDB"):
            await worker.main()


async def test_worker_starts_and_stops_cleanly():
    fake_stop = MagicMock()
    fake_stop.wait = AsyncMock(return_value=True)
    fake_client = MagicMock()
    with (
        patch.object(worker, "ping_database", new=AsyncMock(return_value=True)),
        patch.object(worker, "ensure_indexes", new=AsyncMock()) as ensure_idx,
        patch.object(worker.telemetry, "setup") as tel_setup,
        patch.object(worker.telemetry, "shutdown") as tel_shutdown,
        patch.object(worker.task_queue, "start") as q_start,
        patch.object(worker.task_queue, "stop", new=AsyncMock()) as q_stop,
        patch.object(worker, "client", fake_client),
        patch.object(asyncio, "Event", return_value=fake_stop),
    ):
        await worker.main()

    ensure_idx.assert_awaited_once()
    tel_setup.assert_called_once()
    q_start.assert_called_once()
    q_stop.assert_awaited_once()
    fake_client.close.assert_called_once()
    tel_shutdown.assert_called_once()
