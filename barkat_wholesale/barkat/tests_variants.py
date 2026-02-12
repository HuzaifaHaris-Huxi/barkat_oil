from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from decimal import Decimal
from django.contrib.auth.models import User
from .models import (
    Business, Party, Product, MasterProduct, UnitOfMeasure, ProductCategory, PurchaseOrder
)
from .forms import ProductForm

class ProductVariantTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username="admin", password="password", email="admin@example.com")
        self.uom = UnitOfMeasure.objects.create(name="Kg", code="KG")
        
        # Create two businesses
        self.biz_a = Business.objects.create(name="Business A", code="BA")
        self.biz_b = Business.objects.create(name="Business B", code="BB")

    def test_business_auto_party(self):
        """Verify that a Party is created for each Business."""
        self.biz_a.refresh_from_db()
        self.assertIsNotNone(self.biz_a.associated_party)
        self.assertEqual(self.biz_a.associated_party.display_name, "Business A")
        self.assertEqual(self.biz_a.associated_party.type, Party.BOTH)

    def test_cross_business_variant_creation(self):
        """Verify that creating a product in multiple businesses works."""
        # We'll simulate the form save
        form_data = {
            'business': self.biz_a.id,
            'name': 'Shared Product',
            'uom': self.uom.id,
            'purchase_price': '10.00',
            'sale_price': '15.00',
            'other_businesses': [self.biz_b.id],
            'default_bulk_size': '1.000000',
            'min_stock': '0.000000',
        }
        
        # We need a category for the primary business
        cat_a = ProductCategory.objects.create(name="Cat A", business=self.biz_a)
        form_data['category'] = cat_a.id
        
        form = ProductForm(data=form_data)
        self.assertTrue(form.is_valid(), form.errors)
        
        product_a = form.save()
        
        # Verify MasterProduct was created
        self.assertIsNotNone(product_a.master_product)
        master = product_a.master_product
        self.assertEqual(master.name, 'Shared Product')
        
        # Verify Variant in Business B was created
        product_b = Product.objects.filter(business=self.biz_b, master_product=master).first()
        self.assertIsNotNone(product_b)
        self.assertEqual(product_b.name, 'Shared Product')
        self.assertEqual(product_b.purchase_price, Decimal('10.00'))

    def test_variant_synchronization(self):
        """Verify that updating one variant syncs others via MasterProduct."""
        master = MasterProduct.objects.create(name="Old Name", uom=self.uom)
        p1 = Product.objects.create(name="Old Name", business=self.biz_a, master_product=master, uom=self.uom)
        p2 = Product.objects.create(name="Old Name", business=self.biz_b, master_product=master, uom=self.uom)
        
        # Update p1 name
        p1.name = "New Name"
        p1.save()
        
        # Verify p2 name is updated via signal
        p2.refresh_from_db()
        self.assertEqual(p2.name, "New Name")
        
        # Verify MasterProduct is updated
        master.refresh_from_db()
        self.assertEqual(master.name, "New Name")

    def test_independent_pricing(self):
        """Verify that pricing and stock can be changed independently."""
        master = MasterProduct.objects.create(name="Product X", uom=self.uom)
        p1 = Product.objects.create(name="Product X", business=self.biz_a, master_product=master, uom=self.uom, sale_price=10)
        p2 = Product.objects.create(name="Product X", business=self.biz_b, master_product=master, uom=self.uom, sale_price=20)
        
        # Update p1 price
        p1.sale_price = 15
        p1.save()
        
        # Verify p2 price remains 20
        p2.refresh_from_db()
        self.assertEqual(p2.sale_price, 20)

    def test_internal_purchase_workflow(self):
        """Verify that Business A can purchase from Business B."""
        # Refresh biz_b to get associated_party
        self.biz_b.refresh_from_db()
        
        # Business A wants to buy "Product X" from Business B
        master = MasterProduct.objects.create(name="Product X", uom=self.uom)
        prod_a = Product.objects.create(name="Product X", business=self.biz_a, master_product=master, uom=self.uom)
        prod_b = Product.objects.create(name="Product X", business=self.biz_b, master_product=master, uom=self.uom)
        
        # Business B is the vendor for Business A
        po = PurchaseOrder.objects.create(
            business=self.biz_a,
            supplier=self.biz_b.associated_party,
            created_by=self.user,
            updated_by=self.user
        )
        
        self.assertEqual(po.supplier, self.biz_b.associated_party)
        self.assertEqual(po.business, self.biz_a)
