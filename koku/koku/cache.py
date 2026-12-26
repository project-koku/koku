#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Cache functions."""
import logging
import time
from functools import wraps

from django.conf import settings
from django.core.cache import caches
from django.core.cache.backends.dummy import DummyCache
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from django.db import transaction
from django.views.decorators.cache import cache_page
from django_redis.cache import RedisCache
from prometheus_client import Counter
from redis import Redis

from api.common import log_json
from api.provider.models import Provider
from koku.settings import CacheEnum
from masu.processor import is_feature_flag_enabled_by_schema
from masu.processor import SOURCES_CACHE_TRIGGERS_FLAG


class KokuCacheError(Exception):
    """KokuCacheError Error."""

    pass


LOG = logging.getLogger(__name__)

AWS_CACHE_PREFIX = "aws-view"
AZURE_CACHE_PREFIX = "azure-view"
GCP_CACHE_PREFIX = "gcp-view"
OPENSHIFT_CACHE_PREFIX = "openshift-view"
OPENSHIFT_AWS_CACHE_PREFIX = "openshift-aws-view"
OPENSHIFT_AZURE_CACHE_PREFIX = "openshift-azure-view"
OPENSHIFT_GCP_CACHE_PREFIX = "openshift-gcp-view"
OPENSHIFT_ALL_CACHE_PREFIX = "openshift-all-view"
SOURCES_CACHE_PREFIX = "sources"
TAG_MAPPING_PREFIX = "tag-mapping"
OCP_ON_CLOUD_MATCHED_TAGS_PREFIX = "ocp-on-cloud-matched-tags"
CACHE_GENERATION_PREFIX = "cache-generation"

SOURCES_CACHE_INVALIDATION_COUNTER = Counter(
    "sources_cache_invalidations", "Number of GET /sources/ cache invalidations", ["reason"]
)


def build_cache_generation_key(schema_name, cache_key_prefix):
    """Return the key holding the cache generation of a tenant."""
    return f"{CACHE_GENERATION_PREFIX}:{cache_key_prefix}:{schema_name}"


def get_cache_generation(schema_name, cache_key_prefix):
    """Return the generation that scopes the responses cached under a prefix.

    The generation is part of the key of every response cached under
    `cache_key_prefix`, so dropping those responses only takes a bump of this
    counter: the entries written under the previous generation stop being
    reachable and expire on their own.
    """
    cache = caches[CacheEnum.generation]
    key = build_cache_generation_key(schema_name, cache_key_prefix)
    if (generation := cache.get(key)) is not None:
        return generation
    # Seed from the clock rather than from zero. The counter does not expire,
    # but it can still be lost to an eviction or a flush, and a seed that only
    # grows keeps the new generation from colliding with entries that an older
    # one cached and that have not expired yet. What the seed has to outrun is
    # the bumps: a counter seeded at T sits at T+N after N invalidations, and a
    # re-seed only lands on a used value if those N bumps happened in fewer
    # than N microseconds. A million invalidations a second for one tenant is
    # far past anything the triggers can produce, and the value stays well
    # inside the 64 bits Redis gives INCR.
    generation = int(time.time() * 1_000_000)
    if cache.add(key, generation, timeout=None):
        return generation
    # Another process seeded the counter first, follow it.
    return cache.get(key, default=generation)


def bump_cache_generation(schema_name, cache_key_prefix):
    """Drop every response cached for a tenant under a prefix.

    Costs a single increment, no matter how many responses the prefix holds.
    """
    cache = caches[CacheEnum.generation]
    key = build_cache_generation_key(schema_name, cache_key_prefix)
    try:
        generation = cache.incr(key)
    except ValueError:
        # No counter yet, so the prefix holds nothing worth dropping.
        generation = get_cache_generation(schema_name, cache_key_prefix)
    if generation is None:
        # `IGNORE_EXCEPTIONS` on the cache turns a Redis failure into a None
        # here, which leaves the responses cached under the current generation
        # reachable until they expire. The suppression itself has to stay: the
        # read path calls `get_cache_generation` on every request, and an
        # unreachable Redis has to degrade to "no cache" rather than fail the
        # view. A dropped invalidation is still not an info-level event.
        LOG.warning(
            log_json(
                msg="failed to bump cache generation, cached responses stay until they expire",
                schema=schema_name,
                cache_key_prefix=cache_key_prefix,
            )
        )
        return None
    LOG.info(
        log_json(
            msg="bumped cache generation",
            schema=schema_name,
            cache_key_prefix=cache_key_prefix,
            generation=generation,
        )
    )
    return generation


def invalidate_sources_cache(schema_name, reason="source"):
    """Drop the cached GET /sources/ responses of a tenant."""
    if schema_name:
        bump_cache_generation(schema_name, SOURCES_CACHE_PREFIX)
        SOURCES_CACHE_INVALIDATION_COUNTER.labels(reason=reason).inc()


def sources_cache_triggers_enabled(schema_name):
    """Whether the flagged sources cache triggers run for a tenant."""
    return is_feature_flag_enabled_by_schema(schema_name, SOURCES_CACHE_TRIGGERS_FLAG, dev_fallback=True)


def refresh_sources_cache_on_commit(schema_name, reason):
    """Drop the cached GET /sources/ responses of a tenant once its transaction commits.

    The triggers that react to ingestion and cost model changes run inside the
    transaction that writes them, where a bump would be both premature and
    wrong: a concurrent read could cache the pre-commit state under the new
    generation, and a rollback would leave a bump without a change.

    One logical change can reach this through many rows -- a cost model
    attached to every source it maps, a delete cascading over manifests -- and
    every one of them would drop the same responses and count as its own
    invalidation. Only the first registration of a (schema, reason) pair
    survives the transaction, so the metric counts changes rather than rows.
    Django empties `run_on_commit` on a commit and on a rollback alike, which
    is what keeps the pairs from leaking into the next transaction.
    """
    if not schema_name:
        return

    key = (schema_name, reason)
    for callback in connection.run_on_commit:
        if getattr(callback[1], "sources_cache_refresh", None) == key:
            return

    def refresh():
        if sources_cache_triggers_enabled(schema_name):
            invalidate_sources_cache(schema_name, reason=reason)

    refresh.sources_cache_refresh = key
    transaction.on_commit(refresh)


def cache_page_for_tenant(timeout, *, cache_name, key_prefix):
    """Cache a view the way `cache_page` does, under the tenant's generation.

    Every page of every query string the view answers ends up below the
    generation currently held for the tenant, which is what turns invalidation
    into one increment instead of a search through the keyspace.
    """

    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            generation = get_cache_generation(connection.schema_name, key_prefix)
            cached_view = cache_page(timeout, cache=cache_name, key_prefix=f"{key_prefix}.{generation}")(view_func)
            return cached_view(request, *args, **kwargs)

        return _wrapped_view

    return decorator


def invalidate_cache_for_tenant_and_cache_key(schema_name, cache_key_prefix=None, *, cache_name=CacheEnum.api):
    """Invalidate our view cache for a specific tenant and source type.

    If cache_key_prefix is None, all views will be invalidated.
    """
    cache = caches[cache_name]
    if isinstance(cache, RedisCache):  # pragma: no cover
        cache = Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            username=settings.REDIS_USERNAME,
            password=settings.REDIS_PASSWORD,
            ssl=settings.REDIS_SSL,
            **settings.REDIS_CONNECTION_POOL_KWARGS,
        )
        # KEYS blocks every other client until it has walked the whole keyspace.
        # SCAN walks it in batches, letting the other clients through in between.
        # The keys are matched below rather than by a glob here, because where
        # the schema name sits in the key depends on the cache: only the caches
        # using django_tenants' KEY_FUNCTION put it first.
        all_keys = [key.decode("utf-8") for key in cache.scan_iter(count=1000)]
    elif isinstance(cache, LocMemCache):
        all_keys = cache._cache.keys()
        all_keys = list(all_keys)
        all_keys = [key.split(":") for key in all_keys]
        all_keys = [":".join(splits[-2:]) for splits in all_keys]
    elif isinstance(cache, DummyCache):
        LOG.info(
            log_json(msg=f"skipping cache invalidation because `{cache_name}` caching is disabled", schema=schema_name)
        )
        return
    else:
        msg = "Using an unsupported caching backend!"
        raise KokuCacheError(msg)

    if cache_key_prefix:
        keys_to_invalidate = [key for key in all_keys if (schema_name in key and cache_key_prefix in key)]
    else:
        # Invalidate all cached entries for the tenant
        keys_to_invalidate = [key for key in all_keys if schema_name in key]

    for key in keys_to_invalidate:
        cache.delete(key)

    LOG.info(log_json(msg="invalidated cache", schema=schema_name, cache_key_prefix=cache_key_prefix))


def invalidate_view_cache_for_tenant_and_source_type(schema_name, source_type):
    """ "Invalidate our view cache for a specific tenant and source type."""
    cache_key_prefixes = ()
    if source_type in (Provider.PROVIDER_AWS, Provider.PROVIDER_AWS_LOCAL):
        cache_key_prefixes = (AWS_CACHE_PREFIX, OPENSHIFT_AWS_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX)
    elif source_type in (Provider.PROVIDER_OCP):
        cache_key_prefixes = (
            OPENSHIFT_CACHE_PREFIX,
            OPENSHIFT_AWS_CACHE_PREFIX,
            OPENSHIFT_AZURE_CACHE_PREFIX,
            OPENSHIFT_ALL_CACHE_PREFIX,
            OPENSHIFT_GCP_CACHE_PREFIX,
        )
    elif source_type in (Provider.PROVIDER_AZURE, Provider.PROVIDER_AZURE_LOCAL):
        cache_key_prefixes = (AZURE_CACHE_PREFIX, OPENSHIFT_AZURE_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX)
    elif source_type in (Provider.PROVIDER_GCP, Provider.PROVIDER_GCP_LOCAL):
        cache_key_prefixes = (GCP_CACHE_PREFIX, OPENSHIFT_GCP_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX)

    for cache_key_prefix in cache_key_prefixes:
        invalidate_cache_for_tenant_and_cache_key(schema_name, cache_key_prefix)


def invalidate_view_cache_for_tenant_and_source_types(schema_name, source_types):
    """ "Invalidate our view cache for a specific tenant and a list source types."""
    for source_type in source_types:
        if source_type in Provider.PROVIDER_LIST:
            invalidate_view_cache_for_tenant_and_source_type(schema_name, source_type)
        else:
            LOG.info(
                log_json(
                    msg="unable to invalidate cache, not a valid source type",
                    schema=schema_name,
                    source_type=source_type,
                )
            )


def invalidate_view_cache_for_tenant_and_all_source_types(schema_name):
    """ "Invalidate our view cache for a specific tenant and all (non local) source types."""
    non_local_providers = [provider for provider in Provider.PROVIDER_LIST if "-local" not in provider]

    for source_type in non_local_providers:
        invalidate_view_cache_for_tenant_and_source_type(schema_name, source_type)


def get_value_from_cache(cache_key, cache_choice=CacheEnum.default):
    cache = caches[cache_choice]
    return cache.get(cache_key)


def delete_value_from_cache(cache_key, cache_choice=CacheEnum.default):
    cache = caches[cache_choice]
    return cache.delete(cache_key)


def set_value_in_cache(cache_key, cache_value, cache_choice=CacheEnum.default):
    cache = caches[cache_choice]
    cache.set(cache_key, cache_value)


def is_key_in_cache(cache_key, cache_choice=CacheEnum.default):
    cache = caches[cache_choice]
    return cache.has_key(cache_key)


def build_trino_schema_exists_key(schema_name):
    return f"schema-exists-trino-{schema_name}"


def build_trino_table_exists_key(schema_name, table_name):
    return f"table-exists-trino-{schema_name}-{table_name}"


def build_trino_partition_synced_key(schema_name, table_name, s3_path):
    """Return the key recording that the partition stored at an S3 path is registered in Trino."""
    return f"partition-synced-trino-{schema_name}-{table_name}-{s3_path}"


def build_enabled_currency_codes_key(schema_name):
    """Return the cache key for a tenant's enabled currency codes."""
    return f"enabled-currency-codes-{schema_name}"


def build_ocp_on_cloud_matched_tags_key(schema_name, ocp_provider_uuid, cloud_provider_uuid, month):
    """Return the Valkey key for month-wide OCP-on-cloud matched tags."""
    return f"ocp-on-cloud-matched-tags:{schema_name}:{ocp_provider_uuid}:{cloud_provider_uuid}:{month}"


def get_cached_ocp_on_cloud_matched_tags(schema_name, ocp_provider_uuid, cloud_provider_uuid, month):
    """Return cached month-wide OCP-on-cloud matched tags, or None on a miss."""
    cache = caches[CacheEnum.default]
    return cache.get(build_ocp_on_cloud_matched_tags_key(schema_name, ocp_provider_uuid, cloud_provider_uuid, month))


def set_cached_ocp_on_cloud_matched_tags(schema_name, ocp_provider_uuid, cloud_provider_uuid, month, matched_tags):
    """Cache month-wide OCP-on-cloud matched tags, including an empty list."""
    cache = caches[CacheEnum.default]
    cache.set(
        build_ocp_on_cloud_matched_tags_key(schema_name, ocp_provider_uuid, cloud_provider_uuid, month),
        matched_tags,
        timeout=settings.WORKER_CACHE_TIMEOUT,
    )


def delete_cached_ocp_on_cloud_matched_tags(schema_name, ocp_provider_uuid, cloud_provider_uuid, month):
    """Drop one cluster/cloud/month matched-tags cache entry."""
    cache = caches[CacheEnum.default]
    cache.delete(build_ocp_on_cloud_matched_tags_key(schema_name, ocp_provider_uuid, cloud_provider_uuid, month))


def invalidate_ocp_on_cloud_matched_tags(schema_name):
    """Drop every matched-tags cache entry for a tenant."""
    invalidate_cache_for_tenant_and_cache_key(
        schema_name, OCP_ON_CLOUD_MATCHED_TAGS_PREFIX, cache_name=CacheEnum.default
    )


def get_cached_infra_map(schema_name, provider_type, provider_uuid):
    """Return cached OCP on Cloud infra-map if exists."""
    cache = caches[CacheEnum.default]
    cache_key = f"OCP-on-{provider_type}:{schema_name}:{provider_uuid}:infra-map"
    return cache.get(cache_key)


def set_cached_infra_map(schema_name, provider_type, provider_uuid, infra_map):
    """Return cached OCP on Cloud infra-map if exists."""
    cache = caches[CacheEnum.default]
    cache_key = f"OCP-on-{provider_type}:{schema_name}:{provider_uuid}:infra-map"
    cache.set(cache_key, infra_map)


def get_cached_tag_rate_map(schema_name):
    """Return cached tag rate map for tag mapping."""
    cache = caches[CacheEnum.default]
    cache_key = f"{TAG_MAPPING_PREFIX}:{schema_name}:tag-rate-map"
    return cache.get(cache_key)


def set_cached_tag_rate_map(schema_name, tag_rate_map):
    """Return cached OCP on Cloud infra-map if exists."""
    cache = caches[CacheEnum.default]
    cache_key = f"{TAG_MAPPING_PREFIX}:{schema_name}:tag-rate-map"
    cache.set(cache_key, tag_rate_map)
