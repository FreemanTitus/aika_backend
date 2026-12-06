import logging
from typing import Optional
from django.db import transaction
from .models import RideBooking, SendPackage
from .schemas import RideBookingInput, SendPackageInput

try:
    from .realtime import broadcast_new_booking_to_riders
except ImportError:
    broadcast_new_booking_to_riders = None

logger = logging.getLogger(__name__)


class BookingService:
    @staticmethod
    def _serialize_rider(rider) -> tuple[Optional[str], Optional[str]]:
        if not rider:
            return None, None
        user = getattr(rider, "user", None)
        name = (
            getattr(rider, "full_name", None)
            or (f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip() if user else "")
            or "Assigned Aika Rider"
        )
        phone = getattr(rider, "phone_number", None) or getattr(user, "phone_number", None)
        return name, phone

    @classmethod
    def serialize_booking(cls, booking, booking_type: str) -> dict:
        rider_name, rider_phone = cls._serialize_rider(booking.assigned_rider)
        is_delivery = booking_type == "delivery"

        return {
            "booking_type": booking_type,
            "booking_reference": booking.booking_reference,
            "status": booking.status,
            "status_label": booking.get_status_display(),
            "customer_name": booking.customer_name,
            "customer_phone": booking.customer_phone,
            "pickup_address": booking.pickup_address,
            "dropoff_address": booking.dropoff_address,
            "fare_amount": float(booking.fare_amount),
            "receiver_name": getattr(booking, "receiver_name", None) if is_delivery else None,
            "receiver_phone": getattr(booking, "receiver_phone", None) if is_delivery else None,
            "package_description": getattr(booking, "package_description", None) if is_delivery else None,
            "is_cash_on_delivery": bool(getattr(booking, "is_cash_on_delivery", False)) if is_delivery else False,
            "cod_amount": float(getattr(booking, "cod_amount", 0) or 0) if is_delivery else 0.0,
            "assigned_rider_name": rider_name,
            "assigned_rider_phone": rider_phone,
            "created_at": booking.created_at.isoformat(),
        }

    @staticmethod
    def _schedule_rider_broadcast(booking, booking_type: str, user=None) -> None:
        if broadcast_new_booking_to_riders is None:
            logger.warning("broadcast_new_booking_to_riders is not imported; skipping live rider broadcast.")
            return

        transaction.on_commit(
            lambda: broadcast_new_booking_to_riders(
                booking=booking,
                booking_type=booking_type,
                user=user,
            )
        )

    @classmethod
    def create_ride(cls, data: RideBookingInput, user=None) -> RideBooking:
        with transaction.atomic():
            booking = RideBooking.objects.create(
                user=user,
                customer_name=data.customer_name,
                customer_phone=data.customer_phone,
                pickup_address=data.pickup_address,
                dropoff_address=data.dropoff_address,
                fare_amount=data.fare_amount,
            )
            cls._schedule_rider_broadcast(booking, booking_type="ride", user=user)
            return booking

    @classmethod
    def create_package_delivery(cls, data: SendPackageInput, user=None) -> SendPackage:
        with transaction.atomic():
            booking = SendPackage.objects.create(
                user=user,
                customer_name=data.customer_name,
                customer_phone=data.customer_phone,
                pickup_address=data.pickup_address,
                dropoff_address=data.dropoff_address,
                fare_amount=data.fare_amount,
                receiver_name=data.receiver_name,
                receiver_phone=data.receiver_phone,
                package_description=data.package_description,
                is_cash_on_delivery=data.is_cash_on_delivery,
                cod_amount=data.cod_amount if data.is_cash_on_delivery else 0,
            )
            cls._schedule_rider_broadcast(booking, booking_type="delivery", user=user)
            return booking

    @classmethod
    def lookup_by_reference(cls, booking_reference: str) -> Optional[dict]:
        if not booking_reference:
            return None

        delivery = (
            SendPackage.objects.select_related("assigned_rider", "assigned_rider__user")
            .filter(booking_reference=booking_reference)
            .first()
        )
        if delivery:
            return cls.serialize_booking(delivery, booking_type="delivery")

        ride = (
            RideBooking.objects.select_related("assigned_rider", "assigned_rider__user")
            .filter(booking_reference=booking_reference)
            .first()
        )
        if ride:
            return cls.serialize_booking(ride, booking_type="ride")

        return None

    @classmethod
    def list_user_bookings(cls, user, booking_type: Optional[str] = None) -> list[dict]:
        results = []

        if booking_type in (None, "", "delivery"):
            deliveries = (
                SendPackage.objects.filter(user=user)
                .select_related("assigned_rider", "assigned_rider__user")
                .order_by("-created_at")[:20]
            )
            results.extend(cls.serialize_booking(d, "delivery") for d in deliveries)

        if booking_type in (None, "", "ride"):
            rides = (
                RideBooking.objects.filter(user=user)
                .select_related("assigned_rider", "assigned_rider__user")
                .order_by("-created_at")[:20]
            )
            results.extend(cls.serialize_booking(r, "ride") for r in rides)

        results.sort(key=lambda item: item["created_at"], reverse=True)
        return results[:25]