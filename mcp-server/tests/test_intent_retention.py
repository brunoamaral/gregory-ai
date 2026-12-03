from __future__ import annotations

import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler

import pytest

from gregory_mcp import intent_retention
from gregory_mcp.logging_config import INTENT_LOGGER_NAME, configure_logging

NOW = 1_800_000_000.0
DAY = 86_400


def _line(age_days: float, intent: str) -> str:
	return json.dumps({"ts": NOW - age_days * DAY, "message": "mcp_intent", "intent": intent}) + "\n"


def _intents(path) -> list[str]:
	return [json.loads(line)["intent"] for line in path.read_text().splitlines()]


@pytest.fixture
def handler(tmp_path):
	handler = RotatingFileHandler(tmp_path / "intent.log", maxBytes=10_000_000, backupCount=5, encoding="utf-8")
	yield handler
	handler.close()


def test_lines_are_deleted_at_90_days_and_not_before(tmp_path, handler):
	path = tmp_path / "intent.log"
	path.write_text(_line(91, "old") + _line(90.01, "just over") + _line(89.99, "just under") + _line(0, "new"))

	assert intent_retention.prune(handler, NOW) == 2
	assert _intents(path) == ["just under", "new"]


def test_rotated_backups_are_pruned_too(tmp_path, handler):
	(tmp_path / "intent.log").write_text(_line(1, "live"))
	(tmp_path / "intent.log.1").write_text(_line(95, "old") + _line(80, "kept"))
	(tmp_path / "intent.log.2").write_text(_line(200, "older"))

	assert intent_retention.prune(handler, NOW) == 2
	assert _intents(tmp_path / "intent.log") == ["live"]
	assert _intents(tmp_path / "intent.log.1") == ["kept"]
	assert (tmp_path / "intent.log.2").read_text() == ""


def test_other_files_in_the_directory_are_left_alone(tmp_path, handler):
	others = [tmp_path / name for name in ("telemetry.log", "telemetry.log.1", "intent.log.gz", "my-intent.log")]
	for path in others:
		path.write_text(_line(200, "not ours"))

	assert intent_retention.prune(handler, NOW) == 0
	assert all(_intents(path) == ["not ours"] for path in others)


@pytest.mark.parametrize("line", ["not json", "[]", "null", "{}", '{"ts": "yesterday"}', '{"ts": null}', ""])
def test_a_line_whose_age_cannot_be_read_is_deleted(tmp_path, handler, line):
	path = tmp_path / "intent.log"
	path.write_text(line + "\n" + _line(1, "kept"))

	assert intent_retention.prune(handler, NOW) == 1
	assert _intents(path) == ["kept"]


def test_a_file_with_nothing_expired_is_not_rewritten(tmp_path, handler):
	path = tmp_path / "intent.log"
	path.write_text(_line(1, "kept"))
	inode = path.stat().st_ino

	assert intent_retention.prune(handler, NOW) == 0
	assert path.stat().st_ino == inode


def test_pruning_keeps_the_file_mode(tmp_path, handler):
	path = tmp_path / "intent.log"
	path.write_text(_line(91, "old") + _line(1, "kept"))
	path.chmod(0o600)

	intent_retention.prune(handler, NOW)
	assert path.stat().st_mode & 0o777 == 0o600


def test_a_failed_rewrite_keeps_the_original_and_the_next_sweep_cleans_up(tmp_path, handler, monkeypatch):
	path = tmp_path / "intent.log"
	path.write_text(_line(91, "old") + _line(1, "kept"))

	def fail(*_args):
		raise OSError("disk trouble")

	with monkeypatch.context() as patch:
		patch.setattr(os, "replace", fail)
		with pytest.raises(OSError):
			intent_retention.prune(handler, NOW)
	assert _intents(path) == ["old", "kept"]

	(tmp_path / "intent.log.pruning").write_text(_line(1, "left behind"))
	assert intent_retention.prune(handler, NOW) == 1
	assert _intents(path) == ["kept"]
	assert [p.name for p in tmp_path.iterdir()] == ["intent.log"]


@pytest.fixture
def server_logging(tmp_path):
	"""The real handlers, put back afterwards: configure_logging() is process-wide."""
	loggers = [logging.getLogger(), logging.getLogger(INTENT_LOGGER_NAME)]
	before = [(logger, logger.level, logger.handlers[:], logger.propagate) for logger in loggers]
	configure_logging("INFO", log_dir=str(tmp_path))
	(intent_handler,) = [h for h in loggers[1].handlers if isinstance(h, RotatingFileHandler)]
	yield intent_handler
	for logger, level, handlers, propagate in before:
		logger.setLevel(level)
		logger.handlers = handlers
		logger.propagate = propagate


def test_the_server_keeps_writing_to_the_pruned_file(tmp_path, server_logging):
	intent_logger = logging.getLogger(INTENT_LOGGER_NAME)
	intent_logger.info("mcp_intent", extra={"intent": "before"})

	# 91 days on, "before" has expired and the open file has been replaced.
	assert intent_retention.prune(server_logging, time.time() + 91 * DAY) == 1
	intent_logger.info("mcp_intent", extra={"intent": "after"})

	assert _intents(tmp_path / "intent.log") == ["after"]


def test_a_sweep_logs_a_count_and_never_the_text(tmp_path, server_logging):
	(tmp_path / "intent.log").write_text(json.dumps({"ts": 0, "intent": "SENSITIVE-marker"}) + "\n")

	intent_retention._sweep(server_logging)

	telemetry = (tmp_path / "telemetry.log").read_text()
	assert "mcp_intent_pruned lines=1" in telemetry
	assert "SENSITIVE-marker" not in telemetry


def test_a_failing_sweep_is_logged_and_does_not_raise(tmp_path, server_logging, monkeypatch):
	def fail(_handler):
		raise PermissionError("SENSITIVE-marker")

	monkeypatch.setattr(intent_retention, "prune", fail)
	intent_retention._sweep(server_logging)

	payload = json.loads((tmp_path / "telemetry.log").read_text().splitlines()[-1])
	assert payload["message"] == "mcp_intent_prune_failed"
	assert payload["exc_type"] == "PermissionError"
	assert "SENSITIVE-marker" not in json.dumps(payload)


def test_start_sweeps_the_intent_file_in_a_daemon_thread(server_logging, monkeypatch):
	swept = []
	monkeypatch.setattr(intent_retention, "_sweep_forever", swept.append)

	thread = intent_retention.start()
	thread.join(timeout=5)

	assert thread.daemon
	assert swept == [server_logging]


def test_start_does_nothing_without_a_log_directory(server_logging):
	configure_logging("INFO")
	assert intent_retention.start() is None
