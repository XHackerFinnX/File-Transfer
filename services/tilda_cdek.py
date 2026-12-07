"""
Helpers for the Tilda -> CDEK handoff.

Flow:
1. Receive and store a Tilda payment webhook in routers/tilda_apex_webhook.py.
2. Build a CDEK order payload from the Tilda/Tinkoff payment payload.
3. Create or find an existing CDEK order.
4. Render a PDF with CDEK package barcodes.
5. Send the customer-facing "order accepted" email through your own mail provider.

CDEK does not provide an API method for arbitrary customer emails. Its email,
SMS, PUSH and webhook features are service notifications/events with CDEK-defined
content, so transactional customer mail must be sent by SMTP, SendGrid,
Unisender, or another mail service controlled by the shop.
"""

from __future__ import annotations

import json
import os
import re
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Any

from config import config
from services.tilda_payload import decimal_value, first_value, normalize_order_payload, order_number, payment_payload

import requests

CDEK_BASE_URL = "https://api.cdek.ru/v2"

CDEK_TARIFF_CODE = 136
CDEK_COURIER_TARIFF_CODE = 137
DEFAULT_ITEM_WEIGHT_GRAMS = 700
CDEK_ORDER_NUMBER_PREFIX = ""
CDEK_ORDER_NOT_FOUND_CODES = {
    "v2_entity_not_found",
    "v2_entity_not_found_im_number",
    "v2_order_not_found",
}

SMTP_HOST = "smtp.yandex.com"
SMTP_PORT = 587
SMTP_USER = "sewingnn.notification@2p2p.ru"
SMTP_PASSWORD = config.SMTP_PASSWORD.get_secret_value()
SMTP_FROM = "sewingnn.notification@2p2p.ru"


def _configured_cdek_accounts() -> dict[str, dict[str, Any]]:
    """Return named CDEK credentials.

    CDEK_ACCOUNTS_JSON example:
    {"shop": {"client_id": "...", "client_secret": "...", "prefix_number": "apex", "sender_location": {"address": "..."}}}
    """
    if not config.CDEK_ACCOUNTS_JSON.strip():
        raise ValueError("CDEK_ACCOUNTS_JSON is required")

    try:
        raw_accounts = json.loads(config.CDEK_ACCOUNTS_JSON)
    except json.JSONDecodeError as exc:
        raise ValueError("CDEK_ACCOUNTS_JSON contains invalid JSON") from exc
    if not isinstance(raw_accounts, dict):
        raise ValueError("CDEK_ACCOUNTS_JSON must be a JSON object")

    accounts: dict[str, dict[str, Any]] = {}
    for account_name, credentials in raw_accounts.items():
        normalized_name = str(account_name).strip()
        if not normalized_name:
            raise ValueError("CDEK account name must not be empty")
        if not isinstance(credentials, dict):
            raise ValueError(f"CDEK account {normalized_name!r} must be an object")
        client_id = str(credentials.get("client_id") or "").strip()
        client_secret = str(credentials.get("client_secret") or "").strip()
        sender_location = credentials.get("sender_location")
        if not client_id or not client_secret:
            raise ValueError(
                f"CDEK account {normalized_name!r} requires client_id and client_secret"
            )
        if not isinstance(sender_location, dict) or not sender_location:
            raise ValueError(
                f"CDEK account {normalized_name!r} requires sender_location object"
            )
        accounts[normalized_name] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "sender_location": sender_location,
            "prefix_number": str(credentials.get("prefix_number") or "").strip(),
        }
    return accounts


def cdek_credentials(account_name: str) -> dict[str, Any]:
    """Return CDEK credentials by account name."""
    normalized_name = account_name.strip()
    if not normalized_name:
        raise ValueError("CDEK account name must not be empty")
    accounts = _configured_cdek_accounts()
    credentials = accounts.get(normalized_name)
    if not credentials:
        raise ValueError(f"CDEK account {normalized_name!r} is not configured")
    return credentials


def cdek_sender_location(account_name: str) -> dict[str, Any]:
    """Return CDEK sender location for an account."""
    return cdek_credentials(account_name)["sender_location"]


def cdek_get_token(account_name: str) -> str:
    """Request a CDEK OAuth token for server-to-server calls."""
    credentials = cdek_credentials(account_name)
    response = requests.post(
        f"{CDEK_BASE_URL}/oauth/token",
        params={
            "grant_type": "client_credentials",
            "client_id": credentials["client_id"],
            "client_secret": credentials["client_secret"],
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def normalize_phone(raw: str) -> str:
    """Convert '+7 (985) 895-00-11' to '+79858950011'."""
    return re.sub(r"[^\d+]", "", raw or "")


def build_item_name(product: dict[str, Any]) -> str:
    """Merge the product title and options into the CDEK item name.

    CDEK barcode contents are not customizable: /v2/print/barcodes encodes the
    CDEK waybill/package number. Product details must therefore be placed in
    packages[].items[].name and amount so they are printed as text on the label.
    """
    parts = [str(product.get("name") or product.get("title") or "Товар")]
    parts.extend(
        str(option.get("variant") or option.get("value") or "")
        for option in product.get("options") or []
        if isinstance(option, dict) and (option.get("variant") or option.get("value"))
    )
    return ", ".join(part for part in parts if part)


def cdek_order_number(order_id: str | int, prefix: str | None = None) -> str:
    """Return the shop order number displayed in CDEK as "Номер ИМ".

    CDEK takes this value from the order payload field named "number". Set
    CDEK_ORDER_NUMBER_PREFIX=apexf1_ to send values like apexf1_1239185829
    instead of the raw Tilda/Tinkoff orderid.
    """
    clean_order_id = str(order_id or "").strip()
    clean_prefix = CDEK_ORDER_NUMBER_PREFIX if prefix is None else prefix
    return f"{clean_prefix}{clean_order_id}" if clean_order_id else ""


class CdekOrderRejected(ValueError):
    """CDEK definitively rejected a registration request."""


def _cdek_response_document(response: requests.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _cdek_error_codes(document: dict[str, Any]) -> list[str]:
    request_results = document.get("requests")
    sections = [document, *request_results] if isinstance(request_results, list) else [document]
    codes = []
    for section in sections:
        errors = section.get("errors") if isinstance(section, dict) else None
        if isinstance(errors, list):
            codes.extend(str(error.get("code") or "") if isinstance(error, dict) else "" for error in errors)
    if "error" in document:
        codes.append(str(document["error"]))
    return codes


def _cdek_http_error(response: requests.Response) -> str:
    codes = dict.fromkeys(
        code for code in _cdek_error_codes(_cdek_response_document(response))
        if re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", code)
    )
    return " · ".join((f"HTTP {response.status_code}", *codes))


def cdek_error_detail(exc: Exception) -> str:
    """Keep provider status and error codes without logging URLs or messages."""
    if isinstance(exc, CdekOrderRejected):
        return str(exc)
    response = getattr(exc, "response", None)
    return _cdek_http_error(response) if response is not None else type(exc).__name__


def _recipient_details(payload: dict[str, Any], payment: dict[str, Any]) -> tuple[str, str, str]:
    name = str(payment.get("delivery_fio") or first_value(payload, ["Name", "name", "Имя", "ФИО", "fio"])).strip()
    phone = normalize_phone(str(first_value(payload, ["Phone", "phone", "Телефон"])))
    email = str(first_value(payload, ["Email", "email", "Почта"])).strip()
    return name, phone, email


def validate_cdek_delivery(raw_payload: dict[str, Any]) -> None:
    """Check the order data needed before accepting an explicit registration request."""
    payload = normalize_order_payload(raw_payload)
    payment = payment_payload(payload)
    if not order_number(raw_payload):
        raise ValueError("cdek_order_number_required")
    name, phone, email = _recipient_details(payload, payment)
    if not name or not re.fullmatch(r"\+?\d{10,15}", phone) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("cdek_contacts_required")
    pickup = str(payment.get("delivery_pickup_id") or "").strip()
    description = str(payment.get("delivery") or "")
    if not pickup and (
        re.search(r"пвз|point", description, re.IGNORECASE)
        or not payment.get("delivery_address")
        or not (payment.get("delivery_city") or payment.get("delivery_zip"))
    ):
        raise ValueError("cdek_destination_required")
    products = payment.get("products")
    if not isinstance(products, list) or not products:
        raise ValueError("cdek_products_required")
    for product in products:
        if not isinstance(product, dict):
            raise ValueError("cdek_products_required")
        quantity = decimal_value(first_value(product, ["quantity", "count", "qty"]) or 1)
        price = decimal_value(first_value(product, ["price", "item_price", "Цена", "Стоимость"]))
        weight = decimal_value(product.get("weight") or DEFAULT_ITEM_WEIGHT_GRAMS)
        if (
            quantity is None or quantity < 1 or quantity != quantity.to_integral_value()
            or price is None or price < 0
            or weight is None or weight < 1
        ):
            raise ValueError("cdek_products_required")


def build_cdek_order_payload(
    webhook_data: dict[str, Any], account_name: str, *, number: str | None = None,
) -> dict[str, Any]:
    """Map a stored or raw Tilda/Taplink webhook into POST /v2/orders payload."""
    payload = normalize_order_payload(webhook_data.get("payload", webhook_data))
    payment = payment_payload(payload)
    products = (
        payment.get("products") if isinstance(payment.get("products"), list) else []
    )
    items = [
        {
            "name": build_item_name(product),
            "ware_key": str(product.get("sku") or product.get("externalid") or f"item-{position}"),
            "payment": {"value": 0},
            "cost": float(decimal_value(first_value(product, ["price", "item_price", "Цена", "Стоимость"])) or 0),
            "amount": int(decimal_value(first_value(product, ["quantity", "count", "qty"])) or 1),
            "weight": int(decimal_value(product.get("weight")) or DEFAULT_ITEM_WEIGHT_GRAMS),
        }
        for position, product in enumerate(products, start=1)
    ]
    name, phone, email = _recipient_details(payload, payment)
    pickup = str(payment.get("delivery_pickup_id") or "").strip()
    order = {
        "type": 1,
        "number": number or cdek_order_number(
            payment.get("orderid") or payment.get("order_id") or ""
        ),
        "tariff_code": CDEK_TARIFF_CODE if pickup else CDEK_COURIER_TARIFF_CODE,
        "from_location": cdek_sender_location(account_name),
        "recipient": {
            "name": name or webhook_data.get("customer_name") or "",
            "phones": [
                {"number": phone or normalize_phone(str(webhook_data.get("contact") or ""))}
            ],
            "email": email,
        },
        "packages": [
            {
                "number": "1",
                "weight": sum(item["weight"] * item["amount"] for item in items)
                or DEFAULT_ITEM_WEIGHT_GRAMS,
                "items": items,
            }
        ],
        "print": "BARCODE",
    }
    if pickup:
        order["delivery_point"] = pickup
    else:
        order["to_location"] = {
            key: str(payment[field]).strip()
            for key, field in (
                ("address", "delivery_address"), ("city", "delivery_city"),
                ("region", "delivery_region"), ("postal_code", "delivery_zip"),
            )
            if payment.get(field)
        }
    if payment.get("delivery_comment"):
        order["comment"] = str(payment["delivery_comment"])
    return order


def cdek_creation_error(document: dict[str, Any]) -> str | None:
    for request in document.get("requests") or []:
        if request.get("type") not in {None, "CREATE"}:
            continue
        errors = request.get("errors") or []
        if request.get("state") in {"INVALID", "FAILED"} or errors:
            code = str(errors[0].get("code") or "") if errors else ""
            return code if re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", code) else "cdek_order_rejected"
    return None


def create_cdek_order(payload: dict[str, Any], token: str) -> str:
    """Register a CDEK order and return the CDEK order UUID."""
    response = requests.post(
        f"{CDEK_BASE_URL}/orders",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    if response.status_code in {400, 401, 403, 422}:
        raise CdekOrderRejected(_cdek_http_error(response))
    response.raise_for_status()
    document = response.json()
    if error := cdek_creation_error(document):
        raise CdekOrderRejected(error)
    order_uuid = document.get("entity", {}).get("uuid")
    if not order_uuid:
        raise RuntimeError("CDEK did not confirm the registration UUID")
    return order_uuid


def get_cdek_order(order_uuid: str, token: str) -> dict[str, Any]:
    """Read the order and asynchronous request statuses returned by CDEK."""
    response = requests.get(
        f"{CDEK_BASE_URL}/orders/{order_uuid}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    response.raise_for_status()
    return response.json()



def update_cdek_order(payload: dict[str, Any], token: str) -> str:
    """Update an existing CDEK order and return the CDEK request UUID.

    According to the CDEK OpenAPI spec, order editing is PATCH /v2/orders.
    The order UUID is part of OrderUpdateRequestDto, not a path parameter.
    To change the value displayed in the personal account as "Номер ИМ", send
    the order UUID and desired "number". CDEK allows this only while the cargo
    has no warehouse movement yet, i.e. while the order status is "Создан".
    """
    response = requests.patch(
        f"{CDEK_BASE_URL}/orders",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["entity"]["uuid"]


def update_cdek_order_number(uuid: str, new_number: str, token: str) -> str:
    """Rename CDEK "Номер ИМ" for an already created order."""
    return update_cdek_order({"uuid": uuid, "number": new_number}, token)


def find_cdek_order(
    identifier: str, token: str, by: str = "im_number"
) -> dict[str, Any]:
    """Find an already registered CDEK order by shop number or CDEK number."""
    response = requests.get(
        f"{CDEK_BASE_URL}/orders",
        params={by: identifier},
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    document = _cdek_response_document(response)
    entity = document.get("entity")
    if response.ok and isinstance(entity, dict) and entity.get("uuid"):
        return entity
    codes = set(_cdek_error_codes(document))
    # CDEK returns HTTP 400 for an unknown IM number, with a specific error code.
    if response.status_code in {200, 400, 404} and codes and codes <= CDEK_ORDER_NOT_FOUND_CODES:
        return {}
    response.raise_for_status()
    raise requests.HTTPError("CDEK order lookup returned no order", response=response)


def _as_print_order(identifier: str | int) -> dict[str, Any]:
    value = str(identifier)
    return {"cdek_number": int(value)} if value.isdigit() else {"order_uuid": value}


def print_barcodes_for_orders(
    order_identifiers: list[str | int], token: str, timeout: int = 30
) -> str:
    """Render one PDF with barcode labels for up to 100 existing CDEK orders."""
    headers = {"Authorization": f"Bearer {token}"}
    response = requests.post(
        f"{CDEK_BASE_URL}/print/barcodes",
        json={
            "orders": [_as_print_order(item) for item in order_identifiers],
            "format": "A6",
        },
        headers=headers,
        timeout=30,
    )
    response.raise_for_status()
    barcode_uuid = response.json()["entity"]["uuid"]

    deadline = time.time() + timeout
    while time.time() < deadline:
        info_response = requests.get(
            f"{CDEK_BASE_URL}/print/barcodes/{barcode_uuid}",
            headers=headers,
            timeout=20,
        )
        info_response.raise_for_status()
        url = info_response.json().get("entity", {}).get("url")
        if url:
            return url
        time.sleep(2)
    raise TimeoutError("CDEK barcode PDF was not ready before timeout")


def send_customer_email(
    to_email: str,
    subject: str,
    body_text: str,
    body_html: str | None = None,
    *,
    sender_name: str | None = None,
) -> None:
    """Send a customer-facing email through the shop SMTP."""
    if not to_email:
        return
    if sender_name is not None and any(ord(char) < 32 or ord(char) == 127 for char in sender_name):
        raise ValueError("Invalid sender name")

    if body_html:
        message = MIMEMultipart("alternative")
        message.attach(MIMEText(body_text, "plain", _charset="utf-8"))
        message.attach(MIMEText(body_html, "html", _charset="utf-8"))
    else:
        message = MIMEText(body_text, _charset="utf-8")
    message["Subject"] = subject
    message["From"] = formataddr(((sender_name or "").strip(), SMTP_FROM), charset="utf-8")
    message["To"] = to_email

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(message, from_addr=SMTP_FROM)
        

def send_order_accepted_email(
    to_email: str, customer_name: str, order_number: str
) -> None:
    """Send the customer-facing accepted-order email through the shop SMTP."""
    send_customer_email(
        to_email,
        f"Заказ №{order_number} принят",
        f"Здравствуйте, {customer_name}!\n\n"
        f"Ваш заказ №{order_number} принят и готовится к отправке.\n"
        f"Трек-номер СДЭК пришлём отдельным письмом.",
    )
