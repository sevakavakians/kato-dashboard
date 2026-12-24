"""
Redis connection and utilities
"""
import logging
from typing import Optional, List, Dict, Any
import redis.asyncio as redis
from redis.exceptions import ConnectionError

from app.core.config import get_settings

logger = logging.getLogger("kato_dashboard.db.redis")

# Singleton client
_redis_client: Optional[redis.Redis] = None


async def get_redis_client() -> redis.Redis:
    """Get or create Redis client singleton"""
    global _redis_client

    if _redis_client is None:
        settings = get_settings()
        try:
            _redis_client = await redis.from_url(
                settings.redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=10,
                socket_timeout=60  # Increased for large symbol scans
            )
            # Test connection
            await _redis_client.ping()
            logger.info(f"Redis connected: {settings.redis_url}")
        except ConnectionError as e:
            logger.error(f"Redis connection failed: {e}")
            raise

    return _redis_client


async def close_redis_client():
    """Close Redis client"""
    global _redis_client

    if _redis_client:
        await _redis_client.close()
        _redis_client = None
        logger.info("Redis connection closed")


async def get_redis_info() -> Dict[str, Any]:
    """Get Redis server info"""
    client = await get_redis_client()

    try:
        info = await client.info()

        return {
            'version': info.get('redis_version'),
            'uptime_seconds': info.get('uptime_in_seconds'),
            'connected_clients': info.get('connected_clients'),
            'used_memory': info.get('used_memory'),
            'used_memory_human': info.get('used_memory_human'),
            'used_memory_peak': info.get('used_memory_peak'),
            'used_memory_peak_human': info.get('used_memory_peak_human'),
            'total_commands_processed': info.get('total_commands_processed'),
            'keyspace_hits': info.get('keyspace_hits', 0),
            'keyspace_misses': info.get('keyspace_misses', 0),
            'evicted_keys': info.get('evicted_keys', 0),
            'expired_keys': info.get('expired_keys', 0)
        }
    except Exception as e:
        logger.error(f"Failed to get Redis info: {e}")
        return {}


async def get_cache_hit_rate() -> float:
    """Calculate cache hit rate"""
    info = await get_redis_info()

    hits = info.get('keyspace_hits', 0)
    misses = info.get('keyspace_misses', 0)
    total = hits + misses

    if total == 0:
        return 0.0

    return (hits / total) * 100


async def list_keys(pattern: str = "*", count: int = 100) -> List[str]:
    """
    List Redis keys matching a pattern

    Args:
        pattern: Key pattern (supports * wildcard)
        count: Maximum number of keys to return

    Returns:
        List of matching keys
    """
    client = await get_redis_client()

    try:
        keys = []
        async for key in client.scan_iter(match=pattern, count=count):
            keys.append(key)
            if len(keys) >= count:
                break
        return keys
    except Exception as e:
        logger.error(f"Failed to list keys: {e}")
        return []


async def get_key_info(key: str) -> Optional[Dict[str, Any]]:
    """Get detailed information about a key"""
    client = await get_redis_client()

    try:
        key_type = await client.type(key)
        ttl = await client.ttl(key)

        info = {
            'key': key,
            'type': key_type,
            'ttl': ttl if ttl >= 0 else None,
            'size': await client.memory_usage(key) if hasattr(client, 'memory_usage') else None
        }

        # Get value based on type
        if key_type == 'string':
            info['value'] = await client.get(key)
        elif key_type == 'hash':
            info['value'] = await client.hgetall(key)
        elif key_type == 'list':
            info['length'] = await client.llen(key)
            info['value'] = await client.lrange(key, 0, 9)  # First 10 items
        elif key_type == 'set':
            info['cardinality'] = await client.scard(key)
            info['value'] = await client.smembers(key)
        elif key_type == 'zset':
            info['cardinality'] = await client.zcard(key)
            info['value'] = await client.zrange(key, 0, 9, withscores=True)

        return info
    except Exception as e:
        logger.error(f"Failed to get key info for {key}: {e}")
        return None


async def get_session_keys() -> List[str]:
    """Get all session-related keys"""
    return await list_keys(pattern="session:*", count=1000)


async def delete_key(key: str) -> bool:
    """
    Delete a key (if not in read-only mode)

    Returns:
        True if deleted, False otherwise
    """
    settings = get_settings()
    if settings.database_read_only:  # Using same read-only flag for Redis
        logger.warning("Redis is in read-only mode, delete rejected")
        return False

    client = await get_redis_client()

    try:
        result = await client.delete(key)
        return result > 0
    except Exception as e:
        logger.error(f"Failed to delete key {key}: {e}")
        return False


async def flush_cache(pattern: Optional[str] = None) -> int:
    """
    Flush cache keys matching a pattern

    Args:
        pattern: Optional key pattern to flush (None = flush all)

    Returns:
        Number of keys deleted
    """
    settings = get_settings()
    if settings.database_read_only:
        logger.warning("Redis is in read-only mode, flush rejected")
        return 0

    client = await get_redis_client()

    try:
        if pattern:
            keys = await list_keys(pattern=pattern, count=10000)
            if keys:
                deleted = await client.delete(*keys)
                return deleted
            return 0
        else:
            # Flush all
            await client.flushdb()
            return -1  # Indicate all keys flushed
    except Exception as e:
        logger.error(f"Failed to flush cache: {e}")
        return 0


# ============================================================================
# Pattern Metadata Operations (ClickHouse + Redis Hybrid Architecture)
# ============================================================================


async def get_pattern_frequency(kb_id: str, pattern_name: str) -> int:
    """
    Get frequency for a pattern from Redis.

    Redis key format: {kb_id}:frequency:{pattern_name}

    Args:
        kb_id: Knowledge base identifier (e.g., 'node0_kato')
        pattern_name: Pattern hash/name (SHA1 hash)

    Returns:
        Frequency count (integer), 0 if not found
    """
    client = await get_redis_client()

    key = f"{kb_id}:frequency:{pattern_name}"

    try:
        freq = await client.get(key)
        return int(freq) if freq else 0
    except Exception as e:
        logger.error(f"Failed to get frequency for {pattern_name}: {e}")
        return 0


async def get_patterns_frequencies_batch(kb_id: str, pattern_names: List[str]) -> Dict[str, int]:
    """
    Batch fetch frequencies for multiple patterns using Redis pipeline.

    This is significantly faster than individual GETs when fetching
    metadata for many patterns (e.g., a full page of results).

    Args:
        kb_id: Knowledge base identifier
        pattern_names: List of pattern hashes/names

    Returns:
        Dictionary mapping pattern_name -> frequency
    """
    if not pattern_names:
        return {}

    client = await get_redis_client()

    try:
        async with client.pipeline(transaction=False) as pipe:
            for name in pattern_names:
                pipe.get(f"{kb_id}:frequency:{name}")

            results = await pipe.execute()

        # Build dict mapping pattern_name -> frequency
        frequencies = {}
        for name, freq in zip(pattern_names, results):
            frequencies[name] = int(freq) if freq else 0

        return frequencies
    except Exception as e:
        logger.error(f"Failed to batch fetch frequencies: {e}")
        # Return empty dict on error
        return {name: 0 for name in pattern_names}


# Set a pattern's frequency and move the node's totals by the difference, as
# that many more (or fewer) learns of the pattern would, in one atomic step.
# Every learn adds 1 to total_pattern_frequencies, each of the pattern's
# symbols' counts to symbols:freq and their sum to
# total_symbols_in_patterns_frequencies; KATO's purge takes away
# frequency * count again, so these must stay in step with the frequency.
# KEYS: frequency, total_pattern_frequencies, total_symbols_in_patterns_frequencies,
# symbols:freq, stats:version. ARGV: new frequency, stats version, total symbol
# count, then symbol, count pairs. Returns the old frequency, or -1 when the
# pattern has none (it is not learned on this node).
_SET_FREQUENCY_SCRIPT = """
local previous = tonumber(redis.call('GET', KEYS[1]) or '0')
if previous == 0 then
    return -1
end
local delta = tonumber(ARGV[1]) - previous
if delta ~= 0 then
    redis.call('SET', KEYS[1], ARGV[1])
    redis.call('INCRBY', KEYS[2], delta)
    redis.call('INCRBY', KEYS[3], delta * tonumber(ARGV[3]))
    for i = 4, #ARGV, 2 do
        redis.call('HINCRBY', KEYS[4], ARGV[i], delta * tonumber(ARGV[i + 1]))
    end
    redis.call('SET', KEYS[5], ARGV[2])
end
return previous
"""


async def set_pattern_frequency(kb_id: str, pattern_name: str, frequency: int,
                                pattern_data: List[List[str]]) -> bool:
    """
    Set a learned pattern's frequency, keeping the node's statistics consistent.

    The node's total pattern frequency, its symbols' frequencies and its total
    symbol count move by the difference, as that many more or fewer learns of
    the pattern would move them, and the stats version is bumped so KATO's
    workers reload their symbol tables.

    Args:
        kb_id: Knowledge base identifier
        pattern_name: Pattern hash/name
        frequency: New frequency, at least 1 (to remove a pattern, delete it)
        pattern_data: The pattern's events, as stored (its symbols are counted from them)

    Returns:
        True if set, False if read-only, or if the pattern has no frequency on this node
    """
    import time
    from collections import Counter
    from itertools import chain

    settings = get_settings()
    if settings.database_read_only:
        logger.warning("Redis is in read-only mode, set frequency rejected")
        return False
    if not isinstance(frequency, int) or isinstance(frequency, bool) or frequency < 1:
        raise ValueError("frequency must be an integer of at least 1; delete a pattern to remove it")

    client = await get_redis_client()
    name = pattern_name.removeprefix("PTRN|")
    symbols = list(chain(*pattern_data))
    counts = Counter(symbols)
    args: List[Any] = [frequency, time.time_ns(), len(symbols)]
    for symbol, count in counts.items():
        args.extend([symbol, count])
    previous = await client.eval(
        _SET_FREQUENCY_SCRIPT, 5,
        f"{kb_id}:frequency:{name}",
        f"{kb_id}:global:total_pattern_frequencies",
        f"{kb_id}:global:total_symbols_in_patterns_frequencies",
        f"{kb_id}:symbols:freq",
        f"{kb_id}:stats:version",
        *args)
    if int(previous) < 0:
        logger.warning(f"{name} has no frequency on {kb_id}; not set")
        return False
    logger.info(f"Set frequency for {name} on {kb_id}: {previous} -> {frequency}")
    return True


