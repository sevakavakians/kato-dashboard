"""
Session Manager Service

Lists KATO's sessions by reading KATO's own session records in Redis (KATO has
no endpoint that lists sessions), and changes them only through KATO's API.

KATO keeps, under the prefix ``kato:session:``:

- ``kato:session:<session_id>``: one JSON record per session (``session_id``
  starts with ``session-``), with the session's TTL. Redis removes it when the
  session expires.
- ``kato:session:_active_index``: a set of the live session ids, with no TTL.
  KATO's session counts (``/sessions/count``, ``/metrics``, ``/health``) read
  it, so it must never be deleted.
- ``kato:session:node:<node_id>:active``: the id of a node's latest session.

A session that expired leaves its id in the index and may leave its node's
pointer behind. ``cleanup_expired_session_keys`` removes exactly those; it
never deletes a session record or the index.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.db.redis_client import get_redis_client

logger = logging.getLogger("kato_dashboard.services.session_manager")

PREFIX = "kato:session:"
SESSION_PATTERN = f"{PREFIX}session-*"
ACTIVE_INDEX = f"{PREFIX}_active_index"
NODE_POINTER_PATTERN = f"{PREFIX}node:*:active"

# Delete a node pointer only if it still names the stale session, as KATO does:
# a newer session for the same node keeps its pointer.
_DELETE_IF_EQUALS = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _session_from_record(record: Dict[str, Any], ttl: Optional[int]) -> Dict[str, Any]:
    """The dashboard's view of one KATO session record."""
    return {
        "session_id": record.get("session_id"),
        "node_id": record.get("node_id"),
        "created_at": record.get("created_at"),
        "last_active": record.get("last_accessed"),
        "expires_at": record.get("expires_at"),
        "ttl_seconds": record.get("ttl_seconds"),
        "ttl_remaining": ttl if ttl is not None and ttl >= 0 else None,
        "stm_length": len(record.get("stm") or []),
        "access_count": record.get("access_count"),
        "metadata": record.get("metadata") or {},
        # KATO deletes a session's record when it expires, so a record that
        # exists is a live session.
        "status": "active",
        "source": "redis",
    }


class SessionManager:
    """Reads KATO's session records from Redis; changes sessions through KATO's API."""

    async def _read_session(self, client, key: str) -> Optional[Dict[str, Any]]:
        raw = await client.get(key)
        if not raw:
            return None
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning(f"Session record {key} is not JSON")
            return None
        return _session_from_record(record, await client.ttl(key))

    async def _all_sessions(self) -> List[Dict[str, Any]]:
        client = await get_redis_client()
        sessions = []
        async for key in client.scan_iter(match=SESSION_PATTERN, count=1000):
            session = await self._read_session(client, key)
            if session:
                sessions.append(session)
        return sessions

    async def list_sessions(
        self,
        skip: int = 0,
        limit: int = 50,
        status: Optional[str] = None,
        search: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        List KATO's sessions, most recently used first.

        Args:
            skip: Number of sessions to skip
            limit: Maximum number of sessions to return
            status: Only sessions with this status ("active" is the only one KATO keeps)
            search: Only sessions whose session_id or node_id contains this text

        Returns:
            Dict with sessions list, total count, and pagination info
        """
        try:
            sessions = await self._all_sessions()
            if status:
                sessions = [s for s in sessions if s.get("status") == status]
            if search:
                needle = search.lower()
                sessions = [s for s in sessions
                            if needle in (s.get("session_id") or "").lower()
                            or needle in (s.get("node_id") or "").lower()]
            sessions.sort(key=lambda s: (s.get("last_active") or "", s.get("session_id") or ""), reverse=True)
            total = len(sessions)
            return {
                "sessions": sessions[skip:skip + limit],
                "total": total,
                "skip": skip,
                "limit": limit,
                "page": skip // limit + 1 if limit > 0 else 1,
                "pages": (total + limit - 1) // limit if limit > 0 else 1,
                "source": "redis"
            }
        except Exception as e:
            logger.error(f"Failed to list sessions: {e}")
            return {"sessions": [], "total": 0, "skip": skip, "limit": limit, "error": str(e)}

    async def get_session_by_id(self, session_id: str) -> Optional[Dict[str, Any]]:
        """One KATO session record, or None if KATO holds no session with this id."""
        try:
            client = await get_redis_client()
            return await self._read_session(client, f"{PREFIX}{session_id}")
        except Exception as e:
            logger.error(f"Failed to get session {session_id}: {e}")
            return None

    async def delete_session(self, session_id: str) -> bool:
        """
        Delete a session through KATO's API.

        KATO's DELETE /sessions/{id} also removes the session's learn receipt,
        its entry in the active index and its node's pointer; deleting the
        Redis key alone would leave those behind.
        """
        from app.core.config import get_settings
        from app.services.kato_api import get_kato_client

        if get_settings().database_read_only:
            logger.warning("System is in read-only mode, delete rejected")
            return False
        result = await get_kato_client().delete_session(session_id)
        if "error" in result:
            logger.warning(f"KATO did not delete session {session_id}: {result['error']}")
            return False
        return True

    async def bulk_delete_sessions(self, session_ids: List[str]) -> Dict[str, Any]:
        """Delete several sessions through KATO's API."""
        from app.core.config import get_settings

        if get_settings().database_read_only:
            logger.warning("System is in read-only mode, bulk delete rejected")
            return {"success": False, "deleted_count": 0, "error": "Read-only mode enabled"}
        deleted = [session_id for session_id in session_ids if await self.delete_session(session_id)]
        return {
            "success": True,
            "deleted_count": len(deleted),
            "requested_count": len(session_ids),
            "failed_count": len(session_ids) - len(deleted)
        }

    async def get_session_count(self) -> int:
        """The number of session records in Redis."""
        try:
            client = await get_redis_client()
            count = 0
            async for _ in client.scan_iter(match=SESSION_PATTERN, count=1000):
                count += 1
            return count
        except Exception as e:
            logger.error(f"Failed to count sessions: {e}")
            return 0

    async def _stale(self, client) -> Dict[str, List[str]]:
        """Index entries and node pointers that name a session whose record is gone."""
        stale_index = [session_id for session_id in await client.smembers(ACTIVE_INDEX)
                       if not await client.exists(f"{PREFIX}{session_id}")]
        stale_pointers = []
        async for key in client.scan_iter(match=NODE_POINTER_PATTERN, count=1000):
            target = await client.get(key)
            if target and not await client.exists(f"{PREFIX}{target}"):
                stale_pointers.append(key)
        return {"index": stale_index, "pointers": stale_pointers}

    async def get_session_statistics(self) -> Dict[str, Any]:
        """Session records, the active index, and what an expired session left behind."""
        try:
            client = await get_redis_client()
            records = await self.get_session_count()
            stale = await self._stale(client)
            pointers = 0
            async for _ in client.scan_iter(match=NODE_POINTER_PATTERN, count=1000):
                pointers += 1
            return {
                "redis_total": records,
                "redis_active": records,
                "active_index_size": await client.scard(ACTIVE_INDEX),
                "stale_index_entries": len(stale["index"]),
                "node_pointers": pointers,
                "stale_node_pointers": len(stale["pointers"]),
                "source": "redis_keys",
                "note": ("redis_total counts KATO's session records. Stale index entries and node pointers name "
                         "sessions that expired; 'Clean up' removes them."),
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
        except Exception as e:
            logger.error(f"Failed to get session statistics: {e}")
            return {"redis_total": 0, "redis_active": 0, "error": str(e)}

    async def get_redis_session_keys_diagnostic(self) -> Dict[str, Any]:
        """Every key under kato:session:, with its kind, TTL and what it refers to."""
        try:
            client = await get_redis_client()
            keys = []
            async for key in client.scan_iter(match=f"{PREFIX}*", count=1000):
                ttl = await client.ttl(key)
                entry: Dict[str, Any] = {"redis_key": key, "ttl_seconds": ttl if ttl >= 0 else None,
                                         "expires": ttl > 0}
                if key == ACTIVE_INDEX:
                    entry.update(kind="active_index", members=await client.scard(key))
                elif key.startswith(f"{PREFIX}node:") and key.endswith(":active"):
                    target = await client.get(key)
                    entry.update(kind="node_pointer", node_id=key[len(f"{PREFIX}node:"):-len(":active")],
                                 session_reference=target,
                                 stale=bool(target) and not await client.exists(f"{PREFIX}{target}"))
                elif key.startswith(f"{PREFIX}session-"):
                    entry.update(kind="session", session_id=key[len(PREFIX):])
                else:
                    entry.update(kind="other")
                keys.append(entry)
            keys.sort(key=lambda k: k.get("ttl_seconds") if k.get("ttl_seconds") is not None else float("inf"))
            return {"keys": keys, "total": len(keys), "source": "redis_diagnostic",
                    "timestamp": datetime.now(timezone.utc).isoformat()}
        except Exception as e:
            logger.error(f"Failed to get Redis session keys: {e}")
            return {"keys": [], "total": 0, "error": str(e)}

    async def cleanup_expired_session_keys(self) -> Dict[str, Any]:
        """
        Remove what expired sessions left behind: their ids in the active index
        and node pointers that still name them.

        Session records expire on their own and are never deleted here, and
        neither is the active index itself: KATO's session counts read it.
        """
        try:
            from app.core.config import get_settings

            if get_settings().database_read_only:
                logger.warning("System is in read-only mode, cleanup rejected")
                return {"success": False, "cleaned_count": 0, "error": "Read-only mode enabled"}
            client = await get_redis_client()
            stale = await self._stale(client)
            removed_index = await client.srem(ACTIVE_INDEX, *stale["index"]) if stale["index"] else 0
            removed_pointers = 0
            for key in stale["pointers"]:
                target = await client.get(key)
                if target and not await client.exists(f"{PREFIX}{target}"):
                    removed_pointers += await client.eval(_DELETE_IF_EQUALS, 1, key, target)
            return {
                "success": True,
                "cleaned_count": removed_index + removed_pointers,
                "stale_index_entries_removed": removed_index,
                "stale_node_pointers_removed": removed_pointers,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
        except Exception as e:
            logger.error(f"Failed to cleanup session keys: {e}")
            return {"success": False, "cleaned_count": 0, "error": str(e)}


# Singleton instance
_session_manager: Optional[SessionManager] = None


def get_session_manager() -> SessionManager:
    """Get or create SessionManager singleton"""
    global _session_manager

    if _session_manager is None:
        _session_manager = SessionManager()

    return _session_manager
