# barkat/management/commands/link_businesses_to_parties.py
"""
Management command to create Party records for existing businesses.
Run this once after deploying the business-as-party feature.

Usage:
    python manage.py link_businesses_to_parties
"""

from django.core.management.base import BaseCommand
from barkat.models import Business, Party


class Command(BaseCommand):
    help = 'Create Party records for existing businesses that don\'t have them'

    def handle(self, *args, **options):
        businesses_without_party = Business.objects.filter(
            is_deleted=False,
            associated_party__isnull=True
        )
        
        count = businesses_without_party.count()
        self.stdout.write(f"Found {count} businesses without associated parties...")
        
        for business in businesses_without_party:
            party = Party.objects.create(
                type=Party.BOTH,
                display_name=f"{business.name} (Internal)",
                legal_name=business.legal_name or business.name,
                phone=business.phone,
                email=business.email,
                address=business.address,
                gst_number=business.sales_tax_reg or "",
                default_business=business,
            )
            
            business.associated_party = party
            business.save()
            
            self.stdout.write(
                self.style.SUCCESS(
                    f"✓ Created party '{party.display_name}' for business '{business.name}'"
                )
            )
        
        self.stdout.write(
            self.style.SUCCESS(
                f"\nSuccessfully linked {count} businesses to parties!"
            )
        )
