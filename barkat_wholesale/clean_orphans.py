import sqlite3
import os

db_path = 'db.sqlite3'
if not os.path.exists(db_path):
    print(f"Database {db_path} not found.")
    exit(1)

conn = sqlite3.connect(db_path)
cursor = conn.cursor()

print("Checking table stats...")
cursor.execute("SELECT COUNT(*) FROM barkat_salesorderitem;")
print(f"Total SalesOrderItems: {cursor.fetchone()[0]}")
cursor.execute("SELECT COUNT(*) FROM barkat_salesorder;")
print(f"Total SalesOrders: {cursor.fetchone()[0]}")

print("Checking specific row 1311...")
cursor.execute("SELECT id, sales_order_id FROM barkat_salesorderitem WHERE id = 1311;")
row_1311 = cursor.fetchone()
if row_1311:
    print(f"  Row 1311 exists. SalesOrder ID: {row_1311[1]}")
    cursor.execute("SELECT id FROM barkat_salesorder WHERE id = ?;", (row_1311[1],))
    if cursor.fetchone():
        print(f"  SalesOrder {row_1311[1]} EXISTS in barkat_salesorder table.")
    else:
        print(f"  SalesOrder {row_1311[1]} DOES NOT EXIST in barkat_salesorder table. THIS IS AN ORPHAN.")
else:
    print("  Row 1311 does not exist in barkat_salesorderitem.")

print("\nChecking for orphan rows in barkat_salesorderitem...")
cursor.execute("SELECT id, sales_order_id FROM barkat_salesorderitem WHERE sales_order_id NOT IN (SELECT id FROM barkat_salesorder);")
orphans = cursor.fetchall()

if orphans:
    print(f"Found {len(orphans)} orphan rows.")
    for row in orphans:
        print(f"  SalesOrderItem ID: {row[0]}, points to non-existent SalesOrder ID: {row[1]}")
    
    print("Deleting orphan rows...")
    cursor.execute("DELETE FROM barkat_salesorderitem WHERE sales_order_id NOT IN (SELECT id FROM barkat_salesorder);")
    conn.commit()
    print("Orphan rows deleted successfully.")
else:
    print("No orphan rows found in barkat_salesorderitem.")

# Check for barkat_purchaseorderitem too, just in case
print("\nChecking for orphan rows in barkat_purchaseorderitem...")
try:
    cursor.execute("SELECT id, purchase_order_id FROM barkat_purchaseorderitem WHERE purchase_order_id NOT IN (SELECT id FROM barkat_purchaseorder);")
    orphans_po = cursor.fetchall()
    if orphans_po:
        print(f"Found {len(orphans_po)} orphan rows in barkat_purchaseorderitem.")
        for row in orphans_po:
            print(f"  PurchaseOrderItem ID: {row[0]}, points to non-existent PurchaseOrder ID: {row[1]}")
        
        print("Deleting orphan rows...")
        cursor.execute("DELETE FROM barkat_purchaseorderitem WHERE purchase_order_id NOT IN (SELECT id FROM barkat_purchaseorder);")
        conn.commit()
        print("Orphan rows deleted successfully.")
    else:
        print("No orphan rows found in barkat_purchaseorderitem.")
except Exception as e:
    print(f"Error checking barkat_purchaseorderitem: {e}")

conn.close()
