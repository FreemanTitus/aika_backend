import math
import re
from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from .models import LearnedLandmark, LearnedRouteDistance, RouteCoordinateLog

ROAD_WINDING_FACTOR = 1.25


def normalize_landmark_key(address: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (address or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()[:255]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return r * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)))


def _resolve_coords(rider, lat=None, lng=None) -> tuple[Decimal, Decimal] | None:
    user = getattr(rider, "user", None)

    raw_lat = (
        lat
        if lat is not None
        else getattr(user, "latitude", None)
        if getattr(user, "latitude", None) is not None
        else getattr(rider, "latitude", None)
    )
    raw_lng = (
        lng
        if lng is not None
        else getattr(user, "longitude", None)
        if getattr(user, "longitude", None) is not None
        else getattr(rider, "longitude", None)
    )

    if raw_lat is None or raw_lng is None:
        return None
    try:
        q_lat = Decimal(str(float(raw_lat))).quantize(Decimal("0.000001"))
        q_lng = Decimal(str(float(raw_lng))).quantize(Decimal("0.000001"))
        return q_lat, q_lng
    except (TypeError, ValueError):
        return None


def _save_coords_if_present(obj, lat_field: str, lng_field: str, lat_val: Decimal, lng_val: Decimal) -> None:
    if obj is None:
        return
    has_lat = hasattr(obj, lat_field)
    has_lng = hasattr(obj, lng_field)
    if not (has_lat and has_lng):
        return

    setattr(obj, lat_field, lat_val)
    setattr(obj, lng_field, lng_val)
    fields = [lat_field, lng_field]
    if hasattr(obj, "updated_at"):
        fields.append("updated_at")
    obj.save(update_fields=fields)


def _upsert_landmark(address: str, lat_f: float, lng_f: float, hub_name: str = "") -> LearnedLandmark | None:
    norm_key = normalize_landmark_key(address)
    if not norm_key:
        return None

    q_lat = Decimal(str(lat_f)).quantize(Decimal("0.000001"))
    q_lng = Decimal(str(lng_f)).quantize(Decimal("0.000001"))

    with transaction.atomic():
        landmark = (
            LearnedLandmark.objects.select_for_update(of=("self",))
            .filter(normalized_name=norm_key)
            .first()
        )
        if landmark is None:
            landmark = LearnedLandmark.objects.create(
                normalized_name=norm_key,
                display_name=(address or "").strip()[:255],
                hub_name=hub_name,
                latitude=q_lat,
                longitude=q_lng,
                sample_count=1,
            )
        else:
            n = max(1, int(landmark.sample_count or 1))
            avg_lat = ((float(landmark.latitude) * n) + lat_f) / (n + 1)
            avg_lng = ((float(landmark.longitude) * n) + lng_f) / (n + 1)
            landmark.latitude = Decimal(str(avg_lat)).quantize(Decimal("0.000001"))
            landmark.longitude = Decimal(str(avg_lng)).quantize(Decimal("0.000001"))
            landmark.sample_count = n + 1
            if hub_name and not landmark.hub_name:
                landmark.hub_name = hub_name
            landmark.save(update_fields=["latitude", "longitude", "sample_count", "hub_name", "updated_at"])

    return landmark


def track_on_accept(target, rider, record_kind: str, reference: str, lat=None, lng=None) -> None:
    """
    Call right when a rider accepts an order, package, or ride.
    """
    coords = _resolve_coords(rider, lat, lng)
    if not coords:
        return
    q_lat, q_lng = coords

    RouteCoordinateLog.objects.create(
        reference=str(reference),
        record_kind=record_kind,
        stage="accepted",
        rider=rider,
        latitude=q_lat,
        longitude=q_lng,
    )


def track_on_pickup(target, rider, record_kind: str, reference: str, lat=None, lng=None) -> None:
    """
    Call when a rider marks pickup / in-transit.
    Saves rider coordinates as the pickup point.
    """
    coords = _resolve_coords(rider, lat, lng)
    if not coords:
        return
    q_lat, q_lng = coords

    RouteCoordinateLog.objects.create(
        reference=str(reference),
        record_kind=record_kind,
        stage="picked_up",
        rider=rider,
        latitude=q_lat,
        longitude=q_lng,
    )
    _save_coords_if_present(target, "pickup_latitude", "pickup_longitude", q_lat, q_lng)


def track_on_complete(target, rider, record_kind: str, reference: str, lat=None, lng=None) -> Decimal | None:
    """
    Call when a rider marks delivery / ride as completed/delivered.
    Saves rider coordinates as the dropoff point, calculates distance from pickup,
    and updates LearnedLandmark & LearnedRouteDistance.
    """
    coords = _resolve_coords(rider, lat, lng)
    if not coords:
        return None
    drop_lat, drop_lng = coords

    RouteCoordinateLog.objects.create(
        reference=str(reference),
        record_kind=record_kind,
        stage="completed",
        rider=rider,
        latitude=drop_lat,
        longitude=drop_lng,
    )
    _save_coords_if_present(target, "dropoff_latitude", "dropoff_longitude", drop_lat, drop_lng)

    if target is None:
        return None

    # Fallback to last recorded 'picked_up' coordinate log if booking didn't have pickup_latitude
    pick_lat = getattr(target, "pickup_latitude", None)
    pick_lng = getattr(target, "pickup_longitude", None)
    if pick_lat is None or pick_lng is None:
        pickup_log = (
            RouteCoordinateLog.objects.filter(reference=str(reference), stage="picked_up")
            .order_by("-created_at", "-id")
            .first()
        )
        if pickup_log:
            pick_lat = pickup_log.latitude
            pick_lng = pickup_log.longitude
            _save_coords_if_present(target, "pickup_latitude", "pickup_longitude", pick_lat, pick_lng)

    if pick_lat is None or pick_lng is None:
        return None

    pick_lat_f = float(pick_lat)
    pick_lng_f = float(pick_lng)
    drop_lat_f = float(drop_lat)
    drop_lng_f = float(drop_lng)

    raw_km = haversine_km(pick_lat_f, pick_lng_f, drop_lat_f, drop_lng_f)
    if not (0.05 <= raw_km <= 120.0):
        return None

    street_km = Decimal(str(raw_km * ROAD_WINDING_FACTOR)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    if hasattr(target, "distance_km"):
        target.distance_km = street_km
        fields = ["distance_km"]
        if hasattr(target, "updated_at"):
            fields.append("updated_at")
        target.save(update_fields=fields)

    pickup_addr = getattr(target, "pickup_address", "") or ""
    dropoff_addr = getattr(target, "dropoff_address", "") or ""
    hub_name = str(getattr(getattr(rider, "user", None), "base_location", "") or "").strip()

    origin_lm = _upsert_landmark(pickup_addr, pick_lat_f, pick_lng_f, hub_name)
    dest_lm = _upsert_landmark(dropoff_addr, drop_lat_f, drop_lng_f, hub_name)

    if origin_lm and dest_lm and origin_lm.id != dest_lm.id:
        fare_val = getattr(target, "fare_amount", None) or getattr(target, "total_price", None) or Decimal("0.00")
        with transaction.atomic():
            route = (
                LearnedRouteDistance.objects.select_for_update(of=("self",))
                .filter(origin=origin_lm, destination=dest_lm)
                .first()
            )
            if route is None:
                LearnedRouteDistance.objects.create(
                    origin=origin_lm,
                    destination=dest_lm,
                    distance_km=street_km,
                    sample_count=1,
                    last_fare_amount=Decimal(str(fare_val)),
                )
            else:
                n = max(1, int(route.sample_count or 1))
                avg_km = ((float(route.distance_km) * n) + float(street_km)) / (n + 1)
                route.distance_km = Decimal(str(avg_km)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                route.sample_count = n + 1
                route.last_fare_amount = Decimal(str(fare_val))
                route.save(update_fields=["distance_km", "sample_count", "last_fare_amount", "updated_at"])

    return street_km