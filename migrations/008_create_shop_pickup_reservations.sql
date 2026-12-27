-- Future pickup-reservation storage; no reservation routes or payments are implemented.
-- Apply only after migration 007 and after reviewing the target schema.

CREATE TABLE IF NOT EXISTS shop_pickup_reservations (
    reservation_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    customer_user_id INT NOT NULL,
    inventory_id BIGINT UNSIGNED NOT NULL,
    quantity INT UNSIGNED NOT NULL DEFAULT 1,
    status ENUM('pending', 'confirmed', 'rejected', 'cancelled')
        NOT NULL DEFAULT 'pending',
    customer_note VARCHAR(500) NULL,
    shop_owner_response VARCHAR(500) NULL,
    requested_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    responded_at TIMESTAMP NULL,
    PRIMARY KEY (reservation_id),
    KEY idx_shop_reservations_customer (customer_user_id, status, requested_at),
    KEY idx_shop_reservations_inventory (inventory_id, status, requested_at),
    CONSTRAINT fk_shop_reservations_customer
        FOREIGN KEY (customer_user_id) REFERENCES users (user_id)
        ON DELETE CASCADE,
    CONSTRAINT fk_shop_reservations_inventory
        FOREIGN KEY (inventory_id) REFERENCES local_shop_inventory (inventory_id)
        ON DELETE CASCADE,
    CONSTRAINT chk_shop_reservations_quantity CHECK (quantity > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
