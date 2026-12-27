import os, mysql.connector
from dotenv import load_dotenv

# Load environment variables from .env (outside sandbox, so we use full path)
load_dotenv('C:/PriceMind_AI/.env')

conn = mysql.connector.connect(
    host=os.getenv('DB_HOST'),
    port=int(os.getenv('DB_PORT', 3306)),
    user=os.getenv('DB_USER'),
    password=os.getenv('DB_PASSWORD'),
    database=os.getenv('DB_NAME')
)
cur = conn.cursor()

alter_sql = '''
ALTER TABLE stores
    ADD COLUMN store_type VARCHAR(50) NULL,
    ADD COLUMN supported_categories TEXT NULL,
    ADD COLUMN store_status ENUM('Active','Planned','Temporarily unavailable','Disabled') NOT NULL DEFAULT 'Planned',
    ADD COLUMN price_data_source VARCHAR(100) NULL,
    ADD COLUMN last_price_update DATETIME NULL,
    ADD COLUMN data_availability ENUM('Available','Unavailable') NOT NULL DEFAULT 'Unavailable';
'''

try:
    cur.execute(alter_sql)
    conn.commit()
    print('ALTER TABLE executed successfully')
except mysql.connector.Error as err:
    print('Error executing ALTER:', err)
finally:
    cur.close()
    conn.close()
