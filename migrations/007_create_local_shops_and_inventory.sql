-- Local Quick Buy shops and inventory.
-- Apply only after reviewing the target schema; this file is never run by the app.

CREATE TABLE IF NOT EXISTS local_shops (
    shop_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    owner_user_id INT NOT NULL,
    shop_name VARCHAR(150) NOT NULL,
    address_line VARCHAR(255) NOT NULL,
    area VARCHAR(120) NULL,
    city VARCHAR(120) NOT NULL,
    state VARCHAR(100) NULL,
    postal_code VARCHAR(20) NOT NULL,
    contact_phone VARCHAR(30) NOT NULL,
    contact_email VARCHAR(150) NULL,
    latitude DECIMAL(9, 6) NULL,
    longitude DECIMAL(9, 6) NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (shop_id),
    UNIQUE KEY uq_local_shops_owner (owner_user_id),
    KEY idx_local_shops_city_postal (city, postal_code),
    KEY idx_local_shops_active_city (is_active, city),
    CONSTRAINT fk_local_shops_owner
        FOREIGN KEY (owner_user_id) REFERENCES users (user_id)
        ON DELETE CASCADE,
    CONSTRAINT chk_local_shops_coordinate_pair
        CHECK ((latitude IS NULL AND longitude IS NULL)
            OR (latitude IS NOT NULL AND longitude IS NOT NULL)),
    CONSTRAINT chk_local_shops_latitude
        CHECK (latitude IS NULL OR latitude BETWEEN -90 AND 90),
    CONSTRAINT chk_local_shops_longitude
        CHECK (longitude IS NULL OR longitude BETWEEN -180 AND 180)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS local_shop_inventory (
    inventory_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    shop_id BIGINT UNSIGNED NOT NULL,
    product_id INT NOT NULL,
    local_price DECIMAL(10, 2) NOT NULL,
    stock_quantity INT UNSIGNED NULL,
    stock_status ENUM('in_stock', 'out_of_stock', 'unknown')
        NOT NULL DEFAULT 'unknown',
    stock_verified_at DATETIME NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (inventory_id),
    UNIQUE KEY uq_local_shop_inventory_product (shop_id, product_id),
    KEY idx_local_shop_inventory_product (product_id, shop_id),
    CONSTRAINT fk_local_shop_inventory_shop
        FOREIGN KEY (shop_id) REFERENCES local_shops (shop_id)
        ON DELETE CASCADE,
    CONSTRAINT fk_local_shop_inventory_product
        FOREIGN KEY (product_id) REFERENCES products (product_id)
        ON DELETE CASCADE,
    CONSTRAINT chk_local_shop_inventory_price CHECK (local_price > 0),
    CONSTRAINT chk_local_shop_inventory_stock
        CHECK (
            (stock_status = 'unknown' AND stock_quantity IS NULL)
            OR (stock_status = 'in_stock' AND stock_quantity IS NOT NULL
                AND stock_quantity > 0)
            OR (stock_status = 'out_of_stock' AND stock_quantity IS NOT NULL
                AND stock_quantity = 0)
        )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
