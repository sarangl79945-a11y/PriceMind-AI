CREATE TABLE IF NOT EXISTS telegram_offer_media (
    media_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    telegram_message_id BIGINT NOT NULL,
    telegram_grouped_id BIGINT NULL,
    album_position INT NULL,
    mime_type VARCHAR(100) NOT NULL,
    original_filename VARCHAR(255) NULL,
    image_format VARCHAR(20) NOT NULL,
    content_hash CHAR(64) NOT NULL,
    local_image_path VARCHAR(500) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_telegram_offer_media_message_hash (telegram_message_id, content_hash),
    KEY ix_telegram_offer_media_group (telegram_grouped_id, album_position),
    KEY ix_telegram_offer_media_hash (content_hash)
) ENGINE=InnoDB CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS telegram_offer_media_matches (
    match_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    media_id BIGINT NOT NULL,
    telegram_offer_id BIGINT NOT NULL,
    matching_method VARCHAR(50) NOT NULL,
    confidence_score DECIMAL(5, 4) NULL,
    review_status ENUM('pending', 'confirmed', 'rejected') NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_telegram_offer_media_match (media_id, telegram_offer_id),
    KEY ix_telegram_offer_media_match_offer (telegram_offer_id),
    CONSTRAINT fk_telegram_offer_media_match_media
        FOREIGN KEY (media_id) REFERENCES telegram_offer_media(media_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT fk_telegram_offer_media_match_offer
        FOREIGN KEY (telegram_offer_id) REFERENCES telegram_offers(telegram_offer_id)
        ON UPDATE RESTRICT ON DELETE RESTRICT
) ENGINE=InnoDB CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
