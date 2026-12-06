import secrets
from django.db import models
from decimal import Decimal
from django.conf import settings


class AbstractBooking(models.Model):
    """
    Abstract base model containing common fields for both rides and package deliveries.
    """
    class BookingStatus(models.TextChoices):
        PENDING = 'pending', 'Pending Admin Assignment'
        ASSIGNED = 'assigned', 'Rider Assigned'
        IN_TRANSIT = 'in_transit', 'In Transit'
        COMPLETED = 'completed', 'Completed'
        CANCELLED = 'cancelled', 'Cancelled'

    booking_reference = models.CharField(max_length=15, unique=True, db_index=True)

    # Who is making the request (Null if requested anonymously from homepage)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='%(class)s_bookings'
    )

    # Core contact information
    customer_name = models.CharField(max_length=255, help_text="Passenger name or Sender name")
    customer_phone = models.CharField(max_length=20)

    # Geographic locations
    pickup_address = models.TextField(default="")
    dropoff_address = models.TextField(default="")
    pickup_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    pickup_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    dropoff_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    dropoff_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    # Financials & Dispatch Info
    fare_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Total price of the ride or delivery"
    )
    is_paid = models.BooleanField(default=False)
    payment_reference = models.CharField(max_length=100, blank=True, default="")

    assigned_rider = models.ForeignKey(
        'rider.RiderProfile',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='%(class)s_assigned'
    )
    status = models.CharField(
        max_length=20,
        choices=BookingStatus.choices,
        default=BookingStatus.PENDING,
        db_index=True
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.booking_reference:
            while True:
                potential_ref = f"{secrets.randbelow(10**15):015d}"
                if not self.__class__.objects.filter(booking_reference=potential_ref).exists():
                    self.booking_reference = potential_ref
                    break
        super().save(*args, **kwargs)


class RideBooking(AbstractBooking):
    """
    Handles cross-town passenger motorcycle bookings.
    """
    notes = models.TextField(blank=True, default="", help_text="Optional pickup landmark or rider note")

    def __str__(self):
        return f"TRIP {self.booking_reference} - {self.status}"


class SendPackage(AbstractBooking):
    """
    Handles merchant and individual package deliveries / errand loops.
    """
    receiver_name = models.CharField(max_length=255)
    receiver_phone = models.CharField(max_length=20)
    package_description = models.TextField(help_text="e.g., Laptop, Food parcels")
    is_cash_on_delivery = models.BooleanField(default=False)
    cod_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)

    def __str__(self):
        return f"DELIVERY {self.booking_reference} - {self.status}"
    

class LearnedLandmark(models.Model):
    """
    Captures GPS coordinates for named addresses/landmarks from actual rider pickups and drop-offs.
    """
    normalized_name = models.CharField(max_length=255, unique=True, db_index=True)
    display_name = models.CharField(max_length=255)
    hub_name = models.CharField(max_length=120, blank=True, default="", db_index=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    sample_count = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.display_name} ({self.latitude}, {self.longitude})"


class LearnedRouteDistance(models.Model):
    """
    Stores observed distances between two landmarks recorded during completed trips.
    """
    origin = models.ForeignKey(LearnedLandmark, on_delete=models.CASCADE, related_name="routes_from")
    destination = models.ForeignKey(LearnedLandmark, on_delete=models.CASCADE, related_name="routes_to")
    distance_km = models.DecimalField(max_digits=7, decimal_places=2)
    sample_count = models.PositiveIntegerField(default=1)
    last_fare_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("origin", "destination")

    def __str__(self):
        return f"{self.origin.display_name} -> {self.destination.display_name}: {self.distance_km} km"


class RouteCoordinateLog(models.Model):
    """
    Records rider GPS pings across a trip lifecycle:
    accepted -> picked_up -> in_transit -> completed/delivered.
    """
    reference = models.CharField(max_length=64, db_index=True)
    record_kind = models.CharField(max_length=24, db_index=True)  # 'order', 'package', 'ride'
    stage = models.CharField(max_length=24, db_index=True)        # 'accepted', 'picked_up', 'ping', 'completed'
    rider = models.ForeignKey(
        "rider.RiderProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="coordinate_logs",
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.reference} [{self.stage}] ({self.latitude}, {self.longitude})"