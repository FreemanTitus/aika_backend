import base64
from ninja import Router
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.utils import timezone
from urllib.parse import quote
from django.urls import reverse
from django.conf import settings
import requests
import json
import logging
import hmac
import hashlib
from decimal import Decimal, ROUND_HALF_UP
from .models import SubscriptionPlan, VendorSubscription, SubscriptionInvoice
from accounts.models import CustomUser
from merchant.models import MerchantProfile
from accounts.utils import JWTAuth
from .schemas import (
    SubscriptionInvoiceOut, OPayCheckoutResponseOut, SubscriptionDashboardOut)


logger = logging.getLogger(__name__)

OPAY_BASE_URL = getattr(settings, "OPAY_BASE_URL", "https://sandboxapi.opaycheckout.com")



def _get_monnify_access_token() -> str:
    """Authenticates with Monnify API keys to obtain a short-lived Bearer token."""
    raw_creds = f"{settings.MONNIFY_API_KEY}:{settings.MONNIFY_SECRET_KEY}".encode("utf-8")
    encoded_creds = base64.b64encode(raw_creds).decode("utf-8")

    auth_url = f"{str(settings.MONNIFY_BASE_URL).rstrip('/')}/api/v1/auth/login"
    response = requests.post(
        auth_url,
        headers={
            "Authorization": f"Basic {encoded_creds}",
            "Content-Type": "application/json",
        },
        timeout=15,
    )
    data = response.json()
    if not data.get("requestSuccessful") or not data.get("responseBody", {}).get("accessToken"):
        raise ValueError(data.get("responseMessage") or "Failed to authenticate with Monnify.")

    return data["responseBody"]["accessToken"]


router = Router(tags=["Subscription Billing & OPay"])

        
@router.get("/billing", response={200: SubscriptionDashboardOut, 400: dict, 403: dict}, auth=JWTAuth())
def get_subscription_billing_dashboard(request):
    """
    Retrieves the subscription dashboard state, active tiers, and invoice history for the merchant.
    """
    user = request.auth
    if not user and hasattr(request, 'user'):
        user = request.user

    if not user or not user.is_authenticated:
        return 403, {"detail": "Authentication credentials required."}

    customer_profile = getattr(user, 'merchant_profile', None) or getattr(user, 'customer_profile', None)
    if not customer_profile:
        return 400, {"detail": "Billing operation failed. Complete your vendor profile onboarding setup first."}

    subscription, _ = VendorSubscription.objects.get_or_create(vendor_profile=customer_profile)
    platform_plans = SubscriptionPlan.objects.filter(is_available=True).order_by('price')
    invoices = SubscriptionInvoice.objects.filter(vendor_profile=customer_profile).order_by('-payment_date')

    return 200, {
        "has_access": subscription.has_valid_access,
        "current_plan": subscription.plan if subscription.has_valid_access else None,
        "next_billing_date": subscription.subscription_expires_at if subscription.has_valid_access else None,
        "platform_plans": list(platform_plans),
        "invoices": list(invoices)
    }

# @router.post(
#     "/billing/initiate/{plan_id}",
#     response={200: OPayCheckoutResponseOut, 400: dict, 403: dict, 404: dict},
#     auth=JWTAuth(),
# )
# def initiate_subscription_billing(request, plan_id: int):
#     """
#     Initiates an OPay payment checkout link or activates free tier subscriptions for a plan.
#     """
#     user = getattr(request, "auth", None) or getattr(request, "user", None)
#     if not user or not getattr(user, "is_authenticated", False):
#         return 403, {"detail": "Authentication credentials required."}

#     customer_profile = getattr(user, "merchant_profile", None) or getattr(user, "customer_profile", None)
#     if not customer_profile:
#         return 400, {"detail": "Billing operation failed. Complete your vendor profile onboarding setup first."}

#     try:
#         plan = SubscriptionPlan.objects.get(pk=plan_id, is_available=True)
#     except SubscriptionPlan.DoesNotExist:
#         return 404, {"detail": "Subscription plan not found."}

#     price_dec = Decimal(str(plan.price or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

#     # Handle Free Tier Activation instantly
#     if price_dec <= Decimal("0.00"):
#         cycle_days = getattr(plan, "duration_days", None) or 30
#         vendor_sub, _ = VendorSubscription.objects.get_or_create(vendor_profile=customer_profile)
#         vendor_sub.plan = plan
#         vendor_sub.is_active = True
#         vendor_sub.subscription_expires_at = timezone.now() + timezone.timedelta(days=cycle_days)
#         vendor_sub.save()
#         return 200, {
#             "success": True,
#             "checkout_url": None,
#             "message": f"Free tier '{plan.name}' activated successfully.",
#         }

#     total_amount_kobo = int((price_dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
#     if total_amount_kobo <= 0:
#         return 400, {"detail": "Invalid subscription plan amount."}

#     invoice = None
#     try:
#         with transaction.atomic():
#             invoice = SubscriptionInvoice.objects.create(
#                 vendor_profile=customer_profile,
#                 plan=plan,
#                 amount=price_dec,
#                 reference_id=f"SUB-TMP-{timezone.now().strftime('%Y%m%d%H%M%S')}-{user.id}",
#                 status=SubscriptionInvoice.PaymentStatus.PENDING,
#             )
#             payment_reference = f"SUB-{invoice.id}-{user.id}"
#             invoice.reference_id = payment_reference
#             invoice.save(update_fields=["reference_id"])

#         url = f"{OPAY_BASE_URL}/api/v1/international/cashier/create"

#         headers = {
#             "Content-Type": "application/json",
#             "Authorization": f"Bearer {settings.OPAY_PUBLIC_KEY}",
#             "MerchantId": str(settings.OPAY_MERCHANT_ID),
#         }

#         host_domain = str(settings.BACKEND_URL).rstrip("/")
#         frontend_domain = str(settings.FRONTEND_URL).rstrip("/")

#         verify_path = f"/merchant/billing/verify/{invoice.id}"
#         return_url = f"{frontend_domain}{verify_path}"
#         cancel_url = f"{frontend_domain}/merchant/subscriptions"
#         callback_url = f"{host_domain}/api/v1/payment/billing/verify/{invoice.id}"

#         product_name = f"{plan.name} License"
#         product_desc = "Platform subscription charge for merchant account validation loops."
#         user_name = f"{user.first_name} {user.last_name}".strip() or "Platform Merchant"

#         payload = {
#             "country": "NG",
#             "reference": str(payment_reference),
#             "amount": {
#                 "total": total_amount_kobo,
#                 "currency": "NGN",
#             },
#             "returnUrl": str(return_url),
#             "callbackUrl": str(callback_url),
#             "cancelUrl": str(cancel_url),
#             "expireAt": 20,
#             "userInfo": {
#                 "userEmail": str(user.email),
#                 "userId": str(user.id),
#                 "userName": str(user_name),
#             },
#             "product": {
#                 "name": str(product_name),
#                 "description": str(product_desc[:120]),
#             },
#         }

#         logger.info(
#             "Initiating OPay subscription checkout: invoice=%s plan=%s (%s) price_ngn=%s amount_kobo=%s",
#             invoice.id,
#             plan.id,
#             plan.name,
#             price_dec,
#             total_amount_kobo,
#         )

#         response = requests.post(url, json=payload, headers=headers, timeout=15)
#         response_data = response.json()

#         if response_data.get("code") == "00000":
#             checkout_url = response_data["data"]["cashierUrl"]
#             return 200, {
#                 "success": True,
#                 "checkout_url": checkout_url,
#                 "message": "OPay checkout session initialized successfully.",
#             }

#         if invoice and invoice.id:
#             invoice.delete()
#         gateway_msg = response_data.get("message") or "The payment gateway rejected the request. Please try again later."
#         logger.error("OPay checkout creation rejected (plan=%s, kobo=%s): %s", plan.id, total_amount_kobo, response_data)
#         return 400, {"detail": gateway_msg}

#     except Exception:
#         if invoice and invoice.id:
#             invoice.delete()
#         logger.exception("OPay checkout creation failed for plan=%s", plan_id)
#         return 400, {"detail": "Could not reach the payment gateway. Please try again."}


@router.post(
    "/billing/initiate/{plan_id}",
    response={200: OPayCheckoutResponseOut, 400: dict, 403: dict, 404: dict},
    auth=JWTAuth(),
)
def initiate_subscription_billing(request, plan_id: int):
    """
    Initiates a Monnify payment checkout link or activates free tier subscriptions for a plan.
    """
    user = getattr(request, "auth", None) or getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return 403, {"detail": "Authentication credentials required."}

    customer_profile = getattr(user, "merchant_profile", None) or getattr(user, "customer_profile", None)
    if not customer_profile:
        return 400, {"detail": "Billing operation failed. Complete your vendor profile onboarding setup first."}

    try:
        plan = SubscriptionPlan.objects.get(pk=plan_id, is_available=True)
    except SubscriptionPlan.DoesNotExist:
        return 404, {"detail": "Subscription plan not found."}

    price_dec = Decimal(str(plan.price or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Instant activation for free plans
    if price_dec <= Decimal("0.00"):
        cycle_days = getattr(plan, "duration_days", None) or 30
        vendor_sub, _ = VendorSubscription.objects.get_or_create(vendor_profile=customer_profile)
        vendor_sub.plan = plan
        vendor_sub.is_active = True
        vendor_sub.subscription_expires_at = timezone.now() + timezone.timedelta(days=cycle_days)
        vendor_sub.save()
        return 200, {
            "success": True,
            "checkout_url": None,
            "message": f"Free tier '{plan.name}' activated successfully.",
        }

    invoice = None
    try:
        with transaction.atomic():
            invoice = SubscriptionInvoice.objects.create(
                vendor_profile=customer_profile,
                plan=plan,
                amount=price_dec,
                reference_id=f"SUB-TMP-{timezone.now().strftime('%Y%m%d%H%M%S')}-{user.id}",
                status=SubscriptionInvoice.PaymentStatus.PENDING,
            )
            payment_reference = f"SUB-{invoice.id}-{user.id}"
            invoice.reference_id = payment_reference
            invoice.save(update_fields=["reference_id"])

        access_token = _get_monnify_access_token()
        init_url = f"{str(settings.MONNIFY_BASE_URL).rstrip('/')}/api/v1/merchant/transactions/init-transaction"

        frontend_domain = str(settings.FRONTEND_URL).rstrip("/")
        redirect_url = f"{frontend_domain}/merchant/billing/verify/{invoice.id}"
        user_name = f"{user.first_name} {user.last_name}".strip() or "Platform Merchant"

        payload = {
            "amount": float(price_dec),  # Monnify expects NGN in major units (not kobo)
            "customerName": user_name,
            "customerEmail": str(user.email),
            "paymentReference": str(payment_reference),
            "paymentDescription": f"{plan.name} Subscription Plan",
            "currencyCode": "NGN",
            "contractCode": str(settings.MONNIFY_CONTRACT_CODE),
            "redirectUrl": redirect_url,
            "paymentMethods": ["CARD", "ACCOUNT_TRANSFER", "USSD"],
            "metaData": {
                "invoice_id": str(invoice.id),
                "plan_id": str(plan.id),
                "user_id": str(user.id),
            },
        }

        logger.info(
            "Initiating Monnify subscription checkout: invoice=%s plan=%s (%s) amount_ngn=%s",
            invoice.id,
            plan.id,
            plan.name,
            price_dec,
        )

        response = requests.post(
            init_url,
            json=payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            timeout=15,
        )
        response_data = response.json()

        if response_data.get("requestSuccessful") and response_data.get("responseBody", {}).get("checkoutUrl"):
            checkout_url = response_data["responseBody"]["checkoutUrl"]
            return 200, {
                "success": True,
                "checkout_url": checkout_url,
                "message": "Monnify checkout session initialized successfully.",
            }

        if invoice and invoice.id:
            invoice.delete()
        gateway_msg = response_data.get("responseMessage") or "Monnify rejected the checkout request."
        logger.error("Monnify checkout rejected (plan=%s, amount=%s): %s", plan.id, price_dec, response_data)
        return 400, {"detail": gateway_msg}

    except Exception as exc:
        if invoice and invoice.id:
            invoice.delete()
        logger.exception("Monnify checkout creation failed for plan=%s", plan_id)
        return 400, {"detail": f"Could not initialize Monnify checkout: {exc}"}


# @router.post("/billing/verify/{invoice_id}", response={200: dict, 400: dict, 404: dict})
# def verify_subscription_payment(request, invoice_id: int):
#     """
#     Secure callback and verification endpoint for OPay subscription payments.
#     """
#     try:
#         invoice = SubscriptionInvoice.objects.get(pk=invoice_id)
#     except SubscriptionInvoice.DoesNotExist:
#         return 404, {"detail": "Invoice record not found."}
    
#     if invoice.status == SubscriptionInvoice.PaymentStatus.SUCCESSFUL:
#         return 200, {"success": True, "message": "This subscription transaction has already been verified and applied."}
        
#     url = f"{OPAY_BASE_URL}/api/v1/international/cashier/status"
#     payload_dict = {
#         "country": "NG",
#         "reference": str(invoice.reference_id)
#     }
    
#     payload_json_string = json.dumps(payload_dict, sort_keys=True, separators=(',', ':'))
#     secret_key_bytes = bytes(settings.OPAY_SECRET_KEY, 'utf-8')
#     payload_bytes = bytes(payload_json_string, 'utf-8')
#     generated_signature = hmac.new(secret_key_bytes, payload_bytes, hashlib.sha512).hexdigest()
    
#     headers = {
#         "Content-Type": "application/json",
#         "MerchantId": str(settings.OPAY_MERCHANT_ID),
#         "Authorization": f"Bearer {generated_signature}"
#     }
    
#     try:
#         response = requests.post(url, data=payload_json_string, headers=headers, timeout=15)
#         response_data = response.json()
        
#         api_code = response_data.get("code")
#         inner_data = response_data.get("data", {})
#         payment_status = inner_data.get("status") or inner_data.get("result") or response_data.get("status")

#         if api_code == "00000" and payment_status in ["SUCCESSFUL", "PAID", "SUCCESS"]:
#             # The amount OPay reports must cover the invoice (we send/expect minor units, kobo).
#             reported = inner_data.get("amount")
#             reported_total = reported.get("total") if isinstance(reported, dict) else reported
#             reported_currency = reported.get("currency") if isinstance(reported, dict) else inner_data.get("currency")
#             if reported_total is not None:
#                 try:
#                     paid_kobo = Decimal(str(reported_total))
#                 except Exception:
#                     paid_kobo = Decimal("0")
#                 expected_kobo = (Decimal(invoice.amount) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
#                 if paid_kobo < expected_kobo or (reported_currency and str(reported_currency).upper() != "NGN"):
#                     logger.error(
#                         "OPay amount mismatch for invoice %s: paid=%s %s expected=%s",
#                         invoice_id, paid_kobo, reported_currency, expected_kobo,
#                     )
#                     return 400, {"success": False, "detail": "The amount paid does not match this invoice. Please contact support."}
#             else:
#                 logger.warning("OPay status response for invoice %s has no amount to compare", invoice_id)

#             with transaction.atomic():
#                 # Lock the invoice so two simultaneous callbacks apply the upgrade only once.
#                 locked = SubscriptionInvoice.objects.select_for_update().select_related('plan', 'vendor_profile').get(pk=invoice_id)
#                 if locked.status != SubscriptionInvoice.PaymentStatus.SUCCESSFUL:
#                     locked.status = SubscriptionInvoice.PaymentStatus.SUCCESSFUL
#                     locked.save(update_fields=['status'])

#                     vendor_sub, _ = VendorSubscription.objects.get_or_create(vendor_profile=locked.vendor_profile)
#                     vendor_sub.plan = locked.plan
#                     vendor_sub.is_active = True
#                     vendor_sub.subscription_expires_at = timezone.now() + timezone.timedelta(days=30)
#                     vendor_sub.save()

#             return 200, {"success": True, "message": f"Payment verified! Your account has been upgraded to {invoice.plan.name}."}

#         if payment_status in ["FAILED", "CLOSE", "CLOSED", "CANCELLED", "EXPIRED"]:
#             invoice.status = SubscriptionInvoice.PaymentStatus.FAILED
#             invoice.save(update_fields=['status'])
#             return 400, {"success": False, "detail": "Payment failed or was cancelled."}

#         # Still pending / unknown: leave the invoice PENDING so the real payment can still be applied.
#         # (It used to be marked FAILED just because someone opened this URL too early.)
#         return 400, {"success": False, "detail": "Payment not confirmed yet."}

#     except Exception:
#         logger.exception("OPay verification failed for invoice %s", invoice_id)
#         return 400, {"detail": "Could not verify the payment right now. Please try again shortly."}


def _verify_monnify_subscription_transaction(invoice) -> tuple[bool, str]:
    """
    Queries Monnify for the invoice's paymentReference and checks whether it is PAID
    in NGN for at least invoice.amount.
    Returns (is_paid, terminal_or_status_label).
    """
    access_token = _get_monnify_access_token()
    base_url = str(settings.MONNIFY_BASE_URL).rstrip("/")
    query_url = f"{base_url}/api/v1/merchant/transactions/query"

    response = requests.get(
        query_url,
        params={"paymentReference": str(invoice.reference_id)},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        timeout=15,
    )
    data = response.json()

    if not data.get("requestSuccessful") or not isinstance(data.get("responseBody"), dict):
        return False, "UNKNOWN"

    body = data["responseBody"]
    payment_status = str(body.get("paymentStatus") or body.get("status") or "").upper()

    if payment_status != "PAID":
        return False, payment_status or "PENDING"

    expected_ngn = Decimal(str(invoice.amount or "0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    paid_raw = body.get("amountPaid") if body.get("amountPaid") is not None else body.get("amount")
    currency = str(body.get("currencyCode") or "NGN").upper()

    if paid_raw is not None:
        paid_ngn = Decimal(str(paid_raw))
        if paid_ngn < expected_ngn or currency != "NGN":
            logger.error(
                "Monnify amount mismatch for invoice %s: paid=%s %s expected=%s NGN",
                invoice.id,
                paid_ngn,
                currency,
                expected_ngn,
            )
            return False, "AMOUNT_MISMATCH"
    else:
        logger.warning("Monnify transaction response for invoice %s missing amountPaid", invoice.id)

    return True, "PAID"


@router.post("/billing/verify/{invoice_id}", response={200: dict, 400: dict, 404: dict})
def verify_subscription_payment(request, invoice_id: int):
    """
    Secure callback and verification endpoint for Monnify subscription payments.
    """
    try:
        invoice = SubscriptionInvoice.objects.select_related("plan", "vendor_profile").get(pk=invoice_id)
    except SubscriptionInvoice.DoesNotExist:
        return 404, {"detail": "Invoice record not found."}

    if invoice.status == SubscriptionInvoice.PaymentStatus.SUCCESSFUL:
        return 200, {
            "success": True,
            "message": "This subscription transaction has already been verified and applied.",
        }

    try:
        is_paid, status_label = _verify_monnify_subscription_transaction(invoice)

        if status_label == "AMOUNT_MISMATCH":
            return 400, {
                "success": False,
                "detail": "The amount paid does not match this invoice. Please contact support.",
            }

        if is_paid:
            cycle_days = getattr(invoice.plan, "duration_days", None) or 30
            with transaction.atomic():
                locked = (
                    SubscriptionInvoice.objects.select_for_update()
                    .select_related("plan", "vendor_profile")
                    .get(pk=invoice_id)
                )
                if locked.status != SubscriptionInvoice.PaymentStatus.SUCCESSFUL:
                    locked.status = SubscriptionInvoice.PaymentStatus.SUCCESSFUL
                    locked.save(update_fields=["status"])

                    vendor_sub, _ = VendorSubscription.objects.get_or_create(
                        vendor_profile=locked.vendor_profile
                    )
                    vendor_sub.plan = locked.plan
                    vendor_sub.is_active = True
                    vendor_sub.subscription_expires_at = timezone.now() + timezone.timedelta(
                        days=cycle_days
                    )
                    vendor_sub.save()

            return 200, {
                "success": True,
                "message": f"Payment verified! Your account has been upgraded to {invoice.plan.name}.",
            }

        if status_label in {"FAILED", "CANCELLED", "EXPIRED", "REVERSED"}:
            invoice.status = SubscriptionInvoice.PaymentStatus.FAILED
            invoice.save(update_fields=["status"])
            return 400, {"success": False, "detail": "Payment failed or was cancelled."}

        # Leave invoice PENDING so delayed bank transfers or callbacks can still complete.
        return 400, {"success": False, "detail": "Payment not confirmed yet."}

    except Exception:
        logger.exception("Monnify verification failed for invoice %s", invoice_id)
        return 400, {"detail": "Could not verify the payment right now. Please try again shortly."}