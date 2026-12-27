import os, json, mysql.connector
from dotenv import load_dotenv
load_dotenv('C:/PriceMind_AI/.env')
conn = mysql.connector.connect(
    host=os.getenv('DB_HOST'),
    port=int(os.getenv('DB_PORT', 3306)),
    user=os.getenv('DB_USER'),
    password=os.getenv('DB_PASSWORD'),
    database=os.getenv('DB_NAME')
)
cur = conn.cursor(dictionary=True)
cur.execute('SELECT store_id, store_name, website_url, store_type, store_status, data_availability FROM stores')
rows = cur.fetchall()
print(json.dumps(rows, indent=2))
cur.close()
conn.close()
