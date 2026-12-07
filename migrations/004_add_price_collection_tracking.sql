-- Additive price collection tracking migration.
-- Existing observations are retained and labeled legacy because their
-- original manual/automatic source cannot be determined from the old schema.

CREATE TABLE IF NOT EXISTS price_collection_runs (
    collection_run_id INT NOT NULL AUTO_INCREMENT,
    run_key VARCHAR(64) NOT NULL,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP NULL DEFAULT NULL,
    status ENUM('running', 'completed', 'partial', 'failed') NOT NULL DEFAULT 'running',
    PRIMARY KEY (collection_run_id),
    UNIQUE KEY uq_price_collection_runs_run_key (run_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Apply this ALTER once after confirming the columns, keys, and constraint
-- are absent from the target schema. All additions are nullable/defaulted so
-- existing observations remain intact and are labeled legacy.
ALTER TABLE price_history
    ADD COLUMN tracking_source ENUM('legacy', 'manual', 'automatic')
        NOT NULL DEFAULT 'legacy' AFTER price,
    ADD COLUMN collection_run_id INT NULL DEFAULT NULL AFTER tracking_source,
    ADD KEY idx_price_history_collection_run (collection_run_id),
    ADD UNIQUE KEY uq_price_history_run_product_store
        (collection_run_id, product_id, store_id),
    ADD CONSTRAINT fk_price_history_collection_run
        FOREIGN KEY (collection_run_id)
        REFERENCES price_collection_runs (collection_run_id);
