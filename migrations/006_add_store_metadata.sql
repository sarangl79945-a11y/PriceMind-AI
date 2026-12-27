-- One-time SQL definition for store metadata.
-- For existing databases, use migrate_store_metadata.py to inspect the current
-- schema and add only missing columns. This unconditional ALTER is not safe to
-- rerun directly when any of these columns already exist.
ALTER TABLE stores
    ADD COLUMN store_type VARCHAR(50) NULL,
    ADD COLUMN supported_categories TEXT NULL,
    ADD COLUMN store_status ENUM('Active','Planned','Temporarily unavailable','Disabled') NOT NULL DEFAULT 'Planned',
    ADD COLUMN price_data_source VARCHAR(100) NULL,
    ADD COLUMN last_price_update DATETIME NULL,
    ADD COLUMN data_availability ENUM('Available','Unavailable') NOT NULL DEFAULT 'Unavailable';
