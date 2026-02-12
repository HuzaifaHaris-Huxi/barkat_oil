import os
import django
import sys
from decimal import Decimal

# Setup Django environment
sys.path.append(os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'barkat_wholesale.settings')
django.setup()

from barkat.models import Business, Product, PurchaseOrder, PurchaseOrderItem, Party, MasterProduct, SalesOrder, SummaryStats
from django.contrib.auth import get_user_model

User = get_user_model()

def test_inter_business_transfer():
    print("Testing Inter-Business Stock Transfer...")
    
    # 0. Ensure SummaryStats exists
    SummaryStats.get_stats()
    
    # 1. Setup - find shared product and its businesses
    mp = MasterProduct.objects.filter(pk=1).first()
    if not mp:
        print("MasterProduct #1 not found.")
        return
        
    prods = Product.objects.filter(master_product=mp, is_deleted=False)
    if prods.count() < 2:
        print(f"Product {mp.name} is not shared across businesses.")
        return
        
    prod_a = prods[0]
    prod_b = prods[1]
    
    biz_a = prod_a.business
    biz_b = prod_b.business

    print(f"Buyer: {biz_a.name} ({biz_a.code}), Seller: {biz_b.name} ({biz_b.code})")

    # 2. Ensure biz_b has an associated party that biz_a can buy from
    supplier_party = biz_b.associated_party
    if not supplier_party:
        print(f"Business {biz_b.name} has no associated party. This should have been created by signals.")
        return

    # 3. Get/Create a shared product via MasterProduct
    master = MasterProduct.objects.first()
    if not master:
        print("Need at least one MasterProduct.")
        return
    
    prod_a = Product.objects.filter(business=biz_a, master_product=master).first()
    prod_b = Product.objects.filter(business=biz_b, master_product=master).first()
    
    if not prod_a or not prod_b:
        print(f"Could not find variants for {master.name} in both businesses.")
        return

    # Record initial stock
    stock_a_before = prod_a.stock_qty
    stock_b_before = prod_b.stock_qty
    print(f"Product: {master.name}")
    print(f"Initial Stock - A: {stock_a_before}, B: {stock_b_before}")

    # 4. Create an internal PO
    user = User.objects.first()
    po = PurchaseOrder.objects.create(
        business=biz_a,
        supplier=supplier_party,
        status='pending',
        created_by=user,
        updated_by=user
    )
    
    item = PurchaseOrderItem.objects.create(
        purchase_order=po,
        product=prod_a,
        quantity=Decimal("10"),
        unit_price=Decimal("100"),
        uom=prod_a.uom,
        size_per_unit=Decimal("1")
    )
    
    print(f"Created PO #{po.id}, status={po.status}")

    # 5. Check if SalesOrder was created in Seller business
    from barkat.services.inter_business_sync import sync_inter_business_po
    so = sync_inter_business_po(po)
    
    if so:
        print(f"Sync created/linked Sales Order #{so.id} in {biz_b.code}")
    else:
        print("Sync did not return a Sales Order.")
        return

    # Refresh stock
    prod_a.refresh_from_db()
    prod_b.refresh_from_db()
    print(f"Stock after PENDING PO - A: {prod_a.stock_qty}, B: {prod_b.stock_qty}")

    # 6. Change status to RECEIVED
    print("\nChanging PO status to 'received'...")
    po.status = 'received'
    po.save()
    
    # Simulate the manual view logic for buyer stock since signals don't handle it for PO
    from decimal import Decimal
    from django.db.models import F
    Product.objects.filter(pk=prod_a.id).update(stock_qty=F("stock_qty") + (item.quantity * item.size_per_unit))

    # Signal should have updated seller stock
    
    prod_a.refresh_from_db()
    prod_b.refresh_from_db()
    print(f"Stock after RECEIVED PO - A: {prod_a.stock_qty}, B: {prod_b.stock_qty}")
    
    diff_a = prod_a.stock_qty - stock_a_before
    diff_b = prod_b.stock_qty - stock_b_before
    
    print(f"Net Change - A: {diff_a}, B: {diff_b}")
    
    if diff_a == Decimal("10") and diff_b == Decimal("-10"):
        print("\nSUCCESS: Stock transferred correctly!")
    else:
        print("\nFAILURE: Stock transfer incorrect.")

if __name__ == "__main__":
    test_inter_business_transfer()
