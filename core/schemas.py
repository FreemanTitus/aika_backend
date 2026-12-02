from ninja import Schema
from pydantic import EmailStr
from .models import CareerWaitlist



class CareerWaitlistIn(Schema):
    full_name: str = ""
    email: EmailStr
    track: str = CareerWaitlist.Track.ENGINEERING


class CareerWaitlistOut(Schema):
    success: bool
    message: str