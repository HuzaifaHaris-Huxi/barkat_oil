from django.db.models.signals import post_save, post_delete, pre_save
from django.dispatch import receiver
from django.db.models import Sum, F, Q, Case, When, DecimalField
from decimal import Decimal
from .models import (
    Business, BusinessSummary, SummaryStats,
    SalesOrder, SalesOrderReceipt,
    PurchaseOrder, PurchaseOrderPayment,
    Payment, Expense, Product, MasterProduct,
    StockMove, SalesReturn, SalesReturnRefund,
    PurchaseReturn, PurchaseReturnRefund,
    Party, BankMovement, SalesInvoice, BankAccount
)
from django.utils import timezone
from barkat.services.balance_service import get_party_balances
from django.db import transaction

def _get_summary_stats():
    return SummaryStats.get_stats()

# ---------------------------------------------------------
# SummaryStats Atomic Updates (Real-Time Global Statistics)
# ---------------------------------------------------------

def capture_orig(instance, fields):
    if instance.pk:
        try:
            orig = instance.__class__.objects.only(*fields).get(pk=instance.pk)
            for f in fields:
                setattr(instance, f'_orig_{f}', getattr(orig, f))
        except instance.__class__.DoesNotExist:
            for f in fields:
                setattr(instance, f'_orig_{f}', None)
    else:
        for f in fields:
            setattr(instance, f'_orig_{f}', None)

@receiver(post_save, sender=SummaryStats)
def ensure_singleton(sender, instance, **kwargs):
    if instance.pk != 1:
        instance.delete()
        raise ValueError("SummaryStats is a singleton and must have pk=1")

# 1. SalesOrder Signals (Receivables)
@receiver(pre_save, sender=SalesOrder)
def so_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['net_total', 'status', 'business_id'])

@receiver(post_save, sender=SalesOrder)
def so_post_save(sender, instance, created, **kwargs):
    old_total = getattr(instance, '_orig_net_total', Decimal("0.00")) or Decimal("0.00")
    old_status = getattr(instance, '_orig_status', None)
    
    new_total = instance.net_total or Decimal("0.00")
    new_status = instance.status

    # Only count if not cancelled
    val_old = old_total if old_status != 'CANCELLED' else Decimal("0.00")
    val_new = new_total if new_status != 'CANCELLED' else Decimal("0.00")
    
    diff = val_new - val_old
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(total_receivables=F('total_receivables') + diff)

    # Business summary update
    old_biz_id = getattr(instance, '_orig_business_id', None)
    new_biz_id = instance.business_id
    if old_biz_id and old_biz_id != new_biz_id:
        update_business_summary(old_biz_id)
        # Handle stock transfer when business changes
        _handle_sales_order_business_change(instance, old_biz_id, new_biz_id)
    update_business_summary(new_biz_id)

@receiver(post_delete, sender=SalesOrder)
def so_post_delete(sender, instance, **kwargs):
    if instance.status != 'CANCELLED':
        SummaryStats.objects.filter(pk=1).update(total_receivables=F('total_receivables') - (instance.net_total or 0))
    update_business_summary(instance.business_id)

# 2. PurchaseOrder Signals (Payables)
@receiver(pre_save, sender=PurchaseOrder)
def po_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['net_total', 'status', 'business_id'])

@receiver(post_save, sender=PurchaseOrder)
def po_post_save(sender, instance, created, **kwargs):
    old_total = getattr(instance, '_orig_net_total', Decimal("0.00")) or Decimal("0.00")
    old_status = getattr(instance, '_orig_status', None)
    
    new_total = instance.net_total or Decimal("0.00")
    new_status = instance.status

    val_old = old_total if old_status != 'CANCELLED' else Decimal("0.00")
    val_new = new_total if new_status != 'CANCELLED' else Decimal("0.00")
    
    diff = val_new - val_old
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(total_payables=F('total_payables') + diff)

    # Business summary update
    old_biz_id = getattr(instance, '_orig_business_id', None)
    new_biz_id = instance.business_id
    if old_biz_id and old_biz_id != new_biz_id:
        update_business_summary(old_biz_id)
    update_business_summary(new_biz_id)
    
    # Mirror Transaction (Internal PO -> Internal SO)
    from barkat.services.inter_business_sync import sync_inter_business_po
    sync_inter_business_po(instance)


@receiver(post_delete, sender=PurchaseOrder)
def po_post_delete(sender, instance, **kwargs):
    if instance.status != 'CANCELLED':
        SummaryStats.objects.filter(pk=1).update(total_payables=F('total_payables') - (instance.net_total or 0))
    update_business_summary(instance.business_id)

# 3. Payment Signals (Receivables/Payables reduction + Cash In Hand)
@receiver(pre_save, sender=Payment)
def pay_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['amount', 'direction', 'payment_method', 'bank_account', 'is_deleted', 'business_id'])

@receiver(post_save, sender=Payment)
def pay_post_save(sender, instance, created, **kwargs):
    def get_impact(obj):
        if not obj or getattr(obj, 'is_deleted', False): return (0, 0, 0)
        
        amt = obj.amount or Decimal("0.00")
        dr = obj.direction # 'in' or 'out'
        
        # Receivables/Payables impact
        # IN = money from customer/supplier. OUT = money to customer/supplier.
        # Direction 'in' (Collection): Reduces Receivables (if customer)
        # Direction 'out' (Payment): Reduces Payables (if supplier)
        rec_impact = -amt if dr == 'in' else 0
        pay_impact = -amt if dr == 'out' else 0
        
        # Cash impact logic
        is_cash = False
        if obj.payment_method == 'cash':
            is_cash = True
        elif obj.payment_method == 'bank' and obj.bank_account and obj.bank_account.account_type == 'CASH':
            # Assuming BankAccount also has is_active/is_deleted if we're following the pattern
            if getattr(obj.bank_account, 'is_active', True) and not getattr(obj.bank_account, 'is_deleted', False):
                is_cash = True
        
        cash_impact = 0
        if is_cash:
            cash_impact = amt if dr == 'in' else -amt
            
        return (rec_impact, pay_impact, cash_impact)

    # We treat the old state as a "mock" object for impacts
    class MockPay:
        pass
    
    old_obj = MockPay()
    old_obj.amount = getattr(instance, '_orig_amount', 0)
    old_obj.direction = getattr(instance, '_orig_direction', None)
    old_obj.payment_method = getattr(instance, '_orig_payment_method', None)
    old_obj.bank_account = getattr(instance, '_orig_bank_account', None)
    old_obj.is_deleted = getattr(instance, '_orig_is_deleted', False)
    
    old_rec, old_pay, old_cash = get_impact(old_obj)
    new_rec, new_pay, new_cash = get_impact(instance)
    
    diff_rec = new_rec - old_rec
    diff_pay = new_pay - old_pay
    diff_cash = new_cash - old_cash
    
    if diff_rec != 0 or diff_pay != 0 or diff_cash != 0:
        SummaryStats.objects.filter(pk=1).update(
            total_receivables=F('total_receivables') + diff_rec,
            total_payables=F('total_payables') + diff_pay,
            cash_in_hand=F('cash_in_hand') + diff_cash
        )

    # Business summary update
    old_biz_id = getattr(instance, '_orig_business_id', None)
    new_biz_id = instance.business_id
    if old_biz_id and old_biz_id != new_biz_id:
        update_business_summary(old_biz_id)
    update_business_summary(new_biz_id)

@receiver(post_delete, sender=Payment)
def pay_post_delete(sender, instance, **kwargs):
    # Reverse the impact
    # Reuse impact logic
    def get_impact(obj):
        if getattr(obj, 'is_deleted', False): return (0, 0, 0)
        amt = obj.amount or Decimal("0.00")
        dr = obj.direction
        rec = -amt if dr == 'in' else 0
        pay = -amt if dr == 'out' else 0
        is_cash = (obj.payment_method == 'cash' or 
                  (obj.payment_method == 'bank' and obj.bank_account and obj.bank_account.account_type == 'CASH'))
        cash = (amt if dr == 'in' else -amt) if is_cash else 0
        return (rec, pay, cash)
    
    r, p, c = get_impact(instance)
    SummaryStats.objects.filter(pk=1).update(
        total_receivables=F('total_receivables') - r,
        total_payables=F('total_payables') - p,
        cash_in_hand=F('cash_in_hand') - c
    )
    update_business_summary(instance.business_id)

# 4. Expense Signals (Cash In Hand)
@receiver(pre_save, sender=Expense)
def exp_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['amount', 'payment_source', 'is_deleted', 'business_id'])

@receiver(post_save, sender=Expense)
def exp_post_save(sender, instance, created, **kwargs):
    def get_cash_impact(obj):
        if not obj or getattr(obj, 'is_deleted', False): return 0
        amt = obj.amount or Decimal("0.00")
        # Expense is always OUT
        return -amt if obj.payment_source == 'cash' else 0

    class MockExp: pass
    old_obj = MockExp()
    old_obj.amount = getattr(instance, '_orig_amount', 0)
    old_obj.payment_source = getattr(instance, '_orig_payment_source', None)
    old_obj.is_deleted = getattr(instance, '_orig_is_deleted', False)
    
    old_c = get_cash_impact(old_obj)
    new_c = get_cash_impact(instance)
    
    diff = new_c - old_c
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') + diff)

    # Business summary update
    old_biz_id = getattr(instance, '_orig_business_id', None)
    new_biz_id = instance.business_id
    if old_biz_id and old_biz_id != new_biz_id:
        update_business_summary(old_biz_id)
    update_business_summary(new_biz_id)

@receiver(post_delete, sender=Expense)
def exp_post_delete(sender, instance, **kwargs):
    if not instance.is_deleted and instance.payment_source == 'cash':
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') + (instance.amount or 0))
    update_business_summary(instance.business_id)

# 5. Party Signals (Opening Balance -> Receivables/Payables)
@receiver(pre_save, sender=Party)
def party_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['opening_balance', 'opening_balance_side', 'is_deleted'])

@receiver(post_save, sender=Party)
def party_post_save(sender, instance, created, **kwargs):
    def get_impact(obj):
        if not obj or getattr(obj, 'is_deleted', False): return (0, 0)
        bal = obj.opening_balance or Decimal("0.00")
        side = obj.opening_balance_side # 'Dr' or 'Cr'
        rec = bal if side == 'Dr' else 0
        pay = bal if side == 'Cr' else 0
        return (rec, pay)

    class MockParty: pass
    old_obj = MockParty()
    old_obj.opening_balance = getattr(instance, '_orig_opening_balance', 0)
    old_obj.opening_balance_side = getattr(instance, '_orig_opening_balance_side', 'Dr')
    old_obj.is_deleted = getattr(instance, '_orig_is_deleted', False)
    
    o_rec, o_pay = get_impact(old_obj)
    n_rec, n_pay = get_impact(instance)
    
    diff_rec = n_rec - o_rec
    diff_pay = n_pay - o_pay
    
    if diff_rec != 0 or diff_pay != 0:
        SummaryStats.objects.filter(pk=1).update(
            total_receivables=F('total_receivables') + diff_rec,
            total_payables=F('total_payables') + diff_pay
        )

@receiver(post_delete, sender=Party)
def party_post_delete(sender, instance, **kwargs):
    bal = instance.opening_balance or Decimal("0.00")
    if instance.opening_balance_side == 'Dr':
        SummaryStats.objects.filter(pk=1).update(total_receivables=F('total_receivables') - bal)
    else:
        SummaryStats.objects.filter(pk=1).update(total_payables=F('total_payables') - bal)

# 6. BankAccount Signals (Opening Balance -> Cash In Hand)
@receiver(pre_save, sender=BankAccount)
def bank_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['opening_balance', 'account_type', 'is_active'])

@receiver(post_save, sender=BankAccount)
def bank_post_save(sender, instance, created, **kwargs):
    def get_cash_impact(obj):
        if not obj or not getattr(obj, 'is_active', True): return 0
        if obj.account_type != BankAccount.CASH: return 0
        return obj.opening_balance or Decimal("0.00")

    class MockBank: pass
    old_obj = MockBank()
    old_obj.opening_balance = getattr(instance, '_orig_opening_balance', 0)
    old_obj.account_type = getattr(instance, '_orig_account_type', BankAccount.BANK)
    old_obj.is_active = getattr(instance, '_orig_is_active', True)
    
    old_c = get_cash_impact(old_obj)
    new_c = get_cash_impact(instance)
    
    diff = new_c - old_c
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') + diff)

@receiver(post_delete, sender=BankAccount)
def bank_post_delete(sender, instance, **kwargs):
    if instance.is_active and instance.account_type == BankAccount.CASH:
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') - (instance.opening_balance or 0))

# --- Original Signals ---

@receiver(pre_save, sender=SalesReturn)
def sr_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['net_total', 'status'])

@receiver(post_save, sender=SalesReturn)
def sr_post_save(sender, instance, created, **kwargs):
    old_total = getattr(instance, '_orig_net_total', Decimal("0.00")) or Decimal("0.00")
    old_status = getattr(instance, '_orig_status', None)
    new_total = instance.net_total or Decimal("0.00")
    new_status = instance.status

    # Sales Return reduces Receivables
    val_old = old_total if old_status != 'CANCELLED' else Decimal("0.00")
    val_new = new_total if new_status != 'CANCELLED' else Decimal("0.00")
    
    diff = val_new - val_old
    if diff != 0:
        # Subtract from receivables
        SummaryStats.objects.filter(pk=1).update(total_receivables=F('total_receivables') - diff)

    update_business_summary(instance.business_id)

@receiver(post_delete, sender=SalesReturn)
def sr_post_delete(sender, instance, **kwargs):
    if instance.status != 'CANCELLED':
        SummaryStats.objects.filter(pk=1).update(total_receivables=F('total_receivables') + (instance.net_total or 0))
    update_business_summary(instance.business_id)


@receiver(pre_save, sender=PurchaseReturn)
def pr_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['net_total', 'status'])

@receiver(post_save, sender=PurchaseReturn)
def pr_post_save(sender, instance, created, **kwargs):
    old_total = getattr(instance, '_orig_net_total', Decimal("0.00")) or Decimal("0.00")
    old_status = getattr(instance, '_orig_status', None)
    new_total = instance.net_total or Decimal("0.00")
    new_status = instance.status

    # Purchase Return reduces Payables
    val_old = old_total if old_status != 'CANCELLED' else Decimal("0.00")
    val_new = new_total if new_status != 'CANCELLED' else Decimal("0.00")
    
    diff = val_new - val_old
    if diff != 0:
        # Subtract from payables
        SummaryStats.objects.filter(pk=1).update(total_payables=F('total_payables') - diff)

    update_business_summary(instance.business_id)

@receiver(post_delete, sender=PurchaseReturn)
def pr_post_delete(sender, instance, **kwargs):
    if instance.status != 'CANCELLED':
        SummaryStats.objects.filter(pk=1).update(total_payables=F('total_payables') + (instance.net_total or 0))
    update_business_summary(instance.business_id)


def _handle_sales_order_business_change(sales_order, old_business_id, new_business_id):
    """
    Handle stock transfer when business changes on an existing sales order.
    
    When editing a sales order and changing the business:
    1. Return stock to the original business
    2. Deduct stock from the new business  
    3. Update order items to reference new business's product variants
    
    Args:
        sales_order: SalesOrder instance
        old_business_id: Original business ID
        new_business_id: New business ID
    """
    if not old_business_id or not new_business_id or old_business_id == new_business_id:
        return
    
    import logging
    logger = logging.getLogger(__name__)
    
    logger.info(
        f"Handling business change for Sales Order {sales_order.id}: "
        f"Business {old_business_id} -> {new_business_id}"
    )
    
    old_business = Business.objects.filter(pk=old_business_id).first()
    new_business = Business.objects.filter(pk=new_business_id).first()
    
    if not old_business or not new_business:
        logger.error("Cannot find old or new business for stock transfer")
        return
    
    items = sales_order.items.select_related('product', 'product__master_product').all()
    
    for item in items:
        old_product = item.product
        if not old_product or not old_product.master_product:
            logger.warning(
                f"Item {item.id} has no product or master_product, skipping stock transfer"
            )
            continue
        
        master = old_product.master_product
        
        # Find the new business's variant of this product
        try:
            new_product = Product.objects.get(
                master_product=master,
                business=new_business,
                is_deleted=False
            )
        except Product.DoesNotExist:
            logger.error(
                f"New business {new_business.name} does not have variant of "
                f"{old_product.name} (master: {master.id}). Cannot complete stock transfer."
            )
            # You could raise an exception here to block the business change
            # raise ValueError(f"Missing variant in new business: {old_product.name}")
            continue
        except Product.MultipleObjectsReturned:
            logger.error(
                f"Multiple variants found in {new_business.name} for master {master.id}"
            )
            continue
        
        # Calculate quantity to transfer (in base units)
        qty = (item.quantity or Decimal("0")) * (item.size_per_unit or Decimal("1"))
        
        if qty <= 0:
            continue
        
        logger.info(
            f"Transferring {qty} units of {old_product.name}: "
            f"{old_business.name} <- {qty} -> {new_business.name}"
        )
        
        # Return stock to old business (add back what was sold)
        old_product.stock_qty = (old_product.stock_qty or Decimal("0")) + qty
        old_product.save(update_fields=['stock_qty', 'updated_at'])
        
        # Deduct stock from new business
        new_product.stock_qty = (new_product.stock_qty or Decimal("0")) - qty
        new_product.save(update_fields=['stock_qty', 'updated_at'])
        
        # Update the order item to reference the new product variant
        item.product = new_product
        item.save(update_fields=['product'])
        
        logger.info(
            f"✓ Stock transferred: {old_product.name} "
            f"(Old stock: {old_product.stock_qty}, New stock: {new_product.stock_qty})"
        )
    
    logger.info(f"Completed stock transfer for Sales Order {sales_order.id}")


def update_business_summary(business_id):
    if not business_id:
        return

    from barkat.models import BusinessSummary, CashFlow, Product, Party
    from django.db.models import Q
    from barkat.models import BusinessSummary, CashFlow, Product, Party, BankAccount
    from barkat.services.balance_service import get_party_balances

    summary, created = BusinessSummary.objects.get_or_create(business_id=business_id)
    
    # Unified Cash/Bank Calculation from CashFlow
    # 1. Cash In Hand (Physical Cash + CASH-type BankAccounts)
    cash_in_hand_qs = CashFlow.objects.filter(
        Q(business_id=business_id),
        Q(bank_account__isnull=True) | Q(bank_account__account_type=BankAccount.CASH)
    ).filter(is_deleted=False)
    cash_in_hand = cash_in_hand_qs.aggregate(
        t=Sum(Case(
            When(flow_type=CashFlow.IN, then=F('amount')),
            When(flow_type=CashFlow.OUT, then=-F('amount')),
            default=Decimal('0.00'),
            output_field=DecimalField()
        ))
    )['t'] or Decimal('0.00')
    summary.cash_in_hand = cash_in_hand

    # 2. Bank Balance (Only BANK-type BankAccounts)
    bank_balance_qs = CashFlow.objects.filter(
        business_id=business_id, 
        bank_account__isnull=False,
        bank_account__account_type=BankAccount.BANK
    ).filter(is_deleted=False)
    bank_balance = bank_balance_qs.aggregate(
        t=Sum(Case(
            When(flow_type=CashFlow.IN, then=F('amount')),
            When(flow_type=CashFlow.OUT, then=-F('amount')),
            default=Decimal('0.00'),
            output_field=DecimalField()
        ))
    )['t'] or Decimal('0.00')
    summary.bank_balance = bank_balance

    # Add opening balances of BankAccounts linked to this business
    bank_acc_opening = BankAccount.objects.filter(
        business_id=business_id,
        account_type=BankAccount.BANK,
        is_active=True,
        is_deleted=False
    ).aggregate(s=Sum('opening_balance'))['s'] or Decimal('0.00')
    summary.bank_balance += bank_acc_opening

    cash_acc_opening = BankAccount.objects.filter(
        business_id=business_id,
        account_type=BankAccount.CASH,
        is_active=True,
        is_deleted=False
    ).aggregate(s=Sum('opening_balance'))['s'] or Decimal('0.00')
    summary.cash_in_hand += cash_acc_opening

    # 3. Inventory Value
    val = Product.objects.filter(
        business_id=business_id, 
        is_deleted=False,
        is_active=True
    ).aggregate(
        val=Sum(F('stock_qty') * F('purchase_price'))
    )['val'] or Decimal('0.00')
    summary.inventory_value = val

    # 4. Receivables & Payables (Reconciled)
    # We use get_party_balances for ALL parties and sum by Net Balance
    all_balances = get_party_balances(Party.objects.all(), business_id=business_id)
    
    # Receivables = Sum of positive net_balances (Dr)
    # Payables = Sum of negative net_balances (Cr)
    # Note: net_balance in service is final_dr - final_cr.
    # Positive -> Customer owes us (Receivable).
    # Negative -> We owe Supplier (Payable).
    agg = all_balances.aggregate(
        recv=Sum(Case(When(net_balance__gt=0, then=F('net_balance')), default=0, output_field=DecimalField())),
        pay=Sum(Case(When(net_balance__lt=0, then=-F('net_balance')), default=0, output_field=DecimalField()))
    )
    
    summary.total_receivables = agg['recv'] or Decimal('0.00')
    summary.total_payables = agg['pay'] or Decimal('0.00')

    summary.save()

# --- Signal Receivers ---

@receiver(post_save, sender=SalesOrder)
@receiver(post_delete, sender=SalesOrder)
def on_so_change(sender, instance, **kwargs):
    update_business_summary(instance.business_id)
    if instance.customer_id: update_party_balance(instance.customer_id)

@receiver(post_save, sender=SalesInvoice)
@receiver(post_delete, sender=SalesInvoice)
def on_inv_change(sender, instance, **kwargs):
    update_business_summary(instance.business_id)
    if instance.customer_id: update_party_balance(instance.customer_id)

@receiver(post_save, sender=PurchaseOrder)
@receiver(post_delete, sender=PurchaseOrder)
def on_po_change(sender, instance, **kwargs):
    update_business_summary(instance.business_id)
    if instance.supplier_id: update_party_balance(instance.supplier_id)

@receiver(post_save, sender=Payment)
@receiver(post_delete, sender=Payment)
def on_payment_change(sender, instance, **kwargs):
    update_business_summary(instance.business_id)
    if instance.party_id: update_party_balance(instance.party_id)

@receiver(post_save, sender=Expense)
@receiver(post_delete, sender=Expense)
def on_expense_change(sender, instance, **kwargs):
    update_business_summary(instance.business_id)

@receiver(pre_save, sender=Product)
def product_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['stock_qty', 'purchase_price', 'is_active', 'is_deleted'])

@receiver(post_save, sender=Product)
def on_product_change(sender, instance, created, **kwargs):
    def get_val(obj):
        if not obj or getattr(obj, 'is_deleted', False):
            return Decimal("0.00")
        qty = Decimal(str(obj.stock_qty or 0))
        price = Decimal(str(obj.purchase_price or 0))
        return qty * price

    class MockProd: pass
    old_obj = MockProd()
    old_obj.stock_qty = getattr(instance, '_orig_stock_qty', 0)
    old_obj.purchase_price = getattr(instance, '_orig_purchase_price', 0)
    old_obj.is_active = getattr(instance, '_orig_is_active', True)
    old_obj.is_deleted = getattr(instance, '_orig_is_deleted', False)
    
    old_val = get_val(old_obj)
    new_val = get_val(instance)
    
    diff = new_val - old_val
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(total_inventory_valuation=F('total_inventory_valuation') + diff)

    update_business_summary(instance.business_id)

@receiver(post_save, sender=StockMove)
def on_stock_move(sender, instance, **kwargs):
    if instance.status == 'POSTED':
        if instance.source_business_id: update_business_summary(instance.source_business_id)
        if instance.dest_business_id: update_business_summary(instance.dest_business_id)

@receiver(pre_save, sender=BankMovement)
def bm_pre_save(sender, instance, **kwargs):
    capture_orig(instance, ['amount', 'movement_type', 'business_id'])

@receiver(post_save, sender=BankMovement)
def bm_post_save(sender, instance, created, **kwargs):
    def get_cash_impact(obj):
        if not obj: return 0
        amt = obj.amount or Decimal("0.00")
        mtype = (obj.movement_type or "").lower()
        if mtype in ("deposit", "cash_deposit"):
            return -amt
        elif mtype in ("withdraw", "withdrawal", "cash_withdrawal"):
            return amt
        return 0

    class MockBM: pass
    old_obj = MockBM()
    old_obj.amount = getattr(instance, '_orig_amount', 0)
    old_obj.movement_type = getattr(instance, '_orig_movement_type', None)
    
    old_c = get_cash_impact(old_obj)
    new_c = get_cash_impact(instance)
    
    diff = new_c - old_c
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') + diff)

    # Business summary update
    if instance.business_id:
        update_business_summary(instance.business_id)
    if hasattr(instance, '_orig_business_id') and instance._orig_business_id and instance._orig_business_id != instance.business_id:
        update_business_summary(instance._orig_business_id)
    
    # Existing party balance update
    if instance.party_id: 
        update_party_balance(instance.party_id)
    
    # If linked to PO
    if instance.purchase_order_id:
        update_business_summary(instance.purchase_order.business_id)

@receiver(post_delete, sender=BankMovement)
def bm_post_delete(sender, instance, **kwargs):
    amt = instance.amount or Decimal("0.00")
    mtype = (instance.movement_type or "").lower()
    diff = 0
    if mtype in ("deposit", "cash_deposit"):
        diff = amt # Reverse negative impact
    elif mtype in ("withdraw", "withdrawal", "cash_withdrawal"):
        diff = -amt # Reverse positive impact
    
    if diff != 0:
        SummaryStats.objects.filter(pk=1).update(cash_in_hand=F('cash_in_hand') + diff)
    
    if instance.business_id:
        update_business_summary(instance.business_id)
    if instance.party_id: 
        update_party_balance(instance.party_id)
    if instance.purchase_order_id:
        update_business_summary(instance.purchase_order.business_id)


# ==========================================
# Party Balance Caching Signals (Optimization)
# ==========================================

def update_party_balance(party_id):
    """
    Recalculates and caches the party balance.
    """
    if not party_id:
        return
        
    qs = Party.objects.filter(pk=party_id)
    # Calculate global balance (business_id=None)
    qs = get_party_balances(qs) 
    
    party = qs.first()
    if party:
        net = party.net_balance or Decimal("0.00")
        
        # We must use update() to avoid triggering post_save signal recursion if we had one on Party
        # But currently we don't have a signal on Party save that triggers this.
        # Still, update() is cleaner for a single field update.
        Party.objects.filter(pk=party_id).update(
            cached_balance=net,
            cached_balance_updated_at=timezone.now()
        )

@receiver(post_save, sender=SalesOrder)
@receiver(post_delete, sender=SalesOrder)
def on_so_party_update(sender, instance, **kwargs):
    if instance.customer_id:
        update_party_balance(instance.customer_id)

@receiver(post_save, sender=SalesInvoice)
@receiver(post_delete, sender=SalesInvoice)
def on_inv_party_update(sender, instance, **kwargs):
    if instance.customer_id:
        update_party_balance(instance.customer_id)

@receiver(post_save, sender=PurchaseOrder)
@receiver(post_delete, sender=PurchaseOrder)
def on_po_party_update(sender, instance, **kwargs):
    if instance.supplier_id:
        update_party_balance(instance.supplier_id)

@receiver(post_save, sender=PurchaseReturn)
@receiver(post_delete, sender=PurchaseReturn)
def on_pr_party_update(sender, instance, **kwargs):
    if instance.supplier_id:
        update_party_balance(instance.supplier_id)

@receiver(post_save, sender=SalesReturn)
@receiver(post_delete, sender=SalesReturn)
def on_sr_party_update(sender, instance, **kwargs):
    if instance.customer_id:
        update_party_balance(instance.customer_id)

@receiver(post_save, sender=Payment)
@receiver(post_delete, sender=Payment)
def on_pay_party_update(sender, instance, **kwargs):
    if instance.party_id:
        update_party_balance(instance.party_id)

@receiver(post_save, sender=BankMovement)
@receiver(post_delete, sender=BankMovement)
def on_bm_party_update(sender, instance, **kwargs):
    # Only relevance if movement_type is CHEQUE_PAYMENT and party is set
    # Or generically if it affects party
    if instance.party_id:
        update_party_balance(instance.party_id)
@receiver(post_save, sender=Business)
def business_post_save(sender, instance, created, **kwargs):
    """
    Ensure every Business has an associated Party record for internal transactions.
    """
    if not instance.associated_party:
        # Avoid recursion; check if a party already represents this business but isn't linked yet
        from .models import Party
        party = Party.objects.filter(represented_business=instance).first()
        
        if not party:
            party = Party.objects.create(
                type=Party.BOTH,
                display_name=instance.name,
                legal_name=instance.legal_name or instance.name,
                phone=instance.phone,
                email=instance.email,
                address=instance.address,
                gst_number=instance.ntn,
            )
        
        # Link the party to the business using update to avoid re-triggering signals
        sender.objects.filter(pk=instance.pk).update(associated_party=party)
    else:
        # Sync business details to the associated party
        party = instance.associated_party
        updated = False
        if party.display_name != instance.name:
            party.display_name = instance.name
            updated = True
        if party.legal_name != (instance.legal_name or instance.name):
            party.legal_name = instance.legal_name or instance.name
            updated = True
        if party.phone != instance.phone:
            party.phone = instance.phone
            updated = True
        if party.email != instance.email:
            party.email = instance.email
            updated = True
        if party.address != instance.address:
            party.address = instance.address
            updated = True
        if party.gst_number != instance.ntn:
            party.gst_number = instance.ntn
            updated = True
        
        if updated:
            party.save(update_fields=['display_name', 'legal_name', 'phone', 'email', 'address', 'gst_number', 'updated_at'])

@receiver(post_save, sender=MasterProduct)
def master_product_post_save(sender, instance, **kwargs):
    """
    When a MasterProduct is updated, sync its shared attributes to all its variants (Product records).
    """
    variants = instance.variants.all()
    for variant in variants:
        updated = False
        if variant.name != instance.name:
            variant.name = instance.name
            updated = True
        if variant.company_name != instance.company_name:
            variant.company_name = instance.company_name
            updated = True
        if variant.uom != instance.uom:
            variant.uom = instance.uom
            updated = True
        if variant.is_serialized != instance.is_serialized:
            variant.is_serialized = instance.is_serialized
            updated = True
        if variant.has_expiry != instance.has_expiry:
            variant.has_expiry = instance.has_expiry
            updated = True
        if variant.bulk_uom != instance.bulk_uom:
            variant.bulk_uom = instance.bulk_uom
            updated = True
        if variant.default_bulk_size != instance.default_bulk_size:
            variant.default_bulk_size = instance.default_bulk_size
            updated = True
        if hasattr(instance, 'barcode') and variant.barcode != instance.barcode:
            variant.barcode = instance.barcode
            updated = True
        
        if updated:
            variant.save(update_fields=[
                'name', 'company_name', 'uom', 'is_serialized', 
                'has_expiry', 'bulk_uom', 'default_bulk_size', 'barcode', 'updated_at'
            ])

@receiver(post_save, sender=Product)
def product_post_save(sender, instance, created, **kwargs):
    """
    If a Product variant is updated, ensure its shared attributes are synced back to the MasterProduct.
    The MasterProduct signal will then handle syncing to other variants.
    """
    if getattr(instance, 'master_product', None):
        master = instance.master_product
        updated = False
        if master.name != instance.name:
            master.name = instance.name
            updated = True
        if master.company_name != instance.company_name:
            master.company_name = instance.company_name
            updated = True
        if master.uom != instance.uom:
            master.uom = instance.uom
            updated = True
        if master.is_serialized != instance.is_serialized:
            master.is_serialized = instance.is_serialized
            updated = True
        if master.has_expiry != instance.has_expiry:
            master.has_expiry = instance.has_expiry
            updated = True
        if master.bulk_uom != instance.bulk_uom:
            master.bulk_uom = instance.bulk_uom
            updated = True
        if master.default_bulk_size != instance.default_bulk_size:
            master.default_bulk_size = instance.default_bulk_size
            updated = True
        if hasattr(master, 'barcode') and master.barcode != instance.barcode:
            master.barcode = instance.barcode
            updated = True
        
        if updated:
            master.save(update_fields=[
                'name', 'company_name', 'uom', 'is_serialized', 
                'has_expiry', 'bulk_uom', 'default_bulk_size', 'barcode', 'updated_at'
            ])

# ---------------------------------------------------------
# Business-as-Party Auto-Linking
# ---------------------------------------------------------
@receiver(post_save, sender=Business)
def create_party_for_business(sender, instance, created, **kwargs):
    """
    Automatically create or update a Party record for each Business.
    This allows businesses to purchase from each other.
    """
    if not instance.associated_party:
        # Check if an existing Party with the same name exists (case-insensitive)
        party = Party.objects.filter(
            display_name__iexact=instance.name,
            is_deleted=False
        ).first()
        
        if not party:
            # Create a new Party for this business
            party = Party.objects.create(
                type=Party.BOTH,
                display_name=f"{instance.name} (Internal)",
                legal_name=instance.legal_name or instance.name,
                phone=instance.phone,
                email=instance.email,
                address=instance.address,
                gst_number=instance.sales_tax_reg or "",
                default_business=instance,
            )
        
        # Link the business to the party
        instance.associated_party = party
        Business.objects.filter(pk=instance.pk).update(associated_party=party)
    else:
        # Update existing party if business details changed
        party = instance.associated_party
        updated = False
        
        new_display_name = f"{instance.name} (Internal)"
        if party.display_name != new_display_name:
            party.display_name = new_display_name
            updated = True
        
        if party.legal_name != (instance.legal_name or instance.name):
            party.legal_name = instance.legal_name or instance.name
            updated = True
        
        if party.phone != instance.phone:
            party.phone = instance.phone
            updated = True
        
        if party.email != instance.email:
            party.email = instance.email
            updated = True
        
        if party.address != instance.address:
            party.address = instance.address
            updated = True
        
        if party.gst_number != (instance.sales_tax_reg or ""):
            party.gst_number = instance.sales_tax_reg or ""
            updated = True
        
        if updated:
            party.save(update_fields=[
                'display_name', 'legal_name', 'phone', 
                'email', 'address', 'gst_number', 'updated_at'
            ])
