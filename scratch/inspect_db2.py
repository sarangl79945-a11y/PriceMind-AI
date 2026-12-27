import os, sys, json
# Ensure project root is on sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from database import get_db_connection

def describe(table):
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    cur.execute(f'DESCRIBE {table}')
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return rows

if __name__ == '__main__':
    tables = ['stores', 'products', 'product_prices']
    result = {t: describe(t) for t in tables}
    print(json.dumps(result, indent=2))
