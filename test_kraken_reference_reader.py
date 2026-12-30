"""Offline pricing regression: fresh reads over one session, never cached authority."""
from copy import deepcopy
from datetime import timedelta
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import database
import kraken_paper_pricing as pricing
from kraken_reference_runtime import ReferenceStateReader
from price_pipeline_timing import BoundedPhaseTiming
from test_kraken_paper_pricing import source, rules, provider, NOW


class Clock:
    def __init__(self):
        self.elapsed = 0

    def wall(self):
        return NOW + timedelta(seconds=self.elapsed)

    def mono(self):
        return self.elapsed


class SimulatedDatabase:
    def __init__(self, clock):
        self.clock = clock
        self.snapshot = source()
        self.connects = 0
        self.reads = 0
        self.sessions = []
        self.fail_read = False
        self.fail_connect = False
        self.query_seconds = .12
        self.connect_seconds = 1.5
        self.published = NOW

    def connect(self):
        self.connects += 1
        self.clock.elapsed += self.connect_seconds
        if self.fail_connect:
            raise RuntimeError("private connection details")
        session = SimulatedSession(self)
        self.sessions.append(session)
        return session


class SimulatedSession:
    def __init__(self, db):
        self.db = db
        self.closed = False
        self.broken = False

    def execute(self, sql):
        assert sql == "SELECT updated_at,payload FROM kraken_reference_state WHERE id=1"
        assert not self.closed
        self.db.reads += 1
        self.db.clock.elapsed += self.db.query_seconds
        if self.db.fail_read:
            raise RuntimeError("private read details")
        return SimpleNamespace(fetchone=lambda: {
            "payload": deepcopy(self.db.snapshot), "updated_at": self.db.published})

    def close(self):
        self.closed = True


def setup_adapter(monkeypatch):
    # Independent injected clock and DB; no actual network, DB or subscriptions.
    provider(monkeypatch)
    monkeypatch.setenv("PAPER_AUTONOMOUS_LEARNING", "false")
    clock = Clock()
    db = SimulatedDatabase(clock)
    monkeypatch.setattr(database, "open_reference_read_connection", db.connect)
    data = SimpleNamespace(lock=threading.RLock(), instruments=Mock(return_value={"BTC/USD": rules()}),
                           last_receipt=NOW)
    p = pricing.KrakenPaperPricing(data=data, clock=clock.wall, publish=False)
    return p, db, clock


def test_dedicated_connection_is_server_read_only_autocommit(monkeypatch):
    connect = Mock()
    monkeypatch.setattr(database, "psycopg", SimpleNamespace(connect=connect))
    monkeypatch.setattr(database, "_database_url", lambda: "test-only")
    assert database.open_reference_read_connection() is connect.return_value
    connect.assert_called_once_with("test-only", row_factory=database.dict_row,
                                   connect_timeout=3, autocommit=True,
                                   options="-c default_transaction_read_only=on -c statement_timeout=2000")


def test_repeated_quote_authentication_reuses_connection_not_row(monkeypatch):
    p, db, clock = setup_adapter(monkeypatch)
    try:
        q = p.quote("BTC-USD")
        assert q and p.authentic(q, "BTC-USD") and p.authentic(q, "BTC-USD")
        assert db.connects == 1 and db.reads == 4
        assert 1.5 < clock.elapsed < 2.1
        # A later owner/session or invalidation is observed by the next actual read,
        # not hidden by reader reuse or mutation of the caller's prior receipt.
        old = deepcopy(q)
        db.snapshot["quotes"]["BTC-USD"]["session_id"] = "new-owner-session"
        assert not p.authentic(q, "BTC-USD")
        assert q == old and db.connects == 1 and db.reads == 5
        db.snapshot["connected"] = False
        assert p.quote("BTC-USD") is None
        assert db.connects == 1 and db.reads == 6
    finally:
        p.close_reference_reader()
    assert db.sessions[0].closed


def test_authentication_rechecks_original_5_second_ttl_after_slow_read(monkeypatch):
    p, db, clock = setup_adapter(monkeypatch)
    try:
        q = p.quote("BTC-USD")
        assert q and p.authentic(q, "BTC-USD")
        clock.elapsed = 4.7
        db.query_seconds = .5
        # A fresher same-session book arrives. It must not refresh the earlier receipt.
        new_quote = db.snapshot["quotes"]["BTC-USD"]
        new_quote["quote_timestamp"] = new_quote["received_at"] = clock.wall().isoformat()
        db.published = clock.wall()
        assert not p.authentic(q, "BTC-USD")
        assert clock.elapsed > 5
        assert q["quote_timestamp"] == NOW.isoformat()
    finally:
        p.close_reference_reader()


def test_failure_discards_connection_and_next_call_reconnects_without_cache(monkeypatch):
    p, db, clock = setup_adapter(monkeypatch)
    try:
        assert p.quote("BTC-USD")
        db.fail_read = True
        assert not p.reference().get("quotes")
        assert db.sessions[0].closed and db.connects == 1
        db.fail_read = False
        db.fail_connect = True
        assert not p.reference().get("quotes")
        assert db.connects == 2
        db.fail_connect = False
        # Original source is too old; reconnecting cannot rejuvenate it.
        clock.elapsed = 20
        assert not p.reference().get("quotes")
        assert db.connects == 3
    finally:
        p.close_reference_reader()
    assert db.sessions[-1].closed and not p.reference().get("quotes")
    assert db.connects == 3


def test_shared_reader_serializes_concurrent_reads():
    clock = Clock()
    db = SimulatedDatabase(clock)
    reader = ReferenceStateReader(db.connect, clock.wall)
    try:
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(lambda _: reader(), range(8)))
        assert all(r.get("quotes", {}).get("BTC-USD") for r in results)
        assert db.connects == 1 and db.reads == 8
        # Results are owned copies; no caller can edit the source state or other callers.
        results[0]["quotes"]["BTC-USD"]["book"]["bids"][0][0] = "9"
        assert results[1]["quotes"]["BTC-USD"]["book"]["bids"][0][0] != "9"
        assert reader()["quotes"]["BTC-USD"]["book"]["bids"][0][0] != "9"
    finally:
        reader.close()


def test_reader_timing_is_bounded_and_health_only(caplog):
    logger = Mock()
    clock = Clock()
    timing = BoundedPhaseTiming(logger, "TEST PRICE TIMING", ("connect", "select"), clock=clock.mono)
    sample = timing.start("connect")
    clock.elapsed = 1.5
    sample.enter("select")
    clock.elapsed += .12
    sample.finish("READ_OK", connection_reused=False)
    record = json.loads(logger.info.call_args.args[2])
    assert record["phase_ms"] == {"connect": 1500., "select": 120.}
    assert record["total_ms"] == 1620.
    assert record["execution_impact"] == "NONE" and record["connection_reused"] is False
    timing.start("select").finish("READ_OK", connection_reused=True)
    assert logger.info.call_count == 1
    clock.elapsed += 30
    timing.start("select").finish("READ_OK", connection_reused=True)
    assert logger.info.call_count == 2
