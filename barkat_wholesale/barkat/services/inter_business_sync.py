import logging
from decimal import Decimal
from django.db import transaction
from django.utils import timezone
from django.db.models import Q, F
from barkat.models import (
    Business, Party, PurchaseOrder, SalesOrder, 
    PurchaseOrderItem, SalesOrderItem, Product, MasterProduct,
    Payment, PurchaseOrderPayment, SalesOrderReceipt, StockTransaction
)

logger = logging.getLogger(__name__)

@transaction.atomic
def sync_inter_business_po(purchase_order):
    """
    Synchronizes a PurchaseOrder from Business A with a corresponding
    SalesOrder in Business B (if Business B is the supplier).
    """
    buyer_biz = purchase_order.business
    supplier_party = purchase_order.supplier
    
    # 1. Detect if this is an inter-business purchase
    # Check if the supplier party represents another business
    seller_biz = Business.objects.filter(associated_party=supplier_party).first()
    
    if not seller_biz:
        logger.warning(f"PO #{purchase_order.id}: Supplier party '{supplier_party.display_name}' is not linked to any internal business. Sync aborted.")
        return None # Not an inter-business transaction
    
    if seller_biz == buyer_biz:
        logger.error(f"PO #{purchase_order.id}: Business {buyer_biz.code} is attempting to purchase from itself.")
        return None

    logger.info(f"Syncing Inter-Business PO #{purchase_order.id}: {buyer_biz.code} -> {seller_biz.code}")
    
    # 2. Find or create the corresponding SalesOrder in the Seller Business
    # We'll use the notes or a dedicated field (if we had one) to link them.
    # For now, let's use a convention in the notes or a reference.
    ref_tag = f"INTERNAL-PO-{purchase_order.id}"
    
    sales_order = SalesOrder.objects.filter(
        business=seller_biz,
        notes__contains=ref_tag
    ).first()
    
    if not sales_order:
        # Create corresponding SalesOrder
        # Buyer business needs its own Party profile in the Seller's world
        buyer_party = buyer_biz.associated_party
        
        sales_order = SalesOrder.objects.create(
            business=seller_biz,
            customer=buyer_party,
            status=SalesOrder.Status.OPEN,
            notes=f"Auto-generated from {buyer_biz.name} PO #{purchase_order.id}. {ref_tag}",
            created_at=purchase_order.created_at
        )
        logger.info(f"Created Sales Order #{sales_order.id} in {seller_biz.code}")

    # 3. Sync Items and Stock
    # Note: Stock deduction from Seller is now handled inside sync_po_items_to_so
    sync_po_items_to_so(purchase_order, sales_order)
    
    # 4. Sync Status and Recompute
    po_status = (purchase_order.status or "").lower()
    
    if po_status == "received":
        if sales_order.status != SalesOrder.Status.FULFILLED:
            sales_order.status = SalesOrder.Status.FULFILLED
            sales_order.save(update_fields=['status', 'updated_at'])
            logger.info(f"Marked Sales Order #{sales_order.id} as FULFILLED")
    elif po_status == "pending":
         if sales_order.status != SalesOrder.Status.OPEN:
            sales_order.status = SalesOrder.Status.OPEN
            sales_order.save(update_fields=['status', 'updated_at'])
            
    # 5. Recompute totals (triggers financial signals)
    sales_order.recompute_totals()
    sales_order.save()
    
    return sales_order

def sync_po_items_to_so(purchase_order, sales_order):
    """
    Syncs items from PO to SO, matching variants via MasterProduct.
    Also handles IDEMPOTENT stock deduction for the seller business.
    """
    seller_biz = sales_order.business
    po_items = purchase_order.items.all()
    po_status = (purchase_order.status or "").lower()
    
    # Get current SO items to manage updates/deletions
    so_items_map = {item.product.master_product_id: item for item in sales_order.items.all() if item.product.master_product_id}
    
    processed_master_ids = set()
    
    for po_item in po_items:
        master = po_item.product.master_product
        if not master:
            logger.warning(f"PO Item {po_item.id} has no MasterProduct. Skipping sync.")
            continue
            
        processed_master_ids.add(master.id)
        
        # Find the seller's variant for this master product
        seller_product = Product.objects.filter(
            business=seller_biz,
            master_product=master,
            is_deleted=False
        ).first()
        
        if not seller_product:
            logger.error(f"Seller {seller_biz.code} is missing variant for {master.name}")
            continue
            
        # Update or create SO item
        so_item = so_items_map.get(master.id)
        
        qty = po_item.quantity
        price = po_item.unit_price
        
        if so_item:
            so_item.product = seller_product
            so_item.quantity = qty
            so_item.unit_price = price
            so_item.uom = po_item.uom
            so_item.size_per_unit = po_item.size_per_unit
            so_item.save()
        else:
            so_item = SalesOrderItem.objects.create(
                sales_order=sales_order,
                product=seller_product,
                quantity=qty,
                unit_price=price,
                uom=po_item.uom,
                size_per_unit=po_item.size_per_unit
            )

        # IDEMPOTENT STOCK HANDLING FOR BOTH BUSINESSES
        if po_status == "received":
            # Seller: Decrease stock
            handle_item_stock_deduction(po_item, seller_product, seller_biz)
            # Buyer: Increase stock
            handle_item_stock_addition(po_item, po_item.product, purchase_order.business)
        else:
            # If status is NOT received (e.g. Pending), ensure we reverse any existing changes
            reverse_stock_for_single_item(po_item, seller_product, seller_biz)
            reverse_stock_addition_for_single_item(po_item, po_item.product, purchase_order.business)

    # Remove SO items that are no longer in PO and reverse their stock if needed
    for master_id, so_item in so_items_map.items():
        if master_id not in processed_master_ids:
            # Find the linked po_item to reverse stock
            # We can't easily find it if it was deleted from DB, so we rely on StockTransaction
            reverse_stock_for_deleted_item(master_id, purchase_order, seller_biz)
            so_item.delete()

def handle_item_stock_deduction(po_item, seller_product, seller_biz):
    """
    Deducts stock for a single item, using StockTransaction to ensure idempotency.
    """
    actual_qty = (po_item.quantity or Decimal("0")) * (po_item.size_per_unit or Decimal("1"))
    
    # Check for existing deduction linked to this PO Item
    st = StockTransaction.objects.filter(
        po_item=po_item,
        business=seller_biz,
        movement=StockTransaction.OUT
    ).first()
    
    if st:
        # Update adjustment
        delta = actual_qty - st.quantity
        if delta != 0:
            Product.objects.filter(pk=seller_product.id).update(stock_qty=F("stock_qty") - delta)
            st.quantity = actual_qty
            st.save(update_fields=['quantity', 'updated_at'])
            logger.info(f"Adjusted Seller stock for {seller_product.name} by {delta} (PO Item {po_item.id})")
    else:
        # New deduction
        StockTransaction.objects.create(
            business=seller_biz,
            date=timezone.localdate(),
            movement=StockTransaction.OUT,
            product=seller_product,
            uom=po_item.uom,
            quantity=actual_qty,
            po_item=po_item,
            reference=f"BIZ-PO-{po_item.purchase_order_id}",
            notes=f"Internal sale item from PO #{po_item.purchase_order_id}"
        )
        Product.objects.filter(pk=seller_product.id).update(stock_qty=F("stock_qty") - actual_qty)
        logger.info(f"Deducted {actual_qty} units from Seller {seller_product.id} for PO Item {po_item.id}")

def reverse_stock_for_single_item(po_item, seller_product, seller_biz):
    """
    Reverses stock deduction for a specific PO Item if it's no longer 'received'.
    """
    st = StockTransaction.objects.filter(
        po_item=po_item,
        business=seller_biz,
        movement=StockTransaction.OUT
    ).first()
    
    if st:
        Product.objects.filter(pk=seller_product.id).update(stock_qty=F("stock_qty") + st.quantity)
        logger.info(f"Reversed {st.quantity} units for Seller {seller_product.id} (PO Status Change)")
        st.delete()

def reverse_stock_for_deleted_item(master_id, purchase_order, seller_biz):
    """
    Reverses stock deduction if an item is removed from the PO.
    """
    # Since po_item might be deleted, we search by reference and master_product
    # When po_item is deleted, st.po_item becomes NULL due to SET_NULL.
    st_list = StockTransaction.objects.filter(
        business=seller_biz,
        movement=StockTransaction.OUT,
        reference=f"BIZ-PO-{purchase_order.id}",
        product__master_product_id=master_id,
        po_item__isnull=True
    )
    
    for st in st_list:
        Product.objects.filter(pk=st.product_id).update(stock_qty=F("stock_qty") + st.quantity)
        logger.info(f"Reversed {st.quantity} units for Seller {st.product_id} (Deleted PO Item)")
        st.delete()

def handle_item_stock_addition(po_item, buyer_product, buyer_biz):
    """
    Adds stock for a single item (buyer side), using StockTransaction to ensure idempotency.
    """
    actual_qty = (po_item.quantity or Decimal("0")) * (po_item.size_per_unit or Decimal("1"))
    
    if actual_qty <= 0:
        return
    
    # Check for existing addition linked to this PO Item (for buyer business)
    st = StockTransaction.objects.filter(
        po_item=po_item,
        business=buyer_biz,
        movement=StockTransaction.IN
    ).first()
    
    if st:
        # Update adjustment
        delta = actual_qty - st.quantity
        if delta != 0:
            Product.objects.filter(pk=buyer_product.id).update(stock_qty=F("stock_qty") + delta)
            st.quantity = actual_qty
            st.save(update_fields=['quantity', 'updated_at'])
            logger.info(f"Adjusted Buyer stock for {buyer_product.name} by {delta} (PO Item {po_item.id})")
    else:
        # New addition
        StockTransaction.objects.create(
            business=buyer_biz,
            date=timezone.localdate(),
            movement=StockTransaction.IN,
            product=buyer_product,
            uom=po_item.uom,
            quantity=actual_qty,
            po_item=po_item,
            reference=f"BIZ-PO-{po_item.purchase_order_id}",
            notes=f"Internal purchase item from PO #{po_item.purchase_order_id}"
        )
        Product.objects.filter(pk=buyer_product.id).update(stock_qty=F("stock_qty") + actual_qty)
        logger.info(f"Added {actual_qty} units to Buyer {buyer_product.id} for PO Item {po_item.id}")

def reverse_stock_addition_for_single_item(po_item, buyer_product, buyer_biz):
    """
    Reverses stock addition for a specific PO Item if it's no longer 'received' (buyer side).
    """
    st = StockTransaction.objects.filter(
        po_item=po_item,
        business=buyer_biz,
        movement=StockTransaction.IN
    ).first()
    
    if st:
        Product.objects.filter(pk=buyer_product.id).update(stock_qty=F("stock_qty") - st.quantity)
        logger.info(f"Reversed {st.quantity} units for Buyer {buyer_product.id} (PO Status Change)")
        st.delete()
