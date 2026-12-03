from __future__ import annotations

import dataclasses
import json
import logging
import sys
from logging.handlers import RotatingFileHandler

import httpx2
import pytest
from mcp.client import Client

from gregory_mcp.logging_config import (
	_QUIET_LOGGERS,
	INTENT_LOGGER_NAME,
	IntentJsonFormatter,
	JsonFormatter,
	configure_logging,
)
from gregory_mcp.server import build_server
from gregory_mcp.tenants import init_tenant_resolution
from tests.conftest import TEST_SETTINGS, route_by_path, tenants_payload


@pytest.fixture(autouse=True)
def _restore_logging():
	"""configure_logging() changes process-wide loggers; without this, a test
	that sets ERROR silences every later test that reads a warning."""
	loggers = [logging.getLogger(name) for name in (None, INTENT_LOGGER_NAME, *_QUIET_LOGGERS)]
	before = [(logger, logger.level, logger.handlers[:], logger.propagate) for logger in loggers]
	yield
	for logger, level, handlers, propagate in before:
		logger.setLevel(level)
		logger.handlers = handlers
		logger.propagate = propagate


def _make_record_with_exc_info(logger_name: str, exc_message: str) -> logging.LogRecord:
	logger = logging.getLogger(logger_name)
	try:
		raise ValueError(exc_message)
	except ValueError:
		return logger.makeRecord(logger.name, logging.WARNING, __file__, 0, "something_failed", (), sys.exc_info())


def test_json_formatter_logs_exception_type_never_a_traceback():
	record = _make_record_with_exc_info("gregory_mcp.client", "GET https://gregory.test/articles/?search=SENSITIVE-marker failed")

	payload = json.loads(JsonFormatter().format(record))

	assert payload["exc_type"] == "ValueError"
	assert "exc_info" not in payload
	assert "SENSITIVE-marker" not in json.dumps(payload)
	assert "Traceback" not in json.dumps(payload)


def test_intent_json_formatter_logs_exception_type_never_a_traceback():
	record = _make_record_with_exc_info("gregory_mcp.intent", "taxonomy fetch failed for SENSITIVE-intent-text")

	payload = json.loads(IntentJsonFormatter().format(record))

	assert payload["exc_type"] == "ValueError"
	assert "exc_info" not in payload
	assert "SENSITIVE-intent-text" not in json.dumps(payload)


def test_json_formatter_omits_exc_type_when_there_is_no_exception():
	record = logging.getLogger("gregory_mcp.telemetry").makeRecord(
		"gregory_mcp.telemetry", logging.INFO, __file__, 0, "mcp_request", (), None
	)
	payload = json.loads(JsonFormatter().format(record))
	assert "exc_type" not in payload


def test_json_formatter_includes_site_id_when_resolved():
	record = logging.getLogger("gregory_mcp.telemetry").makeRecord(
		"gregory_mcp.telemetry", logging.INFO, __file__, 0, "mcp_request", (), None, extra={"site_id": 5}
	)
	payload = json.loads(JsonFormatter().format(record))
	assert payload["site_id"] == 5


def test_json_formatter_includes_null_site_id_when_unresolved():
	# telemetry.py always sets this key, even to None -- the formatter must
	# not treat that the same as "never set" (see _add_site_id).
	record = logging.getLogger("gregory_mcp.telemetry").makeRecord(
		"gregory_mcp.telemetry", logging.INFO, __file__, 0, "mcp_request", (), None, extra={"site_id": None}
	)
	payload = json.loads(JsonFormatter().format(record))
	assert "site_id" in payload
	assert payload["site_id"] is None


def test_json_formatter_omits_site_id_when_the_event_never_set_it():
	# A log line from elsewhere in the codebase (a retry warning, a cache-dir
	# failure, ...) never mentions site_id at all -- must stay omitted, not
	# turn into a misleading `"site_id": null` implying "no site resolved"
	# for an event that was never about a site in the first place.
	record = logging.getLogger("gregory_mcp.client").makeRecord(
		"gregory_mcp.client", logging.WARNING, __file__, 0, "gregory_api_retry", (), None
	)
	payload = json.loads(JsonFormatter().format(record))
	assert "site_id" not in payload


def test_json_formatter_writes_the_phase_3_diagnostic_fields():
	"""A warning's structured fields are worth nothing if the formatter
	drops them: the tenant gate and the malformed-row warnings exist to say
	*which* hostname was refused and *which* tenant had a bad row."""
	record = logging.getLogger("gregory_mcp.tenants").makeRecord(
		"gregory_mcp.tenants", logging.WARNING, __file__, 0, "gregory_tenant_gate_refused", (), None,
		extra={
			"host": "unknown.test",
			"domain": "brain-regeneration.com",
			"kind": "prompt",
			"reason": "no tenant matched",
			"prompt": "research_topic",
		},
	)

	payload = json.loads(JsonFormatter().format(record))

	assert payload["host"] == "unknown.test"
	assert payload["domain"] == "brain-regeneration.com"
	assert payload["kind"] == "prompt"
	assert payload["reason"] == "no tenant matched"
	assert payload["prompt"] == "research_topic"


def test_json_formatter_still_drops_a_field_outside_the_allowlist():
	"""The allowlist is a boundary, not a convenience: adding the fields
	above must not turn the formatter into "log every extra"."""
	record = logging.getLogger("gregory_mcp.tenants").makeRecord(
		"gregory_mcp.tenants", logging.WARNING, __file__, 0, "gregory_tenant_row_malformed", (), None,
		extra={"row": {"secret": "SENSITIVE-marker"}, "search": "SENSITIVE-marker"},
	)

	payload = json.loads(JsonFormatter().format(record))

	assert "row" not in payload
	assert "search" not in payload
	assert "SENSITIVE-marker" not in json.dumps(payload)


def test_intent_json_formatter_never_writes_site_id():
	"""The file writer is the last line of the intent/telemetry separation.

	intent.record() does not pass site_id, but this formatter must drop it
	even if some future call site does — resolved or null — because a
	site_id on an intent line would let it be matched to that tenant's nginx
	IP log by timestamp (see intent.py's module docstring).
	"""
	for site_id in (9, None):
		record = logging.getLogger(INTENT_LOGGER_NAME).makeRecord(
			INTENT_LOGGER_NAME, logging.INFO, __file__, 0, "mcp_intent", (), None,
			extra={"tool": "search_articles", "intent": "x", "site_id": site_id},
		)
		payload = json.loads(IntentJsonFormatter().format(record))
		assert "site_id" not in payload, site_id


def test_configure_logging_without_log_dir_only_attaches_stream_handlers():
	configure_logging("INFO")

	root_handlers = logging.getLogger().handlers
	intent_handlers = logging.getLogger(INTENT_LOGGER_NAME).handlers

	assert len(root_handlers) == 1 and isinstance(root_handlers[0], logging.StreamHandler)
	assert not isinstance(root_handlers[0], RotatingFileHandler)
	assert len(intent_handlers) == 1 and isinstance(intent_handlers[0], logging.StreamHandler)
	assert not isinstance(intent_handlers[0], RotatingFileHandler)


def test_configure_logging_with_log_dir_writes_rotated_files(tmp_path):
	configure_logging("INFO", log_dir=str(tmp_path))

	logging.getLogger("gregory_mcp.telemetry").info("mcp_request", extra={"tool": "search_articles"})
	logging.getLogger(INTENT_LOGGER_NAME).info("mcp_intent", extra={"tool": "search_articles", "intent": "test"})

	telemetry_path = tmp_path / "telemetry.log"
	intent_path = tmp_path / "intent.log"
	assert telemetry_path.exists()
	assert intent_path.exists()

	telemetry_payload = json.loads(telemetry_path.read_text().splitlines()[-1])
	assert telemetry_payload["tool"] == "search_articles"

	intent_payload = json.loads(intent_path.read_text().splitlines()[-1])
	assert intent_payload["intent"] == "test"

	# Additive, not a replacement: the stdout/stderr handlers are still there.
	root_handler_types = [type(h) for h in logging.getLogger().handlers]
	intent_handler_types = [type(h) for h in logging.getLogger(INTENT_LOGGER_NAME).handlers]
	assert root_handler_types.count(logging.StreamHandler) == 1
	assert root_handler_types.count(RotatingFileHandler) == 1
	assert intent_handler_types.count(logging.StreamHandler) == 1
	assert intent_handler_types.count(RotatingFileHandler) == 1


def test_configure_logging_writes_site_id_to_disk(tmp_path):
	"""The requirement is site_id in the telemetry JSON *lines written to
	disk*, and never in the intent file --
	exercise the real RotatingFileHandler + formatter pipeline end to end,
	not just the formatter in isolation, the way
	test_configure_logging_with_log_dir_writes_rotated_files already does
	for `tool`/`intent`.
	"""
	configure_logging("INFO", log_dir=str(tmp_path))

	logging.getLogger("gregory_mcp.telemetry").info(
		"mcp_request", extra={"tool": "search_articles", "site_id": 7}
	)
	# Passed on the intent record on purpose, to prove the file writer drops it.
	logging.getLogger(INTENT_LOGGER_NAME).info(
		"mcp_intent", extra={"tool": "search_articles", "intent": "test", "site_id": 7}
	)

	telemetry_payload = json.loads((tmp_path / "telemetry.log").read_text().splitlines()[-1])
	assert telemetry_payload["site_id"] == 7

	intent_payload = json.loads((tmp_path / "intent.log").read_text().splitlines()[-1])
	assert "site_id" not in intent_payload


def test_configure_logging_falls_back_when_log_dir_is_unwritable(tmp_path):
	# A regular file where a directory is expected makes os.makedirs(...,
	# exist_ok=True) raise FileExistsError (an OSError subclass) — the same
	# failure shape as a bind-mounted host directory the container's
	# non-root user can't create/write into.
	blocked_path = tmp_path / "not-a-directory"
	blocked_path.write_text("occupied")

	configure_logging("INFO", log_dir=str(blocked_path))

	root_handlers = logging.getLogger().handlers
	intent_handlers = logging.getLogger(INTENT_LOGGER_NAME).handlers
	assert len(root_handlers) == 1 and isinstance(root_handlers[0], logging.StreamHandler)
	assert not isinstance(root_handlers[0], RotatingFileHandler)
	assert len(intent_handlers) == 1 and isinstance(intent_handlers[0], logging.StreamHandler)
	assert not isinstance(intent_handlers[0], RotatingFileHandler)


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_upstream_request_urls_never_reach_the_log_file(tmp_path, level):
	"""httpx2 logs each request's full URL as its *message*, which the
	formatter's field allowlist does not touch. Drives a real client through the
	real handlers: names, ORCIDs and search text sat in telemetry.log this way."""
	configure_logging(level, log_dir=str(tmp_path))

	transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json={}))
	async with httpx2.AsyncClient(transport=transport, base_url="https://gregory.test") as client:
		await client.get("/authors/", params={"full_name": "SENSITIVE-marker"})
	logging.getLogger("gregory_mcp.telemetry").info("mcp_request")

	lines = (tmp_path / "telemetry.log").read_text()
	assert "mcp_request" in lines
	assert "SENSITIVE-marker" not in lines


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
async def test_a_failed_tools_error_text_never_reaches_the_log_file(tmp_path, mock_gregory, level):
	"""The SDK logs the whole error at INFO, and a "not found" quotes what was
	asked for. The caller still gets the text; the log gets the outcome only."""
	mock_gregory.set_handler(
		route_by_path(
			{
				"/tenants/": lambda request: httpx2.Response(200, json=tenants_payload({"site_id": 3, "domain": "br.test", "patents_enabled": True})),
				"/patents/": lambda request: httpx2.Response(200, json={"count": 0, "next": None, "results": []}),
			}
		)
	)
	init_tenant_resolution(dataclasses.replace(TEST_SETTINGS, site_id_override=3))
	configure_logging(level, log_dir=str(tmp_path))

	async with Client(build_server()) as client:
		result = await client.call_tool("get_patent", {"publication_number": "SENSITIVEMARKER"})

	assert result.is_error
	assert "SENSITIVEMARKER" in result.content[0].text
	lines = (tmp_path / "telemetry.log").read_text()
	assert '"outcome": "error"' in lines
	assert "SENSITIVEMARKER" not in lines


def test_a_crashing_tool_is_still_logged(tmp_path):
	configure_logging("INFO", log_dir=str(tmp_path))
	logging.getLogger("mcp.server.mcpserver.server").error("Tool 'x' raised an unexpected exception")
	assert "unexpected exception" in (tmp_path / "telemetry.log").read_text()


def test_healthcheck_session_lines_are_not_logged(tmp_path):
	configure_logging("INFO", log_dir=str(tmp_path))
	logging.getLogger("mcp.server.streamable_http").info("Terminating session: None")
	logging.getLogger("mcp.server.streamable_http").warning("something worth keeping")

	lines = (tmp_path / "telemetry.log").read_text()
	assert "Terminating session" not in lines
	assert "something worth keeping" in lines


def test_quiet_loggers_are_never_louder_than_the_configured_level():
	configure_logging("ERROR")
	assert not logging.getLogger("httpx2").isEnabledFor(logging.WARNING)
