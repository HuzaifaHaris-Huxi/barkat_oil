import os
import django
import sys
from decimal import Decimal

# Setup Django environment
sys.path.append(os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'barkat_wholesale.settings')
django.setup()

from barkat.models import Business, Product, PurchaseOrder, PurchaseOrderItem, Party, MasterProduct, SalesOrder, SummaryStats, StockTransaction
from django.contrib.auth import get_user_model
from django.db.models import Q

User = get_user_model()

def test_inter_business_transfer():
    print("="*80)
    print("TESTING INTER-BUSINESS STOCK TRANSFER")
    print("="*80)
    
    # 0. Ensure SummaryStats exists
    SummaryStats.get_stats()
    
    # 1. Setup - find shared product and its businesses
    mp = MasterProduct.objects.filter(pk=1).first()
    if not mp:
        print("❌ MasterProduct #1 not found.")
        return
        
    prods = Product.objects.filter(master_product=mp, is_deleted=False)
    if prods.count() < 2:
        print(f"❌ Product {mp.name} is not shared across businesses.")
        return
        
    prod_a = prods[0]
    prod_b = prods[1]
    
    biz_a = prod_a.business
    biz_b = prod_b.business

    print(f"\n📦 Product: {mp.name}")
    print(f"🏢 Buyer: {biz_a.name} ({biz_a.code})")
    print(f"🏭 Seller: {biz_b.name} ({biz_b.code})")

    # 2. Ensure biz_b has an associated party that biz_a can buy from
    supplier_party = biz_b.associated_party
    if not supplier_party:
        print(f"❌ Business {biz_b.name} has no associated party.")
        return

    # Record initial stock
    stock_a_before = prod_a.stock_qty
    stock_b_before = prod_b.stock_qty
    print(f"\n📊 Initial Stock:")
    print(f"   Buyer ({biz_a.code}): {stock_a_before}")
    print(f"   Seller ({biz_b.code}): {stock_b_before}")

    # 3. Create an internal PO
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
    
    print(f"\n✅ Created PO #{po.id} with status='{po.status}'")

    # 4. Check stock after pending (should not change)
    prod_a.refresh_from_db()
    prod_b.refresh_from_db()
    print(f"\n📊 Stock after PENDING PO:")
    print(f"   Buyer ({biz_a.code}): {prod_a.stock_qty} (expected: {stock_a_before})")
    print(f"   Seller ({biz_b.code}): {prod_b.stock_qty} (expected: {stock_b_before})")

    # 5. Change status to RECEIVED
    print(f"\n🔄 Changing PO status to 'received'...")
    po.status = 'received'
    po.save()
    
    # Refresh stock
    prod_a.refresh_from_db()
    prod_b.refresh_from_db()
    
    print(f"\n📊 Stock after RECEIVED PO:")
    print(f"   Buyer ({biz_a.code}): {prod_a.stock_qty} (expected: {stock_a_before + Decimal('10')})")
    print(f"   Seller ({biz_b.code}): {prod_b.stock_qty} (expected: {stock_b_before - Decimal('10')})")
    
    diff_a = prod_a.stock_qty - stock_a_before
    diff_b = prod_b.stock_qty - stock_b_before
    
    print(f"\n📈 Net Changes:")
    print(f"   Buyer: {'+' if diff_a >= 0 else ''}{diff_a}")
    print(f"   Seller: {'+' if diff_b >= 0 else ''}{diff_b}")
    
    # 6. Verify StockTransactions were created
    st_buyer = StockTransaction.objects.filter(
        po_item=item,
        business=biz_a,
        movement=StockTransaction.IN
    ).first()
    
    st_seller_qs = StockTransaction.objects.filter(
        po_item=item,
        business=biz_b,
        movement=StockTransaction.OUT
    )
    st_seller = st_seller_qs.first()
    
    print(f"\n🔍 Stock Transactions:")
    print(f"   Buyer IN: {'✅ Found' if st_buyer else '❌ Missing'}")
    print(f"   Seller OUT: {'✅ Found' if st_seller else '❌ Missing'}")
    
    # 7. Final validation
    print(f"\n" + "="*80)
    if diff_a == Decimal("10") and diff_b == Decimal("-10") and st_buyer and st_seller:
        print("✅ SUCCESS: Stock transferred correctly with StockTransaction audit trail!")
    else:
        print("❌ FAILURE: Stock transfer incorrect or StockTransactions missing.")
        if diff_a != Decimal("10"):
            print(f"   ❌ Buyer stock should increase by 10, but changed by {diff_a}")
        if diff_b != Decimal("-10"):
            print(f"   ❌ Seller stock should decrease by 10, but changed by {diff_b}")
        if not st_buyer:
            print(f"   ❌ Buyer StockTransaction (IN) not created")
        if not st_seller:
            print(f"   ❌ Seller StockTransaction (OUT) not created")
    print("="*80)
    
    # 8. Cleanup
    print(f"\n🧹 Cleaning up test data...")
    if st_buyer:
        st_buyer.delete()
    if st_seller:
        st_seller.delete()
    item.delete()
    po.delete()
    
    # Restore stock
    Product.objects.filter(pk=prod_a.id).update(stock_qty=stock_a_before)
    Product.objects.filter(pk=prod_b.id).update(stock_qty=stock_b_before)
    print(f"✅ Cleanup complete. Stock restored.\n")

if __name__ == "__main__":
    test_inter_business_transfer()
