"""Deletes `intent` log lines once they are 90 days old.

The size-based rotation in logging_config.py doesn't do this: at a few hundred
KB a month, a 10 MB file holds years of intent text. So each line's own `ts` is
checked, in intent.log and in its rotated backups.

Runs in a thread rather than on write, because a server nobody is searching
still has to delete what it holds.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .logging_config import INTENT_LOGGER_NAME

logger = logging.getLogger(__name__)

RETENTION_SECONDS = 90 * 24 * 60 * 60
_SWEEP_INTERVAL_SECONDS = 60 * 60


def _is_current(line: bytes, cutoff: float) -> bool:
	"""A line with no readable timestamp is not current: its age can never be
	known, so keeping it would mean keeping it for good."""
	try:
		return json.loads(line)["ts"] >= cutoff
	except (ValueError, KeyError, TypeError):
		return False


def _prune_file(path: Path, scratch: Path, cutoff: float) -> int:
	"""Rewrites `path` without its expired lines and returns how many went."""
	lines = path.read_bytes().splitlines(keepends=True)
	kept = [line for line in lines if _is_current(line, cutoff)]
	if len(kept) == len(lines):
		return 0
	# Written beside the file and swapped in, so a crash or a full disk part-way
	# leaves the original whole. copymode: an operator may have tightened it.
	try:
		scratch.touch()
		shutil.copymode(path, scratch)
		scratch.write_bytes(b"".join(kept))
		os.replace(scratch, path)
	finally:
		scratch.unlink(missing_ok=True)  # it holds intent text too
	return len(lines) - len(kept)


def prune(handler: RotatingFileHandler, now: float | None = None) -> int:
	"""Deletes every expired line from `handler`'s file and its backups.

	Holds the handler's lock throughout, so no line is written to, and no
	rotation renames, a file being rewritten. Closing the stream first matters:
	the handler would otherwise go on appending to the replaced file. It reopens
	by itself on the next write.

	A file that can't be processed doesn't stop the others from being pruned;
	its error is raised once they are done.
	"""
	cutoff = (time.time() if now is None else now) - RETENTION_SECONDS
	live = Path(handler.baseFilename)
	scratch = live.with_name(live.name + ".pruning")
	backup_name = re.compile(re.escape(live.name) + r"\.\d+")
	removed = 0
	failure: OSError | None = None
	handler.acquire()
	try:
		if handler.stream:
			handler.stream.close()
			handler.stream = None
		# Left by a sweep that was killed.
		scratch.unlink(missing_ok=True)
		for path in sorted(live.parent.iterdir()):
			if path == live or backup_name.fullmatch(path.name):
				try:
					removed += _prune_file(path, scratch, cutoff)
				except OSError as error:
					failure = error
	finally:
		handler.release()
	if failure:
		raise failure
	return removed


def _sweep(handler: RotatingFileHandler) -> None:
	# Logged on the telemetry stream: counts only, never a line's content.
	try:
		removed = prune(handler)
	except Exception:
		logger.warning("mcp_intent_prune_failed", exc_info=True)
		return
	if removed:
		logger.info("mcp_intent_pruned lines=%d", removed)


def _sweep_forever(handler: RotatingFileHandler) -> None:
	while True:
		_sweep(handler)
		time.sleep(_SWEEP_INTERVAL_SECONDS)


def start() -> threading.Thread | None:
	"""Sweeps now and then hourly, if intent is being written to a file."""
	for handler in logging.getLogger(INTENT_LOGGER_NAME).handlers:
		if isinstance(handler, RotatingFileHandler):
			thread = threading.Thread(target=_sweep_forever, args=(handler,), name="intent-retention", daemon=True)
			thread.start()
			return thread
	return None
