import logging
from typing import Optional
from ninja import Router
from ninja.errors import HttpError
from accounts.utils import JWTAuth
from .models import LearnedLandmark, LearnedRouteDistance
from .telemetry import normalize_landmark_key, haversine_km, ROAD_WINDING_FACTOR
from .services import BookingService
from .schemas import RideBookingInput, SendPackageInput, BookingResponse

logger = logging.getLogger(__name__)

router = Router(
    tags=["Disptach & Bookings"],
    auth=JWTAuth(),
)


@router.post("/create/ride", response={200: BookingResponse, 400: dict, 500: dict})
def create_ride_api(request, data: RideBookingInput):
    """
    Validates and stores a new passenger ride booking.
    """
    try:
        user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
        booking = BookingService.create_ride(data, user=user)
        return 200, BookingService.serialize_booking(booking, booking_type="ride")
    except ValueError as e:
        return 400, {"status": "error", "message": str(e)}
    except Exception:
        logger.exception("Failed to create ride booking.")
        return 500, {"status": "error", "message": "An unexpected error occurred while creating your ride."}


@router.post("/create/delivery", response={200: BookingResponse, 400: dict, 500: dict})
def create_delivery_api(request, data: SendPackageInput):
    """
    Validates and stores a new package delivery booking.
    """
    try:
        user = request.user if getattr(request, "user", None) and request.user.is_authenticated else None
        booking = BookingService.create_package_delivery(data, user=user)
        return 200, BookingService.serialize_booking(booking, booking_type="delivery")
    except ValueError as e:
        return 400, {"status": "error", "message": str(e)}
    except Exception:
        logger.exception("Failed to create package delivery booking.")
        return 500, {"status": "error", "message": "An unexpected error occurred while scheduling your delivery."}


@router.get("/my-bookings", response={200: dict})
def list_my_bookings_api(request, booking_type: Optional[str] = None):
    """
    Returns the authenticated user's recent rides and package deliveries.
    """
    bookings = BookingService.list_user_bookings(user=request.user, booking_type=booking_type)
    return 200, {
        "status": "success",
        "count": len(bookings),
        "data": bookings,
    }


@router.get("/track/{booking_reference}", auth=None, response={200: BookingResponse, 404: dict})
def track_booking_api(request, booking_reference: str):
    """
    Public endpoint allowing senders, passengers, or receivers to track a booking reference.
    """
    clean_ref = (booking_reference or "").strip()
    result = BookingService.lookup_by_reference(clean_ref)
    if not result:
        return 404, {"status": "error", "message": "No ride or package delivery found for that reference."}
    return 200, result

@router.get("/estimate-fare", auth=None)
def estimate_fare_api(request, pickup: str, dropoff: str, base_fare: float = 500.0, per_km_rate: float = 150.0):
    orig_key = normalize_landmark_key(pickup)
    dest_key = normalize_landmark_key(dropoff)

    route = (
        LearnedRouteDistance.objects.select_related("origin", "destination")
        .filter(origin__normalized_name=orig_key, destination__normalized_name=dest_key)
        .first()
    )
    if route:
        dist_km = float(route.distance_km)
        estimated_fare = round((base_fare + dist_km * per_km_rate) / 50) * 50
        return {
            "source": "verified_route",
            "distance_km": dist_km,
            "estimated_fare": estimated_fare,
            "pickup_coords": {"lat": float(route.origin.latitude), "lng": float(route.origin.longitude)},
            "dropoff_coords": {"lat": float(route.destination.latitude), "lng": float(route.destination.longitude)},
        }

    orig_lm = LearnedLandmark.objects.filter(normalized_name=orig_key).first()
    dest_lm = LearnedLandmark.objects.filter(normalized_name=dest_key).first()
    if orig_lm and dest_lm:
        dist_km = round(
            haversine_km(float(orig_lm.latitude), float(orig_lm.longitude), float(dest_lm.latitude), float(dest_lm.longitude))
            * ROAD_WINDING_FACTOR,
            2,
        )
        estimated_fare = round((base_fare + dist_km * per_km_rate) / 50) * 50
        return {
            "source": "landmark_coords",
            "distance_km": dist_km,
            "estimated_fare": estimated_fare,
            "pickup_coords": {"lat": float(orig_lm.latitude), "lng": float(orig_lm.longitude)},
            "dropoff_coords": {"lat": float(dest_lm.latitude), "lng": float(dest_lm.longitude)},
        }

    return {"source": "fallback", "distance_km": None, "estimated_fare": 1500}