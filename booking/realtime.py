import logging
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from accounts.models import CoverageArea  # adjust import path if CoverageArea lives elsewhere

logger = logging.getLogger(__name__)


def _resolve_booking_hub_info(booking, user=None) -> tuple[list[int], list[str]]:
    """
    Resolves matching hub IDs and hub names so the rider dashboard can filter
    live WebSocket jobs against the connected rider's regional hub.
    """
    hub_ids = set()
    hub_names = set()

    if getattr(booking, "base_location_id", None):
        hub_ids.add(int(booking.base_location_id))
        base_loc = getattr(booking, "base_location", None)
        if base_loc and getattr(base_loc, "name", None):
            hub_names.add(str(base_loc.name).strip())

    if user and getattr(user, "base_location_id", None):
        hub_ids.add(int(user.base_location_id))
        user_loc = getattr(user, "base_location", None)
        if user_loc and getattr(user_loc, "name", None):
            hub_names.add(str(user_loc.name).strip())

    pickup_text = (getattr(booking, "pickup_address", "") or "").strip()
    if pickup_text:
        for area in CoverageArea.objects.filter(is_active=True).only("id", "name"):
            area_name = (area.name or "").strip()
            if area_name and area_name.lower() in pickup_text.lower():
                hub_ids.add(int(area.id))
                hub_names.add(area_name)

    return list(hub_ids), list(hub_names)


def broadcast_new_booking_to_riders(booking, booking_type: str, user=None) -> None:
    """
    Broadcasts a newly created RideBooking or SendPackage to `rider_job_pool`
    using `send_order_alert` so `RiderDashboardConsumer` pushes it live to riders.
    """
    channel_layer = get_channel_layer()
    if not channel_layer:
        logger.warning("Channel layer not configured; skipping rider WebSocket broadcast.")
        return

    is_delivery = booking_type == "delivery"
    normalized_type = "package_delivery" if is_delivery else "ride"
    hub_ids, hub_names = _resolve_booking_hub_info(booking, user=user)

    order_item = {
        "id": booking.id,
        "booking_type": normalized_type,
        "order_reference": booking.booking_reference,
        "marketplace_id": "N/A",
        "sender_name": booking.customer_name,
        "customer_phone": booking.customer_phone,
        "pickup_address": booking.pickup_address,
        "receiver_name": booking.receiver_name if is_delivery else booking.customer_name,
        "receiver_phone": booking.receiver_phone if is_delivery else booking.customer_phone,
        "delivery_address": booking.dropoff_address,
        "package_description": (
            booking.package_description if is_delivery else "Passenger Bike Ride"
        ),
        "delivery_fee": float(booking.fare_amount),
        "is_cash_on_delivery": bool(getattr(booking, "is_cash_on_delivery", False)) if is_delivery else False,
        "cod_amount": float(getattr(booking, "cod_amount", 0) or 0) if is_delivery else 0.0,
        "status": booking.status,
        "created_at": booking.created_at.isoformat(),
        "hub_ids": hub_ids,
        "hub_names": hub_names,
    }

    payload = {
        "event": "new_available_order",
        "booking_type": normalized_type,
        "order_reference": booking.booking_reference,
        "hub_ids": hub_ids,
        "hub_names": hub_names,
        "order": order_item,
    }

    try:
        async_to_sync(channel_layer.group_send)(
            "rider_job_pool",
            {
                "type": "send_order_alert",
                "payload": payload,
            },
        )
    except Exception:
        logger.exception(
            "Failed sending booking %s to rider_job_pool",
            booking.booking_reference,
        )