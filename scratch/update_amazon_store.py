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

update_sql = """
UPDATE stores
SET price_data_source = %s,
    store_status = %s,
    data_availability = %s
WHERE store_name = %s;
"""

cur.execute(update_sql, ('Amazon PA-API', 'Active', 'Available', 'Amazon'))
conn.commit()
print('Amazon store row updated to Active.')
cur.close()
conn.close()
