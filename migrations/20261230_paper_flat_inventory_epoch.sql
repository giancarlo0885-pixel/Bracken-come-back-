-- Forward-only accounting boundary; historical fills stay NULL/unverified.
ALTER TABLE paper_fills ADD COLUMN IF NOT EXISTS inventory_was_flat BOOLEAN
    CHECK (inventory_was_flat IS NULL OR (inventory_was_flat IS TRUE AND side='BUY'));
