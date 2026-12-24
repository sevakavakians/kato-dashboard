"""Erasing a node or a pattern leaves nothing of it behind, and the node can learn it again.

KATO keeps a node's knowledge in three ClickHouse tables (patterns_data, patterns_metadata, retired_patterns),
many Redis keys under its kb_id, an event stream and a Qdrant collection. Deleting patterns_data rows and a few
Redis keys left the rest: a retired pattern stayed tombstoned, so learning it again was refused.
"""
import pytest

from app.db.hybrid_patterns import bulk_delete_patterns_hybrid, delete_knowledgebase_hybrid


def _learn(kato, node: str, events, times: int = 1) -> str:
    session = kato.post("/sessions", json={"node_id": node}).json()["session_id"]
    try:
        for _ in range(times):
            answer = kato.post(f"/sessions/{session}/observe-sequence",
                               json={"observations": [{"strings": e} for e in events], "learn_at_end": True})
            answer.raise_for_status()
            name = answer.json()["final_learned_pattern"]
        return name.removeprefix("PTRN|")
    finally:
        kato.delete(f"/sessions/{session}")


def _kb_id(kato, node: str) -> str:
    return kato.get("/patterns/count", params={"node_id": node}).json()["node_id"]


def _retire(kato, node: str, name: str) -> None:
    session = kato.post("/sessions", json={"node_id": node}).json()["session_id"]
    try:
        kato.post(f"/sessions/{session}/patterns/retire", json={"pattern_ids": [name]}).raise_for_status()
    finally:
        kato.delete(f"/sessions/{session}")


def _pattern(kato, node: str, name: str):
    return kato.get(f"/pattern/{name}", params={"node_id": node})


async def _rows(table: str, kb_id: str) -> int:
    from app.db.clickhouse import get_clickhouse_client
    client = await get_clickhouse_client()
    return client.query(f"SELECT count() FROM kato.{table} WHERE kb_id = %(kb_id)s",
                        parameters={"kb_id": kb_id}).result_rows[0][0]


async def test_deleting_a_knowledgebase_erases_it_and_it_can_learn_again(kato, redis, node_id):
    kept = _learn(kato, node_id, [["e1"], ["e2"]])
    retired = _learn(kato, node_id, [["e3"], ["e4"]])
    _retire(kato, node_id, retired)
    kb_id = _kb_id(kato, node_id)
    assert await _rows("retired_patterns", kb_id) >= 1

    result = await delete_knowledgebase_hybrid(kb_id)

    assert "error" not in result, result
    left = {table: await _rows(table, kb_id) for table in ("patterns_data", "patterns_metadata", "retired_patterns")}
    keys = [key async for key in redis.scan_iter(match=f"{kb_id}:*", count=1000)]
    assert left == {"patterns_data": 0, "patterns_metadata": 0, "retired_patterns": 0} and keys == [], (left, keys[:5])
    relearn = kato.post("/sessions", json={"node_id": node_id}).json()["session_id"]
    try:
        answer = kato.post(f"/sessions/{relearn}/observe-sequence",
                           json={"observations": [{"strings": ["e3"]}, {"strings": ["e4"]}], "learn_at_end": True})
        assert answer.status_code == 200, f"learning the formerly retired pattern again answered {answer.text[:200]}"
    finally:
        kato.delete(f"/sessions/{relearn}")
    assert _pattern(kato, node_id, kept).status_code == 404


async def test_deleting_patterns_erases_them_and_keeps_the_others(kato, node_id):
    erased = _learn(kato, node_id, [["p1"], ["p2"]], times=2)
    other = _learn(kato, node_id, [["p3"], ["p4"]])
    kb_id = _kb_id(kato, node_id)

    result = await bulk_delete_patterns_hybrid(kb_id, [erased])

    assert "error" not in result, result
    assert _pattern(kato, node_id, erased).status_code == 404, "the erased pattern is still stored"
    assert _pattern(kato, node_id, other).json()["pattern"]["pattern"]["frequency"] == 1
    assert kato.get("/patterns/count", params={"node_id": node_id}).json()["pattern_count"] == 1
    assert await _rows("patterns_metadata", kb_id) == 1, "the erased pattern's metadata row is still there"
    again = _learn(kato, node_id, [["p1"], ["p2"]])
    assert again == erased
    assert _pattern(kato, node_id, again).json()["pattern"]["pattern"]["frequency"] == 1, \
        "the erased pattern came back with its old count"


@pytest.mark.parametrize("node", ["plain_node_1", "team-a.b", "naïve node", "a__b"])
async def test_kb_ids_decode_to_their_node_ids(kato, node):
    from app.services.kato_nodes import node_id_for

    kb_id = _kb_id(kato, node)
    assert node_id_for(kb_id) == node, kb_id


async def test_a_kb_id_that_does_not_name_its_node_is_refused():
    from app.services.kato_nodes import NodeIdUnknownError, erase_patterns

    shortened = "a" * 30 + "__h0123456789abcdef_kato"
    with pytest.raises(NodeIdUnknownError):
        await erase_patterns(shortened, ["0" * 40])
