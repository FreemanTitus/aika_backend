from ninja import Router
from .models import CareerWaitlist
from .schemas import CareerWaitlistIn, CareerWaitlistOut

router = Router(tags=["Careers"])


@router.post("/waitlist", response={200: CareerWaitlistOut, 400: dict})
def join_career_waitlist(request, payload: CareerWaitlistIn):
    valid_tracks = {choice[0] for choice in CareerWaitlist.Track.choices}
    track = payload.track.strip()
    if track not in valid_tracks:
        return 400, {"detail": "Please select a valid area of interest."}

    normalized_email = payload.email.strip().lower()
    clean_name = payload.full_name.strip()[:150]

    entry, created = CareerWaitlist.objects.get_or_create(
        email=normalized_email,
        track=track,
        defaults={"full_name": clean_name},
    )

    if not created and clean_name and not entry.full_name:
        entry.full_name = clean_name
        entry.save(update_fields=["full_name"])

    return 200, {
        "success": True,
        "message": (
            f"You're on the waitlist for {track}! We'll notify {normalized_email} as soon as roles open."
            if created
            else f"{normalized_email} is already registered for {track} updates."
        ),
    }