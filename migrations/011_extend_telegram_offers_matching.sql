-- Backward-compatible extension for LootScanner offer matching and review
ALTER TABLE telegram_offers
    ADD COLUMN IF NOT EXISTS channel_identity VARCHAR(100) NOT NULL DEFAULT '@lootscanner' AFTER telegram_message_id,
    ADD COLUMN IF NOT EXISTS model_variant VARCHAR(255) NULL AFTER product_name,
    ADD COLUMN IF NOT EXISTS discount_percentage DECIMAL(5, 2) NULL AFTER original_price,
    ADD COLUMN IF NOT EXISTS matched_product_id INT NULL AFTER offer_type,
    ADD COLUMN IF NOT EXISTS match_confidence DECIMAL(4, 3) NULL AFTER matched_product_id,
    ADD COLUMN IF NOT EXISTS match_status ENUM('matched', 'review', 'unmatched') NOT NULL DEFAULT 'unmatched' AFTER match_confidence;

CREATE INDEX IF NOT EXISTS idx_telegram_offers_channel_msg
    ON telegram_offers (channel_identity, telegram_message_id, offer_index);

CREATE INDEX IF NOT EXISTS idx_telegram_offers_match_status
    ON telegram_offers (match_status, matched_product_id);

ALTER TABLE price_history
    MODIFY COLUMN tracking_source ENUM('legacy', 'manual', 'automatic', 'telegram_offer')
        NOT NULL DEFAULT 'legacy';

CREATE TABLE IF NOT EXISTS telegram_ingestion_checkpoints (
    channel_identity VARCHAR(100) PRIMARY KEY,
    last_message_id BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
