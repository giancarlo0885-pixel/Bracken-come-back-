-- Prospective diagnostic observation provenance only. Never backfill history
-- with guessed signal IDs or timestamps; legacy data remain visible.
ALTER TABLE oracle_counterfactual_outcomes
    ADD COLUMN IF NOT EXISTS observation_version TEXT,
    ADD COLUMN IF NOT EXISTS entry_source_signal_id BIGINT,
    ADD COLUMN IF NOT EXISTS entry_observed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS horizon_observed_at TIMESTAMPTZ;
