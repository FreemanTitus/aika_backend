from decimal import Decimal
from typing import Optional
from ninja import Schema
from pydantic import Field, field_validator, model_validator


class RideBookingInput(Schema):
    customer_name: str = Field(..., min_length=2, max_length=255)
    customer_phone: str = Field(..., min_length=7, max_length=20)
    pickup_address: str = Field(..., min_length=3)
    dropoff_address: str = Field(..., min_length=3)
    fare_amount: Decimal = Field(..., gt=0)
    notes: Optional[str] = ""

    @field_validator("customer_name", "customer_phone", "pickup_address", "dropoff_address")
    @classmethod
    def strip_required_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @field_validator("notes")
    @classmethod
    def strip_notes(cls, v: Optional[str]) -> str:
        return (v or "").strip()


class SendPackageInput(Schema):
    customer_name: str = Field(..., min_length=2, max_length=255)
    customer_phone: str = Field(..., min_length=7, max_length=20)
    pickup_address: str = Field(..., min_length=3)
    dropoff_address: str = Field(..., min_length=3)
    fare_amount: Decimal = Field(..., gt=0)
    receiver_name: str = Field(..., min_length=2, max_length=255)
    receiver_phone: str = Field(..., min_length=7, max_length=20)
    package_description: str = Field(..., min_length=2)
    is_cash_on_delivery: bool = False
    cod_amount: Decimal = Field(default=Decimal("0.00"), ge=0)

    @field_validator(
        "customer_name",
        "customer_phone",
        "pickup_address",
        "dropoff_address",
        "receiver_name",
        "receiver_phone",
        "package_description",
    )
    @classmethod
    def strip_required_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("This field cannot be blank.")
        return cleaned

    @model_validator(mode="after")
    def validate_cod(self):
        if self.is_cash_on_delivery and self.cod_amount <= 0:
            raise ValueError("COD amount must be greater than ₦0 when Cash on Delivery is enabled.")
        if not self.is_cash_on_delivery:
            self.cod_amount = Decimal("0.00")
        return self


class BookingResponse(Schema):
    booking_type: str
    booking_reference: str
    status: str
    status_label: str
    customer_name: str
    customer_phone: str
    pickup_address: str
    dropoff_address: str
    fare_amount: float
    receiver_name: Optional[str] = None
    receiver_phone: Optional[str] = None
    package_description: Optional[str] = None
    is_cash_on_delivery: bool = False
    cod_amount: float = 0.0
    assigned_rider_name: Optional[str] = None
    assigned_rider_phone: Optional[str] = None
    created_at: str