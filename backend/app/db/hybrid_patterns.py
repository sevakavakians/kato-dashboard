"""
Unified pattern interface combining ClickHouse + Redis.

This module provides the hybrid architecture implementation that combines:
- ClickHouse: Pattern core data (pattern_data, length, tokens, MinHash/LSH)
- Redis: Pattern metadata (frequency, emotives, metadata)

All operations maintain kb_id isolation for multi-processor support.
"""
import logging
from typing import Optional, List, Dict, Any
from app.db import clickhouse, redis_client
from app.core.config import get_settings
from app.services.kato_nodes import display_name

logger = logging.getLogger("kato_dashboard.db.hybrid_patterns")


async def get_patterns_hybrid(
    kb_id: str,
    skip: int = 0,
    limit: int = 100,
    sort_by: str = 'length',
    sort_order: int = -1,
    include_metadata_flags: bool = False,
    search: Optional[str] = None
) -> Dict[str, Any]:
    """
    Get patterns from ClickHouse + enrich with Redis metadata.

    Args:
        kb_id: Knowledge base identifier (e.g., 'node0_kato')
        skip: Pagination offset
        limit: Max results per page
        sort_by: Field to sort by ('frequency', 'length', 'name', 'token_count', 'created_at')
        sort_order: 1 for ASC, -1 for DESC
        include_metadata_flags: If True, include has_emotives and has_metadata flags (default False)

    Returns:
        {
            'patterns': [...],  # List of pattern dictionaries
            'total': int,       # Total count
            'skip': int,        # Pagination offset
            'limit': int,       # Page size
            'has_more': bool    # More results available
        }

    Note:
        - Frequency sorting requires special handling (fetch from Redis first)
        - ClickHouse partition pruning automatically applies with kb_id filter
        - Emotives/metadata are NOT fetched in list view (performance optimization)
        - Use include_metadata_flags=True to get existence indicators for list badges
    """

    # Handle frequency sorting (requires Redis first)
    if sort_by == 'frequency':
        return await _get_patterns_sorted_by_frequency(kb_id, skip, limit, sort_order, include_metadata_flags, search)

    # For other sorts, use ClickHouse directly
    sort_dir = 'DESC' if sort_order == -1 else 'ASC'

    # Get total count
    total = await clickhouse.get_pattern_count(kb_id, search=search)

    # Get patterns from ClickHouse
    patterns_ch = await clickhouse.query_patterns(kb_id, skip, limit, sort_by, sort_dir, search=search)

    # Enrich with Redis frequencies (batch fetch for performance)
    pattern_names = [p['name'] for p in patterns_ch]
    frequencies = await redis_client.get_patterns_frequencies_batch(kb_id, pattern_names)

    # Optionally check metadata existence for list indicators (from ClickHouse, where KATO keeps them)
    metadata_flags = {}
    if include_metadata_flags:
        metadata_flags = await _metadata_flags(kb_id, pattern_names)
    retired = await clickhouse.get_retired_names(kb_id, pattern_names)

    # Combine ClickHouse + Redis data
    patterns = []
    for p in patterns_ch:
        pattern = {
            '_id': p['name'],  # MongoDB compatibility
            'name': p['name'],
            'pattern_data': p['pattern_data'],
            'length': p['length'],
            'token_count': p['token_count'],
            'token_set': p['token_set'],
            'frequency': frequencies.get(p['name'], 0),
            # ClickHouse optimization fields
            'minhash_sig': p['minhash_sig'],
            'lsh_bands': p['lsh_bands'],
            'first_token': p['first_token'],
            'last_token': p['last_token'],
            'created_at': p['created_at'].isoformat() if p['created_at'] else None,
            'updated_at': p['updated_at'].isoformat() if p['updated_at'] else None,
            # Metadata (NOT fetched in list view for performance)
            'emotives': {},
            'metadata': {},
            'retired': p['name'] in retired
        }

        # Add metadata existence flags if requested
        if include_metadata_flags and p['name'] in metadata_flags:
            pattern['has_emotives'] = metadata_flags[p['name']]['has_emotives']
            pattern['has_metadata'] = metadata_flags[p['name']]['has_metadata']

        patterns.append(pattern)

    return {
        'patterns': patterns,
        'total': total,
        'skip': skip,
        'limit': limit,
        'has_more': (skip + len(patterns)) < total
    }


async def _get_patterns_sorted_by_frequency(
    kb_id: str,
    skip: int,
    limit: int,
    sort_order: int,
    include_metadata_flags: bool = False,
    search: Optional[str] = None
) -> Dict[str, Any]:
    """
    Special handling for frequency sorting.

    Strategy:
    1. Get ALL pattern names from ClickHouse (just names, fast column-only query)
    2. Batch fetch ALL frequencies from Redis (Redis pipeline, very fast)
    3. Sort in Python by frequency
    4. Apply pagination (skip/limit)
    5. Fetch full pattern data for page from ClickHouse
    6. Return enriched results

    Performance:
    - Works well for up to ~1M patterns per kb_id
    - node0_kato (1.2M patterns): ~2-3 seconds for full frequency sort
    - For billions of patterns, need pagination strategy (future optimization)

    Args:
        kb_id: Knowledge base identifier
        skip: Pagination offset
        limit: Results per page
        sort_order: 1 for ASC, -1 for DESC
        include_metadata_flags: If True, include has_emotives and has_metadata flags

    Returns:
        Same format as get_patterns_hybrid()
    """
    logger.info(f"Frequency sorting for {kb_id} - fetching all pattern names...")

    # Step 1: Get all pattern names (column-only query, very fast)
    all_names = await clickhouse.get_all_pattern_names(kb_id, search=search)

    logger.info(f"Fetched {len(all_names)} pattern names, now fetching frequencies from Redis...")

    # Step 2: Batch fetch frequencies from Redis
    frequencies = await redis_client.get_patterns_frequencies_batch(kb_id, all_names)

    logger.info(f"Fetched {len(frequencies)} frequencies, now sorting...")

    # Step 3: Sort by frequency in Python
    sorted_names = sorted(
        all_names,
        key=lambda name: frequencies.get(name, 0),
        reverse=(sort_order == -1)
    )

    # Step 4: Apply pagination
    page_names = sorted_names[skip:skip + limit]

    logger.info(f"Sorted and paginated to {len(page_names)} patterns, fetching full data...")

    # Optionally check metadata existence for list indicators (from ClickHouse, where KATO keeps them)
    metadata_flags = {}
    if include_metadata_flags:
        metadata_flags = await _metadata_flags(kb_id, page_names)
    retired = await clickhouse.get_retired_names(kb_id, page_names)

    # Step 5: Fetch full pattern data for page from ClickHouse
    patterns = []
    for name in page_names:
        p = await clickhouse.get_pattern_by_name(kb_id, name)
        if p:
            pattern = {
                '_id': p['name'],
                'name': p['name'],
                'pattern_data': p['pattern_data'],
                'length': p['length'],
                'token_count': p['token_count'],
                'token_set': p['token_set'],
                'frequency': frequencies.get(p['name'], 0),
                'minhash_sig': p['minhash_sig'],
                'lsh_bands': p['lsh_bands'],
                'first_token': p['first_token'],
                'last_token': p['last_token'],
                'created_at': p['created_at'].isoformat() if p['created_at'] else None,
                'updated_at': p['updated_at'].isoformat() if p['updated_at'] else None,
                'emotives': {},
                'metadata': {},
                'retired': p['name'] in retired
            }

            # Add metadata existence flags if requested
            if include_metadata_flags and name in metadata_flags:
                pattern['has_emotives'] = metadata_flags[name]['has_emotives']
                pattern['has_metadata'] = metadata_flags[name]['has_metadata']

            patterns.append(pattern)

    logger.info(f"Frequency sort complete, returning {len(patterns)} patterns")

    return {
        'patterns': patterns,
        'total': len(all_names),
        'skip': skip,
        'limit': limit,
        'has_more': (skip + len(patterns)) < len(all_names)
    }


async def get_pattern_by_id_hybrid(kb_id: str, pattern_name: str) -> Optional[Dict[str, Any]]:
    """
    Get single pattern with full metadata from ClickHouse + Redis.

    This is used for the detail view where we fetch ALL metadata including
    emotives and metadata fields.

    Args:
        kb_id: Knowledge base identifier
        pattern_name: Pattern hash/name (SHA1 hash)

    Returns:
        Complete pattern dictionary with all fields, or None if not found
    """
    # Get pattern core data from ClickHouse
    p = await clickhouse.get_pattern_by_name(kb_id, pattern_name)
    if not p:
        return None

    # Frequency from Redis; emotives and metadata from ClickHouse kato.patterns_metadata, as KATO reads them
    frequency = await redis_client.get_pattern_frequency(kb_id, pattern_name)
    fields = (await clickhouse.get_patterns_metadata(kb_id, [pattern_name])).get(pattern_name, {})
    emotives = fields.get('emotives', [])
    metadata = fields.get('metadata', {})
    retired = pattern_name in await clickhouse.get_retired_names(kb_id, [pattern_name])

    return {
        '_id': p['name'],
        'name': p['name'],
        'pattern_data': p['pattern_data'],
        'length': p['length'],
        'token_count': p['token_count'],
        'token_set': p['token_set'],
        'frequency': frequency,
        'emotives': emotives,
        'metadata': metadata,
        'retired': retired,
        'minhash_sig': p['minhash_sig'],
        'lsh_bands': p['lsh_bands'],
        'first_token': p['first_token'],
        'last_token': p['last_token'],
        'created_at': p['created_at'].isoformat() if p['created_at'] else None,
        'updated_at': p['updated_at'].isoformat() if p['updated_at'] else None
    }


async def get_processors_hybrid() -> List[Dict[str, Any]]:
    """
    Get all processors (kb_ids) with pattern counts and statistics.

    Returns list of processor info dictionaries, one per kb_id.

    Returns:
        [
            {
                'processor_id': 'node0_kato',
                'kb_id': 'node0_kato',
                'patterns_count': 1230391,
                'statistics': {...}
            },
            ...
        ]
    """
    kb_ids = await clickhouse.get_kb_ids()

    processors = []
    for kb_id in kb_ids:
        try:
            count = await clickhouse.get_pattern_count(kb_id)
            stats = await clickhouse.get_pattern_statistics(kb_id)

            processors.append({
                'processor_id': kb_id,
                'kb_id': kb_id,
                'node_id': display_name(kb_id),
                'patterns_count': count,
                'statistics': stats
            })
        except Exception as e:
            logger.error(f"Failed to get stats for {kb_id}: {e}")
            # Include processor even if stats fail
            processors.append({
                'processor_id': kb_id,
                'kb_id': kb_id,
                'patterns_count': 0,
                'statistics': {},
                'error': str(e)
            })

    return processors


async def update_pattern_hybrid(
    kb_id: str,
    pattern_name: str,
    updates: Dict[str, Any]
) -> bool:
    """
    Update a pattern's frequency (if not in read-only mode).

    Only the frequency can be changed, and the node's totals move with it
    (redis_client.set_pattern_frequency). Emotives and metadata are read-only:
    KATO accumulates them as it learns, and has no way to change them.

    Args:
        kb_id: Knowledge base identifier
        pattern_name: Pattern hash/name to update
        updates: Dictionary of fields to update

    Returns:
        True if updated successfully, False otherwise

    Raises:
        ValueError: for any field but frequency, or a frequency below 1
    """
    settings = get_settings()
    if settings.database_read_only:
        logger.warning("Hybrid patterns in read-only mode, update rejected")
        return False

    unsupported = set(updates) - {'frequency'}
    if unsupported:
        raise ValueError(f"only the frequency can be changed; {sorted(unsupported)} are read-only "
                         "(KATO accumulates emotives and metadata as it learns)")
    if 'frequency' not in updates:
        raise ValueError("nothing to update")
    pattern = await clickhouse.get_pattern_by_name(kb_id, pattern_name)
    if not pattern:
        return False
    try:
        changed = await redis_client.set_pattern_frequency(kb_id, pattern_name, updates['frequency'],
                                                           pattern['pattern_data'])
        if changed:
            logger.info(f"Updated the frequency of {pattern_name} on {kb_id}")
        return changed
    except ValueError:
        raise
    except Exception as e:
        logger.error(f"Failed to update pattern {pattern_name}: {e}")
        return False


async def delete_pattern_hybrid(kb_id: str, pattern_name: str) -> bool:
    """
    Delete pattern from both ClickHouse + Redis (if not in read-only mode).

    Args:
        kb_id: Knowledge base identifier
        pattern_name: Pattern hash/name to delete

    Returns:
        True if deleted from both systems, False otherwise
    """
    settings = get_settings()
    if settings.database_read_only:
        logger.warning("Hybrid patterns in read-only mode, delete rejected")
        return False

    try:
        # Through KATO: retire, purge, un-retire (see kato_nodes.erase_patterns).
        from app.services.kato_nodes import erase_patterns
        result = await erase_patterns(kb_id, [pattern_name])
        if result["failed"]:
            logger.warning(f"KATO did not erase {pattern_name}: {result['failed']}")
            return False
        logger.info(f"Erased pattern {pattern_name} from {kb_id} through KATO")
        return True
    except Exception as e:
        logger.error(f"Failed to delete pattern {pattern_name}: {e}")
        if e.__class__.__name__ == "NodeIdUnknownError":
            raise
        return False


async def bulk_delete_patterns_hybrid(kb_id: str, pattern_names: List[str]) -> Dict[str, int]:
    """
    Bulk delete patterns from both ClickHouse + Redis.

    Args:
        kb_id: Knowledge base identifier
        pattern_names: List of pattern hashes/names to delete

    Returns:
        {
            'clickhouse_deleted': int,  # Patterns deleted from ClickHouse
            'redis_keys_deleted': int,  # Redis keys deleted
            'total': int                # Total patterns processed
        }
    """
    settings = get_settings()
    if settings.database_read_only:
        logger.warning("Hybrid patterns in read-only mode, bulk delete rejected")
        return {'clickhouse_deleted': 0, 'redis_keys_deleted': 0, 'total': 0}

    if not pattern_names:
        return {'clickhouse_deleted': 0, 'redis_keys_deleted': 0, 'total': 0}

    try:
        # Through KATO: retire, purge, un-retire (see kato_nodes.erase_patterns).
        from app.services.kato_nodes import erase_patterns
        result = await erase_patterns(kb_id, pattern_names)
        logger.info(f"Erased {len(result['purged'])} of {len(pattern_names)} patterns from {kb_id} through KATO")
        return {
            'clickhouse_deleted': len(result['purged']),
            'redis_keys_deleted': len(result['purged']),
            'purged': result['purged'],
            'failed': result['failed'],
            'total': len(pattern_names)
        }
    except Exception as e:
        logger.error(f"Failed to bulk delete patterns: {e}")
        return {'clickhouse_deleted': 0, 'redis_keys_deleted': 0, 'total': 0, 'error': str(e)}


async def get_pattern_statistics_hybrid(kb_id: str) -> Dict[str, Any]:
    """
    Get aggregate pattern statistics from ClickHouse.

    Args:
        kb_id: Knowledge base identifier

    Returns:
        Statistics dictionary with aggregates
    """
    try:
        stats = await clickhouse.get_pattern_statistics(kb_id)
        return stats
    except Exception as e:
        logger.error(f"Failed to get pattern statistics for {kb_id}: {e}")
        return {
            'total_patterns': 0,
            'avg_length': 0.0,
            'min_length': 0,
            'max_length': 0,
            'avg_token_count': 0.0,
            'error': str(e)
        }


async def delete_knowledgebase_hybrid(kb_id: str) -> Dict[str, Any]:
    """
    Delete entire knowledgebase from ClickHouse, Redis, and Qdrant (if not in read-only mode).

    This is a destructive operation that removes ALL patterns for a kb_id.

    Args:
        kb_id: Knowledge base identifier to delete

    Returns:
        {
            'clickhouse_deleted': int,  # Patterns deleted from ClickHouse
            'redis_keys_deleted': int,  # Redis keys deleted
            'qdrant_deleted': bool,     # Whether Qdrant collection was deleted
            'kb_id': str                # KB ID that was deleted
        }
    """
    settings = get_settings()
    if settings.database_read_only:
        logger.warning(f"Hybrid patterns in read-only mode, knowledgebase delete rejected for {kb_id}")
        return {'clickhouse_deleted': 0, 'redis_keys_deleted': 0, 'qdrant_deleted': False, 'kb_id': kb_id, 'error': 'Read-only mode enabled'}

    try:
        logger.info(f"Deleting entire knowledgebase: {kb_id}")
        from app.services.kato_nodes import clear_node

        # KATO's clear-all erases the node's patterns, their metadata and its
        # retirements in ClickHouse, every Redis key of the node and its event
        # stream, and its Qdrant collection, and resets its caches and counters.
        patterns_before = await clickhouse.get_pattern_count(kb_id)
        await clear_node(kb_id)

        # Clear symbol cache so deleted KB doesn't reappear from stale cache
        from app.db.symbol_stats import _symbol_cache
        _symbol_cache.pop(kb_id, None)

        logger.info(f"Cleared knowledgebase {kb_id} through KATO ({patterns_before} patterns)")

        return {
            'clickhouse_deleted': patterns_before,
            'redis_keys_deleted': None,
            'qdrant_deleted': True,
            'kb_id': kb_id,
            'via': 'KATO clear-all'
        }
    except Exception as e:
        logger.error(f"Failed to delete knowledgebase {kb_id}: {e}")
        return {'clickhouse_deleted': 0, 'redis_keys_deleted': 0, 'qdrant_deleted': False, 'kb_id': kb_id, 'error': str(e)}


async def health_check_hybrid() -> Dict[str, Any]:
    """
    Check health of hybrid architecture (ClickHouse + Redis).

    Returns:
        Health status dictionary with connection info and metrics
    """
    status = {
        'status': 'unknown',
        'mode': 'hybrid',
        'clickhouse': {},
        'redis': {}
    }

    # Check ClickHouse
    try:
        ch_health = await clickhouse.health_check()
        status['clickhouse'] = ch_health
    except Exception as e:
        status['clickhouse'] = {'connected': False, 'error': str(e)}

    # Check Redis
    try:
        import time
        start = time.time()

        client = await redis_client.get_redis_client()
        await client.ping()

        latency = (time.time() - start) * 1000

        # Sample pattern frequency keys of any node
        sample_keys = await redis_client.list_keys("*:frequency:*", count=100)

        status['redis'] = {
            'connected': True,
            'latency_ms': round(latency, 2),
            'sample_pattern_keys': len(sample_keys)
        }
    except Exception as e:
        status['redis'] = {'connected': False, 'error': str(e)}

    # Overall status
    if status['clickhouse'].get('connected') and status['redis'].get('connected'):
        status['status'] = 'healthy'
    elif status['clickhouse'].get('connected') or status['redis'].get('connected'):
        status['status'] = 'degraded'
    else:
        status['status'] = 'offline'

    return status


async def _metadata_flags(kb_id: str, names: List[str]) -> Dict[str, Dict[str, bool]]:
    """Whether each pattern has emotives and metadata, from kato.patterns_metadata."""
    fields = await clickhouse.get_patterns_metadata(kb_id, names)
    return {name: {'has_emotives': bool(fields.get(name, {}).get('emotives')),
                   'has_metadata': bool(fields.get(name, {}).get('metadata'))} for name in names}
