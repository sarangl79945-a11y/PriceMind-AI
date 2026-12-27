-- Migration 013: Add 15-day forecast horizon support
-- MySQL 9.7.1 compatible
-- Preserves NULL, 7-day and 30-day behavior.

ALTER TABLE `price_predictions`
    DROP CONSTRAINT `chk_price_predictions_horizon`,
    ADD CONSTRAINT `chk_price_predictions_horizon`
        CHECK (`horizon_days` IS NULL OR `horizon_days` IN (7, 15, 30));