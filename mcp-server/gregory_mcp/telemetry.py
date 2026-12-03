"""Per-request telemetry: one structured JSON log line per inbound MCP request.

Phase 1 of MCP-TELEMETRY-PLAN.md — timing, outcome, and selectivity.
Phase 2 adds bagged query-shape/taxonomy-match fields for search_articles,
search_trials, and list_categories (see query_shape.py) — still no query
content: `search`/`title`/`summary` are analyzed and discarded, never
logged. `full_name`, `given_name`, `family_name`, `orcid`, `doi` are never
logged at any phase — see the plan's "not logged at any phase" section.
`params_used` records which argument *names* a call supplied, never their
values.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from mcp_types import CLIENT_INFO_META_KEY, CallToolResult
from pydantic import ValidationError

from mcp.server.context import CallNext, HandlerResult, ServerMiddleware, ServerRequestContext
from mcp.shared.exceptions import MCPError

from .enums import CategoryModality
from .site_context import get_current_site_id, get_current_tier, get_editor_context

logger = logging.getLogger("gregory_mcp.telemetry")

_CATEGORY_MODALITY_VALUES = frozenset(CategoryModality.__args__)
# Django's SlugField alphabet: ASCII letters, digits, hyphens, underscores.
_SLUG_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_MAX_SLUG_LENGTH = 100

# Which argument(s) hold the free-text query for a given tool, in
# preference order (the first one present and non-empty wins). Only these
# tools get query-shape analysis — see MCP-TELEMETRY-PLAN.md Phase 2.
_QUERY_ARGS_BY_TOOL = {
	"search_articles": ("search", "title", "summary"),
	"search_trials": ("search", "title", "summary"),
	"search_patents": ("search",),
	"list_categories": ("search",),
}

# Argument names safe to log by value: public, low-cardinality taxonomy IDs
# and pagination controls. Never add `search`, `title`, `summary`,
# `full_name`, `given_name`, `family_name`, `orcid`, `doi`, `condition`,
# `intervention`, or any other free-text/identifying field here — see
# MCP-TELEMETRY-PLAN.md's "not logged at any phase".
_LOGGED_ARG_NAMES = ("page", "page_size", "subject_id", "category_slug", "category_modality")


def _sanitized_logged_value(key: str, value: Any) -> Any | None:
	"""The value to log for a `_LOGGED_ARG_NAMES` key, or None to omit it.

	ServerMiddleware runs *before* schema validation (see the class
	docstring), so this reads the client's raw, unvalidated argument — a
	malformed or malicious client could send free text in a field the
	schema would otherwise reject for having the wrong type (e.g.
	`category_slug: "<arbitrary text>"`), and that text would reach this
	stdout stream by value before validation ever ran. A basic type/format
	check here, not trust in the client's claimed type, is what keeps
	`_LOGGED_ARG_NAMES` honestly limited to "public, low-cardinality" data.
	"""
	if key in ("page", "page_size", "subject_id"):
		return value if isinstance(value, int) and not isinstance(value, bool) else None
	if key == "category_slug":
		if isinstance(value, str) and len(value) <= _MAX_SLUG_LENGTH and _SLUG_RE.fullmatch(value):
			return value
		return None
	if key == "category_modality":
		return value if value in _CATEGORY_MODALITY_VALUES else None
	return None  # pragma: no cover — exhaustive over _LOGGED_ARG_NAMES above


@dataclass
class _UpstreamAccumulator:
	"""Per-request scratch space.

	`GregoryClient.get()` and `CatalogCache.get_or_fetch()` write into the
	active request's accumulator as they run; `TelemetryMiddleware` reads it
	back after `call_next()` returns. A `ContextVar` rather than a parameter
	threaded through every tool signature — see MCP-TELEMETRY-PLAN.md Phase 1.
	"""

	upstream_ms: float = 0.0
	upstream_calls: int = 0
	error_kind: str | None = None
	error_status: int | None = None
	cache_status: str | None = None


_accumulator: contextvars.ContextVar["_UpstreamAccumulator | None"] = contextvars.ContextVar(
	"gregory_mcp_upstream_accumulator", default=None
)


def detach_from_request() -> None:
	"""Called at the start of a background task. A task inherits a copy of its
	creator's context, accumulator included, so without this its upstream calls
	would be counted against whichever request happened to start it."""
	_accumulator.set(None)


def record_upstream_call(duration_ms: float) -> None:
	"""Called by GregoryClient.get() after each HTTP attempt (including
	retries, so upstream_calls > 1 signals a request that hit retry logic)."""
	acc = _accumulator.get()
	if acc is not None:
		acc.upstream_ms += duration_ms
		acc.upstream_calls += 1


def record_upstream_error(status_code: int) -> None:
	"""Called by GregoryClient.get() immediately before it raises
	GregoryAPIError — the exception itself is swallowed by the SDK's tool-call
	handler before it would otherwise reach TelemetryMiddleware, so the status
	code has to be captured on the way up rather than read off the exception."""
	acc = _accumulator.get()
	if acc is not None:
		acc.error_kind = "upstream_error"
		acc.error_status = status_code


def record_truncation_error() -> None:
	"""Called by GregoryClient.get_all_pages() before it raises
	GregoryPaginationTruncatedError, for the same reason as record_upstream_error."""
	acc = _accumulator.get()
	if acc is not None:
		acc.error_kind = "truncation_error"


def record_cache_status(status: str) -> None:
	"""Called by CatalogCache.get_or_fetch() with 'hit', 'miss', or
	'single-flight-wait' — matching MCP-TELEMETRY-PLAN.md's documented taxonomy."""
	acc = _accumulator.get()
	if acc is not None:
		acc.cache_status = status


def _extract_call_tool_result(result: HandlerResult) -> tuple[Any, bool]:
	"""(payload, is_error) for a tools/call result.

	TelemetryMiddleware is registered innermost (see build_server()), so
	call_next() here returns the tool-call handler's own result directly —
	normally a CallToolResult. The dict branch mirrors the wire alias shape
	defensively, the same way OpenTelemetryMiddleware's own match does.

	None of our tools declare a structured-output schema (they return plain
	`dict`), so `structured_content` is unset on the wire; the same dict the
	tool returned is what `content[0].text` holds instead (MCPServer
	JSON-serializes it there — see func_metadata._convert_to_content). Fall
	back to parsing that: it's the identical payload already sent to the
	client, just read from the other place it landed.
	"""
	if isinstance(result, CallToolResult):
		payload = result.structured_content
		if payload is None:
			payload = _parse_first_text_block(result.content)
		return payload, result.is_error
	if isinstance(result, dict):
		payload = result.get("structuredContent")
		if payload is None:
			payload = _parse_first_text_block(result.get("content"))
		return payload, bool(result.get("isError", False))
	return None, False


def _parse_first_text_block(content: Any) -> Any:
	if not content:
		return None
	first = content[0]
	text = getattr(first, "text", None) if not isinstance(first, dict) else first.get("text")
	if not isinstance(text, str):
		return None
	try:
		return json.loads(text)
	except ValueError:
		return None


def _result_shape(payload: Any) -> tuple[int | None, int | None, bool | None]:
	"""(result_count, total_count, has_next) from a tool's returned dict.

	Generic over payload shape rather than special-cased per tool name: every
	list/search tool's return dict carries `count` (see articles.py,
	trials.py, authors.py, catalog.py) and, where paginated, `next_page`. The
	item list itself is under a tool-specific key (`articles`, `trials`,
	`subjects`, ...) — found here as "the first list-valued entry" rather
	than naming each one.
	"""
	if not isinstance(payload, dict) or "count" not in payload:
		return None, None, None
	total_count = payload["count"]
	has_next = payload.get("next_page") is not None if "next_page" in payload else None
	result_count = None
	for value in payload.values():
		if isinstance(value, list):
			result_count = len(value)
			break
	return result_count, total_count, has_next


def _annotate_query_shape(event: dict[str, Any], tool_name: str, arguments: dict[str, Any]) -> None:
	"""Adds Phase 2's shape/taxonomy fields to `event` for the three tools
	that take a free-text query — a no-op for every other tool, and
	best-effort here: any exception is swallowed and logged rather than
	propagated, and nothing here waits for the API. Not `async` on purpose:
	this runs before the tool does, so awaiting the taxonomy (all of
	/categories/, ~20s on a cold cache) delayed the very call it describes.
	With no taxonomy held yet, the two match fields are left out.

	Imports query_shape lazily: query_shape -> cache -> client -> telemetry
	is a real cycle at module-load time (client.py and cache.py both call
	back into this module's record_* functions), so this module can only
	reach query_shape once every module in that chain has finished loading.
	"""
	query_arg_names = _QUERY_ARGS_BY_TOOL.get(tool_name)
	if query_arg_names is None:
		return
	text = next((arguments[name] for name in query_arg_names if arguments.get(name)), None)
	if not isinstance(text, str):
		return

	from . import query_shape

	try:
		shape = query_shape.analyze(text)
	except Exception:
		logger.warning("query_shape_analysis_failed", exc_info=True)
		return

	if shape is None:
		return
	event["term_count"] = shape.term_count
	event["has_boolean_ops"] = shape.has_boolean_ops
	event["has_quoted_phrase"] = shape.has_quoted_phrase
	event["length_bucket"] = shape.length_bucket
	# None is "not checked", which an absent field says; [] is "matched nothing".
	if shape.matched_category_slugs is not None:
		event["matched_category_slugs"] = shape.matched_category_slugs
		event["unmatched_term_count"] = shape.unmatched_term_count


class TelemetryMiddleware(ServerMiddleware[Any]):
	"""Emits one JSON log line per inbound request. No query content, ever.

	Registered last in `MCPServer(middleware=[...])`, which the SDK places
	after its own OpenTelemetry and RequestStateBoundary middleware — so this
	runs innermost, and `call_next(ctx)` is params validation plus the actual
	handler dispatch.
	"""

	async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
		if ctx.request_id is None:
			# Notifications (notifications/cancelled, notifications/initialized, ...)
			# aren't billable/latency-worthy requests.
			return await call_next(ctx)

		accumulator = _UpstreamAccumulator()
		token = _accumulator.set(accumulator)
		start = time.monotonic()
		event: dict[str, Any] = {
			"method": ctx.method,
			"protocol_version": ctx.protocol_version,
			# Always present, even as None (no site resolved) — SiteMiddleware
			# (site.py) is outermost, so this is set for the whole request
			# before TelemetryMiddleware ever runs. An explicit null lets a log
			# consumer tell "resolved to no site" apart from "this server
			# predates site_id" (an absent key can't distinguish the two).
			"site_id": get_current_site_id(),
			# anon (the open /mcp address), public (signed in to the editor
			# address without an editor grant) or editor. Lets us count people
			# who sign in without access. user_id is the Django user id, for
			# editors only, and never joins to `mcp_intent`, which carries neither
			# (intent.py).
			"tier": get_current_tier(),
		}
		session = get_editor_context()
		if session is not None and session.is_editor:
			event["user_id"] = session.user_id

		params = ctx.params or {}
		tool_name = params.get("name") if ctx.method == "tools/call" else None
		if isinstance(tool_name, str):
			event["tool"] = tool_name
			arguments = params.get("arguments")
			if isinstance(arguments, dict):
				event["params_used"] = sorted(k for k, v in arguments.items() if v is not None)
				for key in _LOGGED_ARG_NAMES:
					value = _sanitized_logged_value(key, arguments.get(key))
					if value is not None:
						event[key] = value
				_annotate_query_shape(event, tool_name, arguments)

		client_info = ctx.meta.get(CLIENT_INFO_META_KEY) if ctx.meta else None
		if isinstance(client_info, dict):
			name = client_info.get("name")
			version = client_info.get("version")
			if isinstance(name, str):
				event["client_name"] = name
			if isinstance(version, str):
				event["client_version"] = version

		try:
			result = await call_next(ctx)
		except MCPError as exc:
			event["outcome"] = "error"
			event["error_kind"] = "protocol_error"
			event["status_code"] = exc.error.code
			_emit(event, start, accumulator)
			_accumulator.reset(token)
			raise
		except ValidationError:
			event["outcome"] = "error"
			event["error_kind"] = "validation_error"
			_emit(event, start, accumulator)
			_accumulator.reset(token)
			raise
		except Exception:
			event["outcome"] = "error"
			event["error_kind"] = accumulator.error_kind or "internal_error"
			_emit(event, start, accumulator)
			_accumulator.reset(token)
			raise

		if ctx.method == "tools/call":
			payload, is_error = _extract_call_tool_result(result)
			if is_error:
				event["outcome"] = "error"
				event["error_kind"] = accumulator.error_kind or "tool_error"
				if accumulator.error_status is not None:
					event["status_code"] = accumulator.error_status
			else:
				event["outcome"] = "ok"
				result_count, total_count, has_next = _result_shape(payload)
				if result_count is not None:
					event["result_count"] = result_count
				if total_count is not None:
					event["total_count"] = total_count
				if has_next is not None:
					event["has_next"] = has_next
		else:
			event["outcome"] = "ok"

		_emit(event, start, accumulator)
		_accumulator.reset(token)
		return result


def _emit(event: dict[str, Any], start: float, accumulator: _UpstreamAccumulator) -> None:
	event["duration_ms"] = round((time.monotonic() - start) * 1000, 1)
	if accumulator.upstream_calls:
		event["upstream_ms"] = round(accumulator.upstream_ms, 1)
		event["upstream_calls"] = accumulator.upstream_calls
	if accumulator.cache_status is not None:
		event["cache"] = accumulator.cache_status
	logger.info("mcp_request", extra=event)
