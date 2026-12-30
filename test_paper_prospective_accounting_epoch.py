"""Forward-only clean inventory proof and post-commit learning controls."""
from contextlib import contextmanager
from datetime import timedelta
from copy import deepcopy
from types import SimpleNamespace

import pytest

from paper_exit_research import attach_fill_fee_evidence, reconcile_fifo
from test_paper_exit_research import START, buy, sell
from test_paper_exact_fill_research import exact_allocations


def _future_epoch():
    # A legacy unknown exit has no matching entry. It must stay unknown, but
    # the subsequent observed flat account may establish a fresh, exact cohort.
    old = sell('legacy-gap', 2, 100, 103, .1, 6, minute=10)
    opening = buy('new-entry', 2, 100, .2, minute=20)
    closing = sell('new-exit', 2, 100, 101, .3, 2, minute=40, entry_minute=20)
    links = exact_allocations([opening, closing], {'new-exit': 'new-entry'})
    links[0]['fill']['inventory_was_flat'] = True
    return [old, opening, closing], links


def _report(ledger, links):
    return reconcile_fifo(attach_fill_fee_evidence(ledger, [], links), require_fill_fee_evidence=True,
                          as_of=START+timedelta(days=1))


def test_legacy_unmatched_exit_stays_unknown_but_new_flat_epoch_qualifies():
    ledger, links = _future_epoch()
    original = deepcopy((ledger, links))
    result = _report(ledger, links)
    assert result['qualified_fifo_closes'] == 1
    assert result['closes'][0]['net_pnl'] is None
    assert result['closes'][1]['trade_id'] == 'new-exit'
    assert result['closes'][1]['net_pnl'] == pytest.approx(1.5)
    assert result['diagnostics']['historical_fifo_inventory_isolated'] == 1
    assert (ledger, links) == original


@pytest.mark.parametrize('marker', [False, None, 'true', 1])
def test_no_exact_flat_proof_keeps_historical_gaps_fail_closed(marker):
    ledger, links = _future_epoch()
    links[0]['fill']['inventory_was_flat'] = marker
    ledger[1]['_canonical_inventory_epoch_start'] = True  # spoofed caller annotation
    result = _report(ledger, links)
    assert result['qualified_fifo_closes'] == 0
    assert result['net_pnl'] is None


def test_exact_flat_proof_does_not_override_later_fifo_identity_conflict():
    ledger, links = _future_epoch()
    extra = buy('next-open', 2, 100, .2, minute=21)
    # The stored close is falsely linked to the second lot, while first remains.
    wrong = dict(ledger[-1], entry_time=extra['entry_time'])
    links = exact_allocations([ledger[1], extra, wrong], {'new-exit':'next-open'})
    links[0]['fill']['inventory_was_flat'] = True
    result = _report([ledger[0], ledger[1], extra, wrong], links)
    assert result['qualified_fifo_closes'] == 0
    assert result['closes'][-1]['entry_identity_matches'] is False


def test_later_corrupt_or_ambiguous_boundary_does_not_clear_taint():
    ledger, links = _future_epoch()
    ledger.append(dict(ledger[-1], exit_price=999))
    assert _report(ledger, links)['qualified_fifo_closes'] == 0
    ledger, links = _future_epoch()
    assert _report(ledger, [*links, dict(links[0], lot_id='conflicting')])['qualified_fifo_closes'] == 0


def test_post_commit_brain_cost_verifier_requires_exact_graph(monkeypatch):
    import database
    import paper_fill_provenance
    from paper_execution_accounting import _verified_closed_lot_memory_outcome

    _, links = _future_epoch()
    stored = links[-1]['ledger']
    outcome = dict(stored, round_trip_net_pnl=1.5, entry_cost_basis=200.2)
    observed = []
    allocations = links[-1:]
    class Conn:
        def execute(self, sql, params=()):
            observed.append(sql)
            return SimpleNamespace(fetchall=lambda: [stored])
    @contextmanager
    def connect():
        yield Conn()
    monkeypatch.setattr(database, 'connect', connect)
    monkeypatch.setattr(paper_fill_provenance, 'load_fill_lot_allocations', lambda *_a, **_kw: allocations)
    verified = _verified_closed_lot_memory_outcome([outcome])
    assert verified['cost_provenance'] == 'exact_fifo_round_trip_v1'
    assert verified['net_pnl'] == 1.5
    assert 'READ ONLY' in observed[0]
    assert _verified_closed_lot_memory_outcome([dict(outcome, round_trip_net_pnl=1.7)]) is None
    allocations.clear()  # synthetic legacy lot, absent original exact BUY fee evidence
    assert _verified_closed_lot_memory_outcome([outcome]) is None
    assert _verified_closed_lot_memory_outcome([outcome, outcome]) is None


@pytest.mark.parametrize('position_flat, open_lot, expected', [(True,None,True), (True,{'lot_id':'old'},False), (False,None,False)])
def test_production_buy_attribution_only_marks_empty_locked_inventory(monkeypatch, position_flat, open_lot, expected):
    import oracle_bot
    import paper_execution_accounting as accounting

    calls, recorded = [], []
    class Conn:
        def execute(self, sql, params=()):
            calls.append(sql)
            return SimpleNamespace(fetchone=lambda: open_lot)
    monkeypatch.setattr(oracle_bot, '_paper_execution_accounting_installed', True, raising=False)
    monkeypatch.setattr(accounting, '_record_order_and_fill', lambda conn, **kw: recorded.append(kw))
    oracle_bot._record_buy_attribution(Conn(), market='crypto', symbol='TEST-USD', quantity=2,
        price=100, fees=.2, signal={'signal_id':'test'}, quote_metadata={}, now=START.isoformat(),
        execution_trade_id=123, position_was_flat=position_flat)
    assert recorded[0]['inventory_was_flat'] is expected
    checks = [i for i,sql in enumerate(calls) if 'quantity_remaining<>0 FOR UPDATE' in sql]
    assert bool(checks) is position_flat
    if checks:
        assert checks[0] < next(i for i,sql in enumerate(calls) if 'INSERT INTO position_lots' in sql)
