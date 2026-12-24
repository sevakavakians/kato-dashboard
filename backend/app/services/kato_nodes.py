"""
KATO nodes: from a storage id (kb_id) back to the node id, and the changes to a
node's knowledge that go through KATO's API.

KATO names a node's ClickHouse partitions, Redis keys and Qdrant collection by
its kb_id: ``<E(node_id)>_<E(SERVICE_NAME)>``, where E keeps letters, digits
and single underscores and escapes everything else (``-`` becomes ``__2d``).
An id longer than 60 characters is shortened with a hash (``__h`` + 16 hex
digits); its node id cannot be recovered. This is a copy of KATO's
kato/storage/identifiers.py encoding, which KATO keeps injective.

Erasing a node or a pattern goes through KATO (clear-all; retire, purge and
un-retire), because KATO keeps a node's knowledge in three ClickHouse tables,
many Redis keys, a stream and a Qdrant collection, and updates its caches and
global counters as it erases them. Deleting rows from the stores directly
leaves the rest behind.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from app.core.config import get_settings
from app.services.kato_api import get_kato_client

logger = logging.getLogger("kato_dashboard.services.kato_nodes")

_ESCAPE = "__"
_HASH_MARKER = "__h"
BATCH = 1000            # KATO takes at most 1,000 pattern ids per retire, un-retire or purge request


def _is_plain(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def encode_id_component(value: str) -> str:
    """KATO's injective encoding of an id onto [A-Za-z0-9_]."""
    out = []
    n = len(value)
    for i, ch in enumerate(value):
        if _is_plain(ch) or (ch == "_" and (i == n - 1 or _is_plain(value[i + 1]))):
            out.append(ch)
        else:
            cp = ord(ch)
            if cp < 0x100:
                out.append(f"{_ESCAPE}{cp:02x}")
            elif cp < 0x10000:
                out.append(f"{_ESCAPE}u{cp:04x}")
            else:
                out.append(f"{_ESCAPE}U{cp:06x}")
    return "".join(out)


def decode_id_component(encoded: str) -> str:
    """Invert encode_id_component."""
    out = []
    i = 0
    while i < len(encoded):
        if encoded.startswith(_ESCAPE, i):
            kind = encoded[i + 2:i + 3]
            if kind == "u":
                out.append(chr(int(encoded[i + 3:i + 7], 16)))
                i += 7
            elif kind == "U":
                out.append(chr(int(encoded[i + 3:i + 9], 16)))
                i += 9
            else:
                out.append(chr(int(encoded[i + 2:i + 4], 16)))
                i += 4
        else:
            out.append(encoded[i])
            i += 1
    return "".join(out)


KB_ID_MAX_LENGTH = 60


def kb_id_for(node_id: str) -> str:
    """The kb_id KATO stores a node under (a copy of KATO's build_kb_id)."""
    import hashlib

    base = encode_id_component(get_settings().kato_service_name)
    full = f"{encode_id_component(node_id)}_{base}"
    if len(full) <= KB_ID_MAX_LENGTH:
        return full
    keep = KB_ID_MAX_LENGTH - len(base) - len(_HASH_MARKER) - 16 - 1
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:16]
    return f"{encode_id_component(node_id)[:keep]}{_HASH_MARKER}{digest}_{base}"


def node_id_for(kb_id: str) -> Optional[str]:
    """The node id a kb_id stands for, or None when it cannot be known.

    None for a kb_id of another service name, and for one KATO shortened with a
    hash: its node id is not in it.
    """
    suffix = "_" + encode_id_component(get_settings().kato_service_name)
    if not kb_id.endswith(suffix):
        return None
    encoded = kb_id[:-len(suffix)]
    if not encoded or _HASH_MARKER in encoded:
        return None
    try:
        return decode_id_component(encoded)
    except ValueError:
        return None


def display_name(kb_id: str) -> str:
    """How to show a kb_id: its node id when it can be decoded, else the kb_id itself."""
    return node_id_for(kb_id) or kb_id


class NodeIdUnknownError(ValueError):
    """The kb_id's node id cannot be recovered, so KATO cannot be asked to change the node."""


def _require_node(kb_id: str) -> str:
    node = node_id_for(kb_id)
    if node is None:
        raise NodeIdUnknownError(
            f"{kb_id} does not name its node id (a shortened id, or another service name), so the dashboard "
            "cannot ask KATO to change it; use a client that knows the node id")
    return node


@asynccontextmanager
async def node_session(kb_id: str) -> AsyncIterator[str]:
    """A KATO session on the kb_id's node, deleted afterwards."""
    client = get_kato_client()
    answer = await client.client.post(f"{client.base_url}/sessions", json={"node_id": _require_node(kb_id)})
    answer.raise_for_status()
    session_id = answer.json()["session_id"]
    try:
        yield session_id
    finally:
        try:
            await client.client.delete(f"{client.base_url}/sessions/{session_id}")
        except Exception as e:  # noqa: BLE001 - the session expires on its own
            logger.warning(f"Could not delete session {session_id}: {e}")


async def _post(path: str, body: Dict[str, Any] | None = None) -> Dict[str, Any]:
    client = get_kato_client()
    answer = await client.client.post(f"{client.base_url}{path}", json=body or {}, timeout=300.0)
    answer.raise_for_status()
    return answer.json()


async def clear_node(kb_id: str) -> Dict[str, Any]:
    """Erase everything a node learned, through KATO's clear-all."""
    async with node_session(kb_id) as session_id:
        return await _post(f"/sessions/{session_id}/clear-all")


async def erase_patterns(kb_id: str, pattern_names: List[str]) -> Dict[str, Any]:
    """Erase patterns from a node through KATO, leaving them learnable again.

    KATO erases a pattern in two steps, retire then purge, and keeps its
    tombstone so the sequence is not learned again unnoticed; un-retiring
    removes the tombstone, so a later learn of the same sequence stores it
    anew, as a deleted pattern always could be.
    """
    names = [name.removeprefix("PTRN|") for name in pattern_names]
    purged: List[str] = []
    failed: Dict[str, str] = {}
    async with node_session(kb_id) as session_id:
        for start in range(0, len(names), BATCH):
            batch = names[start:start + BATCH]
            await _post(f"/sessions/{session_id}/patterns/retire", {"pattern_ids": batch})
            result = await _post(f"/sessions/{session_id}/patterns/purge", {"pattern_ids": batch})
            purged.extend(result.get("purged", []))
            failed.update(result.get("failed", {}))
            done = [name for name in batch if name not in result.get("failed", {})]
            if done:
                await _post(f"/sessions/{session_id}/patterns/un-retire", {"pattern_ids": done})
    return {"purged": purged, "failed": failed, "requested": len(names)}
