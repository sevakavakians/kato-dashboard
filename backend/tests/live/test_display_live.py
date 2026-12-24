"""What the dashboard shows matches KATO: node ids, pattern counts and the hierarchy's neighbours.

KATO 9.0 encodes a node id into its kb_id ('-' becomes '__2d', '.' becomes '__2e'), counts a pattern once
however many rows ClickHouse holds for it before merging them, and names a node's storage after its service
name, which need not be 'kato'.
"""
import pytest


def _learn(kato, node: str) -> str:
    session = kato.post("/sessions", json={"node_id": node}).json()["session_id"]
    try:
        answer = kato.post(f"/sessions/{session}/observe-sequence",
                           json={"observations": [{"strings": ["d1"]}, {"strings": ["d2"]}], "learn_at_end": True})
        answer.raise_for_status()
        return answer.json()["final_learned_pattern"].removeprefix("PTRN|")
    finally:
        kato.delete(f"/sessions/{session}")


async def test_knowledgebases_are_listed_by_node_id(kato, node_id):
    from app.db.hybrid_patterns import get_processors_hybrid

    node = f"{node_id}-team.a"
    _learn(kato, node)
    kb_id = kato.get("/patterns/count", params={"node_id": node}).json()["node_id"]

    listed = {p["kb_id"]: p.get("node_id") for p in await get_processors_hybrid()}

    assert listed.get(kb_id) == node, (kb_id, listed.get(kb_id))


async def test_a_pattern_is_counted_once_before_clickhouse_merges_its_rows(kato, node_id):
    from app.db.clickhouse import get_clickhouse_client, get_pattern_count, get_pattern_statistics

    _learn(kato, node_id)
    kb_id = kato.get("/patterns/count", params={"node_id": node_id}).json()["node_id"]
    client = await get_clickhouse_client()
    # A second row of the same pattern, as two workers writing it at once can leave until a merge.
    client.command("INSERT INTO kato.patterns_data SELECT * FROM kato.patterns_data WHERE kb_id = %(kb_id)s",
                   parameters={"kb_id": kb_id})
    assert client.query("SELECT count() FROM kato.patterns_data WHERE kb_id = %(kb_id)s",
                        parameters={"kb_id": kb_id}).result_rows[0][0] == 2

    assert await get_pattern_count(kb_id) == 1
    assert (await get_pattern_statistics(kb_id))["total_patterns"] == 1
    assert kato.get("/patterns/count", params={"node_id": node_id}).json()["pattern_count"] == 1


@pytest.mark.parametrize("service", ["kato", "lab"])
async def test_hierarchy_neighbours_follow_the_service_name(service, monkeypatch):
    from app.core.config import get_settings
    from app.services.hierarchy_analysis import get_child_kb, get_parent_kb

    monkeypatch.setattr(get_settings(), "kato_service_name", service)
    assert get_child_kb(f"node1_{service}") == f"node2_{service}"
    assert get_parent_kb(f"node1_{service}") == f"node0_{service}"
    assert get_child_kb(f"node3_{service}") is None and get_parent_kb(f"node0_{service}") is None
