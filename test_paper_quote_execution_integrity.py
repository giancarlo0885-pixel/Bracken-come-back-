"""Adversarial checks for paper-only receipt provenance and quantity boundaries."""
from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import Mock

import pytest

import coinbase_paper_pricing as shared
import paper_execution_reality as reality
from kraken_research_data import ResearchUnavailable
from test_kraken_paper_pricing import install, provider, NOW


def test_kraken_sell_accounting_rejects_more_units_than_depth_walk(monkeypatch):
    p,q,_,_,_=install(monkeypatch)
    original_price=q['price']
    adjusted, fill=reality._execution_quote(market='crypto',side='SELL',
        reference_price=original_price,quote=q,order_value=250)
    maximum_units=250/original_price
    # Previous notional-only check accepted these extra units because the bid
    # and adverse adjustment reduce proceeds below the requested mid-notional.
    extra_units=(maximum_units+250/fill.fill_price)/2
    assert extra_units>maximum_units and extra_units*fill.fill_price<250
    args=dict(quote=adjusted,side='SELL',market='crypto',reference_price=original_price,
              executed_price=fill.fill_price,fee_pct=fill.fee_pct)
    assert reality.paper_fill_for_accounting(**args,quantity=maximum_units)==fill
    assert reality.paper_fill_for_accounting(**args,quantity=maximum_units*.8)==fill
    with pytest.raises(ResearchUnavailable,match='QUANTITY_MISMATCH'):
        reality.paper_fill_for_accounting(**args,quantity=extra_units)


@pytest.mark.parametrize('field,value,reason',[
    ('reference_price',99,'REFERENCE_MISMATCH'),
    ('market','cash','REFERENCE_MISMATCH'),
    ('fee_pct',0,'FEE_MODEL_MISMATCH'),
    ('fee_pct',.001,'FEE_MODEL_MISMATCH'),
])
def test_fresh_quote_does_not_authorize_favorable_reference_or_fee(monkeypatch,field,value,reason):
    p,q,_,_,_=install(monkeypatch)
    args=dict(market='crypto',side='BUY',reference_price=q['price'],quote=q,order_value=150)
    args[field]=value
    with pytest.raises(ResearchUnavailable,match=reason):
        reality.simulate_fill(**args)
    assert not p.fill_receipts


def test_altered_receipt_cannot_borrow_token_or_order_value(monkeypatch):
    p,q,_,_,_=install(monkeypatch)
    a,fill=reality._execution_quote(market='crypto',side='BUY',
        reference_price=q['price'],quote=q,order_value=150)
    assert p.authentic(a,'BTC-USD')
    for field,value in [('paper_depth_order_value',100),('paper_depth_side','SELL'),
                        ('paper_original_price_quote',{'forged':True})]:
        tampered=deepcopy(a);tampered[field]=value
        assert not p.authentic(tampered,'BTC-USD')
    with pytest.raises(ResearchUnavailable,match='REFERENCE_MISMATCH'):
        reality.simulate_fill(market='crypto',side='BUY',reference_price=q['price'],quote=a,order_value=150)


def test_final_reference_must_still_include_subscribed_symbol(monkeypatch):
    p,state=provider(monkeypatch)
    q=p.quote('BTC-USD')
    assert q and p.authentic(q,'BTC-USD')
    state['subscribed_symbols']=[]
    assert not p.authentic(q,'BTC-USD')
    assert p.quote('BTC-USD') is None
    state['subscribed_symbols']=['BTC-USD']
    latest=deepcopy(state);latest['subscribed_symbols']=[]
    p.reference=Mock(side_effect=[state,latest])
    assert p.quote('BTC-USD') is None


def test_exact_forecast_link_binds_persisted_original_not_equal_timestamp(monkeypatch):
    import database
    p,state=provider(monkeypatch);q=p.quote('BTC-USD')
    ref={'bound_forecast_id':'f','quote_id':q['quote_id'],'source_identity':q['source_identity'],
         'provider':q['provider'],'quote_timestamp':q['quote_timestamp'],'received_at':q['received_at'],
         'reference_price':q['price']}
    record={'created_at':(NOW+timedelta(milliseconds=1)).isoformat(),
            'source_quote_timestamp':q['quote_timestamp'],'details':json.dumps({'forecast_reference':ref})}
    monkeypatch.setattr(database,'rows',lambda *a,**k:[record])
    assert shared.exact_forecast_link('BTC-USD',1,'f',q)
    for key in ('quote_id','source_identity','received_at','bound_forecast_id'):
        bad=deepcopy(ref);bad[key]='wrong';record['details']=json.dumps({'forecast_reference':bad})
        assert not shared.exact_forecast_link('BTC-USD',1,'f',q)
    record['details']='{}'
    assert not shared.exact_forecast_link('BTC-USD',1,'f',q)


def test_slow_governance_expires_receipt_before_final_guard(monkeypatch):
    import oracle_bot
    p,q,_,_,_=install(monkeypatch)
    def slow_link(*a):
        p.clock=lambda:NOW+timedelta(seconds=6)
        return True
    monkeypatch.setattr(shared,'model_approved',lambda s:(True,''))
    monkeypatch.setattr(shared,'exact_forecast_link',slow_link)
    signal={'symbol':'BTC-USD','signal_id':1,'forecast_id':'original'}
    assert oracle_bot._execution_quote_guard('crypto','BTC-USD',q['price'],signal,quote_metadata=q)==(
        False,'PAPER_PRICE_UNVERIFIED_OR_STALE')

def test_coinbase_future_dated_book_is_not_simulation_evidence():
    from test_coinbase_paper_pricing import book, reference
    data=book()
    data['time']=(NOW+timedelta(milliseconds=1)).isoformat()
    with pytest.raises(ResearchUnavailable,match='STALE_PAPER_BOOK'):
        shared.validate_book('BTC-USD',data,NOW,reference(),NOW)


def test_slow_fill_calculation_cannot_mint_expired_receipt(monkeypatch):
    p,q,_,_,_=install(monkeypatch)
    import paper_execution_accounting as accounting
    original=accounting._simulate_fill_explicit_fee
    def slow(**kw):
        result=original(**kw)
        p.clock=lambda:NOW+timedelta(seconds=6)
        return result
    monkeypatch.setattr(accounting,'_simulate_fill_explicit_fee',slow)
    with pytest.raises(ResearchUnavailable,match='STALE'):
        reality.simulate_fill(market='crypto',side='BUY',reference_price=q['price'],
                              order_value=150,quote=q)
    assert not p.fill_receipts
