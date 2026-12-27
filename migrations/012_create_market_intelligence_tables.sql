-- Backward-compatible tables for AI Market Intelligence & Hybrid Predictions
CREATE TABLE IF NOT EXISTS market_intelligence_records (
    record_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    product_id INT NOT NULL,
    title VARCHAR(500) NOT NULL,
    source_name VARCHAR(150) NOT NULL,
    source_url VARCHAR(1000) NOT NULL,
    url_hash CHAR(64) NOT NULL,
    published_at DATETIME NULL,
    collected_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    signal_category ENUM('launch', 'sale', 'promotion', 'demand', 'general') NOT NULL DEFAULT 'general',
    extracted_summary TEXT NULL,
    relevance_score DECIMAL(4, 3) NOT NULL DEFAULT 0.000,
    reliability_score DECIMAL(4, 3) NOT NULL DEFAULT 0.500,
    confidence_level ENUM('high', 'medium', 'low') NOT NULL DEFAULT 'low',
    UNIQUE KEY uq_market_intel_product_url (product_id, url_hash),
    KEY idx_market_intel_product_collected (product_id, collected_at),
    CONSTRAINT fk_market_intel_product FOREIGN KEY (product_id) REFERENCES products(product_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ai_market_analysis (
    analysis_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    product_id INT NOT NULL,
    analysis_date TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    predicted_direction ENUM('increase', 'decrease', 'stable', 'insufficient') NOT NULL DEFAULT 'insufficient',
    influencing_factors JSON NOT NULL,
    supporting_evidence JSON NOT NULL,
    source_references JSON NOT NULL,
    positive_signals JSON NOT NULL,
    negative_signals JSON NOT NULL,
    uncertainty_factors JSON NOT NULL,
    confidence_score DECIMAL(4, 3) NOT NULL DEFAULT 0.000,
    recommended_horizon INT NOT NULL DEFAULT 7,
    provider_used VARCHAR(100) NOT NULL DEFAULT 'deterministic_fallback',
    KEY idx_ai_analysis_product_date (product_id, analysis_date),
    CONSTRAINT fk_ai_analysis_product FOREIGN KEY (product_id) REFERENCES products(product_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS hybrid_price_predictions (
    prediction_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    product_id INT NOT NULL,
    horizon_days INT NOT NULL,
    prediction_origin ENUM('historical_ml', 'market_estimate', 'hybrid', 'insufficient') NOT NULL DEFAULT 'insufficient',
    current_price DECIMAL(10, 2) NULL,
    predicted_price DECIMAL(10, 2) NULL,
    lower_bound DECIMAL(10, 2) NULL,
    upper_bound DECIMAL(10, 2) NULL,
    confidence_level ENUM('high', 'medium', 'low', 'insufficient') NOT NULL DEFAULT 'insufficient',
    recommendation ENUM('BUY NOW', 'WAIT', 'INSUFFICIENT DATA') NOT NULL DEFAULT 'INSUFFICIENT DATA',
    reasoning TEXT NULL,
    generated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_hybrid_pred_product_horizon (product_id, horizon_days, generated_at),
    CONSTRAINT fk_hybrid_pred_product FOREIGN KEY (product_id) REFERENCES products(product_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS market_prediction_runs (
    run_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMP NULL,
    status ENUM('running', 'completed', 'failed') NOT NULL DEFAULT 'running',
    products_processed INT NOT NULL DEFAULT 0,
    records_collected INT NOT NULL DEFAULT 0,
    error_message TEXT NULL
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
