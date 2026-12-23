"""Bounded CloudWatch checks; node samples are never a group aggregate."""

import math
import time
from datetime import datetime, timezone

MAX_DATAPOINTS = 1440
MAX_IDENTIFIER_LENGTH = 256
MAX_PAGE_TOKEN_LENGTH = 8192
DIMENSION_CACHE_TTL_SECONDS = 300
MAX_CACHE_NODES = 100
MAX_WINDOW_MINUTES = 1440
HIGH_RESOLUTION_PERIODS = frozenset({1, 5, 10, 20, 30})
NOT_A_CLUSTER_CODES = frozenset({"DBClusterNotFound", "DBClusterNotFoundFault"})
CACHE_CLUSTER_MISSING_CODES = frozenset({"CacheClusterNotFound", "CacheClusterNotFoundFault"})


def error_code(exc):
    """Botocore error code, or '' when the exception carries no usable response.

    Every caller classifies on the code, so a client error whose ``response`` is not
    a mapping must degrade to "unknown", never raise a second, unrelated error.
    """
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    error = response.get("Error")
    if not isinstance(error, dict):
        return ""
    code = error.get("Code", "")
    return code if isinstance(code, str) else ""


def bounded_identifier(value):
    return isinstance(value, str) and 1 <= len(value) <= MAX_IDENTIFIER_LENGTH


def finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except (OverflowError, TypeError, ValueError):
        return None


def integral(value):
    """int, or a float that is exactly an integer; never bool, never a string.

    Tool arguments arrive as JSON numbers, so a caller asking for 60 minutes can
    reach here as ``60.0``. Rejecting that is a parsing accident, not a contract.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def validate_window(minutes, period=60):
    """Refuse only what CloudWatch itself refuses, and nothing narrower.

    A sub-minute period is the service's high-resolution set (1/5/10/20/30s), not
    a mistake, so it is accepted. The datapoint cap stays because
    GetMetricStatistics returns at most that many points for one call, and the
    1440-minute span is the declared window contract for these tools.
    """
    span = integral(minutes)
    if span is None or not 1 <= span <= MAX_WINDOW_MINUTES:
        raise ValueError("minutes must be an integer in 1..%d" % MAX_WINDOW_MINUTES)
    step = integral(period)
    if step is None or step < 1 or step > 86400 or (
            step not in HIGH_RESOLUTION_PERIODS and step % 60):
        raise ValueError("period must be 1/5/10/20/30 seconds or a multiple of 60 up to 86400")
    if span * 60 // step > MAX_DATAPOINTS:
        raise ValueError("requested datapoint limit exceeded")


def normalize_datapoints(rows, statistics, start=None, end=None, end_inclusive=False):
    """Sorted, de-duplicated rows; a missing statistic is an absent key, not 0.

    ``end_inclusive`` exists for Performance Insights, which labels a bucket with
    the window end: dropping it there silently loses the newest interval and
    reports the result as PARTIAL. CloudWatch labels a bucket with its start, so
    the default stays exclusive.
    """
    output, seen, issues = [], set(), []
    if not isinstance(rows, list):
        return [], ["INVALID_DATAPOINT_LIST"]
    if len(rows) > MAX_DATAPOINTS:
        issues.append("DATAPOINT_CAP")
    for row in rows[:MAX_DATAPOINTS]:
        if not isinstance(row, dict):
            issues.append("INVALID_DATAPOINT"); continue
        stamp = row.get("Timestamp")
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            issues.append("INVALID_TIMESTAMP"); continue
        beyond_end = end is not None and (stamp > end if end_inclusive else stamp >= end)
        if (start and stamp < start) or beyond_end:
            issues.append("OUT_OF_WINDOW"); continue
        instant = stamp.astimezone(timezone.utc)
        label = instant.isoformat()
        if label in seen:
            issues.append("DUPLICATE_TIMESTAMP"); continue
        seen.add(label)
        item = {"timestamp": label}
        for stat in statistics:
            value = finite(row.get(stat))
            if value is None:
                issues.append("MISSING_OR_INVALID_STATISTIC")
            else:
                item[stat] = value
        if len(item) > 1:
            output.append((instant, item))
    # Order on the instant, not on its text: the ISO label is a presentation detail
    # and any format change would silently reorder the evidence behind "latest".
    output.sort(key=lambda pair: pair[0])
    return [item for _, item in output], sorted(set(issues))


def resolve_cache_nodes(ec, identifier):
    """Every node the controller confirms, as (cluster, node) pairs.

    A replication group legitimately has many nodes. Refusing the whole target for
    that reason threw away data the node dimensions can still name, so the
    multi-node answer is the list and picking one of them is the caller's decision.
    No default node 0001 is invented and no group rollup is substituted.
    """
    try:
        response = ec.describe_cache_clusters(CacheClusterId=identifier, ShowCacheNodeInfo=True)
    except Exception as exc:
        if error_code(exc) not in CACHE_CLUSTER_MISSING_CODES:
            raise ValueError("CACHE_TOPOLOGY_UNAVAILABLE") from None
        try:
            response = ec.describe_replication_groups(ReplicationGroupId=identifier)
        except Exception:
            raise ValueError("CACHE_TOPOLOGY_UNAVAILABLE") from None
        if not isinstance(response, dict):
            raise ValueError("CACHE_TOPOLOGY_UNAVAILABLE")
        # Outside the try above on purpose: a truncated page is a distinct cause and
        # must not be rewritten as "unavailable".
        if response.get("Marker"):
            raise ValueError("CACHE_TOPOLOGY_INCOMPLETE")
        groups = response.get("ReplicationGroups", [])
        if not isinstance(groups, list) or len(groups) != 1:
            raise ValueError("CACHE_TOPOLOGY_UNAVAILABLE")
        group = groups[0]
        if not isinstance(group, dict):
            raise ValueError("CACHE_TOPOLOGY_UNAVAILABLE")
        if group.get("ReplicationGroupId") != identifier:
            raise ValueError("CACHE_TARGET_MISMATCH")
        shards = group.get("NodeGroups", [])
        if not isinstance(shards, list) or len(shards) > MAX_CACHE_NODES:
            raise ValueError("CACHE_TOPOLOGY_CAP")
        pairs = []
        for shard in shards:
            members = shard.get("NodeGroupMembers", []) if isinstance(shard, dict) else None
            if not isinstance(members, list) or len(members) > MAX_CACHE_NODES:
                raise ValueError("CACHE_TOPOLOGY_CAP")
            for member in members:
                cluster = member.get("CacheClusterId") if isinstance(member, dict) else None
                node = member.get("CacheNodeId") if isinstance(member, dict) else None
                if not cluster or not node:
                    raise ValueError("CACHE_NODE_UNRESOLVED")
                if not bounded_identifier(cluster) or not bounded_identifier(node):
                    raise ValueError("CACHE_NODE_UNRESOLVED")
                pairs.append((cluster, node))
        if not pairs:
            raise ValueError("EXPLICIT_CACHE_NODE_REQUIRED_USE_NODE_METRICS")
    else:
        if not isinstance(response, dict):
            raise ValueError("CACHE_NODE_UNRESOLVED")
        clusters = response.get("CacheClusters", [])
        if response.get("Marker") or not isinstance(clusters, list) or len(clusters) != 1:
            raise ValueError("CACHE_NODE_UNRESOLVED")
        cluster = clusters[0]
        if not isinstance(cluster, dict):
            raise ValueError("CACHE_NODE_UNRESOLVED")
        if cluster.get("CacheClusterId") != identifier:
            raise ValueError("CACHE_TARGET_MISMATCH")
        nodes = cluster.get("CacheNodes", [])
        if not isinstance(nodes, list):
            raise ValueError("CACHE_NODE_UNRESOLVED")
        if len(nodes) > MAX_CACHE_NODES:
            raise ValueError("CACHE_TOPOLOGY_CAP")
        pairs = []
        for node in nodes:
            node_id = node.get("CacheNodeId") if isinstance(node, dict) else None
            if not node_id:
                # The controller answered but named no node: querying CacheClusterId
                # alone would read a group rollup, so the caller must name the node.
                raise ValueError("EXPLICIT_CACHE_NODE_REQUIRED_USE_NODE_METRICS")
            if not bounded_identifier(node_id):
                raise ValueError("CACHE_NODE_UNRESOLVED")
            pairs.append((identifier, node_id))
        if not pairs:
            raise ValueError("EXPLICIT_CACHE_NODE_REQUIRED_USE_NODE_METRICS")
    unique = []
    for pair in pairs:
        if pair not in unique:
            unique.append(pair)
    if len(unique) > MAX_CACHE_NODES:
        raise ValueError("CACHE_TOPOLOGY_CAP")
    return unique


def cache_node_dimensions(cluster, node):
    return [{"Name": "CacheClusterId", "Value": cluster},
            {"Name": "CacheNodeId", "Value": node}]


def resolve_single_cache_node(ec, identifier):
    """Exactly one confirmed node, or an error — kept for single-node callers."""
    pairs = resolve_cache_nodes(ec, identifier)
    if len(pairs) != 1:
        raise ValueError("EXPLICIT_CACHE_NODE_REQUIRED_USE_NODE_METRICS")
    return cache_node_dimensions(*pairs[0])


class CacheNodeResolver:
    """Caches a confirmed node list per (region, identifier) for a short TTL.

    One describe per target, not one per metric: the topology does not change
    inside a single collection, so repeating the call multiplied throttling risk
    by the metric count without adding information. A failure is not cached.
    """

    def __init__(self, ttl_seconds=DIMENSION_CACHE_TTL_SECONDS, clock=time.monotonic):
        self._ttl = ttl_seconds
        self._clock = clock
        self._entries = {}

    def clear(self):
        self._entries.clear()

    def resolve(self, client_factory, identifier, region=None):
        if not bounded_identifier(identifier):
            raise ValueError("invalid cache identifier")
        key = (region or "", identifier)
        now = self._clock()
        hit = self._entries.get(key)
        if hit is not None and now - hit[1] < self._ttl:
            return list(hit[0])
        pairs = resolve_cache_nodes(client_factory(), identifier)
        self._entries[key] = (pairs, now)
        return list(pairs)


class DimensionResolver:
    """Caches a CloudWatch dimension only when the API proved it.

    An AccessDenied, throttle or timeout is not evidence that the target is a plain
    instance: resolving it to DBInstanceIdentifier would query a dimension that
    publishes nothing for an Aurora cluster, and the empty result reads as NO_DATA
    instead of a permission problem. So a failure that is not an explicit
    "no such cluster" raises, is never cached, and the caller decides.

    Entries expire, and the key carries the region because the same identifier can
    name an instance in one region and a cluster in another.
    """

    def __init__(self, ttl_seconds=DIMENSION_CACHE_TTL_SECONDS, clock=time.monotonic):
        self._ttl = ttl_seconds
        self._clock = clock
        self._entries = {}

    def clear(self):
        self._entries.clear()

    def cached(self):
        return {key: value for key, (value, _) in self._entries.items()}

    def resolve(self, client_factory, identifier, region=None):
        if not bounded_identifier(identifier):
            raise ValueError("invalid DB identifier")
        key = (region or "", identifier)
        now = self._clock()
        hit = self._entries.get(key)
        if hit is not None and now - hit[1] < self._ttl:
            return hit[0]
        try:
            client = client_factory()
            client.describe_db_clusters(DBClusterIdentifier=identifier)
        except Exception as exc:
            code = error_code(exc)
            if code not in NOT_A_CLUSTER_CODES:
                raise ValueError("CW_DIMENSION_UNRESOLVED:" + (code or type(exc).__name__)) from None
            dimension = "DBInstanceIdentifier"
        else:
            dimension = "DBClusterIdentifier"
        self._entries[key] = (dimension, now)
        return dimension


def fetch_pi_pages(client, method, kwargs, result_key, max_pages=5, max_items=200):
    """Bounded pages, retaining earlier pages if a later page fails.

    Returns list + issues; output cap is independent of server-side query cost.
    A response that is not a mapping is treated like a failed page, so the rows
    already collected survive it instead of being lost to an AttributeError.
    """
    rows, issues, seen, token = [], [], set(), None
    for _ in range(max_pages):
        params = dict(kwargs)
        if token:
            params["NextToken"] = token
        try:
            response = getattr(client, method)(**params)
            if not isinstance(response, dict):
                raise TypeError("page response is not a mapping")
        except Exception as exc:
            if not rows:
                if isinstance(exc, TypeError) and "not a mapping" in str(exc):
                    raise ValueError("INVALID_PAGE_RESPONSE") from None
                raise
            issues.append("PAGE_FETCH_FAILED:" + type(exc).__name__)
            break
        batch = response.get(result_key, [])
        if not isinstance(batch, list):
            issues.append("INVALID_PAGE"); break
        room = max_items - len(rows)
        rows.extend(batch[:room])
        token = response.get("NextToken")
        if len(batch) > room or (len(rows) >= max_items and token):
            issues.append("RESULT_CAP"); break
        if not token:
            break
        if not isinstance(token, str) or len(token) > MAX_PAGE_TOKEN_LENGTH or token in seen:
            issues.append("REPEATED_OR_INVALID_PAGE_TOKEN"); break
        seen.add(token)
    else:
        if token:
            issues.append("PAGE_CAP")
    return rows, issues
