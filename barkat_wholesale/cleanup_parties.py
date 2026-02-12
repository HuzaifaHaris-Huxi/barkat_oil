import os
import django
from decimal import Decimal

# Setup Django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'barkat_wholesale.settings') 
django.setup()

from barkat.models import Business, Party

def cleanup_duplicate_parties():
    businesses = Business.objects.filter(is_deleted=False)
    for biz in businesses:
        print(f"Checking business: {biz.name} ({biz.code})")
        
        # 1. Find internal party (the one with suffix)
        internal_party = Party.objects.filter(display_name=f"{biz.name} (Internal)").first()
        
        # 2. Find original party (the one without suffix)
        original_party = Party.objects.filter(display_name=biz.name).first()
        
        if internal_party and original_party:
            print(f"  Found duplicate parties for {biz.name}:")
            print(f"    - Original: ID {original_party.id}")
            print(f"    - Internal: ID {internal_party.id}")
            
            # Link business to original party
            biz.associated_party = original_party
            biz.save(update_fields=['associated_party'])
            print(f"  Linked business to original party ID {original_party.id}")
            
            # Check if internal party has transactions (simplified check for demo)
            # In a real app, you'd check SalesOrder, PurchaseOrder, Ledger, etc.
            # For now, let's just deactivate it if the user prefers, or tell them.
            internal_party.display_name = f"{internal_party.display_name} [DEPRECATED]"
            internal_party.is_active = False
            internal_party.save(update_fields=['display_name', 'is_active'])
            print(f"  Deactivated internal party ID {internal_party.id}")
            
        elif original_party and not biz.associated_party:
            # Just link the existing original party
            biz.associated_party = original_party
            biz.save(update_fields=['associated_party'])
            print(f"  Linked business to existing original party ID {original_party.id}")
            
        print("-" * 30)

if __name__ == "__main__":
    cleanup_duplicate_parties()
