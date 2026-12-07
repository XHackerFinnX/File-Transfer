"""Shop webhook regressions. SMTP and CDEK are always mocked.

Optional SQL checks use a private schema in TEST_TILDA_DATABASE_DSN.
"""

import asyncio
import copy
import json
import os
import sqlite3
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import UniqueViolation
from requests import Response, Timeout

# Import the application with test credentials, without opening database pools.
TEST_ENV = {
    "TURN_SECRET": "test-only", "POSTGRESQL_HOST": "127.0.0.1",
    "POSTGRESQL_USER": "test", "POSTGRESQL_PASSWORD": "test-only", "SMTP_PASSWORD": "",
    **{"POSTGRESQL_DATABASE" + suffix: "unused_test_database" for suffix in (
        "", "_APEX", "_REAL_BABY", "_AMA_LIVING", "_WAYFS", "_FERALRU", "_SHELWEAR",
        "_SHAI", "_ANGEL_AGENT",
    )},
}
with patch.dict(os.environ, TEST_ENV):
    from db import schemas, tilda_orders as storage
    from routers import tilda_apex_webhook as shop

from services.tilda_payload import (
    can_auto_update_cdek, decimal_value, normalize_order_payload, order_identity, order_number,
)
from services import tilda_cdek
from services.tilda_outbox import TildaOutbox


def taplink_order():
    return {
        "ip": "192.0.2.10", "email": "buyer@example.test", "phone": "79000000000",
        "addons": {"2": {"options": []}}, "budget": "30",
        "offers": [{
            "price": "3000", "title": 'Кроп "PURE BABY" белый', "amount": "1",
            "budget": "30", "weight": "0.25", "options": ["Размер: S"],
            "offer_id": "21513768", "picture_id": "67735919", "product_id": "12685660",
            "price_discount": "30",
        }],
        "lead_id": "56140061", "fullname": "Тестовый Покупатель", "order_id": "27956212",
        "records": [{"idx": "1", "type": "3", "title": "ФИО", "value": "Тестовый Покупатель"}],
        "discounts": {"179776": "ТЕСТ99"}, "lead_number": "27", "order_number": "27",
        "currency_code": "RUB", "payment_method": "bankcard", "shipping_price": "0",
        "shipping_fields": json.dumps({
            "shipping_method": "Доставка Яндекс ПВЗ (оплата за доставку при получении)",
            "state": "Тестовый регион", "city": "Тестовый город", "addr1": "Тестовая улица, 1",
        }),
        "records_extended": [
            {"name": "budget", "type": "number", "value": "30"},
            {"name": "shipping", "type": "text", "value": ["Город: Резервный город"]},
        ],
        "payment_method_title": "Банковская карта", "order_status_id": "2",
    }


def tilda_order():
    return {
        "Name": "Тестовый Покупатель", "Email": "buyer@example.test", "Phone": "79000000000",
        "payment": {
            "sys": "tinkoff", "amount": "6088.77", "orderid": "1301626769",
            "delivery": "Доставка в ПВЗ СДЭК", "delivery_price": 688.77,
            "subtotal": "5400", "delivery_fio": "Тестовый Покупатель", "delivery_city": "Город",
            "delivery_address": "Тестовая улица, 1", "delivery_pickup_id": "TEST1",
            "products": [{
                "name": "Зип-Худи", "sku": "hoodie-L", "price": "5400", "amount": 5400,
                "quantity": 1, "options": [{"option": "Размер", "variant": "L"}],
            }],
        },
    }


def cdek_http_response(status, document):
    response = Response()
    response.status_code = status
    response.url = "https://api.edu.cdek.ru/v2/orders"
    response._content = json.dumps(document).encode("utf-8")
    return response


def cdek_order_not_found():
    return cdek_http_response(400, {
        "requests": [{"type": "GET", "state": "INVALID", "errors": [
            {"code": "v2_entity_not_found_im_number"},
        ]}],
        "related_entities": [],
    })


class PayloadTests(unittest.TestCase):
    def test_taplink_envelopes_and_older_form_records_expose_the_order(self):
        raw = taplink_order()
        encoded = json.dumps(raw, ensure_ascii=False)
        for saved_payload in (
            {"data": raw},
            {"data": encoded, "event": "order"},
            {"payload": {"data": encoded}},
            {"data": [raw]},
            {"_raw": encoded},
            {encoded: ""},
        ):
            with self.subTest(wrapper=list(saved_payload)[0][:30]):
                original = copy.deepcopy(saved_payload)
                summary = shop._submission_summary({"id": "old", "payload": saved_payload})
                self.assertEqual(summary["customer_name"], raw["fullname"])
                self.assertEqual(summary["customer_email"], raw["email"])
                self.assertEqual(summary["order_payload"]["payment"]["products"][0]["price"], "30")
                self.assertEqual(order_identity(saved_payload), raw["order_id"])
                self.assertEqual(order_number(saved_payload), "27")
                self.assertFalse(can_auto_update_cdek(saved_payload))
                self.assertEqual(saved_payload, original)
                self.assertEqual(summary["payload"], original)
        lead = {"Name": "Покупатель", "Email": "buyer@example.test", "data": {"email": "tracking@example.test"}}
        self.assertIs(normalize_order_payload(lead), lead)

    def test_taplink_prices_options_shipping_and_identity(self):
        raw = taplink_order()
        before = copy.deepcopy(raw)
        normalized = normalize_order_payload(raw)
        payment = normalized["payment"]
        self.assertEqual(raw, before)
        self.assertEqual(normalized["Name"], raw["fullname"])
        self.assertEqual(payment["amount"], "30")
        self.assertEqual(payment["subtotal"], "30")
        self.assertEqual(payment["delivery_price"], "0")
        self.assertEqual(payment["delivery_city"], "Тестовый город")
        self.assertEqual(payment["delivery_address"], "Тестовая улица, 1")
        self.assertEqual(payment["products"][0]["quantity"], "1")
        self.assertEqual(payment["products"][0]["price"], "30")
        self.assertEqual(payment["products"][0]["original_price"], "3000")
        self.assertEqual(payment["products"][0]["options"], [{"option": "Размер", "variant": "S"}])
        self.assertEqual(order_number(raw), "27")
        self.assertEqual(order_identity(raw), "27956212")
        self.assertEqual(storage._webhook_key(raw), "order:27956212")
        self.assertFalse(can_auto_update_cdek(raw))
        self.assertEqual(normalize_order_payload(normalized), normalized)

    def test_contact_and_shipping_fallbacks_and_form_encoded_structures(self):
        raw = taplink_order()
        for key in ("fullname", "email", "phone"):
            raw.pop(key)
        raw["records"].extend([
            {"title": "Email", "value": "fallback@example.test"},
            {"title": "Телефон", "value": "+79000000001"},
        ])
        raw["shipping_fields"] = "{broken JSON"
        for key in ("records", "offers", "records_extended"):
            raw[key] = json.dumps(raw[key], ensure_ascii=False)
        result = normalize_order_payload(raw)
        self.assertEqual(result["Name"], "Тестовый Покупатель")
        self.assertEqual(result["Email"], "fallback@example.test")
        self.assertEqual(result["Phone"], "+79000000001")
        self.assertEqual(result["payment"]["delivery_city"], "Резервный город")
        self.assertEqual(result["payment"]["products"][0]["price"], "30")

    def test_multiple_quantities_decimal_totals_and_zero_discount(self):
        raw = taplink_order()
        raw.pop("budget")
        raw["records_extended"] = []
        raw["shipping_price"] = "10,20"
        raw["offers"][0].update(amount="3", budget="0,30", price_discount="0,10")
        payment = normalize_order_payload(raw)["payment"]
        self.assertEqual(payment["products"][0]["line_total"], "0.30")
        self.assertEqual(payment["amount"], "10.50")
        raw["offers"][0].update(budget="0", price_discount="0")
        raw["budget"] = 0
        payment = normalize_order_payload(raw)["payment"]
        self.assertEqual(payment["amount"], "0")
        self.assertEqual(payment["products"][0]["price"], "0")
        self.assertEqual(payment["products"][0]["line_total"], "0")

    def test_missing_prices_and_invalid_nested_values_do_not_crash(self):
        raw = taplink_order()
        raw["offers"] = [None, "not a product", {"title": "Без скидки", "price": "120", "amount": "2"}]
        raw["shipping_fields"] = []
        product = normalize_order_payload(raw)["payment"]["products"][0]
        self.assertEqual(product["price"], "120")
        self.assertEqual(product["line_total"], "240")
        for number in ("NaN", "Infinity", "1e999999999", "1e-999999999", True):
            self.assertIsNone(decimal_value(number))

    def test_legacy_tilda_payload_and_numeric_zero_are_preserved(self):
        raw = tilda_order()
        self.assertIs(normalize_order_payload(raw), raw)
        request = shop._email_request_from_submission("submission", raw, "apexf1")
        self.assertEqual(request.order_id, "1301626769")
        self.assertEqual(request.order_sum, "6 088,77 RUB")
        self.assertEqual(request.delivery_sum, "688,77 RUB")
        self.assertTrue(can_auto_update_cdek(raw))
        raw["payment"].update(amount=0, delivery_price=0)
        request = shop._email_request_from_submission("submission", raw, "apexf1")
        self.assertEqual(request.order_sum, "0,00 RUB")
        self.assertEqual(request.delivery_sum, "0,00 RUB")

    def test_old_raw_submissions_get_normalized_without_a_migration(self):
        raw = taplink_order()
        summary = shop._submission_summary({"id": "old", "payload": raw, "im_number": raw["order_id"]})
        self.assertEqual(summary["customer_name"], raw["fullname"])
        self.assertEqual(summary["payload"], raw)
        self.assertEqual(summary["order_payload"]["payment"]["amount"], "30")
        self.assertEqual(summary["im_number"], "27")
        renamed = shop._submission_summary({"payload": raw, "im_number": "custom_27"})
        self.assertEqual(renamed["im_number"], "custom_27")

    def test_cdek_payload_builder_reads_both_formats_without_network_calls(self):
        with patch.object(tilda_cdek, "cdek_sender_location", return_value={"address": "Склад"}):
            for raw in (taplink_order(), tilda_order()):
                for webhook in (raw, {"payload": raw}):
                    result = tilda_cdek.build_cdek_order_payload(webhook, "test")
                    self.assertEqual(result["recipient"]["email"], "buyer@example.test")
                    self.assertEqual(result["recipient"]["name"], "Тестовый Покупатель")
                    self.assertEqual(result["recipient"]["phones"][0]["number"], "79000000000")
                    self.assertEqual(result["number"], order_number(raw))
                    item = result["packages"][0]["items"][0]
                    self.assertEqual(item["cost"], 30 if "offers" in raw else 5400)


class MemoryOrders:
    """Exercise HTTP/formatting paths without production database credentials."""
    def __init__(self):
        self.rows = {}
        self.keys = {}

    async def save(self, target, record):
        key = record["site"], storage._webhook_key(record["payload"])
        if key in self.keys:
            return self.keys[key], False
        self.keys[key] = record["id"]
        self.rows[record["id"]] = {**copy.deepcopy(record), "im_number": record.get("im_number", order_number(record["payload"])), "email_messages": []}
        if record.get("create_cdek"):
            self.rows[record["id"]]["cdek_order"] = {"status": "pending", "request_id": record["id"]}
        return record["id"], True

    async def read(self, target, site):
        return copy.deepcopy([row for row in self.rows.values() if row["site"] == site])

    async def identity(self, target, submission_id):
        row = self.rows.get(submission_id)
        return (row["site"], storage._webhook_key(row["payload"])) if row else None

    async def email(self, target, message):
        messages = self.rows[message["submission_id"]]["email_messages"]
        if not any(existing["id"] == message["id"] for existing in messages):
            messages.append(copy.deepcopy(message))
        return message

    async def edit(self, target, site, submission_id, original, record, *, cdek_request_id=None):
        row = self.rows.get(submission_id)
        if row is None or row["site"] != site:
            return "not_found"
        cdek_order = row.get("cdek_order", {})
        if cdek_request_id and cdek_order.get("request_id") == cdek_request_id:
            return "updated"
        if cdek_order.get("status") == "pending":
            return "cdek_in_progress"
        if cdek_request_id and cdek_order and cdek_order.get("status") != "failed":
            return "cdek_already_linked"
        if any(row.get(key, {}) != original[key] for key in original if key not in {"id", "site", "webhook_key"}):
            return "record_changed"
        old_key = site, storage._webhook_key(row["payload"])
        new_key = site, storage._webhook_key(record["payload"])
        if self.keys.get(new_key, submission_id) != submission_id:
            raise UniqueViolation()
        self.keys.pop(old_key, None)
        self.keys[new_key] = submission_id
        row.update(copy.deepcopy({key: record[key] for key in (
            "payload", "payload_type", "created_at", "cookies", "client", "headers", "im_number",
        )}))
        if cdek_request_id:
            row["cdek_order"] = {"status": "pending", "request_id": cdek_request_id}
        return "updated"

    async def cdek(self, target, site, submission_id, request_id, order, *, im_number=None):
        row = self.rows[submission_id]
        assert row["site"] == site and row["cdek_order"]["request_id"] == request_id
        row["cdek_order"] = {**order, "request_id": request_id}
        if im_number:
            row["im_number"] = im_number
        if order["status"] == "registered" and isinstance(payment := row["payload"].get("payment"), dict):
            payment["delivery_id"] = order["uuid"]
            if order["tracking_number"]:
                payment["delivery_track_number"] = order["tracking_number"]

    async def notified(self, target, site, submission_id):
        return any(message["message_type"] == "order_notification" and message["status"] == "sent"
                   for message in self.rows[submission_id]["email_messages"])

    async def has_cdek_request(self, target, site, submission_id, request_id):
        row = self.rows[submission_id]
        return row["site"] == site and row.get("cdek_order") == {"status": "pending", "request_id": request_id}

    async def update(self, target, site, submission_id, external_id, im_number):
        for row in self.rows.values():
            if row["site"] == site and (row["id"] == submission_id if submission_id else order_identity(row["payload"]) == external_id):
                row["im_number"] = im_number
                return True
        return False


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.orders = MemoryOrders()
        projects = {site: {"secret": "test-only", "database_target": "test-db", "cdek_account": "test"} for site in ("shelwear", "apexf1")}
        self.stack.enter_context(patch.object(shop.config, "TILDA_PROJECTS_JSON", json.dumps(projects)))
        for name, replacement in {
            "save_tilda_submission": self.orders.save, "read_tilda_submissions": self.orders.read,
            "read_tilda_submission_identity": self.orders.identity,
            "save_tilda_email_message": self.orders.email, "update_tilda_submission_im_number": self.orders.update,
            "update_tilda_submission": self.orders.edit, "save_tilda_cdek_order": self.orders.cdek,
            "has_tilda_order_notification": self.orders.notified,
            "has_pending_tilda_cdek_request": self.orders.has_cdek_request,
        }.items():
            self.stack.enter_context(patch.object(shop, name, replacement))
        self.smtp = self.stack.enter_context(patch.object(shop, "send_customer_email"))
        self.token = self.stack.enter_context(patch.object(shop, "cdek_get_token", return_value="test-token"))
        self.find = self.stack.enter_context(patch.object(shop, "find_cdek_order", return_value={"uuid": "test-uuid"}))
        self.create = self.stack.enter_context(patch.object(shop, "create_cdek_order", return_value="new-cdek-uuid"))
        self.get_cdek = self.stack.enter_context(patch.object(shop, "get_cdek_order", return_value={
            "entity": {"uuid": "new-cdek-uuid", "cdek_number": 1234567890},
            "requests": [{"type": "CREATE", "state": "SUCCESSFUL"}],
        }))
        self.stack.enter_context(patch.object(tilda_cdek, "cdek_sender_location", return_value={"code": 44}))
        self.rename = self.stack.enter_context(patch.object(shop, "update_cdek_order_number", return_value="request-uuid"))
        self.stack.enter_context(patch.object(shop, "_cdek_im_number_prefix", return_value="shop_"))
        directory = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.outbox = TildaOutbox(os.path.join(directory, "outbox.sqlite3"), shop._deliver_queued_submission)
        self.stack.enter_context(patch.object(shop, "_get_tilda_outbox", return_value=self.outbox))
        app = FastAPI()
        app.include_router(shop.router)
        self.client = self.stack.enter_context(TestClient(app))

    def submissions(self, site="shelwear"):
        response = self.client.get(f"/tilda/{site}/form/submissions?secret=test-only")
        self.assertEqual(response.status_code, 200)
        return response.json()["submissions"]

    def test_manual_cdek_creation_registers_order_saves_tracking_and_notifies_once(self):
        raw = tilda_order()
        endpoint = "/tilda/apexf1/form/submissions?secret=test-only"
        invalid = copy.deepcopy(raw)
        invalid["payment"].pop("delivery_pickup_id")
        self.assertEqual(self.client.post(endpoint, json={"payload": invalid, "create_cdek": True}).status_code, 422)
        self.create.assert_not_called()
        self.assertEqual(self.submissions("apexf1"), [])
        with patch.object(shop, "find_cdek_order", tilda_cdek.find_cdek_order), \
                patch.object(tilda_cdek.requests, "get", return_value=cdek_order_not_found()) as lookup:
            response = self.client.post(endpoint, json={"payload": raw, "create_cdek": True})
        self.assertEqual([call.kwargs["params"]["im_number"] for call in lookup.call_args_list],
                         ["shop_1301626769", "1301626769"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cdek_order"]["tracking_number"], "1234567890")
        request, token = self.create.call_args.args
        self.assertEqual(request["number"], "shop_1301626769")
        self.assertEqual(request["delivery_point"], "TEST1")
        self.assertEqual(token, "test-token")
        saved, = self.submissions("apexf1")
        self.assertEqual(saved["im_number"], request["number"])
        self.assertEqual(saved["payload"]["payment"]["delivery_id"], "new-cdek-uuid")
        self.assertEqual(saved["payload"]["payment"]["delivery_track_number"], "1234567890")
        self.assertEqual(len(saved["email_messages"]), 1)
        self.assertTrue(self.client.post(endpoint, json={"payload": raw, "create_cdek": True}).json()["duplicate"])
        self.create.assert_called_once()
        self.smtp.assert_called_once()

    def test_edit_can_register_with_custom_number_without_duplicating_webhook_email(self):
        raw = tilda_order()
        initial = self.client.post("/tilda/apexf1/webhook", json=raw).json()
        submission_id = initial["submission_id"]
        row, = self.submissions("apexf1")
        original = {key: row[key] for key in ("created_at", "payload_type", "payload", "cookies", "client", "headers", "im_number")}
        record = {**original, "im_number": "custom-001"}
        self.find.return_value = {}
        endpoint = f"/tilda/apexf1/form/submissions/{submission_id}/edit?secret=test-only"
        response = self.client.post(endpoint, json={"original": original, "record": record, "create_cdek": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.create.call_args.args[0]["number"], "custom-001")
        saved, = self.submissions("apexf1")
        self.assertEqual(saved["id"], submission_id)
        self.assertEqual(saved["im_number"], "custom-001")
        self.assertEqual(len(saved["email_messages"]), 1)
        repeated = self.client.post(endpoint, json={"original": original, "record": record, "create_cdek": True})
        self.assertEqual(repeated.status_code, 409)
        self.assertEqual(repeated.json()["error"], "cdek_already_linked")
        self.create.assert_called_once()
        self.smtp.assert_called_once()

    def test_edit_after_missing_prefixed_number_links_existing_cdek_order(self):
        create = "/tilda/apexf1/form/submissions?secret=test-only"
        self.client.post(create, json={"payload": tilda_order()})
        saved, = self.submissions("apexf1")
        original = {key: saved[key] for key in ("created_at", "payload_type", "payload", "cookies", "client", "headers", "im_number")}
        cdek_fallback = cdek_http_response(200, {
            "entity": {"uuid": "existing-uuid", "number": "1301626769", "cdek_number": 1234567890},
        })
        self.get_cdek.return_value = {"entity": {
            "uuid": "existing-uuid", "number": "shop_1301626769", "cdek_number": 1234567890,
        }}
        endpoint = f'/tilda/apexf1/form/submissions/{saved["id"]}/edit?secret=test-only'
        with patch.object(shop, "find_cdek_order", tilda_cdek.find_cdek_order), \
                patch.object(tilda_cdek.requests, "get", side_effect=[cdek_order_not_found(), cdek_fallback]):
            response = self.client.post(endpoint, json={
                "original": original, "record": original, "create_cdek": True,
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cdek_order"]["status"], "registered")
        self.create.assert_not_called()
        self.rename.assert_called_once_with("existing-uuid", "shop_1301626769", "test-token")
        edited, = self.submissions("apexf1")
        self.assertEqual(edited["im_number"], "shop_1301626769")

    def test_other_cdek_http_400_lookup_errors_do_not_create_a_shipment(self):
        forbidden = cdek_http_response(400, {
            "errors": [{"code": "v2_entity_forbidden", "message": "sensitive details"}],
        })
        with patch.object(shop, "find_cdek_order", tilda_cdek.find_cdek_order), \
                patch.object(tilda_cdek.requests, "get", return_value=forbidden):
            response = self.client.post("/tilda/apexf1/form/submissions?secret=test-only",
                                        json={"payload": tilda_order(), "create_cdek": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["cdek_order"]["error"],
                         "Поиск накладной по номеру ИМ · HTTP 400 · v2_entity_forbidden")
        self.create.assert_not_called()
        self.smtp.assert_not_called()

    def test_cdek_recovers_timed_out_create_by_number_and_waits_for_tracking(self):
        self.find.return_value = {}
        self.create.side_effect = Timeout()
        response = self.client.post("/tilda/apexf1/form/submissions?secret=test-only",
                                    json={"payload": tilda_order(), "create_cdek": True})
        self.assertEqual(response.json()["cdek_order"]["status"], "pending")
        self.smtp.assert_not_called()
        self.find.return_value = {"uuid": "recovered-uuid", "number": "shop_1301626769"}
        self.get_cdek.return_value = {"entity": {"uuid": "recovered-uuid", "number": "shop_1301626769"}}

        def replay():
            with self.outbox._connect() as conn:
                conn.execute("UPDATE webhook_outbox SET retry_at=0")
            self.client.portal.call(self.outbox.run_once)

        replay()
        registered, = self.submissions("apexf1")
        self.assertEqual(registered["cdek_order"]["status"], "registered")
        self.assertEqual(registered["cdek_order"]["tracking_number"], "")
        self.get_cdek.return_value["entity"]["cdek_number"] = 1234567890
        replay()
        tracked, = self.submissions("apexf1")
        self.assertEqual(tracked["payload"]["payment"]["delivery_track_number"], "1234567890")
        self.create.assert_called_once()
        self.smtp.assert_called_once()

    def test_expired_restore_receipt_does_not_authorize_shipping_an_existing_record(self):
        endpoint = "/tilda/apexf1/form/submissions?secret=test-only"
        record = {"id": "existing-restore", "payload": tilda_order()}
        self.assertTrue(self.client.post(endpoint, json=record).json()["restored"])
        with self.outbox._connect() as conn:
            conn.execute("DELETE FROM webhook_outbox WHERE id='existing-restore'")
        response = self.client.post(endpoint, json={**record, "create_cdek": True})
        self.assertTrue(response.json()["duplicate"])
        self.find.assert_not_called()
        self.create.assert_not_called()
        self.smtp.assert_not_called()

    def test_webhook_email_old_and_new_orders_and_retries(self):
        raw = taplink_order()
        response = self.client.post("/tilda/shelwear/webhook", json=raw)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["auto_actions"], {"email_sent": True, "im_number_updated": False})
        to, subject, body, body_html = self.smtp.call_args.args
        self.assertEqual(to, "buyer@example.test")
        self.assertIn("№27", subject)
        for text in (raw["fullname"], "30,00 RUB", "0,00 RUB", "размер: S", "Тестовый город"):
            self.assertIn(text, body)
        self.assertNotIn("цена: 3000", body)
        self.assertIn("Тестовая улица, 1", body_html)
        self.token.assert_not_called()
        duplicate = self.client.post("/tilda/shelwear/webhook", json=raw).json()
        self.assertTrue(duplicate["duplicate"])
        self.smtp.assert_called_once()
        raw["order_id"] = "another-technical-id"
        self.client.post("/tilda/shelwear/webhook", json=raw)
        self.assertEqual(len(self.submissions()), 2)
        self.assertEqual(self.smtp.call_count, 2)
        self.assertEqual(self.client.get("/tilda/shelwear/form/submissions?secret=wrong").status_code, 403)

    def test_urlencoded_webhook_and_manual_notification_defaults(self):
        raw = taplink_order()
        encoded = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value for key, value in raw.items()}
        self.assertEqual(self.client.post("/tilda/shelwear/webhook", data=encoded).status_code, 200)
        submission = self.submissions()[0]
        response = self.client.post("/tilda/shelwear/form/email/send?secret=test-only", json={
            "submission_id": submission["id"], "message_type": "order_notification", "to_email": "buyer@example.test",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.submissions()[0]["email_messages"]), 2)
        _, subject, body, _ = self.smtp.call_args.args
        self.assertIn("№27", subject)
        self.assertIn("Сумма заказа: 30,00 RUB", body)
        self.assertIn("размер: S", body)

    def test_wrapped_form_webhook_exposes_email_and_can_send_a_notification(self):
        raw = taplink_order()
        response = self.client.post("/tilda/shelwear/webhook", data={
            "event": "order", "data": json.dumps(raw, ensure_ascii=False),
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["auto_actions"]["email_sent"])
        submission = self.submissions()[0]
        self.assertEqual(submission["customer_email"], raw["email"])
        self.assertEqual(submission["order_payload"]["payment"]["products"][0]["price"], "30")
        response = self.client.post("/tilda/shelwear/form/email/send?secret=test-only", json={
            "submission_id": submission["id"], "message_type": "order_notification", "to_email": raw["email"],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.smtp.call_count, 2)
        self.assertIn("№27", self.smtp.call_args.args[1])

    def test_json_body_with_a_form_content_type_is_not_saved_as_a_form_key(self):
        raw = taplink_order()
        for index, content_type in enumerate(("application/x-www-form-urlencoded", "text/plain", "")):
            with self.subTest(content_type=content_type):
                body = {**raw, "order_id": f"mislabeled-{index}"}
                response = self.client.post(
                    "/tilda/shelwear/webhook", content=json.dumps(body, ensure_ascii=False).encode(),
                    headers={"Content-Type": content_type},
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["auto_actions"]["email_sent"])
                rows = self.submissions()
                self.assertEqual(next(row for row in rows if row["id"] == response.json()["submission_id"])["payload"], body)

    def test_dashboard_assets_are_versioned_and_responses_are_not_cached(self):
        response = self.client.get("/tilda/shelwear/form?secret=test-only")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(response.text, r'/static/js/tilda/form\.js\?v=[a-f0-9]+')
        self.assertIn("no-store", response.headers["cache-control"])

    def test_database_outage_is_accepted_locally_and_replayed_without_a_new_webhook(self):
        from psycopg_pool import PoolTimeout

        with patch.object(shop, "save_tilda_submission", new_callable=AsyncMock,
                          side_effect=PoolTimeout("database unavailable")):
            response = self.client.post("/tilda/shelwear/webhook", json=taplink_order())
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.json()["queued"])
            self.assertEqual(response.json()["storage"], "local")
            duplicate = self.client.post("/tilda/shelwear/webhook", json=taplink_order())
            self.assertTrue(duplicate.json()["duplicate"])
            self.assertEqual(duplicate.json()["submission_id"], response.json()["submission_id"])
            with patch.object(shop, "read_tilda_submissions", new_callable=AsyncMock,
                              side_effect=PoolTimeout("database unavailable")):
                state = self.client.get("/tilda/shelwear/form/submissions?secret=test-only").json()
            self.assertFalse(state["database_available"])
            self.assertEqual(state["pending_count"], 1)
            self.assertEqual(state["submissions"][0]["storage_status"], "queued")
            self.assertEqual(state["submissions"][0]["payload"], taplink_order())
            self.smtp.assert_not_called()
        self.outbox.blocked_until.clear()
        with self.outbox._connect() as conn:
            conn.execute("UPDATE webhook_outbox SET retry_at=0")
        self.client.portal.call(self.outbox.run_once)
        state = self.client.get("/tilda/shelwear/form/submissions?secret=test-only").json()
        self.assertTrue(state["database_available"])
        self.assertEqual(state["pending_count"], 0)
        self.assertEqual(len(state["submissions"]), 1)
        self.smtp.assert_called_once()

    def test_disk_failure_returns_retryable_error_without_acknowledging_or_sending(self):
        with patch.object(self.outbox, "_enqueue", side_effect=sqlite3.OperationalError("disk is full")):
            response = self.client.post("/tilda/shelwear/webhook", json=taplink_order())
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        self.assertEqual(response.headers["retry-after"], "60")
        self.smtp.assert_not_called()
        self.assertEqual(self.orders.rows, {})

    def test_read_pool_timeout_returns_queue_status_instead_of_http_500(self):
        from psycopg_pool import PoolTimeout

        with patch.object(shop, "read_tilda_submissions", new_callable=AsyncMock,
                          side_effect=PoolTimeout("database unavailable")):
            response = self.client.get("/tilda/shelwear/form/submissions?secret=test-only")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["database_available"])
        self.assertEqual(response.json()["pending_count"], 0)

    def test_pending_order_cannot_send_a_second_notification_manually(self):
        from psycopg_pool import PoolTimeout

        with patch.object(shop, "save_tilda_submission", new_callable=AsyncMock,
                          side_effect=PoolTimeout("database unavailable")):
            response = self.client.post("/tilda/shelwear/webhook", json=taplink_order()).json()
        manual = self.client.post("/tilda/shelwear/form/email/send?secret=test-only", json={
            "submission_id": response["submission_id"], "message_type": "order_notification", "to_email": "buyer@example.test",
        })
        self.assertEqual(manual.status_code, 503)
        self.smtp.assert_not_called()
        response = self.client.get("/tilda/shelwear/form/submissions?secret=test-only")
        self.assertIn("no-store", response.headers["cache-control"])

    def test_taplink_cdek_automatic_and_manual_number_changes(self):
        raw = taplink_order()
        raw["shipping_fields"] = {"shipping_method": "Доставка в ПВЗ СДЭК", "city": "Город"}
        response = self.client.post("/tilda/shelwear/webhook", json=raw).json()
        self.assertEqual(response["auto_actions"]["new_im_number"], "shop_27")
        self.find.assert_called_once_with("27", "test-token", by="im_number")
        submission = self.submissions()[0]
        self.assertEqual(submission["im_number"], "shop_27")
        response = self.client.post("/tilda/shelwear/form/cdek/im-number?secret=test-only", json={
            "submission_id": submission["id"], "order_id": raw["order_id"],
            "current_im_number": "shop_27", "new_im_number": "shelwear_27",
        })
        self.assertEqual(response.status_code, 200)
        self.find.assert_called_with("shop_27", "test-token", by="im_number")
        self.assertEqual(self.submissions()[0]["im_number"], "shelwear_27")
        self.assertEqual(self.submissions()[0]["payload"], raw)

    def test_legacy_tilda_webhook_still_sends_and_renumbers(self):
        raw = tilda_order()
        response = self.client.post("/tilda/apexf1/webhook", json=raw)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["auto_actions"]["email_sent"])
        self.find.assert_called_once_with("1301626769", "test-token", by="im_number")
        self.assertEqual(self.submissions("apexf1")[0]["im_number"], "shop_1301626769")
        _, _, body, _ = self.smtp.call_args.args
        self.assertIn("6 088,77 RUB", body)
        self.assertIn("размер: L", body)

    def test_shop_names_reach_smtp_for_webhooks_and_both_manual_message_types(self):
        projects = json.loads(shop.config.TILDA_PROJECTS_JSON)
        projects["real_baby"] = {"secret": "test-only", "database_target": "test-db", "cdek_account": "test"}
        with patch.object(shop.config, "TILDA_PROJECTS_JSON", json.dumps(projects)), \
                patch.object(shop, "send_customer_email", tilda_cdek.send_customer_email), \
                patch.object(tilda_cdek.smtplib, "SMTP") as smtp:
            server = smtp.return_value.__enter__.return_value

            def assert_sender(expected):
                message = server.send_message.call_args.args[0]
                parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
                address, = parsed["From"].addresses
                self.assertEqual(address.display_name, expected)
                self.assertEqual(address.addr_spec, tilda_cdek.SMTP_FROM)
                self.assertEqual(server.send_message.call_args.kwargs["from_addr"], tilda_cdek.SMTP_FROM)

            for site, expected in (("apexf1", "APEX"), ("shelwear", "SHELWEAR"), ("real_baby", "REAL BABY")):
                # The request body cannot choose the sender's shop name or mailbox.
                raw = {**taplink_order(), "sender_name": "Other shop", "From": "other@example.test"}
                response = self.client.post(f"/tilda/{site}/webhook", json=raw)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["auto_actions"]["email_sent"])
                assert_sender(expected)
                submission_id = response.json()["submission_id"]
                for message_type in ("order_notification", "custom_message"):
                    response = self.client.post(f"/tilda/{site}/form/email/send?secret=test-only", json={
                        "submission_id": submission_id,
                        "message_type": message_type, "to_email": raw["email"],
                        "custom_subject": "Вопрос по заказу", "custom_body": "Здравствуйте!",
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    assert_sender(expected)
            self.assertEqual(server.send_message.call_count, 9)

    def test_manual_restore_preserves_fields_and_does_not_repeat_email_or_cdek(self):
        record = {"id": "restored-order", "site": "shelwear", "created_at": "2026-10-28T18:00:00+03:00",
                  "payload_type": "json", "payload": taplink_order(), "im_number": "shelwear_27",
                  "cookies": {"source": "shop"}, "client": {"host": "192.0.2.1", "port": 10},
                  "headers": {"content-type": "application/json"}, "webhook_key": "order:27956212"}
        response = self.client.post("/tilda/shelwear/form/submissions?secret=test-only", json=record)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["restored"])
        stored = self.orders.rows["restored-order"]
        for key in record:
            self.assertEqual(stored[key], record[key])
        self.smtp.assert_not_called()
        self.token.assert_not_called()
        again = self.client.post("/tilda/shelwear/form/submissions?secret=test-only", json=record)
        self.assertTrue(again.json()["duplicate"])
        self.assertEqual(len(self.orders.rows), 1)

    def test_manual_restore_requires_auth_and_validates_shop_key_id_and_json(self):
        record = {"id": "restored", "payload": taplink_order()}
        self.assertEqual(self.client.post("/tilda/shelwear/form/submissions", json=record).status_code, 403)
        for change in ({"site": "apexf1"}, {"webhook_key": "order:wrong"}, {"payload": []},
                       {"created_at": "2026-10-29T12:00:00"}, {"payload": {}}, {"id": "bad\nheader"}):
            response = self.client.post("/tilda/shelwear/form/submissions?secret=test-only", json={**record, **change})
            self.assertEqual(response.status_code, 422, response.text)
        self.client.post("/tilda/shelwear/form/submissions?secret=test-only", json=record)
        wrong = {**record, "payload": {**taplink_order(), "order_id": "different-order"}}
        self.assertEqual(self.client.post("/tilda/shelwear/form/submissions?secret=test-only", json=wrong).status_code, 409)
        self.assertEqual(len(self.orders.rows), 1)
        self.smtp.assert_not_called()

    def test_google_confirmation_is_required_for_http_success_when_database_is_down(self):
        from psycopg_pool import PoolTimeout
        from services.tilda_sheets import SheetsBackupError
        google = AsyncMock(side_effect=SheetsBackupError("sheets_connection_error"))
        self.outbox.backup.send = google
        with patch.object(shop, "save_tilda_submission", side_effect=PoolTimeout("private DSN")):
            response = self.client.post("/tilda/shelwear/webhook", json=taplink_order())
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json()["ok"])
        self.assertTrue(response.json()["queued"])
        self.assertEqual(response.json()["error"], "external_backup_pending")
        self.assertEqual(len(self.client.get("/tilda/shelwear/form/submissions?secret=test-only").json()["submissions"]), 1)
        google.side_effect = None
        google.return_value = {"status": "saved", "url": "https://docs.google.com/spreadsheets/d/test/edit"}
        with self.outbox._connect() as conn:
            conn.execute("UPDATE webhook_sheet_backups SET retry_at=0")
        again = self.client.post("/tilda/shelwear/webhook", json=taplink_order())
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["duplicate"])
        self.assertEqual(again.json()["external_backup"]["status"], "saved")
        summary = self.client.get("/tilda/shelwear/form/submissions?secret=test-only").json()["submissions"][0]
        self.assertEqual(summary["external_backup"]["status"], "saved")
        self.smtp.assert_not_called()


class MailHeaderTests(unittest.TestCase):
    def test_unicode_sender_name_is_encoded_as_one_mailbox(self):
        with patch.object(tilda_cdek.smtplib, "SMTP") as smtp:
            tilda_cdek.send_customer_email("buyer@example.test", "Тема", "Текст", sender_name='Магазин "Дом", одежда')
            server = smtp.return_value.__enter__.return_value
            message = server.send_message.call_args.args[0]
            parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
            address, = parsed["From"].addresses
            self.assertEqual(address.display_name, 'Магазин "Дом", одежда')
            self.assertEqual(address.addr_spec, tilda_cdek.SMTP_FROM)
            self.assertEqual(server.send_message.call_args.kwargs["from_addr"], tilda_cdek.SMTP_FROM)
            self.assertEqual(parsed.get_content(), "Текст")

    def test_sender_name_cannot_inject_headers(self):
        with patch.object(tilda_cdek.smtplib, "SMTP") as smtp:
            with self.assertRaises(ValueError):
                tilda_cdek.send_customer_email("buyer@example.test", "Тема", "Текст", sender_name="Shop\r\nBcc: other@example.test")
            smtp.assert_not_called()


@unittest.skipUnless(os.environ.get("TEST_TILDA_DATABASE_DSN"), "Set TEST_TILDA_DATABASE_DSN for isolated PostgreSQL checks")
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg_pool import ConnectionPool

        dsn = os.environ["TEST_TILDA_DATABASE_DSN"]
        schema = "test_tilda_" + uuid.uuid4().hex
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        def drop_schema():
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addCleanup(drop_schema)
        pool = ConnectionPool(dsn, min_size=1, max_size=2, kwargs={"options": f"-c search_path={schema}"})
        self.addCleanup(pool.close)
        for module in (schemas, storage):
            mocked = patch.object(module, "get_pool", return_value=pool)
            mocked.start()
            self.addCleanup(mocked.stop)
        schemas._create_tilda_submissions_schema("test-db")

    def save(self, submission_id, payload, site="shelwear"):
        return storage._save_tilda_submission("test-db", {
            "id": submission_id, "site": site, "created_at": datetime.now(timezone.utc).isoformat(),
            "payload_type": "json", "payload": payload,
        })

    def test_sql_preserves_raw_payload_deduplicates_and_reads_email_history(self):
        raw = taplink_order()
        self.assertEqual(self.save("one", raw), ("one", True))
        self.assertEqual(self.save("retry", raw), ("one", False))
        self.assertEqual(self.save("wrapped-retry", {"data": json.dumps(raw)}), ("one", False))
        raw2 = {**raw, "order_id": "different-id"}
        self.assertEqual(self.save("two", raw2), ("two", True))
        message = storage._save_tilda_email_message("test-db", {
            "id": "mail", "submission_id": "one", "site": "shelwear",
            "created_at": datetime.now(timezone.utc).isoformat(), "message_type": "order_notification",
            "to_email": "buyer@example.test", "subject": "test", "body": "test", "body_html": "test", "status": "sent",
        })
        storage._save_tilda_email_message("test-db", {**message, "body_html": "test"})
        rows = {row["id"]: row for row in storage._read_tilda_submissions("test-db", "shelwear", None)}
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows["one"]["payload"], raw)
        self.assertEqual(rows["one"]["im_number"], "27")
        self.assertEqual(rows["one"]["email_messages"][0]["id"], "mail")

    def test_sql_number_update_only_changes_selected_submission_in_its_site(self):
        raw = taplink_order()
        self.save("one", raw)
        self.save("two", {**raw, "order_id": "other-id"})
        self.save("another-site", raw, site="another")
        # An ID in the request must take precedence over any matching order_id.
        self.assertTrue(storage._update_tilda_submission_im_number("test-db", "shelwear", "one", "other-id", "renamed"))
        rows = {row["id"]: row for row in storage._read_tilda_submissions("test-db", "shelwear", None)}
        self.assertEqual(rows["one"]["im_number"], "renamed")
        self.assertEqual(rows["two"]["im_number"], "27")
        self.assertFalse(storage._update_tilda_submission_im_number("test-db", "shelwear", "missing", "other-id", "wrong"))
        self.assertTrue(storage._update_tilda_submission_im_number("test-db", "shelwear", "", "other-id", "by-external-id"))
        rows = {row["id"]: row for row in storage._read_tilda_submissions("test-db", "shelwear", None)}
        self.assertEqual(rows["two"]["im_number"], "by-external-id")
        self.assertEqual(storage._read_tilda_submissions("test-db", "another", None)[0]["im_number"], "27")

    def test_manual_database_fields_are_preserved_in_postgresql(self):
        record = {"id": "restored", "site": "shelwear", "created_at": "2026-10-29T12:00:00+03:00", "payload_type": "json",
                  "payload": taplink_order(), "im_number": "shelwear_27", "cookies": {"source": "test"},
                  "client": {"host": "192.0.2.1"}, "headers": {"content-type": "application/json"}}
        self.assertEqual(storage._save_tilda_submission("test-db", record), ("restored", True))
        saved, = storage._read_tilda_submissions("test-db", "shelwear", None)
        for key in ("id", "site", "payload_type", "payload", "im_number", "cookies", "client", "headers"):
            self.assertEqual(saved[key], record[key])
        self.assertEqual(datetime.fromisoformat(saved["created_at"]), datetime.fromisoformat(record["created_at"]))
        import asyncio
        self.assertEqual(asyncio.run(storage.read_tilda_submission_identity("test-db", "restored")), ("shelwear", "order:27956212"))

    def test_sql_edit_preserves_history_checks_version_and_enforces_site_and_order_number(self):
        self.save("one", tilda_order())
        self.save("two", {**tilda_order(), "payment": {"orderid": "taken"}})
        storage._save_tilda_email_message("test-db", {
            "id": "mail", "submission_id": "one", "site": "shelwear",
            "created_at": datetime.now(timezone.utc).isoformat(), "message_type": "custom_message",
            "to_email": "buyer@example.test", "subject": "test", "body": "test",
            "body_html": "test", "status": "sent",
        })
        rows = {row["id"]: row for row in storage._read_tilda_submissions("test-db", "shelwear", None)}
        original = rows["one"]
        record = {**original, "payload": {"Name": "Изменено", "payment": {"orderid": "new"}}}
        record.pop("id")
        record.pop("site")
        record.pop("email_messages")
        edit = storage.update_tilda_submission
        self.assertEqual(asyncio.run(edit("test-db", "wrong-site", "one", original, record)), "not_found")
        with self.assertRaises(UniqueViolation):
            asyncio.run(edit("test-db", "shelwear", "one", original, {
                **record, "payload": {"payment": {"orderid": "taken"}},
            }))
        self.assertEqual(asyncio.run(edit("test-db", "shelwear", "one", original, record)), "updated")
        self.assertEqual(asyncio.run(edit("test-db", "shelwear", "one", original, record)), "record_changed")
        self.assertEqual(self.save("duplicate", record["payload"]), ("one", False))
        rows = {row["id"]: row for row in storage._read_tilda_submissions("test-db", "shelwear", None)}
        self.assertEqual(rows["one"]["payload"], record["payload"])
        self.assertEqual(rows["one"]["email_messages"][0]["id"], "mail")

    def test_sql_cdek_request_owns_registration_and_tracking_update_preserves_later_im_number(self):
        self.save("one", tilda_order())
        original, = storage._read_tilda_submissions("test-db", "shelwear", None)
        edit = storage.update_tilda_submission
        args = ("test-db", "shelwear", "one", original, original)
        self.assertEqual(asyncio.run(edit(*args, cdek_request_id="first")), "updated")
        self.assertEqual(asyncio.run(edit(*args, cdek_request_id="first")), "updated")
        self.assertEqual(asyncio.run(edit(*args, cdek_request_id="second")), "cdek_in_progress")
        self.assertTrue(asyncio.run(storage.has_pending_tilda_cdek_request("test-db", "shelwear", "one", "first")))

        registered = {"status": "registered", "uuid": "cdek-uuid", "number": "shop_1", "tracking_number": ""}
        save = storage.save_tilda_cdek_order
        asyncio.run(save("test-db", "shelwear", "one", "first", registered, im_number="shop_1"))
        storage._update_tilda_submission_im_number("test-db", "shelwear", "one", "", "changed-after-registration")
        asyncio.run(save("test-db", "shelwear", "one", "second", {**registered, "tracking_number": "wrong"}))
        asyncio.run(save("test-db", "shelwear", "one", "first", {**registered, "tracking_number": "1234567890"}))
        saved, = storage._read_tilda_submissions("test-db", "shelwear", None)
        self.assertEqual(saved["im_number"], "changed-after-registration")
        self.assertEqual(saved["payload"]["payment"]["delivery_id"], "cdek-uuid")
        self.assertEqual(saved["payload"]["payment"]["delivery_track_number"], "1234567890")
        self.assertEqual(saved["cdek_order"]["request_id"], "first")

    def test_local_queue_replays_into_real_postgresql_with_email_history(self):
        import asyncio
        from pathlib import Path
        from psycopg_pool import PoolTimeout

        async def check(path):
            box = TildaOutbox(path, shop._deliver_queued_submission)
            await box.initialize()
            raw = taplink_order()
            record = {"id": "queued-order", "site": "shelwear", "payload_type": "json", "payload": raw,
                      "created_at": datetime.now(timezone.utc).isoformat()}
            with patch.object(storage, "get_pool", side_effect=PoolTimeout("offline")):
                item_id, _ = await box.enqueue("test-db", record)
                self.assertTrue((await box.process(item_id))["queued"])
            box.blocked_until.clear()
            with box._connect() as conn:
                conn.execute("UPDATE webhook_outbox SET retry_at=0")
            await box.run_once()
            self.assertEqual(await box.pending_submissions("test-db", "shelwear"), [])
            rows = storage._read_tilda_submissions("test-db", "shelwear", None)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], "queued-order")
            self.assertEqual(rows[0]["payload"], raw)
            self.assertEqual(len(rows[0]["email_messages"]), 1)

        with tempfile.TemporaryDirectory() as directory, patch.object(shop, "send_customer_email") as smtp:
            asyncio.run(check(Path(directory) / "outbox.sqlite3"))
            smtp.assert_called_once()


if __name__ == "__main__":
    unittest.main()
