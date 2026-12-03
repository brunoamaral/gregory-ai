"""Structured (JSON) logging for the Gregory MCP server."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

# 10 MB x 5 backups per file: generous enough that low-traffic instances never
# rotate for weeks, capped so an unattended instance can't fill the disk.
_LOG_MAX_BYTES = 10_000_000
_LOG_BACKUP_COUNT = 5


# Explicit allowlist, not "every extra field": this is the boundary that
# keeps a stray `extra={"search": ...}` elsewhere in the codebase from ever
# reaching the log. See gregory_mcp/telemetry.py and MCP-TELEMETRY-PLAN.md.
_EXTRA_FIELDS = (
	"tool",
	"duration_ms",
	"status_code",
	"path",
	"method",
	"outcome",
	"error_kind",
	"upstream_ms",
	"upstream_calls",
	"result_count",
	"total_count",
	"has_next",
	"params_used",
	"page",
	"page_size",
	"subject_id",
	"category_slug",
	"category_modality",
	"client_name",
	"client_version",
	"protocol_version",
	"cache",
	"term_count",
	"has_boolean_ops",
	"has_quoted_phrase",
	"length_bucket",
	"matched_category_slugs",
	"unmatched_term_count",
	# Phase 3 diagnostics, on warnings rather than on the telemetry stream.
	# Each is low-cardinality and carries no caller text: `host` is the
	# inbound Host header and `domain` a tenant's own public domain (the
	# same attribution `site_id` already carries), `kind` is one of
	# subject/prompt/document, `reason` one of two fixed strings, and
	# `prompt` an authored prompt's slug. A whole API row, or anything else
	# free-form, still has no way through — that is what this allowlist is
	# for (see tenants.py's malformed-row warning, which logs the domain
	# rather than the row it rejected).
	"host",
	"domain",
	"kind",
	"reason",
	"prompt",
	# Editor access (MCP-AUTH-PLAN.md). `tier` is anon, public or editor;
	# `user_id` a Django user id (editors only); on an `mcp_edit` line,
	# `article_id`, `patent_id`, `medicine_id`, `source_id` and/or `category_id`, and `fields` (the NAMES of the fields
	# a write changed, never their values -- those live in Django's history,
	# which has its own access control). An Authorization header or token has
	# no way through. `record_type` is what the edit was about (article,
	# category, medicine, patent, source) and `action` which way a two-way tool went (link,
	# unlink, assign, unassign): both fixed vocabularies set by this server,
	# never caller text.
	"tier",
	"user_id",
	"article_id",
	"patent_id",
	"medicine_id",
	"source_id",
	"category_id",
	"fields",
	"record_type",
	"action",
)


def _add_exc_type(payload: dict, record: logging.LogRecord) -> None:
	"""Adds the exception's *class name* only — never a formatted traceback.

	A traceback routinely embeds exactly the kind of caller-controlled text
	this module's two formatters exist to keep out: an httpx transport
	error's message can carry the full request URL (query string and all),
	a ValueError's message echoes whatever made it invalid. Both formatters
	otherwise gate every field through an explicit allowlist for the same
	reason (see _EXTRA_FIELDS/_INTENT_FIELDS above) — exc_info bypassed that
	gate entirely until this function existed. The class name alone (e.g.
	"ConnectError") is diagnostically useful without carrying any of that.
	"""
	if record.exc_info:
		payload["exc_type"] = record.exc_info[0].__name__


# Sentinel distinguishing "the event never mentioned site_id" from "the event
# set it to None" — a plain `getattr(record, "site_id", None)` default can't
# tell those apart, and they mean different things (see _add_site_id).
_SITE_ID_UNSET = object()


def _add_site_id(payload: dict, record: logging.LogRecord) -> None:
	"""Adds `site_id` when, and only when, the log call explicitly set it.

	Unlike every _EXTRA_FIELDS entry, this is not "omit when None":
	telemetry.py's `mcp_request` event always puts a `site_id` key on its
	`extra` dict (an int, or None when nothing resolved) — so the key must
	survive to the formatted JSON, with `null` meaning "no site resolved"
	rather than being indistinguishable from an absent key (an older server
	version that never recorded site_id at all).

	Used by JsonFormatter only. IntentJsonFormatter deliberately never calls
	it: the intent stream must share no field with `mcp_request` (see
	intent.py's module docstring for why `site_id` in particular). Every *other* log line on these loggers
	(a retry warning, a cache-dir failure, ...) never sets `site_id`, so it
	stays omitted for them exactly as before this existed — the sentinel
	default is what tells "never set" apart from "set to None".
	"""
	site_id = getattr(record, "site_id", _SITE_ID_UNSET)
	if site_id is not _SITE_ID_UNSET:
		payload["site_id"] = site_id


class JsonFormatter(logging.Formatter):
	def format(self, record: logging.LogRecord) -> str:
		payload = {
			"ts": round(time.time(), 3),
			"level": record.levelname,
			"logger": record.name,
			"message": record.getMessage(),
		}
		_add_site_id(payload, record)
		for key in _EXTRA_FIELDS:
			value = getattr(record, key, None)
			if value is not None:
				payload[key] = value
		_add_exc_type(payload, record)
		return json.dumps(payload)


# `intent` (Phase 4 of MCP-TELEMETRY-PLAN.md) gets its own tiny, separate
# allowlist rather than a few more entries on _EXTRA_FIELDS above — so
# nothing from the telemetry stream's field set (duration_ms, upstream_ms,
# a request id, ...) can end up on an intent log line even by accident, and
# so an intent-only field can never end up on a telemetry line either. Two
# independent boundaries, not one shared one.
INTENT_LOGGER_NAME = "gregory_mcp.intent"
_INTENT_FIELDS = ("tool", "intent", "pii_flags")


class IntentJsonFormatter(logging.Formatter):
	def format(self, record: logging.LogRecord) -> str:
		payload = {
			"ts": round(time.time(), 3),
			"level": record.levelname,
			"logger": record.name,
			"message": record.getMessage(),
		}
		# No _add_site_id() here, on purpose: this writer is the last line of
		# the intent/telemetry separation, so a site_id passed on an intent
		# record by some future call site is still never written to disk.
		for key in _INTENT_FIELDS:
			value = getattr(record, key, None)
			if value is not None:
				payload[key] = value
		_add_exc_type(payload, record)
		return json.dumps(payload)


# Third-party loggers held at WARNING whatever LOG_LEVEL says. The formatters'
# allowlists gate *fields*, not the message itself, so a library that puts data
# in its message text goes straight past them:
#
# - httpx2 logs every request at INFO with its full URL, so a search's text, an
#   author's name, an ORCID and a DOI all reached telemetry.log that way.
#   httpcore2 does the same at DEBUG. `mcp_request` already records the upstream
#   call count and duration, and client.py logs retries and transport errors.
# - mcp.server.streamable_http logs "Terminating session: None" once per
#   stateless request, the 30s Docker healthcheck included: 84% of telemetry.log
#   by size in December 2026, rotating the real events out early.
# - mcp.server.mcpserver.server logs a failed tool's whole error text at INFO,
#   and those errors quote the call ("No article with DOI ... was found").
#   `mcp_request` has the tool and error_kind; a crash is logged at ERROR and
#   still gets through.
# - sse_starlette.sse logs every response chunk at DEBUG.
_QUIET_LOGGERS = (
	"httpx2",
	"httpcore2",
	"mcp.server.streamable_http",
	"mcp.server.mcpserver.server",
	"sse_starlette.sse",
)


def configure_logging(level: str, log_dir: str | None = None) -> None:
	handler = logging.StreamHandler(sys.stdout)
	handler.setFormatter(JsonFormatter())
	root = logging.getLogger()
	root.handlers = [handler]
	root.setLevel(level)
	for name in _QUIET_LOGGERS:
		# max(): a logger's own level overrides root's, so a plain WARNING would
		# make these louder than LOG_LEVEL=ERROR asks for.
		logging.getLogger(name).setLevel(max(root.level, logging.WARNING))

	# `intent` goes to stderr, not stdout — a distinct OS-level stream, not
	# just a distinct logger name, so it can be routed and retained
	# separately downstream (see the plan's "separation is protection").
	# propagate=False keeps it off the root handler above entirely: an
	# intent event is written once, to this stream only. Retention (90-day
	# hard delete) and actual downstream routing are deploy-side — Phase 6,
	# same boundary as the rest of this file's rotation/retention story.
	intent_logger = logging.getLogger(INTENT_LOGGER_NAME)
	intent_handler = logging.StreamHandler(sys.stderr)
	intent_handler.setFormatter(IntentJsonFormatter())
	intent_logger.handlers = [intent_handler]
	intent_logger.propagate = False
	intent_logger.setLevel(level)

	# Optional on-disk mirror of both streams, additive to stdout/stderr
	# above rather than a replacement — `docker logs` keeps working exactly
	# as before whether or not this is configured. Best-effort: the
	# container runs as non-root `appuser` (UID 1000, see Dockerfile), so a
	# bind-mounted host directory that hasn't been created/chowned for that
	# UID makes this raise OSError. That must not crash the server — fall
	# back to stdout/stderr-only logging instead. Both handlers are built
	# before either is attached, so a failure never leaves one stream
	# mirrored to disk and the other not.
	if log_dir:
		try:
			os.makedirs(log_dir, exist_ok=True)

			telemetry_file_handler = RotatingFileHandler(
				os.path.join(log_dir, "telemetry.log"),
				maxBytes=_LOG_MAX_BYTES,
				backupCount=_LOG_BACKUP_COUNT,
				encoding="utf-8",
			)
			telemetry_file_handler.setFormatter(JsonFormatter())

			intent_file_handler = RotatingFileHandler(
				os.path.join(log_dir, "intent.log"),
				maxBytes=_LOG_MAX_BYTES,
				backupCount=_LOG_BACKUP_COUNT,
				encoding="utf-8",
			)
			intent_file_handler.setFormatter(IntentJsonFormatter())
		except OSError:
			logging.getLogger(__name__).warning("mcp_log_dir_unwritable", exc_info=True)
		else:
			root.handlers.append(telemetry_file_handler)
			intent_logger.handlers.append(intent_file_handler)
