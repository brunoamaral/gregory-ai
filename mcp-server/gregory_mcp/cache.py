"""Server-side cache for the catalog endpoints (/subjects/, /categories/).

Deliberately narrow: only those two endpoints go through this. Search
results are high-cardinality — every distinct filter combination is a new
key — and must never be served stale, so search tools never touch this
cache; only client_get_all_pages callers backing the small, slow-changing
catalogs do.

Single-flight: on a cold cache, N concurrent callers for the same key await
one upstream fetch rather than each starting their own. /categories/ costs
about a second per request and takes 12 requests to read in full (measured
against a live instance — see HANDOVER-MCP-FOLLOWUP-PLAN.md), so that ~6s
window is wide enough for concurrent callers to actually collide in
practice.

Per-replica, in-process — no Redis. The stateless-core model means each
replica keeps its own cache and does one cold fetch after a deploy; that's
an acceptable cost for this data, and avoids reintroducing the shared state
the 2026-07-28 spec revision deliberately removed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .client import get_client
from .site_context import get_cache_tier, get_current_site_id
from .telemetry import detach_from_request, record_cache_status

logger = logging.getLogger("gregory_mcp.cache")

# The single source of truth for how long the catalog is considered fresh.
# CacheHint (server.py, the client-facing MCP `ttlMs` hint) and this
# server-side cache's actual expiry both derive from this constant — two
# numbers that have to agree will eventually disagree if hardcoded twice.
CATALOG_CACHE_TTL_MS = 10 * 60 * 1000


class _Entry:
	__slots__ = ("value", "expires_at")

	def __init__(self, value: Any, expires_at: float):
		self.value = value
		self.expires_at = expires_at


class CatalogCache:
	"""A small TTL cache with single-flight, keyed on (path, sorted params).

	`clock` is injectable so tests can control expiry without real sleeping.
	"""

	def __init__(self, ttl_ms: int = CATALOG_CACHE_TTL_MS, clock: Callable[[], float] = time.monotonic):
		self._ttl_seconds = ttl_ms / 1000
		self._clock = clock
		self._entries: dict[str, _Entry] = {}
		self._locks: dict[str, asyncio.Lock] = {}
		# Background refreshes in flight, by key. Holding the task is also what
		# keeps it alive: the event loop itself only has a weak reference.
		self._refreshes: dict[str, asyncio.Task[None]] = {}

	def _key(self, path: str, params: dict[str, Any] | None) -> str:
		# None-valued params are dropped the same way client.get() drops them
		# before sending the request — so an explicit `{"team_id": None}` and
		# an omitted `team_id` land on the same cache entry. Without this,
		# list_subjects()'s no-filter call and the subjects_catalog resource's
		# no-params call would miss each other despite requesting the same data.
		clean = {k: v for k, v in (params or {}).items() if v is not None}
		items = tuple(sorted(clean.items()))
		# Mixed in regardless of whether `params` itself carries a `site_id` —
		# GregoryClient.get() adds it transport-side (see client.py), invisible
		# to callers of this cache, so the key must read the same source of
		# truth or two different sites would collide on one cache entry. This
		# is the highest-risk failure mode here: one site's subjects/categories
		# served to another's caller because the key didn't vary by site.
		#
		# And the tier (anon or editor): an editor's reads can return more than
		# an anonymous caller's for the same site, so the two must never share an
		# entry. The data is the same for every editor of a site, so the person
		# is not part of the key.
		return f"{get_current_site_id()}:{get_cache_tier()}:{path}?{items!r}"

	def _lock_for(self, key: str) -> asyncio.Lock:
		lock = self._locks.get(key)
		if lock is None:
			lock = asyncio.Lock()
			self._locks[key] = lock
		return lock

	async def get_or_fetch(
		self,
		path: str,
		params: dict[str, Any] | None,
		fetch: Callable[[], Awaitable[Any]],
	) -> Any:
		"""Return the cached value for (path, params), fetching on a miss.

		Concurrent callers that miss on the same key all await the same
		fetch — the lock is acquired before the fresh-entry re-check, so a
		caller that was waiting on it sees the value the winner just stored
		rather than triggering a second fetch.
		"""
		key = self._key(path, params)
		entry = self._entries.get(key)
		if entry is not None and entry.expires_at > self._clock():
			record_cache_status("hit")
			return entry.value

		async with self._lock_for(key):
			entry = self._entries.get(key)
			if entry is not None and entry.expires_at > self._clock():
				# Another caller filled the entry while this one waited on the lock.
				record_cache_status("single-flight-wait")
				return entry.value

			record_cache_status("miss")
			value = await fetch()
			self._entries[key] = _Entry(value, self._clock() + self._ttl_seconds)
			return value

	def peek(self, path: str, params: dict[str, Any] | None, fetch: Callable[[], Awaitable[Any]]) -> Any | None:
		"""The copy already held for (path, params), even an expired one, or
		None if there is none. Never waits.

		When that copy is missing or expired, starts one background refresh so a
		later call finds a fresh one. The refresh goes through get_or_fetch(), so
		it shares the single-flight lock with ordinary callers.
		"""
		key = self._key(path, params)
		entry = self._entries.get(key)
		if (entry is None or entry.expires_at <= self._clock()) and key not in self._refreshes:
			# create_task copies the current context, so the refresh keeps this
			# request's site and tier, and lands on the same key.
			task = asyncio.create_task(self._refresh(path, params, fetch))
			self._refreshes[key] = task
			task.add_done_callback(lambda _task: self._refreshes.pop(key, None))
		return None if entry is None else entry.value

	async def _refresh(self, path: str, params: dict[str, Any] | None, fetch: Callable[[], Awaitable[Any]]) -> None:
		detach_from_request()
		try:
			await self.get_or_fetch(path, params, fetch)
		except Exception:
			logger.warning("catalog_refresh_failed", extra={"path": path}, exc_info=True)

	def clear(self) -> None:
		self._entries.clear()
		self._locks.clear()


_catalog_cache: CatalogCache | None = None


def get_catalog_cache() -> CatalogCache:
	global _catalog_cache
	if _catalog_cache is None:
		_catalog_cache = CatalogCache()
	return _catalog_cache


def reset_catalog_cache() -> None:
	"""Replace the process-wide cache with a fresh one. Test-only."""
	global _catalog_cache
	_catalog_cache = None


def _fetch_all_pages(path: str, params: dict[str, Any] | None) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
	async def fetch() -> list[dict[str, Any]]:
		return await get_client().get_all_pages(path, params)

	return fetch


async def get_all_pages_cached(path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
	"""Cached `client.get_all_pages` for the two catalog endpoints.

	Cache the concatenated, parsed `results` rows — not a tool- or
	resource-specific projection of them — so list_subjects/list_categories
	and the matching gregory-ai://subjects / gregory-ai://categories resources
	share one cache entry per (path, params) instead of each fetching their
	own copy of the same data.
	"""
	return await get_catalog_cache().get_or_fetch(path, params, _fetch_all_pages(path, params))


def get_all_pages_if_cached(path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]] | None:
	"""Like get_all_pages_cached, but never waits for the API: returns the copy
	already held (an expired one included), or None, and refreshes it in the
	background. For best-effort annotation, which must not hold up a caller —
	anything a caller actually asked for belongs on get_all_pages_cached.
	"""
	return get_catalog_cache().peek(path, params, _fetch_all_pages(path, params))
