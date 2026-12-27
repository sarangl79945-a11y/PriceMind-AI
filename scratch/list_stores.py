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
cursor = conn.cursor(dictionary=True)
cursor.execute('SELECT * FROM stores')
rows = cursor.fetchall()
print(json.dumps(rows, indent=2))
cursor.close()
conn.close()
