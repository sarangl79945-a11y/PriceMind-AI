-- Additive extension for retailer-specific, backtested forecast snapshots.
-- Existing product-level predictions remain untouched and have NULL horizon/store.
-- Apply once after reviewing the target schema; do not run automatically at app startup.

ALTER TABLE price_predictions
    ADD COLUMN store_id INT NULL AFTER product_id,
    ADD COLUMN horizon_days SMALLINT UNSIGNED NULL AFTER store_id,
    ADD COLUMN forecast_origin_date DATE NULL AFTER horizon_days,
    ADD COLUMN lower_bound DECIMAL(10, 2) NULL AFTER prediction_date,
    ADD COLUMN upper_bound DECIMAL(10, 2) NULL AFTER lower_bound,
    ADD COLUMN prediction_interval_level DECIMAL(5, 2) NULL AFTER upper_bound,
    ADD COLUMN training_observation_count INT UNSIGNED NULL AFTER model_name,
    ADD COLUMN backtest_mae DECIMAL(10, 2) NULL AFTER training_observation_count,
    ADD COLUMN baseline_model_name VARCHAR(100) NULL AFTER backtest_mae,
    ADD COLUMN baseline_mae DECIMAL(10, 2) NULL AFTER baseline_model_name,
    ADD COLUMN backtest_origin_count SMALLINT UNSIGNED NULL AFTER baseline_mae,
    ADD KEY idx_price_predictions_product_store_date
        (product_id, store_id, prediction_date),
    ADD UNIQUE KEY uq_price_predictions_product_store_horizon_origin
        (product_id, store_id, horizon_days, forecast_origin_date, model_name),
    ADD CONSTRAINT fk_price_predictions_store
        FOREIGN KEY (store_id) REFERENCES stores (store_id),
    ADD CONSTRAINT chk_price_predictions_horizon
        CHECK (horizon_days IS NULL OR horizon_days IN (7, 30)),
    ADD CONSTRAINT chk_price_predictions_interval
        CHECK (prediction_interval_level IS NULL OR
               (prediction_interval_level > 0 AND prediction_interval_level < 100)),
    ADD CONSTRAINT chk_price_predictions_bounds
        CHECK (lower_bound IS NULL OR upper_bound IS NULL OR lower_bound <= upper_bound);
