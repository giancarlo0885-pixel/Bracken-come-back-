from __future__ import annotations

from datetime import datetime, timezone
import math
import re

import pandas as pd
import streamlit as st

from database import database_ready, rows
from oracle_brain import build_learning_validation_snapshot, build_oracle_brain_snapshot
from oracle_brain_component import render_oracle_brain_component
from paper_exit_research import REPORT_VERSION
from paper_aeve_generation_controller import PROVENANCE_VERSION


def _format_research_number(value, places=3, *, prefix="", suffix=""):
    if isinstance(value, bool):
        return "Unavailable"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return "Unavailable"
    if not math.isfinite(number):
        return "Unavailable"
    return f"{prefix}{number:,.{places}f}{suffix}"


st.set_page_config(
    page_title="Oracle Brain - GARIBALDI MARKET ORACLE",
    page_icon="ORCL",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Mobile-first Brain layout; desktop columns remain unchanged.
st.markdown("""<style>
@media (max-width: 720px) {
  [data-testid="stHorizontalBlock"] {flex-wrap:wrap !important;gap:.5rem !important}
  [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {flex:1 1 min(42%,180px) !important;min-width:0 !important}
  [data-testid="stMetricLabel"] {white-space:normal !important;overflow-wrap:anywhere}
  [data-testid="stIFrame"] {max-width:100% !important}
}
</style>""", unsafe_allow_html=True)


health = database_ready(connect_timeout=5)
if not health.get("ok"):
    st.error("Oracle Brain cannot safely display evidence because PostgreSQL is unavailable.")
    st.caption(str(health.get("message") or "Database readiness check failed."))
    st.stop()

@st.cache_data(ttl=15, show_spinner=False)
def _brain_rows(query, params=()):
    if (not query.lstrip().upper().startswith(("SELECT", "WITH"))
            or re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE|MERGE|CALL)\b", query, re.I)):
        raise ValueError("Brain display queries must be read-only")
    return rows(query, params)


view = st.radio("Brain scope", ["Crypto", "All markets"], horizontal=True)
market_scope = "crypto" if view == "Crypto" else None
scope_where = " WHERE market IN ('crypto','US_CRYPTO','us_crypto')" if market_scope else ""
scope_and = " AND market IN ('crypto','US_CRYPTO','us_crypto')" if market_scope else ""
if st.button("Refresh Brain", type="primary"):
    _brain_rows.clear()
    st.rerun()

# Read-only Kelly V1 evidence. Never equate a sum of per-trade hypothetical
# fractions with actual account equity or Council realized dollars.
with st.expander("Kelly V1 — forward paper-only sizing research"):
    try:
        kelly_summary = _brain_rows("""
            SELECT generation,config_hash,COUNT(*)::int AS compared,
                   COUNT(*) FILTER (WHERE eligible)::int AS sized,
                   COUNT(DISTINCT episode_id)::int AS episodes,
                   AVG(proposed_fraction) AS avg_allocation,
                   AVG(council_net_return_pct) AS avg_council_return_pct,
                   SUM(shadow_return_on_equity_pct) AS hypothetical_sum_return_pct,
                   SUM(fixed10_return_on_equity_pct) AS matched_fixed10_sum_return_pct,
                   COUNT(*) FILTER (WHERE NOT eligible AND council_net_pnl>0)::int AS abstained_winners
            FROM paper_kelly_shadow_results
            WHERE version='kelly-v1-forward-council-benchmark'
            GROUP BY generation,config_hash ORDER BY generation DESC
        """)
        kelly_recent = _brain_rows("""
            SELECT trade_id,regime,entry_time,prior_trades,prior_episodes,
                   eligible,reason,proposed_fraction,council_net_return_pct,
                   shadow_return_on_equity_pct,fixed10_return_on_equity_pct
            FROM paper_kelly_shadow_results
            WHERE version='kelly-v1-forward-council-benchmark'
            ORDER BY exit_time DESC LIMIT 30
        """)
    except Exception:
        kelly_summary,kelly_recent = [],[]
    if not kelly_summary:
        st.caption("No completed Kelly research observations yet. The isolated shadow epoch records only future Council entries that subsequently close with exact-lot attribution.")
    else:
        st.dataframe(pd.DataFrame(kelly_summary), width="stretch", hide_index=True)
        st.caption("Council return = verified net return on each entry notional. Kelly hypothetical = Council return multiplied by Kelly's proposed equity fraction. The fixed-10% reference uses the same Council outcomes, scaled to a hypothetical 10% equity allocation per entry. Summed hypothetical percentages do not represent independently executed fills, compounded portfolio performance, or profit proof. Episode confidence assumes independent UTC days and has not been calibrated out of sample.")
        if kelly_recent:
            st.dataframe(pd.DataFrame(kelly_recent),width="stretch",hide_index=True)

snapshot = build_oracle_brain_snapshot(_brain_rows, market_scope=market_scope)

brief_receipt = snapshot["market_brief_receipt"]
if brief_receipt["status"] == "learned":
    st.success(
        "Monday Market Intelligence received and learned: "
        f"brief {brief_receipt['brief_id']} · "
        f"{brief_receipt['sources_learned']}/{brief_receipt['sources_expected']} source records in Brain · "
        "execution authority NONE"
    )
elif brief_receipt["status"] in {"awaiting_brain_sync", "partially_learned"}:
    st.info(
        "Monday Market Intelligence received and awaiting the next Brain sync: "
        f"brief {brief_receipt['brief_id']} · "
        f"{brief_receipt['sources_learned']}/{brief_receipt['sources_expected']} source records learned · "
        "execution authority NONE"
    )

with st.expander("Paper fill reconciliation"):
    try:
        reconciliation_rows = _brain_rows(f"SELECT market,updated_at,report FROM paper_exit_research_reports WHERE version=%s{scope_and} ORDER BY market", (REPORT_VERSION,))
    except Exception:
        reconciliation_rows = []
    if not reconciliation_rows:
        st.caption("Reconciliation evidence is not available yet.")
    for item in reconciliation_rows:
        report = item.get("report")
        if not isinstance(report, dict):
            continue
        st.write(f"**{str(item.get('market') or '').upper()}** · updated {item.get('updated_at')}")
        left, center, right = st.columns(3)
        left.metric("Reconciled FIFO closes", report.get("qualified_fifo_closes", 0))
        center.metric("Reconciled net P&L", _format_research_number(report.get('net_pnl'), 2, prefix="$"))
        right.metric("Cost-metric discrepancies", report.get("metric_discrepancies", 0))
        st.caption("Persisted paper prices and explicit fees. Missing observations remain unavailable. These totals do not certify a profitable model or premature exits.")
        economics = report.get("economic_diagnosis") or {}
        if economics:
            st.write("**Post-cost economic diagnosis**")
            st.caption(str(economics.get("status", "UNAVAILABLE")))
            accounting = economics.get("accounting") or {}
            gross, fees, net = st.columns(3)
            gross.metric("Fill P&L before explicit fees", _format_research_number(accounting.get("gross_fill_price_pnl"), 2, prefix="$"))
            fees.metric("Explicit paper fees", _format_research_number(accounting.get("explicit_fees"), 2, prefix="$"))
            net.metric("Completed-lot net P&L", _format_research_number(accounting.get("net_pnl"), 2, prefix="$"))
            st.caption("Only fully closed, accounting-qualified entry lots with original cohort evidence. Fill prices already include simulated spread/slippage. This report does not establish why an entry or exit failed.")
            st.latex(r"\mathbb{E}[R_{net}] = p_w\,\overline{R}_w - p_l\,|\overline{R}_l|")
            st.caption("Observed winning and losing frequencies, including flat outcomes in the denominator; not forecast probabilities or an order rule.")
            st.json(economics)
        else:
            st.caption("Post-cost economic diagnosis has not been produced by the worker yet.")
        frozen_research = report.get("winner_edge_research") or {}
        if frozen_research:
            st.write("**Frozen forward strategy test**")
            st.caption("Compare the frozen selection with all observed completed entries, including avoided losses and rejected winners. Unexecuted opportunities are not inferred.")
            st.json({"cutoff": frozen_research.get("cutoff"),
                     "discovery_frozen": frozen_research.get("discovery_frozen"),
                     "forward": frozen_research.get("forward"),
                     "research_blocker": frozen_research.get("research_blocker"),
                     "promotion_action": frozen_research.get("promotion_action")})
        if report.get("cohorts"):
            st.dataframe(pd.DataFrame(report["cohorts"]), width="stretch", hide_index=True)
        memory = report.get("winner_entry_memory") or {}
        st.caption(f"Observed entry evidence: {memory.get('winners', 0)} complete winning BUY lots and {memory.get('losers', 0)} losing lots with verified costs and original entry features.")
        winners = [r for r in memory.get("records", []) if r.get("net_pnl", 0) > 0]
        if winners:
            st.json(winners)
        st.json({"winner_feature_exclusions": memory.get("exclusions"), "source_coverage": report.get("source_query_diagnostics"),
                 "fifo_exclusions": report.get("diagnostics"),
                 "post_exit_path_coverage": report.get("path_coverage"),
                 "since_previous_report": report.get("since_previous_report"),
                 "chronological_validation": report.get("chronological_oos"),
                 "premature_exit_verdict": report.get("premature_exit_verdict")})

# Authoritative AEVE research-generation progress. Count only generation-isolated
# outcomes produced by the AEVE evaluator; Council approvals/signals are not trades.
try:
    aeve_rows = _brain_rows("""
        SELECT g.generation,g.started_at,g.config_hash,g.status,
               COUNT(o.id)::int AS observed_outcomes,
               COUNT(o.id) FILTER (WHERE o.entry_evidence_complete AND o.would_trade AND o.provenance_version = %s)::int AS accepted_trades,
               COUNT(o.id) FILTER (
                   WHERE o.entry_evidence_complete AND o.provenance_version = %s
                     AND o.config_hash = g.config_hash
               )::int AS verified_trades,
               COUNT(o.id) FILTER (
                   WHERE o.entry_evidence_complete AND o.would_trade AND o.net_pnl > 0
                     AND o.provenance_version = %s AND o.config_hash = g.config_hash
               )::int AS winners,
               COUNT(o.id) FILTER (
                   WHERE o.entry_evidence_complete AND o.would_trade AND o.net_pnl <= 0
                     AND o.provenance_version = %s AND o.config_hash = g.config_hash
               )::int AS non_winners,
               SUM(o.net_pnl) FILTER (
                   WHERE o.entry_evidence_complete AND o.would_trade AND o.provenance_version = %s
                     AND o.config_hash = g.config_hash
               )::double precision AS net_pnl
        FROM paper_aeve_generations g
        LEFT JOIN paper_aeve_generation_outcomes o
          ON o.generation=g.generation AND o.config_hash=g.config_hash
        WHERE g.status='ACTIVE'
        GROUP BY g.generation,g.started_at,g.config_hash,g.status
        ORDER BY g.generation DESC LIMIT 1
    """, (PROVENANCE_VERSION,) * 5)
except Exception:
    aeve_rows = []

if aeve_rows:
    aeve = aeve_rows[0]
    completed = int(aeve.get("verified_trades") or 0)
    accepted = int(aeve.get("accepted_trades") or 0)
    target = 1000
    st.subheader("AEVE Generation Progress")
    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Generation", int(aeve.get("generation") or 1))
    p2.metric("Verified outcomes", f"{completed:,} / {target:,}")
    p3.metric("Remaining", f"{max(0, target-completed):,}")
    p4.metric("Accepted shadow P&L", _format_research_number(aeve.get('net_pnl'), 2, prefix="$"))
    st.progress(min(1.0, completed / target))
    st.caption(
        f"Forward crypto outcomes only · provenance v{PROVENANCE_VERSION} · active config hash matched · complete entry evidence {completed:,} · accepted by AEVE {accepted:,} · "
        f"winners {int(aeve.get('winners') or 0):,} · "
        f"non-winners {int(aeve.get('non_winners') or 0):,}. "
        "Incomplete, legacy, or incompatible outcomes remain auditable but do not increment the 1,000-outcome window."
    )
else:
    st.warning("AEVE generation progress is unavailable; no active generation-isolated outcome row was returned.")

# Research diagnostics: expose the economics behind the counter, not merely volume.
try:
    aeve_diag = _brain_rows("""
        SELECT COUNT(*) FILTER (WHERE would_trade)::int AS trades,
               AVG(net_pnl) FILTER (WHERE would_trade) AS expectancy,
               CASE WHEN ABS(SUM(CASE WHEN would_trade AND net_pnl<0 THEN net_pnl ELSE 0 END)) > 0
                    THEN SUM(CASE WHEN would_trade AND net_pnl>0 THEN net_pnl ELSE 0 END)
                         / ABS(SUM(CASE WHEN would_trade AND net_pnl<0 THEN net_pnl ELSE 0 END))
                    ELSE NULL END AS profit_factor,
               AVG(mfe_pct) FILTER (WHERE would_trade AND excursion_sample_count>0) AS avg_mfe_pct,
               AVG(mae_pct) FILTER (WHERE would_trade AND excursion_sample_count>0) AS avg_mae_pct,
               AVG(cost_pct) FILTER (WHERE would_trade) AS avg_cost_pct
        FROM paper_aeve_generation_outcomes o
        JOIN paper_aeve_generations g
          ON g.generation=o.generation AND g.config_hash=o.config_hash
        WHERE g.status='ACTIVE' AND o.provenance_version=%s AND o.entry_evidence_complete
    """, (PROVENANCE_VERSION,))
except Exception:
    aeve_diag = []
if aeve_diag:
    d = aeve_diag[0]
    st.caption(
        "Generation economics · accepted shadow · "
        f"expectancy {_format_research_number(d.get('expectancy'), 6)} · "
        f"PF {_format_research_number(d.get('profit_factor'))} · "
        f"avg MFE {_format_research_number(d.get('avg_mfe_pct'), suffix='%')} · "
        f"avg MAE {_format_research_number(d.get('avg_mae_pct'), suffix='%')} · "
        f"avg measured cost {_format_research_number(d.get('avg_cost_pct'), 4, suffix='%')}"
    )

# Lifecycle reconciliation makes the difference between a decision and a completed trade explicit.
try:
    lifecycle = _brain_rows(f"""
        SELECT COUNT(*)::int AS closed_trades,
               COUNT(*) FILTER (WHERE m.entry_time IS NOT NULL AND m.exit_time IS NOT NULL)::int AS complete_lifecycle,
               COUNT(*) FILTER (WHERE t.entry_signal_id IS NOT NULL AND t.feature_snapshot IS NOT NULL)::int AS exact_entry_provenance
        FROM paper_regime_trade_metrics m
        LEFT JOIN trade_ledger t ON t.trade_id=m.trade_id
        WHERE m.strategy='oracle_council_v3'{" AND m.market IN ('crypto','US_CRYPTO','us_crypto')" if market_scope else ""}
    """)
except Exception:
    lifecycle = []
if lifecycle:
    life = lifecycle[0]
    st.subheader("Paper Trade Lifecycle")
    q1, q2, q3 = st.columns(3)
    q1.metric("Closed Council trades", int(life.get("closed_trades") or 0))
    q2.metric("Complete entry → exit", int(life.get("complete_lifecycle") or 0))
    q3.metric("Exact entry provenance", int(life.get("exact_entry_provenance") or 0))
    st.caption("Signals and approvals are not counted as completed trades. Closed lifecycle evidence is the source of truth.")

# Unified research cockpit: evidence throughput, knowledge use, source health and control comparison.
try:
    cockpit = _brain_rows("""
        WITH active AS (
          SELECT g.generation,g.config_hash,GREATEST(g.started_at,p.started_at) AS started_at
          FROM paper_aeve_generations g
          JOIN paper_aeve_provenance_epochs p ON p.provenance_version=%s
          WHERE g.status='ACTIVE' ORDER BY g.generation DESC LIMIT 1
        )
        SELECT
          a.generation,a.config_hash,a.started_at,
          COUNT(o.id) FILTER (WHERE o.entry_evidence_complete AND o.provenance_version=%s)::int AS aeve_trades,
          COUNT(o.id) FILTER (WHERE o.entry_evidence_complete AND o.would_trade AND o.provenance_version=%s)::int AS accepted_outcomes,
          COUNT(o.id) FILTER (WHERE o.provenance_version<%s)::int AS legacy_provenance
        FROM active a LEFT JOIN paper_aeve_generation_outcomes o
          ON o.generation=a.generation AND o.config_hash=a.config_hash
        GROUP BY a.generation,a.config_hash,a.started_at
    """, (PROVENANCE_VERSION,) * 4)
except Exception:
    cockpit=[]
if cockpit:
    cp=cockpit[0]
    st.subheader("Oracle Research Cockpit")
    completed=int(cp.get("aeve_trades") or 0)
    elapsed=max(0.001,(datetime.now(timezone.utc)-cp["started_at"]).total_seconds()/3600.0) if cp.get("started_at") else 0.0
    tph=completed/elapsed if elapsed else 0.0
    c1,c2,c3,c4=st.columns(4)
    c1.metric("Verified AEVE", f"{completed:,} / 1,000")
    c2.metric("Learning velocity", f"{tph:.2f}/hr")
    c3.metric(f"Provenance v{PROVENANCE_VERSION}", completed)
    c4.metric("Accepted by AEVE", int(cp.get("accepted_outcomes") or 0))
    st.caption(f"The authoritative generation counter uses complete forward crypto entry evidence under provenance v{PROVENANCE_VERSION} and the active config hash. Shadow acceptance is separate; rejected valid outcomes still teach the next generation.")

try:
    source_health=_brain_rows("""
        SELECT provider,
               COUNT(*)::int AS observations,
               COUNT(*) FILTER (WHERE status='active')::int AS active,
               COUNT(*) FILTER (WHERE status='stale')::int AS stale,
               AVG(freshness_score) AS freshness,
               AVG(confidence) AS confidence
        FROM oracle_brain_sources
        GROUP BY provider ORDER BY observations DESC LIMIT 12
    """)
except Exception:
    source_health=[]
if source_health:
    st.subheader("Intelligence Data Lineage & Health")
    st.dataframe(source_health, width="stretch", hide_index=True)
    st.caption("Provider → freshness → confidence is visible. Stale evidence remains research evidence and is not silently treated as current.")

# Learning + validation cockpit (research-only).
try:
    validation_snapshot = build_learning_validation_snapshot(_brain_rows, market_scope=market_scope)
    lv = _brain_rows("""SELECT
      (SELECT COUNT(*)::int FROM oracle_counterfactual_outcomes) counterfactuals,
      (SELECT COUNT(*)::int FROM oracle_counterfactual_outcomes WHERE outcome_class='avoided_loss' AND observation_version='bounded_signal_price_proxy_v1') avoided_losses,
      (SELECT COUNT(*)::int FROM oracle_counterfactual_outcomes WHERE outcome_class='missed_winner' AND observation_version='bounded_signal_price_proxy_v1') counterfactual_missed_opportunities,
      (SELECT COUNT(*)::int FROM oracle_decision_replays) decision_replays,
      (SELECT COUNT(*)::int FROM oracle_challenger_validation WHERE state='shadow'
        AND evidence->>'accounting_version'='exact_round_trip_v1'
        AND evidence->>'cost_provenance'='exact_lot' AND evidence->>'canonical_graph_validation'='verified_fill_lot_entry_v1') shadow_challengers
    """)
    if lv:
        lv[0] = {**lv[0], **validation_snapshot}
    failure_rows=_brain_rows("""SELECT failure_class,COUNT(*)::int samples FROM oracle_failure_taxonomy GROUP BY failure_class ORDER BY samples DESC""")
    challenger_rows=_brain_rows(f"""SELECT candidate_key,market,samples,expectancy,profit_factor,max_drawdown,state,updated_at FROM oracle_challenger_validation
        WHERE evidence->>'accounting_version'='exact_round_trip_v1'
          AND evidence->>'cost_provenance'='exact_lot' AND evidence->>'canonical_graph_validation'='verified_fill_lot_entry_v1'{scope_and}
        ORDER BY state DESC,samples DESC LIMIT 30""")
    setup_rows=validation_snapshot["setups"][:30]
except Exception:
    lv,failure_rows,challenger_rows,setup_rows=[],[],[],[]

if lv:
    v=lv[0]
    st.subheader("Shared learning & validation")
    st.caption("Research activity totals are retained separately. Setup, calibration and qualification metrics require complete round-trip cost evidence; legacy rollups remain observational and unavailable for profitability claims.")
    c1,c2,c3,c4=st.columns(4)
    c1.metric("Decision replays",int(v.get("decision_replays") or 0))
    c2.metric("Bounded gross price-down observations",int(v.get("avoided_losses") or 0))
    c3.metric("Bounded gross price-up observations",int(v.get("counterfactual_missed_opportunities") or 0))
    c4.metric("Shadow challengers",int(v.get("shadow_challengers") or 0))
    c5,c6,c7,c8=st.columns(4)
    c5.metric("Counterfactuals",int(v.get("counterfactuals") or 0))
    c6.metric("Setup cohorts",int(v.get("setup_cohorts") or 0))
    c7.metric("Negative cohorts",int(v.get("negative_cohorts") or 0))
    err=v.get("calibration_error"); c8.metric("Calibration error","n/a" if err is None else f"{float(err):.3f}")
    st.caption("The total retains legacy rows; directional counts require bounded signal-time observations. They are simulated research evidence, not executed trades or verified post-cost profit, and never contribute ranking authority. Execution authority: NONE.")
    with st.expander("Setup-specific learning"):
        st.dataframe(pd.DataFrame(setup_rows),width="stretch",hide_index=True)
    with st.expander("Failure taxonomy"):
        st.dataframe(pd.DataFrame(failure_rows),width="stretch",hide_index=True)
        st.caption("Retained observational classifications may predate complete round-trip accounting.")
    with st.expander("Walk-forward challengers"):
        st.dataframe(pd.DataFrame(challenger_rows),width="stretch",hide_index=True)

summary = snapshot["summary"]
growth = snapshot["growth"]
safety = snapshot["safety"]

st.title("Oracle Brain")
activity = snapshot["learning_activity"]
st.caption(
    f"Brain growth: {growth['knowledge_units']:,} retained evidence units · "
    f"{growth['relationships']:,} learned relationships · "
    f"learning state {activity['status']} · last sync {activity['last_sync_at'] or 'not recorded'}"
)

a1, a2, a3, a4, a5 = st.columns(5)
a1.metric("Brain state", activity["status"])
a2.metric("New sources", activity["new_sources"])
a3.metric("Revised sources", activity["revised_sources"])
a4.metric("New exact outcomes", activity["new_exact_episodes"])
a5.metric("Lessons updated", activity["lessons_updated"])

if activity["status"] == "LEARNING":
    st.success(
        f"Oracle Brain learned from {activity['learned_this_cycle']} new or revised evidence item(s) "
        "in its latest completed learning cycle."
    )
elif activity["status"] == "SYNCED — NO NEW EVIDENCE":
    st.info("Oracle Brain completed its latest sync successfully, but no new/revised evidence was available to learn.")
elif activity["status"] == "STALE":
    st.warning("Oracle Brain learning sync is stale. The visualization will stay dim until a fresh learning cycle completes.")
else:
    st.warning("Oracle Brain has not recorded a completed learning sync yet.")

# Evidence-driven anatomical neural field. Raw generated HTML runs in Streamlit's supported iframe.
st.iframe(
    render_oracle_brain_component(snapshot),
    height=700,
)
st.caption(
    "The brain shape is a visualization of persisted research memory. "
    "Learning status comes from completed Oracle Brain sync records; execution authority: NONE."
)

retention = snapshot["retention_health"]
st.subheader("Brain retention health")
rh1, rh2, rh3, rh4 = st.columns(4)
rh1.metric("Persistent entries", retention["entries"]["count"])
rh2.metric("Retained sources", retention["sources"]["count"])
rh3.metric("Entry-linked episodes retained", retention["episodes"]["count"])
rh4.metric("Learning pipelines", retention["learning_pipelines"])
st.caption(
    f"Store: {retention['persistent_store']} · Last learning sync: "
    f"{retention['last_sync_at'] or 'not recorded'} · "
    f"Oldest retained knowledge: {retention['entries']['oldest'] or 'not recorded'} · "
    "Read-only; execution authority: NONE."
)

c1, c2, c3, c4 = st.columns(4)
c1.metric("Active knowledge entries", summary["active_entries"])
c2.metric("Exact trade episodes", summary["exact_episodes"])
c3.metric("Knowledge sources", summary["knowledge_sources"])
c4.metric("Concept links", summary["concept_links"])

l1, l2, l3, l4 = st.columns(4)
l1.metric("Research topics", summary["research_topics"])
l2.metric("Open contradictions", summary["active_contradictions"])
l3.metric("High-confidence links", summary["high_confidence_links"])
l4.metric("Stale sources", summary["stale_sources"])

if safety["safe_research_boundary"]:
    st.success(
        f"Research boundary intact: execution_mode={safety['execution_mode']}, "
        "broker submission disabled, live trading disarmed."
    )
else:
    st.error(
        "Research boundary is not fully isolated. "
        f"execution_mode={safety['execution_mode']}, "
        f"broker_submission={safety['broker_submission_enabled']}, "
        f"live_armed={safety['live_trading_armed']}."
    )

st.subheader("Permanent doctrine")
for item in snapshot["doctrine"]:
    with st.expander(item["title"]):
        st.write(item["body"])

if snapshot["derived_lessons"]:
    st.subheader("Evidence-derived lessons")
    for lesson in snapshot["derived_lessons"]:
        if lesson["level"] == "warning":
            st.warning(f"**{lesson['title']}** — {lesson['body']}")
        else:
            st.info(f"**{lesson['title']}** — {lesson['body']}")

st.subheader("Learning system")
st.caption(
    "Orange nodes are acquired source facts, green/red nodes are exact-provenance outcome episodes, "
    "purple nodes are durable lessons, and blue nodes are regime evidence. None has execution authority."
)

if snapshot["research_queue"]:
    st.markdown("**Research queue**")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Topic": item["topic"],
                    "Market": item["market"],
                    "Priority": item["priority"],
                    "Reason": item["reason"],
                    "Updated": item["updated_at"],
                }
                for item in snapshot["research_queue"]
            ]
        ),
        width="stretch",
        hide_index=True,
    )

if snapshot["contradictions"]:
    st.markdown("**Active contradictions**")
    for item in snapshot["contradictions"]:
        st.warning(
            f"{item['subject_key']}: {item.get('prior_polarity') or 'unknown'} → "
            f"{item.get('current_polarity') or 'unknown'} — {item['reason']}"
        )

with st.expander("Recent acquired knowledge sources"):
    if snapshot["sources"]:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Provider": item["provider"],
                        "Category": item["category"],
                        "Symbol": item["symbol"],
                        "Title": item["title"],
                        "Quality": item["source_quality"],
                        "Freshness": item["freshness_score"],
                        "Confidence": item["confidence"],
                        "Verification": item.get("verification_status", "reported"),
                        "Ranking eligible": item.get("ranking_eligible", False),
                        "Source": item.get("source_ref"),
                        "Status": item["status"],
                    }
                    for item in snapshot["sources"]
                ]
            ),
            width="stretch",
            hide_index=True,
        )
    else:
        st.info("No acquired source facts are available yet.")

with st.expander("Recent exact-provenance episodes"):
    if snapshot["episodes"]:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Market": item["market"],
                        "Symbol": item["symbol"],
                        "Strategy": item["strategy"],
                        "Regime": item["regime"],
                        "Net P&L": item["net_pnl"],
                        "MFE %": item["mfe_pct"],
                        "MAE %": item["mae_pct"],
                        "Confidence": item["confidence"],
                        "Exit": item["exit_time"],
                    }
                    for item in snapshot["episodes"]
                ]
            ),
            width="stretch",
            hide_index=True,
        )
    else:
        st.info("No exact-provenance outcome episodes are available yet.")

with st.expander("Strongest concept relationships"):
    if snapshot["concept_links"]:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "From": item["source_key"],
                        "Relation": item["relation"],
                        "To": item["target_key"],
                        "Evidence": item["evidence_count"],
                        "Confidence": item["confidence"],
                        "Weight": item["weight"],
                    }
                    for item in snapshot["concept_links"][:50]
                ]
            ),
            width="stretch",
            hide_index=True,
        )
    else:
        st.info("Concept links will appear as the learner observes repeated relationships.")

st.subheader("Persistent knowledge ledger")
entries = snapshot["entries"]
if entries:
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Category": item["category"],
                    "Key": item["brain_key"],
                    "Title": item["title"],
                    "Confidence": item["confidence"],
                    "Evidence": item["evidence_ref"],
                    "Execution impact": item["execution_impact"],
                    "Created": item["created_at"],
                }
                for item in entries
            ]
        ),
        width="stretch",
        hide_index=True,
    )
else:
    st.info("No active Oracle Brain entries are available yet.")

st.subheader("Regime economics evidence")
regimes = snapshot["regime_economics"]
if regimes:
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Strategy": item["strategy"],
                    "Regime": item["regime"],
                    "Samples": item["samples"],
                    "Net P&L": item["net_pnl"],
                    "Fees": item["fees"],
                    "Expectancy": item["expectancy"],
                    "Avg MFE %": item["avg_mfe_pct"],
                    "Avg MAE %": item["avg_mae_pct"],
                    "State": item["evidence_state"],
                }
                for item in regimes
            ]
        ),
        width="stretch",
        hide_index=True,
    )
else:
    st.info("No regime economics rows are available.")

st.subheader("Worker context")
if snapshot["workers"]:
    st.dataframe(pd.DataFrame(snapshot["workers"]), width="stretch", hide_index=True)
else:
    st.info("Worker heartbeat data is unavailable.")

with st.expander("Brain safety boundary"):
    st.markdown(
        """
- The dashboard performs SELECT-only evidence reads.
- The learning worker runs asynchronously after scans and does not participate in order approval.
- Durable sources, episodes, links, contradictions, and Brain ledger entries enforce execution impact NONE.
- Exact trade provenance is required before an outcome becomes a durable episode.
- Brain knowledge cannot arm live trading, submit orders, size positions, or bypass Council/risk/capacity gates.
"""
    )
