-- Add nullable original/MRP prices to historical observations.
-- Existing observations remain valid and receive NULL original_price.
-- Apply only once after reviewing the target schema.
-- This migration does not backfill or calculate discounts.

ALTER TABLE price_history
    ADD COLUMN original_price DECIMAL(10, 2) NULL AFTER price;
