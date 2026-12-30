"""Independent, read-only FIFO reconciliation of persisted paper execution prices.

Fill prices already contain simulated slippage. Only explicit entry/exit fees are
deducted here. Missing fills, timestamps and forward observations stay unknown.
No execution or policy-changing API is used by this module.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import logging
import math
from typing import Any

log = logging.getLogger("paper-exit-research")
REPORT_VERSION = "canonical-fifo-exit-research-v5-flat-epoch"
POST_EXIT_MINUTES = (15, 60, 240)
REPORT_DETAIL_LIMIT = 250
TOLERANCE = Decimal("0.000001")


def _terminal_quantity_roundoff(lot: dict[str, Any], residual: Decimal, exit_price: Decimal) -> bool:
    """Recognize only negligible residuals inside the existing quantity contract.

    Callers additionally require original exact CLOSED evidence and exact prior
    allocations. No absolute quantity floor can forgive a missing tiny lot.
    Bound notional and entry-fee effects by the existing accounting tolerance.
    """
    from paper_fill_provenance import close
    return bool(residual > 0
                and close(lot["opened"] - residual, lot["opened"], quantity=True)
                and residual * max(lot["price"], exit_price) <= TOLERANCE
                and lot["fee"] * residual / lot["opened"] <= TOLERANCE)


def timestamp(value: Any) -> datetime | None:
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def number(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def observed_path(samples: list[dict[str, Any]], start: datetime, end: datetime,
                  reference: float, as_of: datetime) -> dict[str, Any]:
    valid = []
    for sample in samples:
        observed = timestamp(sample.get("observed_at"))
        price = number(sample.get("price"))
        if observed is not None and start < observed <= min(end, as_of) and price is not None and price > 0:
            valid.append((observed, float(price)))
    if not valid or reference <= 0:
        return {"status": "unavailable", "samples": 0, "mfe_pct": None, "mae_pct": None}
    returns = [(price / reference - 1) * 100 for _, price in valid]
    return {"status": "observed", "samples": len(valid),
            "horizon_elapsed": as_of >= end,
            "endpoint_observed": any(end - timedelta(minutes=1) <= t <= end for t, _ in valid),
            "first_observed_at": min(t for t, _ in valid).isoformat(),
            "last_observed_at": max(t for t, _ in valid).isoformat(),
            "mfe_pct": max(0.0, max(returns)), "mae_pct": min(0.0, min(returns))}


def signal_price_samples(rows: list[dict[str, Any]], as_of: datetime) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Recover observed post-exit prices from independently continuing scans."""
    result = defaultdict(list)
    for row in rows:
        payload = row.get("details") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                continue
        if not isinstance(payload, dict):
            continue
        route = payload.get("market_data_route") or {}
        quote = {**(route if isinstance(route, dict) else {}), **payload}
        observed = timestamp(quote.get("quote_timestamp") or quote.get("source_quote_timestamp"))
        symbol = str(row.get("symbol") or "").upper()
        requested = str(quote.get("requested_symbol") or quote.get("symbol") or "").upper()
        price = number(row.get("price"))
        if (quote.get("quote_verified") is not True or not symbol or requested != symbol
                or observed is None or observed > as_of or price is None or price <= 0):
            continue
        result[(row["market"], symbol)].append({"observed_at": observed, "price": float(price),
                                               "source": "persisted_verified_signal_quote"})
    return result


def clustered_expectancy_ci(rows: list[dict[str, Any]]) -> list[float | None]:
    """Resample whole dependence windows, keeping the trade-weighted estimand."""
    import numpy as np
    clusters = defaultdict(list)
    for row in rows:
        entry = datetime.fromisoformat(row["entry_time"])
        seconds = 86400 if row["market"] == "cash" else 14400
        clusters[int(entry.timestamp()) // seconds].append(row["net_pnl"])
    if len(clusters) < 10:
        return [None, None]
    sums = np.array([sum(values) for values in clusters.values()])
    sizes = np.array([len(values) for values in clusters.values()])
    rng = np.random.default_rng(42)
    means = []
    for _ in range(2000):
        indexes = rng.integers(0, len(sums), len(sums))
        means.append(float(sums[indexes].sum() / sizes[indexes].sum()))
    return [float(v) for v in np.quantile(means, [0.025, 0.975])]


def reconcile_fifo(fills: list[dict[str, Any]], metrics: dict[str, dict[str, Any]] | None = None,
                   prices: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
                   *, as_of: datetime | None = None, require_fill_fee_evidence: bool = False) -> dict[str, Any]:
    """Rebuild BUY -> SELL matches in persisted event/id order without mutation."""
    metrics, prices = metrics or {}, prices or {}
    as_of = as_of or datetime.now(timezone.utc)
    unique, tainted, events = {}, set(), []
    taint_times = defaultdict(list)
    diagnostics = defaultdict(int)
    for raw in fills:
        row = dict(raw)
        identity = str(row.get("trade_id") or "")
        key = (str(row.get("market") or ""), str(row.get("symbol") or ""))
        # Future records cannot taint historical duplicate-identity checks.
        side = str(row.get("side") or "").upper()
        event_time = timestamp(row.get("entry_time") if side == "BUY" else row.get("exit_time"))
        if event_time is not None and event_time > as_of:
            diagnostics["future_fill"] += 1
            continue
        if identity in unique:
            if row == unique[identity]:
                diagnostics["duplicate_fill"] += 1
            else:
                diagnostics["conflicting_fill_identity"] += 1
                previous = unique[identity]
                previous_key = (str(previous.get("market") or ""), str(previous.get("symbol") or ""))
                previous_time = timestamp(previous.get("entry_time") if previous.get("side") == "BUY" else previous.get("exit_time"))
                tainted.update((key, previous_key))
                # Conflicting source identity invalidates both event times.
                taint_times[key].append(event_time)
                taint_times[previous_key].append(previous_time)
            continue
        unique[identity] = row
        side = str(row.get("side") or "").upper()
        event_time = timestamp(row.get("entry_time") if side == "BUY" else row.get("exit_time"))
        price = number(row.get("entry_price") if side == "BUY" else row.get("exit_price"))
        qty, fee = number(row.get("quantity")), number(row.get("fees"))
        if (not identity or not all(key) or side not in {"BUY", "SELL"} or event_time is None
                or price is None or price <= 0 or qty is None or qty <= 0 or fee is None or fee < 0):
            diagnostics["invalid_fill_evidence"] += 1
            tainted.add(key)
            taint_times[key].append(event_time)
            continue
        if event_time > as_of:
            diagnostics["future_fill"] += 1
            continue
        events.append((event_time, int(row.get("id") or 0), identity, key, side, price, qty, fee, row))
    lots = defaultdict(deque)
    closes = []
    for when, _, identity, key, side, price, qty, fee, row in sorted(events, key=lambda item: item[:3]):
        # The atomic writer observed a genuinely flat canonical position and
        # locked lot inventory at this BUY. Old unreconciled ledger history
        # cannot supply opening quantities for the new episode. No historical
        # close is upgraded and a newer/ambiguous corrupt event remains fatal.
        if (side == "BUY" and row.get("_canonical_inventory_epoch_start") is True
                and row.get("_fill_accounting_provenance") == "exact_fill_lot_v1"
                and row.get("_canonical_entry_trade_id") == identity
                and row.get("_canonical_fill_id") == row.get("_canonical_entry_fill_id")
                and all(t is not None and t < when for t in taint_times[key])):
            if lots[key] or key in tainted:
                diagnostics["historical_fifo_inventory_isolated"] += 1
            lots[key].clear()
            tainted.discard(key)
            diagnostics["verified_flat_inventory_epoch"] += 1
        if key in tainted:
            diagnostics["tainted_symbol_fill"] += 1
            continue
        if side == "BUY":
            confirmed_fee = number(row.get("_canonical_fill_fee"))
            lots[key].append(dict(identity=identity, time=when, price=price, opened=qty,
                                  remaining=qty, fee=confirmed_fee if confirmed_fee is not None else fee,
                                  fee_verified=confirmed_fee is not None and abs(confirmed_fee-fee) <= TOLERANCE,
                                  exact_exit_history=True, row=row))
            continue
        remaining, gross, entry_fees, members = qty, Decimal(0), Decimal(0), []
        identity_matches = True
        entry_fees_verified = True
        exact_linkage_verified = True
        while remaining > 0 and lots[key]:
            lot = lots[key][0]
            matched = min(remaining, lot["remaining"])
            gross += (price - lot["price"]) * matched
            entry_fees += lot["fee"] * matched / lot["opened"]
            entry_fees_verified &= lot["fee_verified"]
            declared_price = number(row.get("entry_price"))
            declared_time = timestamp(row.get("entry_time"))
            identity_matches &= declared_price == lot["price"] and declared_time == lot["time"]
            # Scalar prices and times cannot establish a durable lot identity.
            # Contradictory entry IDs must fail even when those scalars match.
            for field in ("entry_signal_id", "entry_decision_id", "entry_forecast_id", "entry_quote_id"):
                declared_id, original_id = row.get(field), lot["row"].get(field)
                if declared_id or original_id:
                    identity_matches &= declared_id == original_id
            exact_member = bool(
                row.get("_fill_accounting_provenance") == "exact_fill_lot_v1"
                and lot["row"].get("_fill_accounting_provenance") == "exact_fill_lot_v1"
                and row.get("_canonical_lot_id")
                and row.get("_canonical_lot_id") == lot["row"].get("_canonical_lot_id")
                and row.get("_canonical_entry_trade_id") == lot["identity"]
                and row.get("_canonical_entry_fill_id") == lot["row"].get("_canonical_fill_id")
                and row.get("_canonical_fill_id") and lot["row"].get("_canonical_fill_id")
            )
            exact_linkage_verified &= exact_member
            lot["exact_exit_history"] &= exact_member
            if row.get("_canonical_lot_id") or lot["row"].get("_canonical_lot_id"):
                identity_matches &= exact_member
            members.append({"buy_trade_id": lot["identity"], "sell_trade_id": identity,
                            "buy_fill_id": lot["row"].get("_canonical_fill_id"),
                            "sell_fill_id": row.get("_canonical_fill_id"),
                            "lot_id": lot["row"].get("_canonical_lot_id") if exact_member else None,
                            "quantity": float(matched), "entry_time": lot["time"].isoformat(),
                            "opened_quantity": float(lot["opened"]),
                            "decision_timestamp": timestamp(lot["row"].get("decision_timestamp")).isoformat() if timestamp(lot["row"].get("decision_timestamp")) else None,
                            "feature_snapshot": lot["row"].get("feature_snapshot"),
                            "entry_strategy": lot["row"].get("strategy"),
                            "entry_regime": (lot["row"].get("feature_snapshot") or {}).get("regime") if isinstance(lot["row"].get("feature_snapshot"), dict) else None})
            lot["remaining"] -= matched
            remaining -= matched
            # The persisted writer explicitly closed this original lot. Its
            # float arithmetic can leave decimal reconstruction a few ULPs
            # short/over. Never carry that residue into an unrelated exact lot,
            # alter recorded quantities/P&L, or infer closure from current lot
            # state. Missing/nonterminal/conflicting proof retains strict FIFO.
            if (exact_member and exact_linkage_verified and identity_matches and lot["exact_exit_history"]
                    and row.get("_canonical_lot_terminal_close") is True):
                if remaining == 0 and _terminal_quantity_roundoff(lot, lot["remaining"], price):
                    members[-1]["normalized_lot_quantity_residual"] = str(lot["remaining"])
                    diagnostics["normalized_terminal_lot_residual"] += 1
                    lot["remaining"] = Decimal(0)
                elif lot["remaining"] == 0 and _terminal_quantity_roundoff(lot, remaining, price):
                    members[-1]["normalized_sell_quantity_residual"] = str(remaining)
                    diagnostics["normalized_terminal_sell_residual"] += 1
                    remaining = Decimal(0)
            if lot["remaining"] == 0:
                lots[key].popleft()
        if remaining > 0:
            diagnostics["unmatched_sell"] += 1
            tainted.add(key)  # Do not qualify until a verified flat-inventory BUY epoch.
            taint_times[key].append(when)
        confirmed_exit_fee = number(row.get("_canonical_fill_fee"))
        exit_fee = confirmed_exit_fee if confirmed_exit_fee is not None else fee
        fee_evidence_verified = (entry_fees_verified and confirmed_exit_fee is not None
                                 and exact_linkage_verified and remaining == 0)
        fee_semantics = ("exit_only" if abs(fee-exit_fee) <= TOLERANCE else
                         "round_trip" if abs(fee-entry_fees-exit_fee) <= TOLERANCE else "unreconciled")
        net = gross - entry_fees - exit_fee if remaining == 0 else None
        declared_gross, declared_net = number(row.get("gross_pnl")), number(row.get("net_pnl"))
        gross_delta = gross - declared_gross if declared_gross is not None and net is not None else None
        # Reconcile the ledger's own declared fee convention separately. Older
        # SELL rows store total fees; verified fills determine actual exit fees.
        exit_net_delta = gross - fee - declared_net if declared_net is not None and net is not None else None
        metric = metrics.get(identity, {})
        metric_net = number(metric.get("round_trip_net_pnl"))
        metric_delta = net - metric_net if net is not None and metric_net is not None else None
        complete = bool(net is not None and identity_matches and gross_delta is not None
                        and abs(gross_delta) <= TOLERANCE and exit_net_delta is not None
                        and abs(exit_net_delta) <= TOLERANCE
                        and (not require_fill_fee_evidence or (fee_evidence_verified and fee_semantics != "unreconciled")))
        if not identity_matches:
            diagnostics["fifo_entry_identity_mismatch"] += 1
        if gross_delta is None or abs(gross_delta) > TOLERANCE:
            diagnostics["gross_accounting_unreconciled"] += 1
        if exit_net_delta is None or abs(exit_net_delta) > TOLERANCE:
            diagnostics["sell_net_accounting_unreconciled"] += 1
        if require_fill_fee_evidence and not fee_evidence_verified:
            diagnostics["unverified_canonical_fill_fees"] += 1
        if fee_evidence_verified and fee_semantics == "unreconciled":
            diagnostics["unreconciled_ledger_fee_semantics"] += 1
        entry = min((timestamp(m["entry_time"]) for m in members), default=None)
        observed = prices.get(key, [])
        closes.append({"trade_id": identity, "ledger_id": int(row.get("id") or 0), "market": key[0], "symbol": key[1],
                       "fifo_complete": complete, "entry_identity_matches": bool(identity_matches),
                       "fill_fee_evidence_verified": bool(fee_evidence_verified),
                       "exact_fill_lot_linkage_verified": bool(exact_linkage_verified and remaining == 0 and identity_matches),
                       "exit_fill_id": row.get("_canonical_fill_id"),
                       "ledger_fee_semantics": fee_semantics,
                       "unmatched_quantity": float(remaining), "members": members,
                       "entry_time": entry.isoformat() if entry else None, "exit_time": when.isoformat(),
                       "hold_minutes": (when - entry).total_seconds() / 60 if entry else None,
                       "strategy": row.get("strategy") or "unknown", "regime": metric.get("regime") or "unknown",
                       "exit_reason": row.get("order_id") or "unknown",
                       "net_pnl": float(net) if net is not None and complete else None,
                       "gross_pnl": float(gross) if net is not None and complete else None,
                       "entry_fees": float(entry_fees), "exit_fees": float(exit_fee),
                       "gross_difference": float(gross_delta) if gross_delta is not None else None,
                       "exit_net_difference": float(exit_net_delta) if exit_net_delta is not None else None,
                       "round_trip_metric_difference": float(metric_delta) if metric_delta is not None else None,
                       "during_hold": observed_path(observed, entry, when, float(row["entry_price"]), as_of) if entry and number(row.get("entry_price")) else {"status": "unavailable"},
                       "post_exit": {str(minutes): observed_path(observed, when, when + timedelta(minutes=minutes), float(price), as_of)
                                     for minutes in POST_EXIT_MINUTES}})
    eligible = [r for r in closes if r["fifo_complete"]]
    cohorts = defaultdict(list)
    for row in eligible:
        cohorts[(row["strategy"], row["regime"], row["exit_reason"])].append(row)
    summaries = []
    for (strategy, regime, reason), rows in sorted(cohorts.items()):
        pnl = [r["net_pnl"] for r in rows]
        loss = -sum(x for x in pnl if x < 0)
        seconds = 86400 if rows[0]["market"] == "cash" else 14400
        episodes = {int(datetime.fromisoformat(r["entry_time"]).timestamp()) // seconds for r in rows}
        summaries.append({"strategy": strategy, "regime": regime, "exit_reason": reason,
                          "samples": len(rows), "episode_windows": len(episodes),
                          "overlap_disclosure": "Four-hour entry windows cluster trades; economic independence is not certified.",
                          "net_pnl": sum(pnl), "expectancy": sum(pnl) / len(pnl),
                          "profit_factor": sum(x for x in pnl if x > 0) / loss if loss > 0 else None,
                          "clustered_expectancy_ci": clustered_expectancy_ci(rows),
                          "worst_trade": min(pnl)})
    return {"version": REPORT_VERSION, "as_of": as_of.isoformat(),
            "source": "persisted PAPER trade_ledger execution prices; no extra slippage deduction",
            "observed_closes": len(closes), "qualified_fifo_closes": len(eligible),
            "fill_fee_validation_required": require_fill_fee_evidence,
            "net_pnl": sum(r["net_pnl"] for r in eligible) if eligible else None,
            "sell_signal_losses": sum(r["exit_reason"] == "sell_signal" and r["net_pnl"] < 0 for r in eligible),
            "metric_discrepancies": sum(r["round_trip_metric_difference"] is not None and abs(r["round_trip_metric_difference"]) > float(TOLERANCE) for r in eligible),
            "diagnostics": dict(diagnostics), "cohorts": summaries, "closes": closes,
            "premature_exit_verdict": "insufficient_data", "execution_impact": "NONE"}


def attach_fill_fee_evidence(
    ledger: list[dict[str, Any]], paper_fills: list[dict[str, Any]],
    allocations: list[dict[str, Any]] | None = None,
    *, as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    """Use durable exact fill/lot allocations; legacy coincidences stay unknown.

    The paper_fills argument is retained for caller compatibility. Matching its
    prices, timestamps or quantities cannot create an explicit execution link.
    """
    from paper_fill_provenance import attach_exact_fill_lot_evidence
    return attach_exact_fill_lot_evidence(ledger, allocations or [], as_of=as_of)


def chronological_oos_report(experiments: list[dict[str, Any]], cutoff: datetime,
                             *, as_of: datetime | None = None) -> dict[str, Any]:
    """Evaluate only observed frozen-model outcomes; purge future and boundary leaks."""
    from paper_shadow_exit_challenger import BrainCohortAnalyzerV4
    as_of = as_of or datetime.now(timezone.utc)
    if cutoff.tzinfo is None or as_of.tzinfo is None or cutoff > as_of:
        raise ValueError("cutoff and as_of must be ordered timezone-aware timestamps")
    # An episode belongs to discovery as soon as its entry is observed.
    # Waiting for its exit to precede the freeze leaks cross-cutoff episodes
    # into the purported independent forward cohort.
    training_episodes = set()
    for row in experiments:
        episode_id = row.get("episode_id")
        entry, exit_time = timestamp(row.get("entry_time")), timestamp(row.get("exit_time"))
        if episode_id and ((entry is not None and entry <= cutoff)
                           or (exit_time is not None and exit_time <= cutoff)):
            training_episodes.add(str(episode_id))
    valid, exclusions = [], defaultdict(int)
    for raw in experiments:
        row = dict(raw)
        entry, exit_time = timestamp(row.get("entry_time")), timestamp(row.get("exit_time"))
        trigger = row.get("trigger_snapshot") or {}
        if isinstance(trigger, str):
            try:
                trigger = json.loads(trigger)
            except ValueError:
                trigger = {}
        trigger_time = timestamp(trigger.get("challenger_trigger_at")) if isinstance(trigger, dict) else None
        if entry is None or exit_time is None or trigger_time is None or not entry <= trigger_time <= exit_time:
            exclusions["invalid_temporal_evidence"] += 1
        elif entry > as_of or trigger_time > as_of or exit_time > as_of:
            # A persisted future timestamp is not an observed completed outcome.
            exclusions["future_or_open_outcome"] += 1
        elif entry <= cutoff or str(row.get("episode_id")) in training_episodes:
            exclusions["pre_cutoff_or_overlapping_episode"] += 1
        elif row.get("challenger_exit_type") != "FORWARD_EVIDENCE_EXIT":
            exclusions["no_qualified_treatment"] += 1
        elif (not row.get("episode_id") or number(row.get("actual_realized_r_net")) is None
              or number(row.get("challenger_counterfactual_r_net")) is None):
            exclusions["invalid_outcome_evidence"] += 1
        else:
            valid.append(row)
    return {"cutoff": cutoff.isoformat(), "as_of": as_of.isoformat(),
            "cutoff_basis": "persisted frozen-model epoch start",
            "exclusions": dict(exclusions),
            **BrainCohortAnalyzerV4(valid).evaluate_portfolio_safety_gate(),
            "avoided_loss_candidates": sum(float(r["actual_realized_r_net"]) < 0 and float(r["challenger_counterfactual_r_net"]) > float(r["actual_realized_r_net"]) for r in valid),
            "harmed_winner_candidates": sum(float(r["actual_realized_r_net"]) > 0 and float(r["challenger_counterfactual_r_net"]) < float(r["actual_realized_r_net"]) for r in valid),
            "promotion_action": "NONE", "execution_impact": "NONE"}


def ensure_reconciliation_schema(conn: Any) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exit_research_reports(
        market TEXT NOT NULL,version TEXT NOT NULL,updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        report JSONB NOT NULL,PRIMARY KEY(market,version))""")


def source_query_diagnostics(conn: Any, market: str, model_version: str) -> dict[str, int]:
    rows = conn.execute("""SELECT reason,COUNT(*)::int AS count FROM (
        SELECT CASE WHEN m.trade_id IS NULL THEN 'missing_regime_metric'
            WHEN m.entry_time IS NULL OR m.exit_time IS NULL THEN 'missing_event_time'
            WHEN e.started_at IS NULL THEN 'missing_model_epoch'
            WHEN m.exit_time < e.started_at THEN 'before_model_epoch'
            WHEN COALESCE(m.cost_provenance,'') <> 'exact_lot' THEN 'unqualified_cost_provenance'
            WHEN m.round_trip_net_pnl IS NULL THEN 'missing_round_trip_pnl'
            ELSE 'eligible_source_close' END AS reason
        FROM trade_ledger l LEFT JOIN paper_regime_trade_metrics m ON m.trade_id=l.trade_id
        LEFT JOIN garibaldi_shadow_exit_epochs e ON e.model_version=%s
        WHERE l.market=%s AND l.side='SELL' AND l.broker_mode='PAPER' AND l.account_environment='PAPER'
        ) source GROUP BY reason""", (model_version, market)).fetchall()
    return {r["reason"]: int(r["count"]) for r in rows}


def json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def emit_winner_edge_diagnostics(market: str, edge: dict[str, Any]) -> None:
    """Expose bounded forward economics without interpreting selection as fills."""
    log.info("PAPER WINNER EDGE RESEARCH | market=%s | phase=%s | verified_entry_lots=%s | cohorts=%s | research_candidates=%s | forward_trades=%s | coverage=%s | execution_impact=NONE | promotion_action=NONE",
             market, edge["phase"], edge["history_coverage"].get("exported_trades", 0),
             edge["search_cohorts"], sum(c["research_candidate"] for c in edge["candidates"]),
             edge["forward"]["baseline"]["trades"], json.dumps(edge["history_coverage"], sort_keys=True))
    # These are the frozen selector's observed completed entries, not all
    # signals or unobserved market paths. Selection remains counterfactual.
    log.info("PAPER WINNER FORWARD ECONOMICS | market=%s | cutoff=%s | discovery_frozen=%s | statistics=%s | scope=verified_completed_entries | selection=COUNTERFACTUAL | execution_impact=NONE | promotion_action=NONE",
             market, edge["cutoff"], edge["discovery_frozen"],
             json.dumps(json_safe(edge["forward"]), sort_keys=True, allow_nan=False))


def emit_reconciliation(market: str) -> dict[str, Any]:
    from database import connect
    from paper_shadow_exit_challenger import active, MODEL_VERSION
    if not active():
        return {"active": False, "execution_impact": "NONE"}
    if market not in {"cash", "crypto"}:
        raise ValueError("invalid market")
    with connect() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"paper_exit_research:{market}",))
        previous = conn.execute("SELECT report FROM paper_exit_research_reports WHERE market=%s AND version=%s",
                                (market, REPORT_VERSION)).fetchone() or {}
        if not previous:
            # Older reports remain durable history. Their frozen selections
            # must be archived, rather than silently reranked after upgrading
            # the accounting contract.
            previous = conn.execute("""SELECT report FROM paper_exit_research_reports
                WHERE market=%s ORDER BY updated_at DESC,version DESC LIMIT 1""", (market,)).fetchone() or {}
        previous_report = previous.get("report") or {}
        if isinstance(previous_report, str):
            previous_report = json.loads(previous_report)
        # Full per-market FIFO history is required. An arbitrary row limit would
        # drop opening lots and manufacture reconciliation failures.
        fills = list(conn.execute("""SELECT id,trade_id,market,symbol,side,quantity,entry_price,
            exit_price,entry_time,exit_time,fees,gross_pnl,net_pnl,strategy,order_id,
            decision_timestamp,feature_snapshot,entry_signal_id,entry_decision_id,
            entry_forecast_id,entry_quote_id,broker_mode,account_environment
            FROM trade_ledger WHERE market=%s AND broker_mode='PAPER' AND account_environment='PAPER'
            AND side IN ('BUY','SELL')""", (market,)).fetchall())
        metrics = {r["trade_id"]: dict(r) for r in conn.execute(
            "SELECT trade_id,round_trip_net_pnl,regime FROM paper_regime_trade_metrics WHERE market=%s", (market,)).fetchall()}
        sells = sorted((r for r in fills if r["side"] == "SELL" and timestamp(r.get("entry_time"))),
                       key=lambda r: timestamp(r.get("exit_time")) or datetime.min.replace(tzinfo=timezone.utc))[-REPORT_DETAIL_LIMIT:]
        prices = defaultdict(list)
        if sells:
            samples = list(conn.execute("""SELECT symbol,observed_at,price FROM paper_regime_price_samples
                WHERE market=%s AND observed_at >= %s AND observed_at <= %s
                ORDER BY observed_at DESC,id DESC LIMIT 50001""",
                (market, min(timestamp(r["entry_time"]) for r in sells), datetime.now(timezone.utc))).fetchall())
            for sample in samples[:50000]:
                prices[(market, sample["symbol"])].append(dict(sample))
            signals = list(conn.execute("""SELECT market,symbol,price,details FROM signals
                WHERE market=%s AND NULLIF(created_at,'')::timestamptz >= %s
                  AND NULLIF(created_at,'')::timestamptz <= %s
                ORDER BY id DESC LIMIT 6000""", (market, min(timestamp(r["entry_time"]) for r in sells),
                                                   datetime.now(timezone.utc))).fetchall())
            for key, observations in signal_price_samples([dict(r) for r in signals], datetime.now(timezone.utc)).items():
                prices[key].extend(observations)
        else:
            samples = []
        from paper_fill_provenance import load_fill_lot_allocations
        as_of = datetime.now(timezone.utc)
        allocations = load_fill_lot_allocations(conn, market=market, as_of=as_of)
        fee_verified_ledger = attach_fill_fee_evidence([dict(r) for r in fills], [], allocations, as_of=as_of)
        report = reconcile_fifo(fee_verified_ledger, metrics, prices, as_of=as_of, require_fill_fee_evidence=True)
        from paper_winner_memory import winner_entry_memory
        report["winner_entry_memory"] = winner_entry_memory(report["closes"])
        # Reuse the verified FIFO snapshot; do not query or modify execution state.
        from paper_winner_edge_research import verified_ledger_inputs, runtime_report
        winner_rows, winner_coverage = verified_ledger_inputs(
            [dict(r) for r in fills], [], as_of=as_of, fifo_report=report)
        from paper_economic_diagnosis import diagnose_economics
        report["economic_diagnosis"] = diagnose_economics(
            winner_rows, market=market, as_of=as_of, coverage=winner_coverage)
        report["winner_edge_research"] = json_safe(runtime_report(
            winner_rows, as_of=as_of,
            previous=previous_report.get("winner_edge_research"), coverage=winner_coverage))
        report["snapshot_semantics"] = "repeatable_read"
        watermark = max((int(r["id"]) for r in fills), default=0)
        previous_watermark = previous_report.get("ledger_watermark")
        newly_observed = [r for r in report["closes"] if previous_watermark is not None and r["ledger_id"] > previous_watermark]
        new_qualified = [r for r in newly_observed if r["fifo_complete"]]
        report["ledger_watermark"] = watermark
        report["since_previous_report"] = {"baseline_available": previous_watermark is not None,
            "new_closes": len(newly_observed) if previous_watermark is not None else None,
            "qualified_net_pnl": sum(r["net_pnl"] for r in new_qualified) if new_qualified else None}
        report["price_sample_limit_reached"] = len(samples) > 50000
        report["source_query_diagnostics"] = source_query_diagnostics(conn, market, MODEL_VERSION)
        epoch = conn.execute("SELECT started_at FROM garibaldi_shadow_exit_epochs WHERE model_version=%s", (MODEL_VERSION,)).fetchone() or {}
        experiments = list(conn.execute("""SELECT * FROM garibaldi_shadow_experiments
            WHERE market=%s AND model_version=%s ORDER BY exit_time ASC""", (market, MODEL_VERSION)).fetchall())
        if timestamp(epoch.get("started_at")):
            report["chronological_oos"] = json_safe(chronological_oos_report([dict(r) for r in experiments], timestamp(epoch["started_at"])))
        # Keep one current report and a bounded detailed window per market.
        report["detail_limit"] = REPORT_DETAIL_LIMIT
        report["closes"] = report["closes"][-REPORT_DETAIL_LIMIT:]
        report["path_coverage"] = {str(minutes): {
            "detailed_closes": len(report["closes"]),
            "observed_paths": sum(r["post_exit"][str(minutes)]["status"] == "observed" for r in report["closes"]),
            "observed_endpoints": sum(r["post_exit"][str(minutes)].get("endpoint_observed") is True for r in report["closes"]),
        } for minutes in POST_EXIT_MINUTES}
        report["path_semantics"] = "Observed persisted snapshots only; continuous market coverage and fresh provider ticks are not certified."
        conn.execute("""INSERT INTO paper_exit_research_reports(market,version,report) VALUES (%s,%s,%s::jsonb)
            ON CONFLICT(market,version) DO UPDATE SET report=EXCLUDED.report,updated_at=NOW()""",
            (market, REPORT_VERSION, json.dumps(report, allow_nan=False)))
    log.info("PAPER FIFO RECONCILIATION | market=%s | closes=%s | qualified=%s | net_pnl=%s | sell_signal_losses=%s | metric_discrepancies=%s | diagnostics=%s | verdict=INSUFFICIENT_DATA | execution_impact=NONE",
             market, report["observed_closes"], report["qualified_fifo_closes"], report["net_pnl"],
             report["sell_signal_losses"], report["metric_discrepancies"], json.dumps(report["diagnostics"], sort_keys=True))
    memory = report["winner_entry_memory"]
    edge = report["winner_edge_research"]
    log.info("PAPER ECONOMIC DIAGNOSIS | market=%s | evidence=%s | execution_impact=NONE",
             market, json.dumps(json_safe(report["economic_diagnosis"]), sort_keys=True))
    emit_winner_edge_diagnostics(market, edge)
    log.info("PAPER WINNER ENTRY MEMORY | market=%s | winners=%s | losers=%s | exclusions=%s",
             market, memory["winners"], memory["losers"], json.dumps(memory["exclusions"], sort_keys=True))
    for winner in memory["records"]:
        if winner["net_pnl"] > 0:
            log.info("PAPER INDIVIDUAL WINNER | evidence=%s", json.dumps(json_safe(winner), sort_keys=True))
    log.info("SHADOW EXIT SOURCE COVERAGE | market=%s | exclusions=%s | new_since_baseline=%s | execution_impact=NONE",
             market, json.dumps(report["source_query_diagnostics"], sort_keys=True), json.dumps(report["since_previous_report"], sort_keys=True))
    return report
