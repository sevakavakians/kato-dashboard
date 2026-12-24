"""
ClickHouse async client for pattern queries.

This module provides access to KATO's ClickHouse database for reading
pattern data stored in the hybrid architecture (ClickHouse + Redis).

Key concepts:
- kb_id: Knowledge base identifier (e.g., 'node0_kato') for multi-processor isolation
- patterns_data table: Stores pattern core data with kb_id partitioning
- Uses ClickHouse HTTP API (port 8123) for queries
"""
import json
import logging
from typing import Optional, List, Dict, Any
import clickhouse_connect

logger = logging.getLogger("kato_dashboard.db.clickhouse")

# Singleton client
_clickhouse_client: Optional[Any] = None


async def get_clickhouse_client():
    """
    Get or create ClickHouse client singleton.

    Returns:
        ClickHouse client instance

    Raises:
        Exception: If connection fails
    """
    global _clickhouse_client

    if _clickhouse_client is None:
        from app.core.config import get_settings
        settings = get_settings()

        try:
            _clickhouse_client = clickhouse_connect.get_client(
                host=settings.clickhouse_host,
                port=settings.clickhouse_http_port,  # 8123 HTTP port
                database=settings.clickhouse_db,
                username=settings.clickhouse_user,
                password=settings.clickhouse_password,
                compress=True
            )
            # Test connection
            result = _clickhouse_client.command('SELECT 1')
            logger.info(f"ClickHouse connected: {settings.clickhouse_host}:{settings.clickhouse_http_port}")
        except Exception as e:
            logger.error(f"ClickHouse connection failed: {e}")
            raise

    return _clickhouse_client


async def close_clickhouse_client():
    """Close ClickHouse client connection."""
    global _clickhouse_client

    if _clickhouse_client:
        _clickhouse_client.close()
        _clickhouse_client = None
        logger.info("ClickHouse connection closed")


async def query_patterns(
    kb_id: str,
    skip: int = 0,
    limit: int = 100,
    sort_by: str = 'length',
    sort_order: str = 'DESC',
    search: Optional[str] = None
) -> List[Dict[str, Any]]:
    """
    Query patterns from ClickHouse for specific kb_id.

    Args:
        kb_id: Knowledge base identifier (e.g., 'node0_kato')
        skip: Offset for pagination
        limit: Max results per page
        sort_by: Column to sort by (length, name, token_count, created_at)
        sort_order: 'ASC' or 'DESC'
        search: Optional substring search on pattern name (case-insensitive)

    Returns:
        List of pattern dictionaries with ClickHouse fields

    Note:
        - For frequency sorting, use hybrid_patterns.get_patterns_hybrid()
          which fetches from Redis first
        - ClickHouse partition pruning automatically applies with kb_id filter
    """
    client = await get_clickhouse_client()

    # Map sort fields to ClickHouse columns
    sort_fields = {
        'length': 'length',
        'name': 'name',
        'token_count': 'token_count',
        'created_at': 'created_at',
        'updated_at': 'updated_at'
    }

    sort_col = sort_fields.get(sort_by, 'length')

    search_clause = ""
    params = {'kb_id': kb_id, 'limit': limit, 'skip': skip}
    if search:
        search_clause = "AND name ILIKE %(search)s"
        params['search'] = f"%{search}%"

    query = f"""
    SELECT
        kb_id,
        name,
        pattern_data,
        length,
        token_set,
        token_count,
        minhash_sig,
        lsh_bands,
        first_token,
        last_token,
        created_at,
        updated_at
    FROM kato.patterns_data
    WHERE kb_id = %(kb_id)s
    {search_clause}
    ORDER BY {sort_col} {sort_order}
    LIMIT %(limit)s
    OFFSET %(skip)s
    """

    result = client.query(query, parameters=params)

    # Convert to list of dicts
    patterns = []
    for row in result.result_rows:
        patterns.append({
            'kb_id': row[0],
            'name': row[1],
            'pattern_data': row[2],
            'length': row[3],
            'token_set': row[4],
            'token_count': row[5],
            'minhash_sig': row[6],
            'lsh_bands': row[7],
            'first_token': row[8],
            'last_token': row[9],
            'created_at': row[10],
            'updated_at': row[11]
        })

    return patterns


async def get_pattern_by_name(kb_id: str, pattern_name: str) -> Optional[Dict[str, Any]]:
    """
    Get single pattern by name from ClickHouse.

    Args:
        kb_id: Knowledge base identifier
        pattern_name: Pattern hash/name (SHA1 hash)

    Returns:
        Pattern dictionary or None if not found
    """
    client = await get_clickhouse_client()

    query = """
    SELECT
        kb_id, name, pattern_data, length, token_set, token_count,
        minhash_sig, lsh_bands, first_token, last_token, created_at, updated_at
    FROM kato.patterns_data
    WHERE kb_id = %(kb_id)s AND name = %(name)s
    LIMIT 1
    """

    result = client.query(query, parameters={'kb_id': kb_id, 'name': pattern_name})

    if not result.result_rows:
        return None

    row = result.result_rows[0]
    return {
        'kb_id': row[0],
        'name': row[1],
        'pattern_data': row[2],
        'length': row[3],
        'token_set': row[4],
        'token_count': row[5],
        'minhash_sig': row[6],
        'lsh_bands': row[7],
        'first_token': row[8],
        'last_token': row[9],
        'created_at': row[10],
        'updated_at': row[11]
    }


async def get_all_pattern_names(kb_id: str, search: Optional[str] = None) -> List[str]:
    """
    Get all pattern names for kb_id (efficient, name-only query).

    Used for frequency sorting - fetch all names, get frequencies from Redis,
    sort in Python, then fetch full pattern data for page.

    Args:
        kb_id: Knowledge base identifier
        search: Optional substring search on pattern name (case-insensitive)

    Returns:
        List of pattern names (SHA1 hashes)
    """
    client = await get_clickhouse_client()

    search_clause = ""
    params = {'kb_id': kb_id}
    if search:
        search_clause = "AND name ILIKE %(search)s"
        params['search'] = f"%{search}%"

    query = f"SELECT name FROM kato.patterns_data WHERE kb_id = %(kb_id)s {search_clause} ORDER BY name"
    result = client.query(query, parameters=params)

    return [row[0] for row in result.result_rows]


def _json_or(value: Any, default: Any) -> Any:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return default
    return parsed if parsed is not None else default


async def get_patterns_metadata(kb_id: str, pattern_names: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    Emotives and metadata of patterns, as KATO reads them.

    KATO keeps them in kato.patterns_metadata, a ReplacingMergeTree it reads
    with argMax(column, version) GROUP BY name: the newest row of each pattern,
    whether or not ClickHouse has merged the older ones away.

    Returns:
        {name: {'emotives': list, 'metadata': dict}} for the patterns that have a row
    """
    if not pattern_names:
        return {}
    client = await get_clickhouse_client()
    found: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(pattern_names), 5000):          # the names go into the statement text
        rows = client.query(
            "SELECT name, argMax(emotives, version), argMax(metadata, version) FROM kato.patterns_metadata "
            "WHERE kb_id = %(kb_id)s AND name IN %(names)s GROUP BY name",
            parameters={'kb_id': kb_id, 'names': list(pattern_names[start:start + 5000])}).result_rows
        for name, emotives, metadata in rows:
            found[name] = {'emotives': _json_or(emotives, []), 'metadata': _json_or(metadata, {})}
    return found


async def get_retired_names(kb_id: str, pattern_names: Optional[List[str]] = None) -> set:
    """
    The patterns of a node that KATO has retired (or retired and purged).

    KATO records each retirement in kato.retired_patterns and reads its state
    with argMax(state, version); 'active' means un-retired.
    """
    client = await get_clickhouse_client()
    sql = ("SELECT name, argMax(state, version) AS state FROM kato.retired_patterns "
           "WHERE kb_id = %(kb_id)s")
    parameters: Dict[str, Any] = {'kb_id': kb_id}
    if pattern_names is not None:
        if not pattern_names:
            return set()
        sql += " AND name IN %(names)s"
        parameters['names'] = list(pattern_names)
    rows = client.query(sql + " GROUP BY name", parameters=parameters).result_rows
    return {name for name, state in rows if state in ('retired', 'purged')}


async def get_kb_ids() -> List[str]:
    """
    Get list of all kb_ids (processors) in ClickHouse.

    Returns:
        List of kb_id strings (e.g., ['node0_kato', 'node1_kato', ...])
    """
    client = await get_clickhouse_client()

    query = "SELECT DISTINCT kb_id FROM kato.patterns_data ORDER BY kb_id"
    result = client.query(query)

    return [row[0] for row in result.result_rows]


async def get_pattern_count(kb_id: str, search: Optional[str] = None) -> int:
    """
    Get total pattern count for kb_id.

    Args:
        kb_id: Knowledge base identifier
        search: Optional substring search on pattern name (case-insensitive)

    Returns:
        Total number of patterns
    """
    client = await get_clickhouse_client()

    search_clause = ""
    params = {'kb_id': kb_id}
    if search:
        search_clause = "AND name ILIKE %(search)s"
        params['search'] = f"%{search}%"

    # A pattern can have more than one row until ClickHouse merges them; KATO counts names (uniqExact).
    query = f"SELECT uniqExact(name) FROM kato.patterns_data WHERE kb_id = %(kb_id)s {search_clause}"
    result = client.query(query, parameters=params)

    return result.result_rows[0][0]


async def get_pattern_statistics(kb_id: str) -> Dict[str, Any]:
    """
    Get aggregate statistics for kb_id patterns.

    Args:
        kb_id: Knowledge base identifier

    Returns:
        Dictionary with aggregate stats:
        - total_patterns: Total count
        - avg_length: Average pattern length
        - min_length: Minimum pattern length
        - max_length: Maximum pattern length
        - avg_token_count: Average unique token count
    """
    client = await get_clickhouse_client()

    query = """
    SELECT
        uniqExact(name) as total,
        AVG(length) as avg_length,
        MIN(length) as min_length,
        MAX(length) as max_length,
        AVG(token_count) as avg_token_count
    FROM kato.patterns_data
    WHERE kb_id = %(kb_id)s
    """

    result = client.query(query, parameters={'kb_id': kb_id})
    row = result.result_rows[0]

    import math

    def safe_float(val, default=0.0):
        """Convert to float, replacing None/nan/inf with default."""
        if val is None:
            return default
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f

    return {
        'total_patterns': row[0] or 0,
        'avg_length': safe_float(row[1]),
        'min_length': row[2] if row[2] is not None else 0,
        'max_length': row[3] if row[3] is not None else 0,
        'avg_token_count': safe_float(row[4]),
    }


async def health_check() -> Dict[str, Any]:
    """
    Check ClickHouse connection health.

    Returns:
        Health status dictionary with connection info and metrics
    """
    try:
        import time
        start = time.time()

        client = await get_clickhouse_client()
        total_patterns = client.command('SELECT uniqExact(kb_id, name) FROM kato.patterns_data')

        latency = (time.time() - start) * 1000

        return {
            'connected': True,
            'latency_ms': round(latency, 2),
            'total_patterns': total_patterns,
            'database': 'kato',
            'table': 'patterns_data'
        }
    except Exception as e:
        logger.error(f"ClickHouse health check failed: {e}")
        return {
            'connected': False,
            'error': str(e)
        }
