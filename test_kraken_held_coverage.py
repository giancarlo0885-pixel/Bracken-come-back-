"""Held-symbol coverage tests: no network, production DB, orders or balances."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import json
import threading

import pytest

import kraken_reference_runtime as runtime
import kraken_research_data as research
from kraken_paper_pricing import KrakenPaperPricing
from kraken_reference_book import BookIntegrityError
from test_kraken_reference_book import NOW, ack, message
from test_kraken_paper_pricing import rules


def metadata():
    return {s.replace('-', '/'): rules(s) for s in
            ['BTC-USD','ETH-USD','ADA-USD','AAVE-USD','PAXG-USD','SOL-USD']}


def enable_paper(monkeypatch, *, research_on=True):
    for k,v in {'EXECUTION_MODE':'paper','ENABLE_BROKER_SUBMISSION':'false',
                'LIVE_TRADING_ARMED':'false','DATABASE_URL':'test-placeholder',
                'KRAKEN_REFERENCE_WS_ENABLED':'true','CRYPTO_PAPER_PRICING_PROVIDER':'kraken',
                'KRAKEN_PRIMARY_RESEARCH_ENABLED':'true' if research_on else 'false'}.items():
        monkeypatch.setenv(k,v)


def test_held_not_on_watchlist_displaces_discretionary_and_dedupes():
    result = research.select_instruments(metadata(), ['AAVE-USD','ADA-USD','BTC-USD','AAVE-USD'],
                                        held=['PAXG-USD','PAXG-USD','BTC-USD'])
    assert list(result) == ['BTC/USD','ETH/USD','PAXG/USD','AAVE/USD']


def test_cap_and_multiple_holds_are_deterministic():
    held = ['SOL-USD','PAXG-USD','ADA-USD','BTC-USD','PAXG-USD']
    a = research.select_instruments(metadata(), ['AAVE-USD'], held=held)
    b = research.select_instruments(metadata(), ['AAVE-USD'], held=reversed(held))
    assert a == b == {'BTC/USD':'BTC-USD','ETH/USD':'ETH-USD','ADA/USD':'ADA-USD','PAXG/USD':'PAXG-USD'}
    assert 'SOL/USD' not in a  # Uncovered holding remains missing, not a guessed mark.


@pytest.mark.parametrize('mutate', [
    lambda m: m.pop('PAXG/USD'),
    lambda m: m['PAXG/USD'].update(status='cancel_only'),
    lambda m: m['PAXG/USD'].update(base='XAUT'),
    lambda m: m['PAXG/USD'].update(quote='USDT'),
    lambda m: m['PAXG/USD'].update(aclass_quote='tokenized_asset'),
    lambda m: m['PAXG/USD'].update(lot_multiplier=2),
    lambda m: m['PAXG/USD'].update(tick_size='NaN'),
])
def test_ineligible_or_unverified_held_metadata_does_not_consume_slot(mutate):
    m = metadata(); mutate(m)
    result = research.select_instruments(m, ['AAVE-USD','ADA-USD'], held=['PAXG-USD'])
    assert list(result) == ['BTC/USD','ETH/USD','AAVE/USD','ADA/USD']


def test_paper_pricing_only_installs_held_coverage(monkeypatch):
    enable_paper(monkeypatch, research_on=False)
    service = runtime.KrakenReferenceService(connect_factory=Mock())
    service.start = Mock()
    monkeypatch.setattr(runtime, 'KrakenReferenceService', lambda: service)
    worker = SimpleNamespace(WATCHLISTS={'crypto':{'ADA-USD':'ADA'}})
    assert runtime.install_kraken_reference(worker)
    assert service.research_symbols == []    # Held coverage without discretionary research.


def test_owner_runtime_subscribes_held_then_receipts_from_real_book(monkeypatch):
    enable_paper(monkeypatch)
    monkeypatch.setattr(runtime, 'utc_now', lambda: NOW)
    clock = {'value': 0.0}
    monkeypatch.setattr(runtime.time, 'monotonic', lambda: clock['value'])
    conn = Mock()
    conn.execute.return_value.fetchall.return_value = [{'symbol':'PAXG-USD'}]
    monkeypatch.setattr(runtime, 'claim_owner', lambda _: True)
    @contextmanager
    def connect(): yield conn
    meta = metadata()
    discovery = SimpleNamespace(instruments=Mock(return_value=meta))
    monkeypatch.setattr(research, 'PublicResearchData', lambda: discovery)
    symbols = ['BTC/USD','ETH/USD','PAXG/USD','AAVE/USD']
    events = iter([*(ack(s) for s in symbols),
                   *(message(symbol=s) for s in symbols), '{"channel":"heartbeat"}'])
    ws = Mock()
    service = runtime.KrakenReferenceService(connect_factory=connect, socket_factory=lambda *a,**k:ws,
                                             research_symbols=['AAVE-USD','ADA-USD'])
    def receive():
        raw = next(events)
        if raw == '{"channel":"heartbeat"}':
            clock['value'] = 5.1
            service.stop_event.set()
        return raw
    ws.recv.side_effect = receive
    service._run()
    sent = json.loads(ws.send.call_args_list[0].args[0])
    assert sent['params']['symbol'] == symbols
    conn.execute.assert_any_call("SELECT symbol FROM positions WHERE market=%s AND quantity>0 ORDER BY symbol", ("crypto",))
    discovery.instruments.assert_called_once_with()
    # The actual runtime published all four checksum-verified reference books.
    publication = []
    for call in conn.execute.call_args_list:
        if str(call.args[0]).startswith('INSERT INTO kraken_reference_state'):
            publication.append(json.loads(call.args[1][1]))
    state = next(p for p in publication if p.get('quotes', {}).get('PAXG-USD'))
    assert state['execution_authority'] == 'NONE'
    ref = runtime.display_state(state, NOW, NOW)
    data = SimpleNamespace(lock=threading.RLock(), instruments=Mock(return_value=meta), last_receipt=NOW)
    provider = KrakenPaperPricing(data, lambda: deepcopy(ref), lambda: NOW, publish=False)
    receipt = provider.quote('PAXG-USD')
    assert receipt and receipt['execution_authority'] == 'PAPER_SIMULATION_ONLY'
    assert receipt['quote_timestamp'] == NOW.isoformat() == receipt['received_at']
    assert provider.authentic(receipt, 'PAXG-USD')
    assert not provider.authentic(receipt, 'BTC-USD')

    # Exercise the installed production quote adapter and the actual portfolio
    # repricing/risk-account gate. Build the account with a synthetic input;
    # fixture time comes exclusively from the adapter's real freshness check.
    import oracle_bot
    import test_coinbase_paper_pricing as adapter_test
    monkeypatch.setattr(adapter_test,'provider',lambda _:provider)
    monkeypatch.setattr(oracle_bot,'quote_is_fresh',lambda *a,**k:True)
    monkeypatch.setattr(oracle_bot,'EXECUTION_MODE','paper')
    monkeypatch.setattr(oracle_bot,'PAPER_BROKER_MODE',True)
    _,_,worker,_=adapter_test.install(monkeypatch,real_contract=True)
    quotes={s:v.to_quote_payload() for s,v in worker.get_many_snapshots(['PAXG-USD'],live=True).items()}
    positions=[{'symbol':'PAXG-USD','current_price':1.0}]
    account_sentinel = object()
    build = Mock(return_value=account_sentinel)
    monkeypatch.setattr(oracle_bot,'build_account',build)
    monkeypatch.setattr(oracle_bot,'ensure_portfolio',lambda _: {})
    account,missing,repriced = oracle_bot._current_account_from_quotes('crypto',positions,quotes,set())
    assert account is account_sentinel and missing == []
    assert repriced[0]['current_price'] == receipt['price']

    # Losing just the PAXG reference immediately prevents use of its old receipt.
    ref['quotes'].pop('PAXG-USD')
    assert provider.quote('PAXG-USD') is None
    assert not provider.authentic(receipt, 'PAXG-USD')
    build.reset_mock()
    account,missing,repriced = oracle_bot._current_account_from_quotes('crypto',positions,quotes,set())
    assert account is None and missing == ['PAXG-USD']
    build.assert_not_called()
    assert repriced[0]['current_price'] == positions[0]['current_price'] == 1.0


def test_reconnect_refresh_and_failed_hold_read_revert_to_base():
    service = runtime.KrakenReferenceService(connect_factory=Mock(), research_symbols=['AAVE-USD','ADA-USD'])
    conn = Mock()
    discovery = SimpleNamespace(instruments=Mock(return_value=metadata()))
    conn.execute.return_value.fetchall.side_effect = [
        [{'symbol':'PAXG-USD'}],
        [{'symbol':'SOL-USD'}],
        RuntimeError('DB unavailable')]
    service.refresh_coverage(conn, discovery)
    service.state.opened(NOW)
    service.state.ingest(ack('PAXG/USD'),NOW)
    service.state.ingest(message(symbol='PAXG/USD'),NOW)
    assert 'PAXG/USD' in service.state.books
    service.refresh_coverage(conn, discovery)
    assert list(service.symbols) == ['BTC/USD','ETH/USD','SOL/USD','AAVE/USD']
    assert not service.state.books and not service.state.connected
    service.refresh_coverage(conn, discovery)
    assert service.symbols == runtime.SYMBOLS
    assert discovery.instruments.call_count == 2


def test_idle_expanded_book_does_not_disconnect_fresh_anchor_books(monkeypatch):
    real = {'now':NOW, 'mono':0.0}
    monkeypatch.setattr(runtime, 'utc_now', lambda: real['now'])
    monkeypatch.setattr(runtime.time, 'monotonic', lambda: real['mono'])
    # Simulate 11 seconds of inactivity in PAXG, while anchors update normally.
    symbols = {'BTC/USD':'BTC-USD','ETH/USD':'ETH-USD','PAXG/USD':'PAXG-USD'}
    ws = Mock()
    service = runtime.KrakenReferenceService(connect_factory=Mock(), socket_factory=lambda *a,**k:ws)
    service.symbols = symbols; service.state = runtime.ReferenceBooks(symbols)
    service.reference_history = {s:runtime.deque(maxlen=128) for s in symbols.values()}
    t6 = NOW+timedelta(seconds=6)
    t11 = NOW+timedelta(seconds=11)
    t12 = NOW+timedelta(seconds=12)
    sequence = iter([
        *((NOW,ack(s)) for s in symbols),
        *((NOW,message(symbol=s)) for s in symbols),
        (t6,message(symbol='BTC/USD', kind='update', when=t6)),
        (t6,message(symbol='ETH/USD', kind='update', when=t6)),
        (t11,message(symbol='BTC/USD', kind='update', when=t11)),
        (t11,message(symbol='ETH/USD', kind='update', when=t11)),
        (t12,'{"channel":"heartbeat"}'),
    ])
    def receive():
        now, raw = next(sequence)
        real['now']=now; real['mono']=(now-NOW).total_seconds()
        if now == t12:
            state = service.state.health(now)
            assert state['connected']
            assert set(state['quotes']) == {'BTC-USD','ETH-USD'}
            assert state['status'] == 'STALE_OR_AWAITING_SNAPSHOT'
            service.stop_event.set()
        return raw
    ws.recv.side_effect=receive
    service.publish=Mock()
    service._session(Mock())
    assert service.state.counts['stale_rejections'] == 1
    assert ws.close.called


def test_stale_anchor_still_closes_session(monkeypatch):
    real = {'now':NOW, 'mono':0.0}
    monkeypatch.setattr(runtime, 'utc_now', lambda: real['now'])
    monkeypatch.setattr(runtime.time, 'monotonic', lambda: real['mono'])
    ws = Mock()
    service = runtime.KrakenReferenceService(connect_factory=Mock(), socket_factory=lambda *a,**k:ws)
    service.publish = Mock()
    sequence = iter([ack('BTC/USD'),ack('ETH/USD'),message(symbol='BTC/USD'),message(symbol='ETH/USD'),
                     '{"channel":"heartbeat"}'])
    def receive():
        raw = next(sequence)
        if raw == '{"channel":"heartbeat"}':
            real['now']=NOW+timedelta(seconds=11); real['mono']=11
        return raw
    ws.recv.side_effect=receive
    with pytest.raises(BookIntegrityError,match='stale_book'):
        service._session(Mock())
    assert ws.close.called
