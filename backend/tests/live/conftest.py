"""Live tests: the dashboard's backend against a real KATO and its stores.

They create sessions and patterns, retire and purge them, and delete nodes, so
they run only against a KATO stack of their own, never one in use. Point them
at it with:

    DASHBOARD_TEST_KATO_URL         e.g. http://127.0.0.1:18000 (KATO's live-test stack)
    DASHBOARD_TEST_REDIS_URL        a Redis URL with an admin login
    DASHBOARD_TEST_CLICKHOUSE_HOST, DASHBOARD_TEST_CLICKHOUSE_PORT,
    DASHBOARD_TEST_CLICKHOUSE_USER, DASHBOARD_TEST_CLICKHOUSE_PASSWORD
    DASHBOARD_TEST_QDRANT_URL

and run, from backend/:  PYTHONPATH=. python -m pytest -c tests/pytest.ini tests/live

Without DASHBOARD_TEST_KATO_URL every test is skipped; a KATO on port 8000 is refused.
"""
import os
import uuid
from urllib.parse import urlparse

import httpx
import pytest

KATO_URL = os.environ.get("DASHBOARD_TEST_KATO_URL", "").rstrip("/")


def _refused(url: str) -> bool:
    parsed = urlparse(url)
    return not url or parsed.port in (None, 8000) or parsed.hostname == "kato"


if not _refused(KATO_URL):
    # The dashboard reads its settings from the environment once, on first use.
    os.environ.update({
        "KATO_API_URL": KATO_URL,
        "REDIS_URL": os.environ["DASHBOARD_TEST_REDIS_URL"],
        "CLICKHOUSE_HOST": os.environ["DASHBOARD_TEST_CLICKHOUSE_HOST"],
        "CLICKHOUSE_HTTP_PORT": os.environ["DASHBOARD_TEST_CLICKHOUSE_PORT"],
        "CLICKHOUSE_USER": os.environ["DASHBOARD_TEST_CLICKHOUSE_USER"],
        "CLICKHOUSE_PASSWORD": os.environ["DASHBOARD_TEST_CLICKHOUSE_PASSWORD"],
        "QDRANT_URL": os.environ["DASHBOARD_TEST_QDRANT_URL"],
        "DATABASE_READ_ONLY": "false",
    })


def pytest_collection_modifyitems(config, items):
    if _refused(KATO_URL):
        skip = pytest.mark.skip(reason="set DASHBOARD_TEST_KATO_URL to a KATO of the tests' own (never port 8000)")
        for item in items:
            item.add_marker(skip)


@pytest.fixture
def kato():
    """KATO's API, for setting up and checking what the dashboard did."""
    with httpx.Client(base_url=KATO_URL, timeout=60) as client:
        yield client


@pytest.fixture
def node_id():
    return f"test_dash_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def open_session(kato):
    """Open KATO sessions; delete those still open afterwards."""
    opened = []

    def _open(node: str, **body) -> str:
        answer = kato.post("/sessions", json={"node_id": node, **body})
        answer.raise_for_status()
        opened.append(answer.json()["session_id"])
        return opened[-1]

    yield _open
    for session_id in opened:
        kato.delete(f"/sessions/{session_id}")


@pytest.fixture
async def redis():
    from app.db.redis_client import get_redis_client
    return await get_redis_client()
