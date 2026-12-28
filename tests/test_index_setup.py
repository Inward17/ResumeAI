"""ensure_indexes: a unique index that can't be built is reported, and stops startup in strict mode."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pymongo.errors import DuplicateKeyError, OperationFailure

from app import database


def _db_failing(unique_fails: bool, plain_fails: bool):
    def collection(name):
        col = MagicMock()

        async def create_index(keys, **options):
            if options.get("unique") and unique_fails:
                raise DuplicateKeyError("E11000 duplicate key")
            if not options.get("unique") and plain_fails:
                raise OperationFailure("index build failed")
        col.create_index = AsyncMock(side_effect=create_index)
        return col
    fake = MagicMock()
    fake.__getitem__.side_effect = collection
    return fake


async def test_unique_failures_are_returned_and_logged_as_errors(caplog):
    with patch.object(database, "db", _db_failing(unique_fails=True, plain_fails=False)), \
         patch.object(database, "STRICT_INDEXES", False):
        failed = await database.ensure_indexes()
    assert "one_verification_per_candidate_version" in failed
    assert len(failed) == sum(1 for _, _, o in database._INDEXES if o.get("unique"))
    assert any(r.levelname == "ERROR" and "UNIQUE" in r.getMessage() for r in caplog.records)


async def test_plain_index_failures_stay_warnings():
    with patch.object(database, "db", _db_failing(unique_fails=False, plain_fails=True)), \
         patch.object(database, "STRICT_INDEXES", True):
        assert await database.ensure_indexes() == []


async def test_strict_mode_stops_startup_on_unique_failure():
    with patch.object(database, "db", _db_failing(unique_fails=True, plain_fails=False)), \
         patch.object(database, "STRICT_INDEXES", True):
        with pytest.raises(database.IndexSetupError):
            await database.ensure_indexes()


async def test_strict_mode_does_not_start_without_a_database():
    from app import main
    with patch.object(main, "ping_database", AsyncMock(return_value=False)), \
         patch.object(main, "STRICT_INDEXES", True), patch.object(main.task_queue, "start") as start:
        with pytest.raises(database.IndexSetupError):
            async with main.lifespan(main.app):
                pass
    start.assert_not_called()
