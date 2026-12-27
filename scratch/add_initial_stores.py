import os, mysql.connector
from dotenv import load_dotenv

load_dotenv('C:/PriceMind_AI/.env')

conn = mysql.connector.connect(
    host=os.getenv('DB_HOST'),
    port=int(os.getenv('DB_PORT', 3306)),
    user=os.getenv('DB_USER'),
    password=os.getenv('DB_PASSWORD'),
    database=os.getenv('DB_NAME')
)
cur = conn.cursor()

stores_to_add = [
    # (store_name, website_url, store_type)
    ('Reliance Digital', 'https://www.reliancedigital.in/', 'Retailer'),
    ('Vijay Sales', 'https://www.vijaysales.com/', 'Retailer'),
    ('Poorvika', 'https://www.poorvika.com/', 'Retailer'),
    ('Tata CLiQ', 'https://www.tatacliq.com/', 'Marketplace'),
    ('Apple India', 'https://www.apple.com/in/', 'Brand-store'),
    ('Samsung India', 'https://www.samsung.com/in/', 'Brand-store'),
    ('OnePlus India', 'https://www.oneplus.in/', 'Brand-store'),
    ('Xiaomi India', 'https://www.mi.com/', 'Brand-store'),
    ('HP India', 'https://www.hp.com/in-en/', 'Brand-store'),
    ('Dell India', 'https://www.dell.com/en-in/', 'Brand-store'),
]

insert_sql = '''
INSERT INTO stores (store_name, website_url, store_type, store_status, data_availability)
VALUES (%s, %s, %s, 'Planned', 'Unavailable')
ON DUPLICATE KEY UPDATE
    website_url = VALUES(website_url),
    store_type = VALUES(store_type),
    store_status = VALUES(store_status),
    data_availability = VALUES(data_availability);
'''

for store in stores_to_add:
    cur.execute(insert_sql, store)

conn.commit()
print(f"Inserted/updated {cur.rowcount} store rows.")
cur.close()
conn.close()
