"""Watch loop: list checks, queued deliveries, KST logs and the health heartbeat."""

import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import listing, store, webhook
from .listing import CheckError
from .store import StateError
from .webhook import DeliveryError

LOG = logging.getLogger("upiece_watch")
KST = timezone(timedelta(hours=9), "KST")  # Seoul has kept UTC+09:00 without DST since 1988
STATE_PATH = "/data/state.json"
HEARTBEAT_PATH = "/tmp/upiece-watch-health.json"
HEALTH_MAX_AGE = 24 * 3600
MAX_SLEEP = 30
TEMPORARY_STATUSES = frozenset((429, 502, 503, 504))
REJECTED_STATUSES = frozenset((401, 403, 404))
REDACTED = "<redacted>"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    source_url: str
    webhook_url: str
    webhook_secret: str
    signature_header: str
    signature_prefix: str
    check_interval: float
    check_retry: float
    delivery_retry: float
    state_path: str = STATE_PATH
    heartbeat_path: str = HEARTBEAT_PATH


def load_config(env):
    def minutes(name, default):
        raw = (env.get(name) or "").strip() or default
        try:
            value = float(raw)
        except ValueError:
            raise ConfigError(f"{name} must be a number of minutes") from None
        if not (math.isfinite(value) and value > 0):
            raise ConfigError(f"{name} must be greater than 0")
        return value * 60

    header = (env.get("WEBHOOK_SIGNATURE_HEADER") or "").strip() or "x-signature-256"
    if not re.fullmatch(r"[A-Za-z0-9-]+", header):
        raise ConfigError("WEBHOOK_SIGNATURE_HEADER must be a plain header name")
    return Config(
        source_url=(env.get("SOURCE_URL") or "").strip() or listing.SOURCE_URL,
        webhook_url=(env.get("WEBHOOK_URL") or "").strip(),
        webhook_secret=env.get("WEBHOOK_SECRET") or "",
        signature_header=header,
        signature_prefix=env.get("WEBHOOK_SIGNATURE_PREFIX", "sha256="),
        check_interval=minutes("CHECK_INTERVAL_MINUTES", "480"),
        check_retry=minutes("CHECK_RETRY_MINUTES", "60"),
        delivery_retry=minutes("DELIVERY_RETRY_MINUTES", "45"),
    )


def _mins(seconds):
    return f"{seconds / 60:g} min"


def sensitive_values(config):
    values = {config.webhook_url, config.webhook_secret}
    if config.webhook_url:
        try:
            parts = urlsplit(config.webhook_url)
        except ValueError:
            pass
        else:
            values.update((parts.netloc, parts.hostname or ""))
    return sorted((value for value in values if value), key=len, reverse=True)


def redact(text, values):
    for value in values:
        text = text.replace(value, REDACTED)
    return text


class _Formatter(logging.Formatter):
    def __init__(self, values):
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self.values = values

    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, KST).strftime("%Y-%m-%d %H:%M:%S KST")

    def format(self, record):
        return redact(super().format(record), self.values)


def setup_logging(config, stream=None):
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(_Formatter(sensitive_values(config)))
    LOG.handlers[:] = [handler]
    LOG.setLevel(logging.INFO)
    LOG.propagate = False


def _beat(path, ok):
    now = time.time()
    since, last_ok = now, None
    try:
        with open(path, "rb") as f:
            previous = json.load(f)
        since = float(previous["since"])
        last_ok = previous.get("last_ok")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    if ok:
        last_ok = now
    try:
        store.atomic_write(path, json.dumps({"since": since, "last_ok": last_ok}).encode("utf-8"))
    except OSError as exc:
        LOG.error("health record not written (%s)", exc.strerror or type(exc).__name__)


def healthcheck(path=HEARTBEAT_PATH, now=None):
    try:
        with open(path, "rb") as f:
            beat = json.load(f)
        reference = float(beat["last_ok"] or beat["since"])
    except (OSError, ValueError, KeyError, TypeError):
        print("unhealthy: no health record")
        return 1
    age = (time.time() if now is None else now) - reference
    if age > HEALTH_MAX_AGE:
        print(f"unhealthy: no successful check for {age / 3600:.1f} h")
        return 1
    print(f"healthy: last successful check {age / 3600:.1f} h ago")
    return 0


def _log_failure(exc, delivery_id, pending, retry):
    later = f"retry in {_mins(retry)}"
    if exc.status in TEMPORARY_STATUSES:
        LOG.info(
            "webhook temporarily unavailable (HTTP %s); delivery_id=%s stays pending (%d), %s",
            exc.status, delivery_id, pending, later,
        )
    elif exc.status in REJECTED_STATUSES:
        LOG.error(
            "webhook rejected delivery (HTTP %s); check WEBHOOK_URL and WEBHOOK_SECRET; delivery_id=%s stays pending (%d), %s",
            exc.status, delivery_id, pending, later,
        )
    elif exc.status is not None and 300 <= exc.status < 400:
        LOG.error(
            "webhook answered HTTP %s; redirects are not followed, WEBHOOK_URL must be the final address; delivery_id=%s stays pending (%d), %s",
            exc.status, delivery_id, pending, later,
        )
    elif exc.status is not None:
        LOG.warning(
            "webhook answered HTTP %s; delivery_id=%s stays pending (%d), %s",
            exc.status, delivery_id, pending, later,
        )
    else:
        LOG.warning(
            "webhook unreachable (%s); delivery_id=%s stays pending (%d), %s",
            exc, delivery_id, pending, later,
        )


class Watcher:
    def __init__(self, config, fetch=listing.fetch_text, send=webhook.send):
        self.config = config
        self.fetch = fetch
        self.send = send
        self.state = None
        self.check_due = 0.0
        self.delivery_due = None

    def load(self):
        self.state = store.load(self.config.state_path)
        if self.state is None:
            LOG.info("no state file yet; the first successful check saves the list as already seen")
        else:
            LOG.info(
                "state loaded: week=%s songs=%d pending=%d",
                self.state["week"] or "(none)", len(self.state["songs"]), len(self.state["pending"]),
            )

    def serve(self):
        cfg = self.config
        _beat(cfg.heartbeat_path, ok=False)
        self.check_due = time.monotonic()
        self.delivery_due = self.check_due if self._pending() else None
        while True:
            if time.monotonic() >= self.check_due:
                self.check_due = time.monotonic() + self.run_check()
                if self._pending() and self.delivery_due is None:
                    self.delivery_due = time.monotonic()
            if self.delivery_due is not None and time.monotonic() >= self.delivery_due:
                self.delivery_due = self.deliver_head()
            due = [t for t in (self.check_due, self.delivery_due) if t is not None]
            time.sleep(min(max(min(due) - time.monotonic(), 0.0), MAX_SLEEP))

    def _pending(self):
        return self.state["pending"] if self.state is not None else []

    def _persist(self, state, retry):
        try:
            store.save(self.config.state_path, state)
        except OSError as exc:
            LOG.error(
                "state not saved (%s); saved state unchanged; retry in %s",
                exc.strerror or type(exc).__name__, _mins(retry),
            )
            return False
        self.state = state
        return True

    def run_check(self):
        cfg = self.config
        try:
            snap = listing.read_snapshot(self.fetch, cfg.source_url)
        except CheckError as exc:
            LOG.error("check failed: %s; saved state unchanged; retry in %s", exc, _mins(cfg.check_retry))
            return cfg.check_retry
        except Exception:
            LOG.exception("check failed unexpectedly; saved state unchanged; retry in %s", _mins(cfg.check_retry))
            return cfg.check_retry
        for warning in snap.warnings:
            LOG.warning("%s", warning)
        if snap.week is None:
            LOG.warning("week heading not found; using an empty week")
        week = snap.week or ""
        songs = snap.songs
        saved = store.saved_songs(songs)
        if self.state is None:
            state = {"schema": store.SCHEMA, "week": week, "songs": saved, "pending": []}
            if not self._persist(state, cfg.check_retry):
                return cfg.check_retry
            LOG.info(
                "first run: week=%s songs=%d pages=%d; saved as already seen, nothing sent",
                week or "(none)", len(songs), snap.pages,
            )
            _beat(cfg.heartbeat_path, ok=True)
            return cfg.check_interval
        old = self.state
        items = store.new_items(old["songs"], songs)
        removed = len(set(old["songs"]) - {song["id"] for song in songs})
        state = dict(old, week=week, songs=saved, pending=list(old["pending"]))
        entry = None
        if items:
            entry = store.new_entry(week, items)
            state["pending"].append(entry)
        if state != old and not self._persist(state, cfg.check_retry):
            return cfg.check_retry
        if week != old["week"]:
            LOG.info("week heading changed: %s -> %s", old["week"] or "(none)", week or "(none)")
        if entry is None:
            LOG.info("check ok: week=%s songs=%d removed=%d; nothing to send", week or "(none)", len(songs), removed)
        else:
            LOG.info(
                "change: week=%s new_or_gained=%d removed=%d queued delivery_id=%s; %d pending",
                week or "(none)", entry["count"], removed, entry["delivery_id"], len(state["pending"]),
            )
        _beat(cfg.heartbeat_path, ok=True)
        return cfg.check_interval

    def deliver_head(self):
        cfg = self.config
        pending = self.state["pending"]
        head = pending[0]
        missing = [
            name
            for name, value in (("WEBHOOK_URL", cfg.webhook_url), ("WEBHOOK_SECRET", cfg.webhook_secret))
            if not value
        ]
        if missing:
            LOG.warning(
                "webhook not configured (%s missing); %d pending, retry in %s",
                ", ".join(missing), len(pending), _mins(cfg.delivery_retry),
            )
            return time.monotonic() + cfg.delivery_retry
        try:
            self.send(head["body"], cfg.webhook_url, cfg.webhook_secret, cfg.signature_header, cfg.signature_prefix)
        except DeliveryError as exc:
            _log_failure(exc, head["delivery_id"], len(pending), cfg.delivery_retry)
            return time.monotonic() + cfg.delivery_retry
        state = dict(self.state, pending=pending[1:])
        try:
            store.save(cfg.state_path, state)
        except OSError as exc:
            LOG.error(
                "delivered delivery_id=%s but state not saved (%s); the same body will be sent again",
                head["delivery_id"], exc.strerror or type(exc).__name__,
            )
            return time.monotonic() + cfg.delivery_retry
        self.state = state
        LOG.info("delivered: delivery_id=%s items=%d; %d pending", head["delivery_id"], head["count"], len(state["pending"]))
        return time.monotonic() if state["pending"] else None


def main():
    try:
        config = load_config(os.environ)
    except ConfigError as exc:
        print(f"upiece-watch: configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(config)
    watcher = Watcher(config)
    try:
        watcher.load()
    except StateError as exc:
        LOG.error("state file %s cannot be used (%s); it is not overwritten, exiting", config.state_path, exc)
        return 1
    LOG.info(
        "started: source=%s check every %s (retry %s), delivery retry %s; webhook %s",
        config.source_url, _mins(config.check_interval), _mins(config.check_retry), _mins(config.delivery_retry),
        "configured" if config.webhook_url and config.webhook_secret else "not configured",
    )
    watcher.serve()
    return 0
