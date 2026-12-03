CREATE TABLE IF NOT EXISTS telegram_offers (
    telegram_offer_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    telegram_message_id BIGINT NOT NULL,
    offer_index INT NOT NULL,
    product_name VARCHAR(500) NULL,
    price DECIMAL(10, 2) NULL,
    original_price DECIMAL(10, 2) NULL,
    retailer_name VARCHAR(100) NULL,
    product_url VARCHAR(1000) NULL,
    additional_retailer_urls JSON NOT NULL,
    original_message TEXT NOT NULL,
    message_date DATETIME NULL,
    image_available BOOLEAN NULL,
    offer_type VARCHAR(50) NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_telegram_message_offer (telegram_message_id, offer_index)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
