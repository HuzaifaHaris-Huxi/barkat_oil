import sqlite3
import os

db_path = 'db.sqlite3'
conn = sqlite3.connect(db_path)
cursor = conn.cursor()

# 1. Disable FKs to allow cleanup
cursor.execute("PRAGMA foreign_keys = OFF;")

tables_to_check = [
    ('barkat_salesorderitem', 'sales_order_id', 'barkat_salesorder'),
    ('barkat_purchaseorderitem', 'purchase_order_id', 'barkat_purchaseorder'),
    ('barkat_payment', 'party_id', 'barkat_party'),
    # Add more as needed
]

print("Starting deep cleanup...")

for table, col, parent in tables_to_check:
    print(f"Checking {table}...")
    try:
        # Check specifically for row 1311 if it's the one mentioned
        cursor.execute(f"SELECT id, {col} FROM {table} WHERE id = 1311;")
        row = cursor.fetchone()
        if row:
            print(f"  Row 1311 FOUND in {table}. {col} = {row[1]}")
            cursor.execute(f"SELECT id FROM {parent} WHERE id = ?", (row[1],))
            if not cursor.fetchone():
                print(f"  Row 1311 is an ORPHAN (parent {row[1]} missing). Deleting...")
                cursor.execute(f"DELETE FROM {table} WHERE id = 1311;")
                conn.commit()
        
        # General orphan cleanup
        cursor.execute(f"SELECT id FROM {table} WHERE {col} NOT IN (SELECT id FROM {parent});")
        orphans = cursor.fetchall()
        if orphans:
            print(f"  Found {len(orphans)} orphans in {table}. Deleting...")
            cursor.execute(f"DELETE FROM {table} WHERE {col} NOT IN (SELECT id FROM {parent});")
            conn.commit()
            print(f"  Deleted {len(orphans)} orphans from {table}.")
    except Exception as e:
        print(f"  Error checking {table}: {e}")

print("\nRunning PRAGMA foreign_key_check...")
cursor.execute("PRAGMA foreign_key_check;")
violations = cursor.fetchall()
if violations:
    print(f"Remaining violations: {violations}")
    for v in violations:
        v_table, v_rowid, v_parent, v_fkid = v
        print(f"  Deleting violation in {v_table} (rowid {v_rowid})...")
        cursor.execute(f"DELETE FROM {v_table} WHERE rowid = {v_rowid};")
    conn.commit()
    print("Violations deleted.")
else:
    print("No FK violations found.")

# Re-enable FKs
cursor.execute("PRAGMA foreign_keys = ON;")
conn.close()
print("Cleanup complete.")
