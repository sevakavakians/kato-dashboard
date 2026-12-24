"""Sessions as KATO keeps them: the dashboard lists, counts, deletes and cleans them up correctly.

KATO stores a session as the record kato:session:<session_id> (with its TTL), lists the live ones in the set
kato:session:_active_index (no TTL; KATO's session counts read it), and points kato:session:node:<node>:active
at a node's latest session. A session that expires leaves its id in the index and may leave its node's pointer.
"""
import pytest

from app.services.session_manager import get_session_manager

PREFIX = "kato:session:"                   # KATO's session keys
ACTIVE_INDEX = f"{PREFIX}_active_index"


@pytest.fixture
async def index_kept(redis):
    """Put the active index back afterwards, whatever a test (or the code it tests) did to it."""
    members = await redis.smembers(ACTIVE_INDEX)
    yield
    if members:
        await redis.sadd(ACTIVE_INDEX, *members)


def _expire(redis, session_id: str):
    """What Redis does when a session's TTL runs out: the record goes, nothing else."""
    return redis.delete(f"{PREFIX}{session_id}")


async def test_cleanup_keeps_the_active_index_and_removes_only_what_expired(
        redis, kato, node_id, open_session, index_kept):
    live, expired = open_session(node_id), open_session(f"{node_id}_b")
    # KATO's node pointers, as its get-or-create path writes them: one names the live session, one the other.
    live_pointer, stale_pointer = f"{PREFIX}node:{node_id}:active", f"{PREFIX}node:{node_id}_b:active"
    await redis.set(live_pointer, live, ex=3600)
    await redis.set(stale_pointer, expired, ex=3600)
    await _expire(redis, expired)

    result = await get_session_manager().cleanup_expired_session_keys()

    assert result["success"], result
    assert await redis.exists(ACTIVE_INDEX), "the active index KATO counts sessions with was deleted"
    assert await redis.sismember(ACTIVE_INDEX, live), "a live session was dropped from the index"
    assert not await redis.sismember(ACTIVE_INDEX, expired), "the expired session's id is still indexed"
    assert not await redis.exists(stale_pointer), "the pointer to the expired session is still there"
    assert await redis.get(live_pointer) == live, "the pointer to the live session was removed"
    assert kato.get(f"/sessions/{live}").status_code == 200, "the live session is gone"
    await redis.delete(live_pointer)


async def test_sessions_are_listed_with_their_real_ids(node_id, open_session):
    session_id = open_session(node_id)

    listed = await get_session_manager().list_sessions(search=node_id)

    assert [(s["session_id"], s["node_id"]) for s in listed["sessions"]] == [(session_id, node_id)], listed
    one = await get_session_manager().get_session_by_id(session_id)
    assert one and one["node_id"] == node_id and one["created_at"] and one["last_active"]


async def test_deleting_sessions_goes_through_kato(redis, kato, node_id, open_session):
    first, second = open_session(node_id), open_session(node_id)

    result = await get_session_manager().bulk_delete_sessions([first, second])

    assert result["deleted_count"] == 2, result
    for session_id in (first, second):
        assert kato.get(f"/sessions/{session_id}").status_code == 404, f"{session_id} is still open"
        assert not await redis.sismember(ACTIVE_INDEX, session_id)


async def test_the_session_events_read_katos_count(kato, node_id, open_session):
    from app.services.session_events import SessionEventManager

    open_session(node_id)
    manager = SessionEventManager()
    await manager.check_session_changes()          # the first check records the count it read
    expected = kato.get("/sessions/count").json()["active_session_count"]

    assert expected > 0 and manager._last_session_count == expected


async def test_session_trends_read_the_session_records(node_id, open_session):
    from app.services.analytics import get_session_duration_trends

    open_session(node_id)
    trends = await get_session_duration_trends(period_hours=24)

    assert "error" not in trends, trends
    assert trends["total_sessions"] >= 1, trends
