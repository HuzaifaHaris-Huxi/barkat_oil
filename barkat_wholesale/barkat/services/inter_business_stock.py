# barkat/services/inter_business_stock.py
"""
Service for handling stock transfers between businesses when they purchase from each other.

This service:
1. Detects when a Purchase Order is from one business to another
2. Matches product variants via master_product
3. Transfers stock from supplier business to purchasing business
4. Creates audit trail records
"""

from decimal import Decimal
from typing import Optional, Tuple
from django.db import transaction
from django.utils import timezone
import logging

logger = logging.getLogger(__name__)


class InterBusinessStockTransfer:
    """Handles automatic stock transfers between businesses."""
    
    def __init__(self, purchase_order):
        """
        Initialize with a PurchaseOrder instance.
        
        Args:
            purchase_order: PurchaseOrder instance
        """
        self.purchase_order = purchase_order
        self.supplier_business = self._get_supplier_business()
        self.purchasing_business = purchase_order.business
        
    def _get_supplier_business(self) -> Optional['Business']:
        """
        Check if the supplier is actually a business (inter-business purchase).
        
        Returns:
            Business instance if supplier represents a business, None otherwise
        """
        supplier_party = self.purchase_order.supplier
        if not supplier_party:
            return None
            
        # Check if this party has a represented_business (reverse FK)
        try:
            return supplier_party.represented_business
        except:
            return None
    
    def is_inter_business_purchase(self) -> bool:
        """
        Determine if this is an inter-business purchase.
        
        Returns:
            True if supplier is another business, False otherwise
        """
        return self.supplier_business is not None
    
    def find_supplier_variant(self, purchasing_product) -> Optional['Product']:
        """
        Find the matching product variant in the supplier's business.
        
        Args:
            purchasing_product: Product instance from purchasing business
            
        Returns:
            Product instance from supplier business, or None if not found
        """
        if not self.supplier_business:
            return None
            
        master = purchasing_product.master_product
        if not master:
            logger.warning(
                f"Product {purchasing_product.id} has no master_product. "
                f"Cannot match variant for inter-business transfer."
            )
            return None
        
        # Import here to avoid circular imports
        from barkat.models import Product
        
        try:
            supplier_variant = Product.objects.get(
                master_product=master,
                business=self.supplier_business,
                is_deleted=False
            )
            return supplier_variant
        except Product.DoesNotExist:
            logger.warning(
                f"Supplier business {self.supplier_business.name} does not have "
                f"variant of product {purchasing_product.name} (master: {master.id})"
            )
            return None
        except Product.MultipleObjectsReturned:
            logger.error(
                f"Multiple variants found in business {self.supplier_business.name} "
                f"for master_product {master.id}. This should not happen."
            )
            return None
    
    @transaction.atomic
    def transfer_stock_for_item(self, po_item) -> Tuple[bool, str]:
        """
        Transfer stock for a single PO item from supplier to purchasing business.
        
        Args:
            po_item: PurchaseOrderItem instance
            
        Returns:
            Tuple of (success: bool, message: str)
        """
        from barkat.models import Product
        
        if not self.is_inter_business_purchase():
            logger.info(f"PO Item {po_item.id}: Not an inter-business purchase")
            return False, "Not an inter-business purchase"
        
        logger.info(
            f"Processing inter-business transfer for PO Item {po_item.id}. "
            f"Purchasing Business: {self.purchasing_business.name}, "
            f"Supplier Business: {self.supplier_business.name}"
        )
        
        purchasing_product = po_item.product
        logger.info(f"Purchasing product: {purchasing_product.name} (ID: {purchasing_product.id})")
        
        supplier_product = self.find_supplier_variant(purchasing_product)
        
        if not supplier_product:
            msg = f"Supplier does not have variant of {purchasing_product.name}"
            logger.warning(msg)
            return False, msg
        
        logger.info(
            f"Found supplier variant: {supplier_product.name} (ID: {supplier_product.id}) "
            f"in business {self.supplier_business.name}"
        )
        
        # Calculate transfer quantity (convert to base units if needed)
        transfer_qty = (po_item.quantity or Decimal("0")) * (po_item.size_per_unit or Decimal("1"))
        
        if transfer_qty <= 0:
            return False, "Transfer quantity must be positive"
        
        # Log stock levels BEFORE transfer
        supplier_stock_before = supplier_product.stock_qty or Decimal("0")
        purchasing_stock_before = purchasing_product.stock_qty or Decimal("0")
        
        logger.info(
            f"BEFORE Transfer - Supplier stock: {supplier_stock_before}, "
            f"Purchasing stock: {purchasing_stock_before}, "
            f"Transfer qty: {transfer_qty}"
        )
        
        # Check supplier stock
        if supplier_stock_before < transfer_qty:
            logger.warning(
                f"Supplier {self.supplier_business.name} has insufficient stock "
                f"for {purchasing_product.name}. Available: {supplier_stock_before}, Needed: {transfer_qty}"
            )
            # Allow transfer but log warning - business can go negative
        
        # Perform stock transfer
        supplier_product.stock_qty = (supplier_product.stock_qty or Decimal("0")) - transfer_qty
        purchasing_product.stock_qty = (purchasing_product.stock_qty or Decimal("0")) + transfer_qty
        
        logger.info(
            f"CALCULATED - Supplier stock: {supplier_product.stock_qty}, "
            f"Purchasing stock: {purchasing_product.stock_qty}"
        )
        
        supplier_product.save(update_fields=['stock_qty', 'updated_at'])
        purchasing_product.save(update_fields=['stock_qty', 'updated_at'])
        
        # Reload and verify
        supplier_product.refresh_from_db()
        purchasing_product.refresh_from_db()
        
        logger.info(
            f"AFTER Transfer (verified from DB) - "
            f"Supplier stock: {supplier_product.stock_qty}, "
            f"Purchasing stock: {purchasing_product.stock_qty}"
        )
        
        logger.info(
            f"✓ Inter-business stock transfer completed: {transfer_qty} of {purchasing_product.name} "
            f"from {self.supplier_business.name} to {self.purchasing_business.name}"
        )
        
        return True, f"Transferred {transfer_qty} units successfully"

    
    @transaction.atomic
    def transfer_all_items(self) -> dict:
        """
        Transfer stock for all items in the purchase order.
        
        Returns:
            Dictionary with transfer results:
            {
                'success': bool,
                'total_items': int,
                'transferred': int,
                'skipped': int,
                'messages': [str]
            }
        """
        if not self.is_inter_business_purchase():
            return {
                'success': False,
                'total_items': 0,
                'transferred': 0,
                'skipped': 0,
                'messages': ['Not an inter-business purchase']
            }
        
        items = self.purchase_order.items.all()
        total_items = items.count()
        transferred = 0
        skipped = 0
        messages = []
        
        for po_item in items:
            success, message = self.transfer_stock_for_item(po_item)
            if success:
                transferred += 1
            else:
                skipped += 1
                messages.append(f"Item {po_item.id}: {message}")
        
        overall_success = transferred > 0
        if overall_success:
            messages.insert(0, f"Transferred {transferred} of {total_items} items")
        
        return {
            'success': overall_success,
            'total_items': total_items,
            'transferred': transferred,
            'skipped': skipped,
            'messages': messages
        }
    
    @transaction.atomic
    def reverse_transfer_all_items(self) -> dict:
        """
        Reverse stock transfer for all items (e.g., when PO is cancelled).
        Returns stock from purchasing business back to supplier business.
        
        Returns:
            Dictionary with reversal results
        """
        if not self.is_inter_business_purchase():
            return {
                'success': False,
                'total_items': 0,
                'reversed': 0,
                'skipped': 0,
                'messages': ['Not an inter-business purchase']
            }
        
        items = self.purchase_order.items.all()
        total_items = items.count()
        reversed_count = 0
        skipped = 0
        messages = []
        
        for po_item in items:
            purchasing_product = po_item.product
            supplier_product = self.find_supplier_variant(purchasing_product)
            
            if not supplier_product:
                skipped += 1
                messages.append(f"Item {po_item.id}: Cannot find supplier variant")
                continue
            
            # Reverse the transfer
            transfer_qty = (po_item.quantity or Decimal("0")) * (po_item.size_per_unit or Decimal("1"))
            
            supplier_product.stock_qty = (supplier_product.stock_qty or Decimal("0")) + transfer_qty
            purchasing_product.stock_qty = (purchasing_product.stock_qty or Decimal("0")) - transfer_qty
            
            supplier_product.save(update_fields=['stock_qty', 'updated_at'])
            purchasing_product.save(update_fields=['stock_qty', 'updated_at'])
            
            reversed_count += 1
            logger.info(
                f"Reversed inter-business transfer: {transfer_qty} of {purchasing_product.name} "
                f"from {self.purchasing_business.name} back to {self.supplier_business.name}"
            )
        
        overall_success = reversed_count > 0
        if overall_success:
            messages.insert(0, f"Reversed {reversed_count} of {total_items} items")
        
        return {
            'success': overall_success,
            'total_items': total_items,
            'reversed': reversed_count,
            'skipped': skipped,
            'messages': messages
        }


def handle_purchase_order_stock_transfer(purchase_order, old_status=None):
    """
    Handle stock transfer when PurchaseOrder status changes.
    
    This function should be called from signals when PO status changes.
    
    Args:
        purchase_order: PurchaseOrder instance
        old_status: Previous status (if status changed)
    """
    transfer_service = InterBusinessStockTransfer(purchase_order)
    
    # Only proceed if this is an inter-business purchase
    if not transfer_service.is_inter_business_purchase():
        return
    
    current_status = purchase_order.status
    
    # Transfer stock when status changes to 'received'
    if current_status == 'received' and old_status != 'received':
        result = transfer_service.transfer_all_items()
        logger.info(
            f"PO #{purchase_order.id} stock transfer result: {result['messages']}"
        )
    
    # Reverse transfer if PO goes from 'received' back to 'pending'
    elif current_status == 'pending' and old_status == 'received':
        result = transfer_service.reverse_transfer_all_items()
        logger.info(
            f"PO #{purchase_order.id} stock transfer reversal: {result['messages']}"
        )
