import sqlite3
import os

db_path = 'db.sqlite3'
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

def check_table(table_name):
    print(f"\n--- Table: {table_name} ---")
    try:
        cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
        print(f"Total Rows: {cursor.fetchone()[0]}")
        
        cursor.execute(f"PRAGMA table_info({table_name});")
        columns = [c[1] for c in cursor.fetchall()]
        print(f"Columns: {columns}")
        
        if table_name == 'barkat_salesorderitem':
            print("Checking for Row 1311...")
            cursor.execute("SELECT * FROM barkat_salesorderitem WHERE id = 1311")
            row = cursor.fetchone()
            if row:
                print(f"Row 1311 found: {dict(zip(columns, row))}")
                so_id = row[columns.index('sales_order_id')]
                cursor.execute(f"SELECT id FROM barkat_salesorder WHERE id = {so_id}")
                if cursor.fetchone():
                    print(f"Parent SalesOrder {so_id} exists.")
                else:
                    print(f"Parent SalesOrder {so_id} DOES NOT exist. (Orphan)")
            else:
                print("Row 1311 NOT found.")
                
            print("Finding all orphans...")
            cursor.execute("SELECT id, sales_order_id FROM barkat_salesorderitem WHERE sales_order_id NOT IN (SELECT id FROM barkat_salesorder)")
            orphans = cursor.fetchall()
            print(f"Total orphans found: {len(orphans)}")
            for o in orphans[:10]:
                print(f"  Orphan: Item ID {o[0]} -> SO ID {o[1]}")
    except Exception as e:
        print(f"Error checking {table_name}: {e}")

check_table('barkat_salesorder')
check_table('barkat_salesorderitem')

print("\n--- Foreign Key Check ---")
cursor.execute("PRAGMA foreign_key_check;")
violations = cursor.fetchall()
print(f"FK violations (table, rowid, parent, fkid): {violations}")

conn.close()
