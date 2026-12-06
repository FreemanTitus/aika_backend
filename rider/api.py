import logging

import httpx
from django.conf import settings
from ninja import Router
from django.core.exceptions import FieldDoesNotExist
from ninja.errors import HttpError
from django.db import transaction
from asgiref.sync import sync_to_async
from .models import RiderProfile, RiderPaymentAccount, RiderWallet
from marketplace.models import MarketplaceOrder
from .schemas import RiderDashboardResponse, RiderStatusSchema, ActiveOrdersListSchema, RiderPreferencesSchema
from order.models import Order
from booking.models import RideBooking, SendPackage
from booking.telemetry import track_on_complete, track_on_pickup
from accounts.utils import JWTAuth
from marketing.models import UserNotification
from channels.layers import get_channel_layer
from wallet.utils import process_order_revenue_split
from django.db.models import Count, Sum, Q
from decimal import Decimal


logger = logging.getLogger(__name__)

router = Router(tags=["Riders"], auth=JWTAuth())

def _has_model_field(model, field_name: str) -> bool:
    try:
        model._meta.get_field(field_name)
        return True
    except FieldDoesNotExist:
        return False

def _build_booking_region_filter(model_cls, rider_location_id: int, rider_hub_name: str) -> Q:
    """
    Matches bookings where the requesting user belongs to the rider's hub
    or the pickup address contains the hub name (covers guest homepage bookings).
    """
    q = Q(user__base_location_id=rider_location_id)
    if _has_model_field(model_cls, 'base_location'):
        q |= Q(base_location_id=rider_location_id)
    if rider_hub_name:
        q |= Q(pickup_address__icontains=rider_hub_name)
    return q

def get_rider_wallet_stats(rider):
    """
    Computes financial statistics for a rider, pulling the actual spendable 
    balance directly from the persistent RiderWallet model.
    """
    # 1. Fetch or get the actual persistent wallet record
    wallet, _ = RiderWallet.objects.get_or_create(rider=rider, defaults={'balance': Decimal('0.00'), 'total_earned': Decimal('0.00')})

    # 2. Filter for successfully delivered or completed orders assigned to this rider for counts/commissions
    delivered_orders = Order.objects.filter(
        assigned_rider=rider, 
        status__in=[Order.OrderStatus.DELIVERED, Order.OrderStatus.COMPLETED]
    )

    stats = delivered_orders.aggregate(
        total_deliveries=Count('id'),
        platform_commission_total=Sum('platform_fee')
    )

    total_deliveries = stats['total_deliveries'] or 0
    platform_commission = stats['platform_commission_total'] or Decimal('0.00')
    
    # Use wallet.balance and wallet.total_earned from the database table
    rider_balance = wallet.balance
    gross_volume = rider_balance + platform_commission

    return {
        "wallet_balance": float(rider_balance),
        "total_deliveries": total_deliveries,
        "platform_commission_withheld": float(platform_commission),
        "gross_delivery_volume": float(gross_volume)
    }

@router.get("/dashboard", response=RiderDashboardResponse)
def get_rider_dashboard(request):
    user = request.user

    if not user.is_authenticated:
        raise HttpError(403, 'Forbidden')

    try:
        rider = RiderProfile.objects.select_related('user', 'user__base_location').get(user=user)
    except RiderProfile.DoesNotExist:
        raise HttpError(403, 'Forbidden: Rider profile not found')

    wallet_stats = get_rider_wallet_stats(rider)
    active_statuses = [
        Order.OrderStatus.ASSIGNED,
        Order.OrderStatus.IN_TRANSIT,
    ]

    active_deliveries = []

    # 1. Standard / Marketplace Logistics Orders
    orders_qs = (
        Order.objects.filter(
            assigned_rider=rider,
            status__in=active_statuses,
        )
        .order_by('-created_at')
    )
    for order in orders_qs:
        active_deliveries.append({
            "id": order.id,
            "booking_type": "order",
            "order_reference": order.order_reference,
            "marketplace_order_id": order.marketplace_order_id,
            "sender_name": order.sender_name,
            "customer_phone": getattr(order, 'sender_phone', '') or '',
            "receiver_name": order.receiver_name,
            "receiver_phone": order.receiver_phone,
            "delivery_address": order.delivery_address,
            "package_description": order.package_description or "Store Marketplace Item Pickup",
            "delivery_fee": float(order.delivery_fee),
            "is_cash_on_delivery": False,
            "cod_amount": 0.0,
            "status": order.status,
            "created_at": order.created_at,
        })

    # 2. Direct Package Deliveries (SendPackage)
    packages_qs = (
        SendPackage.objects.filter(
            assigned_rider=rider,
            status__in=[
                SendPackage.BookingStatus.ASSIGNED,
                SendPackage.BookingStatus.IN_TRANSIT,
            ],
        )
        .order_by('-created_at')
    )
    for pkg in packages_qs:
        active_deliveries.append({
            "id": pkg.id,
            "booking_type": "package_delivery",
            "order_reference": pkg.booking_reference,
            "booking_reference": pkg.booking_reference,
            "marketplace_order_id": None,
            "sender_name": pkg.customer_name,
            "customer_phone": pkg.customer_phone,
            "receiver_name": pkg.receiver_name,
            "receiver_phone": pkg.receiver_phone,
            "delivery_address": pkg.dropoff_address,
            "package_description": pkg.package_description or "Errand / Package Delivery",
            "delivery_fee": float(pkg.fare_amount),
            "is_cash_on_delivery": bool(pkg.is_cash_on_delivery),
            "cod_amount": float(pkg.cod_amount or 0),
            "status": pkg.status,
            "created_at": pkg.created_at,
        })

    # 3. Passenger Bike Rides (RideBooking)
    rides_qs = (
        RideBooking.objects.filter(
            assigned_rider=rider,
            status__in=[
                RideBooking.BookingStatus.ASSIGNED,
                RideBooking.BookingStatus.IN_TRANSIT,
            ],
        )
        .order_by('-created_at')
    )
    for ride in rides_qs:
        active_deliveries.append({
            "id": ride.id,
            "booking_type": "ride",
            "order_reference": ride.booking_reference,
            "booking_reference": ride.booking_reference,
            "marketplace_order_id": None,
            "sender_name": ride.customer_name,
            "customer_phone": ride.customer_phone,
            "receiver_name": ride.customer_name,
            "receiver_phone": ride.customer_phone,
            "delivery_address": ride.dropoff_address,
            "package_description": "Passenger Bike Ride",
            "delivery_fee": float(ride.fare_amount),
            "is_cash_on_delivery": False,
            "cod_amount": 0.0,
            "status": ride.status,
            "created_at": ride.created_at,
        })

    active_deliveries.sort(key=lambda item: item["created_at"], reverse=True)
    for item in active_deliveries:
        item["created_at"] = item["created_at"].isoformat()

    base_loc = getattr(user, 'base_location', None)
    base_loc_id = getattr(user, 'base_location_id', None)

    return {
        "rider_name": rider.full_name,
        "status": rider.status,
        "rating": float(rider.rating),
        "is_vetted": bool(rider.is_vetted),
        "base_location": str(base_loc.name) if base_loc else None,
        "base_location_id": base_loc_id,
        "latitude": float(rider.latitude) if getattr(rider, 'latitude', None) is not None else None,
        "longitude": float(rider.longitude) if getattr(rider, 'longitude', None) is not None else None,
        "wallet": wallet_stats,
        "pending_tasks_count": len(active_deliveries),
        "active_deliveries": active_deliveries,
    }


@router.post("/dashboard/status")
async def update_rider_status(request, data: RiderStatusSchema):
    if data.status not in ['available', 'busy', 'offline']:
        raise HttpError(400, "Invalid status")

    try:
        rider = await RiderProfile.objects.aget(user=request.user)
    except RiderProfile.DoesNotExist:
        raise HttpError(404, "Rider profile not found.")

    rider.status = data.status
    await rider.asave(update_fields=['status'])  # RiderProfile has no updated_at column

    # Tell the admin tracking desk that this rider changed status.
    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            await channel_layer.group_send(
                "admin_tracking_desk",
                {
                    "type": "broadcast_dashboard_event",
                    "payload": {
                        "event": "rider_status_change",
                        "rider_id": str(rider.id),
                        "new_status": rider.status,
                    },
                },
            )
    except Exception:
        logger.exception("Rider status broadcast failed for rider %s", rider.id)

    return {"status": "success", "new_status": rider.status}


@router.get("/available-orders", response={200: ActiveOrdersListSchema})
def get_available_orders(request):
    # 1. Guardrail
    if request.user.role != 'rider':
        raise HttpError(403, "Access restricted.")

    # 2. Resolve the rider's assigned regional hub
    rider_location = getattr(request.user, 'base_location', None)
    rider_location_id = getattr(request.user, 'base_location_id', None)

    if not rider_location_id:
        return 200, {"status": "success", "active_orders": []}

    rider_hub_name = str(rider_location.name).strip() if rider_location else ""

    # 3. Restrict logistics orders strictly to the rider's regional hub
    region_filter = Q(marketplace_order__vendor__user__base_location_id=rider_location_id)

    sender_field = Order._meta.get_field('sender')
    sender_model = sender_field.related_model
    if _has_model_field(sender_model, 'base_location'):
        region_filter |= Q(marketplace_order__isnull=True, sender__base_location_id=rider_location_id)
    elif _has_model_field(sender_model, 'user'):
        region_filter |= Q(marketplace_order__isnull=True, sender__user__base_location_id=rider_location_id)

    if _has_model_field(Order, 'base_location'):
        region_filter |= Q(base_location_id=rider_location_id)
    elif rider_hub_name:
        region_filter |= Q(
            marketplace_order__isnull=True,
            pickup_address__icontains=rider_hub_name
        )

    orders_qs = (
        Order.objects.select_related(
            'marketplace_order',
            'marketplace_order__vendor__user__base_location',
            'sender'
        )
        .filter(
            status=Order.OrderStatus.ACKNOWLEDGED,
            assigned_rider__isnull=True
        )
        .filter(region_filter)
        .distinct()
        .order_by('-created_at')
    )

    combined_items = []

    # A. Standard & Marketplace Logistics Orders
    for order in orders_qs:
        m_id = order.marketplace_order_id if order.marketplace_order_id else "N/A"
        combined_items.append({
            "id": order.id,
            "booking_type": "order",
            "order_reference": order.order_reference,
            "marketplace_id": str(m_id),
            "sender_name": order.sender_name,
            "customer_phone": getattr(order, 'sender_phone', '') or '',
            "pickup_address": order.pickup_address,
            "receiver_name": order.receiver_name,
            "receiver_phone": getattr(order, 'receiver_phone', '') or '',
            "delivery_address": order.delivery_address,
            "package_description": order.package_description or "Standard Package",
            "delivery_fee": float(order.delivery_fee),
            "is_cash_on_delivery": False,
            "cod_amount": 0.0,
            "status": "pending",
            "created_at": order.created_at,
        })

    # B. Direct Package Delivery Bookings (SendPackage)
    package_region_q = _build_booking_region_filter(SendPackage, rider_location_id, rider_hub_name)
    packages_qs = (
        SendPackage.objects.select_related('user')
        .filter(
            status=SendPackage.BookingStatus.PENDING,
            assigned_rider__isnull=True,
        )
        .filter(package_region_q)
        .distinct()
        .order_by('-created_at')
    )

    for pkg in packages_qs:
        combined_items.append({
            "id": pkg.id,
            "booking_type": "package_delivery",
            "order_reference": pkg.booking_reference,
            "marketplace_id": "N/A",
            "sender_name": pkg.customer_name,
            "customer_phone": pkg.customer_phone,
            "pickup_address": pkg.pickup_address,
            "receiver_name": pkg.receiver_name,
            "receiver_phone": pkg.receiver_phone,
            "delivery_address": pkg.dropoff_address,
            "package_description": pkg.package_description or "Errand / Package Delivery",
            "delivery_fee": float(pkg.fare_amount),
            "is_cash_on_delivery": bool(pkg.is_cash_on_delivery),
            "cod_amount": float(pkg.cod_amount or 0),
            "status": pkg.status,
            "created_at": pkg.created_at,
        })

    # C. Passenger Bike Ride Bookings (RideBooking)
    ride_region_q = _build_booking_region_filter(RideBooking, rider_location_id, rider_hub_name)
    rides_qs = (
        RideBooking.objects.select_related('user')
        .filter(
            status=RideBooking.BookingStatus.PENDING,
            assigned_rider__isnull=True,
        )
        .filter(ride_region_q)
        .distinct()
        .order_by('-created_at')
    )

    for ride in rides_qs:
        combined_items.append({
            "id": ride.id,
            "booking_type": "ride",
            "order_reference": ride.booking_reference,
            "marketplace_id": "N/A",
            "sender_name": ride.customer_name,
            "customer_phone": ride.customer_phone,
            "pickup_address": ride.pickup_address,
            "receiver_name": ride.customer_name,
            "receiver_phone": ride.customer_phone,
            "delivery_address": ride.dropoff_address,
            "package_description": "Passenger Bike Ride",
            "delivery_fee": float(ride.fare_amount),
            "is_cash_on_delivery": False,
            "cod_amount": 0.0,
            "status": ride.status,
            "created_at": ride.created_at,
        })

    # Sort all available jobs newest-first
    combined_items.sort(key=lambda x: x["created_at"], reverse=True)

    return 200, {"status": "success", "active_orders": combined_items}

# 1. Create a synchronous helper function for the transaction
def assign_order_transaction(mkt_id: str, rider_id: str):
    """
    Atomically claims an ACKNOWLEDGED waybill for a rider. The waybill row is locked, so
    two riders tapping "accept" at the same moment cannot both win.
    """
    with transaction.atomic():
        order = (
            Order.objects.select_for_update(of=('self',))
            .filter(marketplace_order_id=mkt_id, status=Order.OrderStatus.ACKNOWLEDGED)
            .order_by('-id')
            .first()
        )
        if order is None:
            raise Order.DoesNotExist("No acknowledged waybill is available for this order.")

        order.assigned_rider_id = rider_id
        order.status = Order.OrderStatus.ASSIGNED
        order.save(update_fields=['assigned_rider', 'status', 'updated_at'])

        MarketplaceOrder.objects.filter(
            id=mkt_id,
            status__in=[
                MarketplaceOrder.OrderStatus.PAID_UNASSIGNED,
                MarketplaceOrder.OrderStatus.PROCESSING,
            ],
        ).update(status=MarketplaceOrder.OrderStatus.PROCESSING)

        return order
    
def _assign_dispatch_booking(reference: str, rider: RiderProfile) -> str:
    """
    Atomically claims a pending SendPackage or RideBooking by its booking_reference.
    Raises LookupError if no matching record exists in either table, or ValueError if already taken.
    """
    clean_ref = (reference or "").strip()

    with transaction.atomic():
        pkg = (
            SendPackage.objects.select_for_update()
            .filter(booking_reference=clean_ref)
            .first()
        )
        if pkg:
            if pkg.status != SendPackage.BookingStatus.PENDING or pkg.assigned_rider_id is not None:
                raise ValueError("This package delivery has already been claimed or is no longer available.")
            pkg.assigned_rider = rider
            pkg.status = SendPackage.BookingStatus.ASSIGNED
            pkg.save(update_fields=["assigned_rider", "status", "updated_at"])
            return "package_delivery"

        ride = (
            RideBooking.objects.select_for_update()
            .filter(booking_reference=clean_ref)
            .first()
        )
        if ride:
            if ride.status != RideBooking.BookingStatus.PENDING or ride.assigned_rider_id is not None:
                raise ValueError("This ride request has already been claimed or is no longer available.")
            ride.assigned_rider = rider
            ride.status = RideBooking.BookingStatus.ASSIGNED
            ride.save(update_fields=["assigned_rider", "status", "updated_at"])
            return "ride"

    raise LookupError("Booking not found.")


@router.post("/accept-order/{marketplace_id}")
def accept_order(request, marketplace_id: str):
    try:
        rider = RiderProfile.objects.get(user=request.user)
    except RiderProfile.DoesNotExist:
        raise HttpError(404, "Rider profile not found.")

    if not rider.is_vetted:
        raise HttpError(403, "Your account is pending vetting approval. You cannot accept delivery orders yet.")

    # 1. Try claiming a standard or marketplace Order first
    try:
        assign_order_transaction(mkt_id=marketplace_id, rider_id=rider.id)
        return {
            "status": "success",
            "booking_type": "order",
            "message": "Order accepted successfully."
        }
    except Order.DoesNotExist:
        pass
    except ValueError as e:
        raise HttpError(400, str(e))

    # 2. Fall back to SendPackage or RideBooking by 15-digit booking_reference
    try:
        booking_type = _assign_dispatch_booking(reference=marketplace_id, rider=rider)
        label = "Bike ride" if booking_type == "ride" else "Package delivery"
        return {
            "status": "success",
            "booking_type": booking_type,
            "message": f"{label} accepted successfully."
        }
    except LookupError:
        raise HttpError(404, "This order is no longer available or does not exist.")
    except ValueError as e:
        raise HttpError(400, str(e))

def _pickup_dispatch_booking(reference: str, rider: RiderProfile):
    """
    Transitions a SendPackage or RideBooking from ASSIGNED to IN_TRANSIT.
    Returns (ref_code, customer_user, booking_kind) or None if reference is not found.
    Raises ValueError if the booking is not in ASSIGNED status.
    """
    clean_ref = (reference or "").strip()
    if not clean_ref:
        return None

    # Ensure rider.user is loaded so _resolve_coords doesn't trigger an extra query
    if getattr(rider, "user_id", None) and "user" not in getattr(rider, "_state", object()).__dict__.get("fields_cache", {}):
        rider = RiderProfile.objects.select_related("user").filter(pk=rider.pk).first() or rider

    with transaction.atomic():
        pkg = (
            SendPackage.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(booking_reference=clean_ref, assigned_rider=rider)
            .first()
        )
        if pkg:
            if pkg.status != SendPackage.BookingStatus.ASSIGNED:
                raise ValueError("Package delivery must be assigned before it can be marked as picked up.")
            pkg.status = SendPackage.BookingStatus.IN_TRANSIT
            pkg.save(update_fields=["status", "updated_at"])
            track_on_pickup(pkg, rider, "package", pkg.booking_reference)
            return pkg.booking_reference, pkg.user, "package_delivery"

    with transaction.atomic():
        ride = (
            RideBooking.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(booking_reference=clean_ref, assigned_rider=rider)
            .first()
        )
        if ride:
            if ride.status != RideBooking.BookingStatus.ASSIGNED:
                raise ValueError("Ride booking must be assigned before pickup can be confirmed.")
            ride.status = RideBooking.BookingStatus.IN_TRANSIT
            ride.save(update_fields=["status", "updated_at"])
            track_on_pickup(ride, rider, "ride", ride.booking_reference)
            return ride.booking_reference, ride.user, "ride"

    return None

@router.post("/order/pickup/{marketplace_id}")
async def rider_mark_as_picked_up(request, marketplace_id: str):
    """
    Triggered when the rider picks up a marketplace order, package delivery, or ride.
    For marketplace orders, atomically releases vendor wallet split and sets IN_TRANSIT.
    """
    try:
        rider = await RiderProfile.objects.aget(user=request.user)
    except RiderProfile.DoesNotExist:
        raise HttpError(404, "Rider profile not found.")

    clean_id = (marketplace_id or "").strip()

    def _execute_pickup():
        # 1. Check MarketplaceOrder only when identifier is a plausible integer PK
        if clean_id.isdigit() and len(clean_id) <= 10:
            with transaction.atomic():
                order = (
                    MarketplaceOrder.objects.select_for_update(of=("self",))
                    .select_related("vendor", "customer", "customer__user", "logistics_dispatch")
                    .filter(id=int(clean_id), logistics_dispatch__assigned_rider=rider)
                    .first()
                )
                if order is not None:
                    if order.status != MarketplaceOrder.OrderStatus.PROCESSING:
                        raise ValueError("Order must be in processing status before it can be picked up.")

                    if not process_order_revenue_split(order, force=False):
                        raise ValueError("Failed to process vendor revenue split.")

                    order.status = MarketplaceOrder.OrderStatus.IN_TRANSIT
                    order.save(update_fields=["status"])

                    dispatch = order.logistics_dispatch
                    if dispatch:
                        dispatch.status = Order.OrderStatus.IN_TRANSIT
                        dispatch.save(update_fields=["status", "updated_at"])

                    customer_user = order.customer.user if (order.customer and order.customer.user_id) else None
                    return str(order.id), customer_user, "order"

        # 2. Check SendPackage / RideBooking by booking_reference
        dispatch_res = _pickup_dispatch_booking(clean_id, rider)
        if dispatch_res is not None:
            return dispatch_res

        raise LookupError("Order or booking not found or not assigned to you.")

    try:
        order_id_ref, customer_user, booking_kind = await sync_to_async(_execute_pickup, thread_sensitive=True)()
    except LookupError:
        raise HttpError(404, "Order or booking not found or not assigned to you.")
    except ValueError as e:
        raise HttpError(400, str(e))

    # --- Notifications run after the commit and can never fail the pickup ---
    try:
        if booking_kind == "ride":
            title = "Rider En Route to Pickup!"
            message = f"Your bike rider is now on the way for ride #{order_id_ref}."
        else:
            title = "Order On The Way!"
            message = f"Your order #{order_id_ref} has been picked up by the rider and is now on the way!"

        if customer_user:
            await UserNotification.objects.acreate(
                user=customer_user,
                title=title,
                message=message,
                notification_type=UserNotification.NotificationType.ORDER_UPDATE,
            )

            channel_layer = get_channel_layer()
            if channel_layer:
                await channel_layer.group_send(
                    f"customer_{customer_user.id}",
                    {
                        "type": "order_in_transit_alert",
                        "payload": {"order_reference": str(order_id_ref), "message": message},
                    },
                )

            if booking_kind == "order":
                def _send_web_push():
                    from webpush import send_user_notification
                    send_user_notification(
                        user=customer_user,
                        payload={
                            "head": title,
                            "body": message,
                            "icon": "/images/logo.png",
                            "url": f"/customer/orders/{order_id_ref}",
                        },
                        ttl=1000,
                    )

                await sync_to_async(_send_web_push)()
    except Exception:
        logger.exception("Failed to dispatch transit notifications for %s", order_id_ref)

    msg = (
        "Ride pickup confirmed. Status transitioned to in_transit."
        if booking_kind == "ride"
        else "Package picked up successfully. Status transitioned to in_transit."
    )
    return {
        "status": "success",
        "message": msg,
    }


def _complete_dispatch_booking(reference: str, rider: RiderProfile, lat=None, lng=None):
    """
    Transitions a SendPackage or RideBooking from IN_TRANSIT to COMPLETED.
    Returns (ref_code, customer_user, booking_kind) or None if reference is not found.
    Raises ValueError if not currently IN_TRANSIT.
    """
    clean_ref = (reference or "").strip()
    if not clean_ref:
        return None

    if getattr(rider, "user_id", None) and "user" not in getattr(rider, "_state", object()).__dict__.get("fields_cache", {}):
        rider = RiderProfile.objects.select_related("user").filter(pk=rider.pk).first() or rider

    with transaction.atomic():
        pkg = (
            SendPackage.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(booking_reference=clean_ref, assigned_rider=rider)
            .first()
        )
        if pkg:
            if pkg.status != SendPackage.BookingStatus.IN_TRANSIT:
                raise ValueError("Package delivery must be in transit before it can be completed.")
            pkg.status = SendPackage.BookingStatus.COMPLETED
            pkg.save(update_fields=["status", "updated_at"])
            track_on_complete(pkg, rider, "package", pkg.booking_reference, lat=lat, lng=lng)
            return pkg.booking_reference, pkg.user, "package_delivery"

        ride = (
            RideBooking.objects.select_for_update(of=("self",))
            .select_related("user")
            .filter(booking_reference=clean_ref, assigned_rider=rider)
            .first()
        )
        if ride:
            if ride.status != RideBooking.BookingStatus.IN_TRANSIT:
                raise ValueError("Ride must be in transit before it can be completed.")
            ride.status = RideBooking.BookingStatus.COMPLETED
            ride.save(update_fields=["status", "updated_at"])
            track_on_complete(ride, rider, "ride", ride.booking_reference, lat=lat, lng=lng)
            return ride.booking_reference, ride.user, "ride"

    return None

@router.post("/complete-delivery/{mkt_id}")
async def complete_delivery(request, mkt_id: str):
    """
    Rider marks a marketplace waybill as DELIVERED (awaiting customer confirmation)
    or marks a direct SendPackage / RideBooking as COMPLETED.
    """
    try:
        rider = await RiderProfile.objects.aget(user=request.user)
    except RiderProfile.DoesNotExist:
        raise HttpError(404, "Rider profile not found.")

    rider_label = getattr(rider, "first_name", None) or getattr(request.user, "first_name", None) or "Rider"

    def _mark_delivered():
        with transaction.atomic():
            order = (
                Order.objects.select_for_update(of=("self",))
                .select_related("marketplace_order")
                .filter(
                    marketplace_order_id=mkt_id,
                    assigned_rider=rider,
                    status=Order.OrderStatus.IN_TRANSIT,
                )
                .first()
            )
            if order is not None:
                order.status = Order.OrderStatus.DELIVERED
                order.save(update_fields=["status", "updated_at"])
                m_order = order.marketplace_order
                track_on_complete(order, rider, "order", str(m_order.id))
                return str(m_order.id), m_order.vendor_id, "order"

        dispatch_res = _complete_dispatch_booking(mkt_id, rider)
        if dispatch_res is not None:
            ref_code, customer_user, booking_kind = dispatch_res
            return ref_code, customer_user, booking_kind

        raise LookupError("Order or booking not found, not assigned to you, or not in transit.")

    try:
        order_id_ref, extra_ref, booking_kind = await sync_to_async(_mark_delivered, thread_sensitive=True)()
    except LookupError:
        raise HttpError(404, "Order or booking not found, not assigned to you, or not in transit.")
    except ValueError as e:
        raise HttpError(400, str(e))

    try:
        channel_layer = get_channel_layer()
        if channel_layer:
            if booking_kind == "order":
                await channel_layer.group_send(
                    "admin_notifications",
                    {
                        "type": "order_completed_alert",
                        "payload": {
                            "order_reference": order_id_ref,
                            "message": f"Rider {rider_label} marked Order #{order_id_ref} as delivered. Awaiting customer confirmation.",
                        },
                    },
                )
                await channel_layer.group_send(
                    f"vendor_{extra_ref}",
                    {
                        "type": "order_completed_alert",
                        "payload": {
                            "order_reference": order_id_ref,
                            "message": f"Your order #{order_id_ref} has been delivered by the rider. Awaiting customer sign-off.",
                        },
                    },
                )
            else:
                kind_label = "Ride" if booking_kind == "ride" else "Package delivery"
                await channel_layer.group_send(
                    "admin_notifications",
                    {
                        "type": "order_completed_alert",
                        "payload": {
                            "order_reference": order_id_ref,
                            "message": f"Rider {rider_label} completed {kind_label} #{order_id_ref}.",
                        },
                    },
                )
                if extra_ref:
                    await channel_layer.group_send(
                        f"customer_{extra_ref.id}",
                        {
                            "type": "order_completed_alert",
                            "payload": {
                                "order_reference": order_id_ref,
                                "message": f"Your {kind_label.lower()} #{order_id_ref} has been completed.",
                            },
                        },
                    )
    except Exception:
        logger.exception("Delivery broadcast failed for %s", order_id_ref)

    if booking_kind == "order":
        return {"status": "success", "message": "Delivery marked as delivered. Awaiting customer confirmation."}
    if booking_kind == "ride":
        return {"status": "success", "message": "Ride marked as completed."}
    return {"status": "success", "message": "Package delivery marked as completed."}

def _resolve_bank_account_name(account_number: str, bank_code: str) -> str:
    """Asks Paystack who owns the account. The client-supplied account_name is never trusted."""
    try:
        response = httpx.get(
            "https://api.paystack.co/bank/resolve",
            params={"account_number": account_number, "bank_code": bank_code},
            headers={"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"},
            timeout=10.0,
        )
        body = response.json()
    except (httpx.RequestError, ValueError):
        raise HttpError(503, "Bank verification service is unavailable. Please try again shortly.")
    if response.status_code == 200 and body.get("status"):
        return body["data"]["account_name"]
    raise HttpError(400, "Could not verify this bank account.")


@router.get("/preferences")
def get_rider_preferences(request):
    """Current payout schedule/method and the linked settlement account (used by the settings page)."""
    if request.user.role != 'rider':
        raise HttpError(403, "Access restricted.")

    rider = RiderProfile.objects.select_related('settlement_account').filter(user=request.user).first()
    if rider is None:
        raise HttpError(404, "Rider profile not found.")

    account = getattr(rider, 'settlement_account', None)  # reverse one-to-one: missing row -> None
    return {
        "payout_schedule": rider.payout_schedule,
        "payout_method": rider.payout_method,
        "settlement_account": {
            "bank_name": account.bank_name,
            "bank_code": account.bank_code,
            "account_number": account.account_number,
            "account_name": account.account_name,
            "is_verified": account.is_verified,
        } if account else None,
    }


@router.post("/preferences")
def update_rider_preferences(request, payload: RiderPreferencesSchema):
    if request.user.role != 'rider':
        raise HttpError(403, "Access restricted.")

    if payload.payout_schedule not in ('daily', 'weekly'):
        raise HttpError(400, "Invalid payout schedule.")
    if payload.payout_method not in ('cash', 'account'):
        raise HttpError(400, "Invalid payout method.")

    try:
        rider = RiderProfile.objects.get(user=request.user)
    except RiderProfile.DoesNotExist:
        raise HttpError(404, "Rider profile not found.")

    resolved_name = None
    if payload.payout_method == 'account':
        existing = RiderPaymentAccount.objects.filter(rider=rider).first()
        number = (payload.account_number or (existing.account_number if existing else "") or "").strip()
        code = "".join(ch for ch in (payload.bank_code or (existing.bank_code if existing else "") or "") if ch.isdigit())
        if len(number) != 10 or not number.isdigit() or not code:
            raise HttpError(400, "A valid 10-digit account number and bank are required.")
        # Network call happens before opening the transaction.
        resolved_name = _resolve_bank_account_name(number, code)

    with transaction.atomic():
        rider.payout_schedule = payload.payout_schedule
        rider.payout_method = payload.payout_method
        rider.save(update_fields=['payout_schedule', 'payout_method'])

        if payload.payout_method == 'account':
            account, _created = RiderPaymentAccount.objects.get_or_create(
                rider=rider,
                defaults={'bank_name': payload.bank_name or '', 'account_number': number,
                          'account_name': resolved_name},
            )
            account.bank_name = payload.bank_name or account.bank_name
            account.bank_code = code
            account.account_number = number
            account.account_name = resolved_name      # from Paystack, not from the client
            account.is_verified = True                # verified by the gateway lookup above
            account.save()

    return {"status": "success", "message": "Payout preferences updated successfully."}
