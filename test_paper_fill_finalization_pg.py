"""A valid simulated fill is immutable evidence; database latency is not a new fill."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import uuid

import pytest
from test_paper_fill_provenance_pg import fill_evidence_db


def setup_fill(monkeypatch, *, side='BUY', notional=150):
    import test_kraken_paper_pricing as fixtures
    import paper_execution_reality as reality
    clock = datetime.now(timezone.utc)
    monkeypatch.setattr(fixtures, 'NOW', clock)
    provider, quote, _, _, _ = fixtures.install(monkeypatch)
    adjusted, fill = reality._execution_quote(market='crypto', side=side,
        reference_price=quote['price'], quote=quote, order_value=notional)
    assert provider.authentic(adjusted, 'BTC-USD')
    return provider, adjusted, fill, clock


def record(conn, quote, fill, *, notional=150, fail=False, quantity_override=None):
    from paper_execution_accounting import _record_order_and_fill
    side=quote['paper_depth_side']
    quantity=notional/(fill.reference_price if side=='SELL' else fill.fill_price)
    if quantity_override is not None:quantity=quantity_override
    proceeds=quantity*fill.fill_price
    fee=proceeds*.006
    lot='finalization-lot:'+uuid.uuid4().hex; ledger='finalization-ledger:'+uuid.uuid4().hex
    at=datetime.now(timezone.utc).isoformat()
    conn.execute("INSERT INTO position_lots VALUES(%s,'crypto','BTC-USD',%s,%s,%s,%s,%s,'PAPER','PAPER')",
        (lot,at,fill.fill_price,fee,quantity,quantity))
    conn.execute("""INSERT INTO trade_ledger VALUES(%s,'crypto','BTC-USD',%s,%s,%s,NULL,%s,NULL,
        0,%s,%s,'PAPER','PAPER','s','d','f',%s)""",
        (ledger,side,quantity,at,fill.fill_price,-fee,fee,quote['quote_id']))
    trade=conn.execute("""INSERT INTO trades(market,symbol,side,quantity,price,value,realized_pnl,created_at)
        VALUES('crypto','BTC-USD',%s,%s,%s,%s,0,%s) RETURNING id""",
        (side,quantity,fill.fill_price,proceeds,at)).fetchone()['id']
    _record_order_and_fill(conn, execution_trade_id=trade, market='crypto', symbol='BTC-USD',side=side,
        quantity=quantity, price=fill.fill_price, reference_price=fill.reference_price,
        fee_amount=fee, requested_notional=notional,
        lot_links=[(lot,ledger,quantity)], quote=quote,reason='disposable finalization fixture')
    if fail:raise RuntimeError('after receipt insert')
    return trade


def schema(connection):
    with connection() as conn:
        conn.execute((Path(__file__).parent/'migrations/20261019_coinbase_paper_price_evidence.sql').read_text())


@pytest.mark.parametrize('side',['BUY','SELL'])
def test_valid_fill_survives_only_post_fill_database_delay(fill_evidence_db, monkeypatch, side):
    import paper_execution_reality as reality
    provider,quote,fill,clock=setup_fill(monkeypatch,side=side)
    provider.clock=lambda:clock+timedelta(seconds=6)
    assert not provider.authentic(quote,'BTC-USD')
    # A stale packet still cannot authorize another simulation or entry.
    with pytest.raises(ValueError,match='PAPER_PRICE_UNVERIFIED_OR_STALE'):
        reality.simulate_fill(side=side,market='crypto',reference_price=fill.reference_price,
                             quote=quote,order_value=150)
    connection,reader=fill_evidence_db;schema(connection)
    with connection() as conn:trade=record(conn,quote,fill)
    with reader() as conn:
        row=conn.execute('SELECT * FROM paper_fills WHERE canonical_trade_id=%s',(trade,)).fetchone()
        assert row['fill_price']==fill.fill_price
        quantity=150/(fill.reference_price if side=='SELL' else fill.fill_price)
        assert row['fee_amount']==pytest.approx(quantity*fill.fill_price*.006)
        assert row['quote_timestamp']==quote['quote_timestamp']


def test_sell_proceeds_within_budget_cannot_hide_depth_quantity_overrun(fill_evidence_db,monkeypatch):
    provider,quote,fill,_=setup_fill(monkeypatch,side='SELL')
    expected=150/fill.reference_price
    # Artificial extra quantity still has proceeds below the requested
    # mid-notional, so the old proceeds-only guard admitted this exact case.
    oversized=(expected+150/fill.fill_price)/2
    assert oversized>expected and oversized*fill.fill_price<150
    connection,reader=fill_evidence_db;schema(connection)
    with pytest.raises(ValueError,match='PAPER_FILL_RECEIPT_QUANTITY_MISMATCH'):
        with connection() as conn:
            record(conn,quote,fill,quantity_override=oversized)
    with reader() as conn:
        for table in ('trades','position_lots','trade_ledger','paper_orders','paper_fills','paper_fill_lot_links','paper_fill_price_evidence'):
            assert conn.execute('SELECT count(*) AS n FROM '+table).fetchone()['n']==0


@pytest.mark.parametrize('tamper',['original','price','order','quantity','fees','missing'])
def test_mutated_or_missing_fill_receipt_rolls_back_every_row(fill_evidence_db,monkeypatch,tamper):
    from copy import deepcopy
    provider,quote,fill,clock=setup_fill(monkeypatch)
    quote=deepcopy(quote)
    provider.clock=lambda:clock+timedelta(seconds=6)
    notional=150
    if tamper=='original':quote['paper_original_price_quote']['checksum']=0
    if tamper=='price':quote['price']+=.1
    if tamper=='order':quote['paper_depth_order_value']=151
    if tamper=='quantity':notional=151
    if tamper=='fees':quote['estimated_fees_pct']=0
    if tamper=='missing':provider.fill_receipts.clear()
    connection,reader=fill_evidence_db;schema(connection)
    with pytest.raises(ValueError,match='PAPER_FILL_RECEIPT'):
        with connection() as conn:record(conn,quote,fill,notional=notional)
    with reader() as conn:
        for table in ('trades','position_lots','trade_ledger','paper_orders','paper_fills','paper_fill_lot_links','paper_fill_price_evidence'):
            assert conn.execute('SELECT count(*) AS n FROM '+table).fetchone()['n']==0


def test_finalized_receipt_still_rolls_back_atomically_on_later_failure(fill_evidence_db,monkeypatch):
    provider,quote,fill,clock=setup_fill(monkeypatch)
    provider.clock=lambda:clock+timedelta(seconds=6)
    connection,reader=fill_evidence_db;schema(connection)
    with pytest.raises(RuntimeError,match='after receipt insert'):
        with connection() as conn:record(conn,quote,fill,fail=True)
    with reader() as conn:
        for table in ('trades','position_lots','trade_ledger','paper_orders','paper_fills','paper_fill_lot_links','paper_fill_price_evidence'):
            assert conn.execute('SELECT count(*) AS n FROM '+table).fetchone()['n']==0


def test_concurrent_fills_keep_their_original_depth_and_fee_receipts(fill_evidence_db,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import paper_execution_reality as reality
    provider,quote,first,clock=setup_fill(monkeypatch,notional=150)
    # A second order on the same authenticated book has a different depth VWAP.
    base=quote['paper_original_price_quote']
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures=[executor.submit(reality._execution_quote,market='crypto',side='BUY',
            reference_price=base['price'],quote=base,order_value=value) for value in (50,150)]
        fills=[f.result() for f in futures]
    assert fills[0][1].fill_price!=fills[1][1].fill_price
    provider.clock=lambda:clock+timedelta(seconds=6)
    connection,reader=fill_evidence_db;schema(connection)
    def write(pair,notional):
        with connection() as conn:return record(conn,*pair,notional=notional)
    with ThreadPoolExecutor(max_workers=2) as executor:
        ids=list(executor.map(lambda args:write(*args),zip(fills,(50,150))))
    with reader() as conn:
        records=list(conn.execute('SELECT canonical_trade_id,notional,fee_amount,fill_price FROM paper_fills ORDER BY notional').fetchall())
        assert {r['canonical_trade_id'] for r in records}==set(ids)
        assert [r['notional'] for r in records]==pytest.approx([50,150])
        assert [r['fee_amount'] for r in records]==pytest.approx([.3,.9])
        assert [r['fill_price'] for r in records]==[f[1].fill_price for f in fills]


def test_book_invalidation_cannot_mint_new_fill_or_destroy_original_receipt(fill_evidence_db,monkeypatch):
    import paper_execution_reality as reality
    provider,quote,fill,_=setup_fill(monkeypatch)
    snapshot=provider.reference();snapshot['connected']=False
    provider.reference=lambda:snapshot
    assert not provider.authentic(quote,'BTC-USD')
    with pytest.raises(ValueError,match='PAPER_PRICE_UNVERIFIED_OR_STALE'):
        reality.simulate_fill(side='BUY',market='crypto',reference_price=fill.reference_price,
                             quote=quote,order_value=150)
    connection,reader=fill_evidence_db;schema(connection)
    with connection() as conn:trade=record(conn,quote,fill)
    with reader() as conn:
        assert conn.execute('SELECT count(*) AS n FROM paper_fills WHERE canonical_trade_id=%s',(trade,)).fetchone()['n']==1


def test_one_simulated_receipt_cannot_finalize_two_execution_ids(fill_evidence_db, monkeypatch):
    provider, quote, fill, clock = setup_fill(monkeypatch)
    provider.clock = lambda: clock + timedelta(hours=1)
    connection, reader = fill_evidence_db
    schema(connection)
    with connection() as conn:
        first = record(conn, quote, fill)
    with pytest.raises(ValueError, match='already finalized'):
        with connection() as conn:
            record(conn, quote, fill)
    with reader() as conn:
        assert conn.execute('SELECT count(*) AS n FROM paper_fills').fetchone()['n'] == 1
        row = conn.execute('SELECT evidence FROM paper_fill_price_evidence').fetchone()['evidence']
        assert row['execution']['simulation_receipt_id'] == quote['paper_fill_receipt_id']
        assert conn.execute('SELECT canonical_trade_id FROM paper_fills').fetchone()['canonical_trade_id'] == first


def test_failed_transaction_does_not_consume_original_receipt(fill_evidence_db, monkeypatch):
    provider, quote, fill, clock = setup_fill(monkeypatch)
    provider.clock = lambda: clock + timedelta(seconds=6)
    connection, reader = fill_evidence_db
    schema(connection)
    with pytest.raises(RuntimeError, match='after receipt insert'):
        with connection() as conn:
            record(conn, quote, fill, fail=True)
    with connection() as conn:
        record(conn, quote, fill)
    with reader() as conn:
        assert conn.execute('SELECT count(*) AS n FROM paper_fills').fetchone()['n'] == 1


def test_concurrent_replay_commits_exactly_one_execution(fill_evidence_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    provider, quote, fill, clock = setup_fill(monkeypatch)
    provider.clock = lambda: clock + timedelta(hours=1)
    connection, reader = fill_evidence_db
    schema(connection)
    barrier = threading.Barrier(2)
    def attempt():
        try:
            with connection() as conn:
                barrier.wait(timeout=5)
                record(conn, quote, fill)
            return 'committed'
        except ValueError as exc:
            assert 'already finalized' in str(exc)
            return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert sorted(f.result(timeout=15) for f in futures) == ['committed', 'rejected']
    with reader() as conn:
        assert conn.execute('SELECT count(*) AS n FROM paper_fills').fetchone()['n'] == 1


def test_repeatable_read_snapshot_cannot_replay_a_committed_receipt(fill_evidence_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import psycopg
    provider, quote, fill, clock = setup_fill(monkeypatch)
    provider.clock = lambda: clock + timedelta(hours=1)
    connection, reader = fill_evidence_db
    schema(connection)
    barrier = threading.Barrier(2)
    def attempt():
        try:
            with connection() as conn:
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                conn.execute('SELECT count(*) FROM paper_fills').fetchone()
                barrier.wait(timeout=5)
                record(conn, quote, fill)
            return 'committed'
        except psycopg.errors.UniqueViolation:
            return 'rejected'
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(attempt) for _ in range(2)]
        assert sorted(job.result(timeout=15) for job in jobs) == ['committed', 'rejected']
    with reader() as conn:
        assert conn.execute('SELECT count(*) AS n FROM paper_fills').fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM trades').fetchone()['n'] == 1
