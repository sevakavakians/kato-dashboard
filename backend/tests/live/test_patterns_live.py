"""A pattern's emotives, metadata, frequency and retirement, as KATO keeps them.

KATO stores emotives and metadata in ClickHouse kato.patterns_metadata (read with argMax by version), the
frequency in Redis with the node's totals beside it, and retirements in kato.retired_patterns. The dashboard read
emotives and metadata from Redis keys KATO no longer writes, wrote edits there that KATO never read, set a
frequency without the totals a learn and a purge keep in step, and did not show retirements.
"""
import pytest
from fastapi import HTTPException

from app.db.hybrid_patterns import get_pattern_by_id_hybrid, get_patterns_hybrid


def _session(kato, node: str) -> str:
    return kato.post("/sessions", json={"node_id": node}).json()["session_id"]


def _learn(kato, node: str, events, times: int = 1, emotives=None, metadata=None) -> str:
    session = _session(kato, node)
    try:
        for _ in range(times):
            observations = [{"strings": e} for e in events]
            if emotives:
                observations[0]["emotives"] = emotives
            if metadata:
                observations[0]["metadata"] = metadata
            answer = kato.post(f"/sessions/{session}/observe-sequence",
                               json={"observations": observations, "learn_at_end": True})
            answer.raise_for_status()
        return answer.json()["final_learned_pattern"].removeprefix("PTRN|")
    finally:
        kato.delete(f"/sessions/{session}")


def _kb_id(kato, node: str) -> str:
    return kato.get("/patterns/count", params={"node_id": node}).json()["node_id"]


def _kato_pattern(kato, node: str, name: str) -> dict:
    return kato.get(f"/pattern/{name}", params={"node_id": node}).json()["pattern"]["pattern"]


async def test_emotives_and_metadata_are_what_kato_stores(kato, node_id):
    name = _learn(kato, node_id, [["m1"], ["m2"]], emotives={"joy": 0.5}, metadata={"source": "row 7"})
    kb_id = _kb_id(kato, node_id)
    stored = _kato_pattern(kato, node_id, name)

    shown = await get_pattern_by_id_hybrid(kb_id, name)
    listed = await get_patterns_hybrid(kb_id, include_metadata_flags=True)

    assert (shown["emotives"], shown["metadata"]) == (stored["emotives"], stored["metadata"]), shown
    assert stored["emotives"] and stored["metadata"]
    flags = {p["name"]: (p.get("has_emotives"), p.get("has_metadata")) for p in listed["patterns"]}
    assert flags[name] == (True, True), flags


async def test_emotives_and_metadata_cannot_be_edited(kato, node_id):
    from app.api.routes import update_pattern

    name = _learn(kato, node_id, [["r1"], ["r2"]], metadata={"source": "row 1"})
    kb_id = _kb_id(kato, node_id)
    for field, value in (("metadata", {"source": ["edited"]}), ("emotives", {"joy": [1.0]})):
        with pytest.raises(HTTPException) as refused:
            await update_pattern(kb_id, name, {field: value})
        assert refused.value.status_code == 400, refused.value.detail
    assert _kato_pattern(kato, node_id, name)["metadata"] == {"source": ["row 1"]}


async def _totals(redis, kb_id: str) -> dict:
    return {
        "patterns": int(await redis.get(f"{kb_id}:global:total_pattern_frequencies") or 0),
        "symbols": int(await redis.get(f"{kb_id}:global:total_symbols_in_patterns_frequencies") or 0),
        "symbol_freq": {k: int(v) for k, v in (await redis.hgetall(f"{kb_id}:symbols:freq")).items()},
    }


async def test_a_frequency_edit_moves_the_nodes_totals_with_it(kato, redis, node_id):
    from app.api.routes import update_pattern

    name = _learn(kato, node_id, [["f1", "f2"], ["f3"]], times=2)
    kb_id = _kb_id(kato, node_id)
    assert await _totals(redis, kb_id) == {"patterns": 2, "symbols": 6, "symbol_freq": {"f1": 2, "f2": 2, "f3": 2}}

    await update_pattern(kb_id, name, {"frequency": 5})

    assert _kato_pattern(kato, node_id, name)["frequency"] == 5
    assert await _totals(redis, kb_id) == {"patterns": 5, "symbols": 15, "symbol_freq": {"f1": 5, "f2": 5, "f3": 5}}, \
        "the node's totals did not move with the frequency"
    # KATO's purge takes away frequency x each symbol's count: with the totals in step it leaves the node at zero.
    session = _session(kato, node_id)
    try:
        kato.post(f"/sessions/{session}/patterns/retire", json={"pattern_ids": [name]}).raise_for_status()
        purged = kato.post(f"/sessions/{session}/patterns/purge", json={"pattern_ids": [name]}).json()
    finally:
        kato.delete(f"/sessions/{session}")
    assert purged["purged"] == [name], purged
    assert await _totals(redis, kb_id) == {"patterns": 0, "symbols": 0, "symbol_freq": {}}


async def test_a_frequency_below_one_is_refused(kato, node_id):
    from app.api.routes import update_pattern

    name = _learn(kato, node_id, [["z1"], ["z2"]])
    with pytest.raises(HTTPException) as refused:
        await update_pattern(_kb_id(kato, node_id), name, {"frequency": 0})
    assert refused.value.status_code == 400
    assert _kato_pattern(kato, node_id, name)["frequency"] == 1


async def test_retired_patterns_are_flagged(kato, node_id):
    retired = _learn(kato, node_id, [["t1"], ["t2"]])
    active = _learn(kato, node_id, [["t3"], ["t4"]])
    session = _session(kato, node_id)
    try:
        kato.post(f"/sessions/{session}/patterns/retire", json={"pattern_ids": [retired]}).raise_for_status()
    finally:
        kato.delete(f"/sessions/{session}")
    kb_id = _kb_id(kato, node_id)

    listed = {p["name"]: p.get("retired") for p in (await get_patterns_hybrid(kb_id))["patterns"]}
    detail = await get_pattern_by_id_hybrid(kb_id, retired)

    assert listed == {retired: True, active: False}, listed
    assert detail["retired"] is True
