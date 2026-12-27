-- Optional additive extension for saving RMSE and MAPE forecast evaluation metrics.
-- Existing forecast queries and inserts remain backward-compatible without this migration.
-- Apply only once after reviewing the target schema.

ALTER TABLE price_predictions
    ADD COLUMN backtest_rmse DECIMAL(10, 2) NULL AFTER backtest_mae,
    ADD COLUMN backtest_mape_pct DECIMAL(6, 2) NULL AFTER backtest_rmse,
    ADD COLUMN baseline_rmse DECIMAL(10, 2) NULL AFTER baseline_mae,
    ADD COLUMN baseline_mape_pct DECIMAL(6, 2) NULL AFTER baseline_rmse;
