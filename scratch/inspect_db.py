import json
from database import get_db_connection

def describe_table(table):
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    cur.execute(f'DESCRIBE {table}')
    rows = cur.fetchall()
    cur.close()
    conn.close()
    return rows

def main():
    tables = ['stores', 'products', 'product_prices']
    result = {t: describe_table(t) for t in tables}
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
