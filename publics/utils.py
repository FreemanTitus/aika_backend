from django.db.models import Q
from django.utils import timezone
from typing import Optional
from datetime import datetime



def featured_landing_merchant_q(now: Optional[datetime] = None) -> Q:
    now = now or timezone.now()
    return Q(
        is_approved=True,
        is_active_store=True,
        vendorsubscription__is_active=True,
        vendorsubscription__subscription_expires_at__gt=now,
        vendorsubscription__plan__has_featured_placement=True,
    )