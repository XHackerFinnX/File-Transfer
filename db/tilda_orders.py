import asyncio
from datetime import datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

from db.connections import get_pool
from db.schemas import TILDA_EMAIL_MESSAGES_TABLE, TILDA_SUBMISSIONS_TABLE
from services.tilda_payload import order_identity, order_number, webhook_key as _webhook_key


def _extract_order_id(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        return ""

    return order_identity(payload)


def _with_database_retry(database_name: str, operation):
    """Run a database operation and retry once if the pooled connection is stale."""
    pool = get_pool(database_name)
    try:
        with pool.connection() as conn:
            return operation(conn)
    except (PoolTimeout, PoolClosed, TooManyRequests):
        raise
    except (psycopg.OperationalError, psycopg.InterfaceError):
        pool.check()
        with pool.connection() as conn:
            return operation(conn)


def _save_tilda_submission(
    database_name: str, submission: dict[str, Any]
) -> tuple[str, bool]:
    query = f"""
        INSERT INTO {TILDA_SUBMISSIONS_TABLE} (
            id, site, created_at, payload_type, payload, cookies, client, headers,
            im_number, webhook_key, cdek_order
        ) VALUES (
            %(id)s, %(site)s, %(created_at)s, %(payload_type)s,
            %(payload)s::jsonb, %(cookies)s::jsonb, %(client)s::jsonb, %(headers)s::jsonb,
            %(im_number)s, %(webhook_key)s, %(cdek_order)s
        )
        ON CONFLICT (site, webhook_key) WHERE webhook_key <> '' DO NOTHING
        RETURNING id
    """
    params = {
        **submission,
        "payload": Jsonb(submission.get("payload", {})),
        "cookies": Jsonb(submission.get("cookies", {})),
        "client": Jsonb(submission.get("client", {})),
        "headers": Jsonb(submission.get("headers", {})),
        "im_number": submission.get("im_number", order_number(submission.get("payload", {}))),
        "webhook_key": _webhook_key(submission.get("payload", {})),
        "cdek_order": Jsonb(
            {"status": "pending", "request_id": submission["id"]}
            if submission.get("create_cdek") else {}
        ),
    }
    
    def execute_insert(conn):
        inserted = conn.execute(query, params).fetchone()
        if inserted:
            return str(inserted[0]), True
        existing = conn.execute(
            f"""
            SELECT id FROM {TILDA_SUBMISSIONS_TABLE}
            WHERE site = %(site)s AND webhook_key = %(webhook_key)s
            """,
            params,
        ).fetchone()
        return str(existing[0]), False
        
    return _with_database_retry(database_name, execute_insert)


async def save_tilda_submission(
    database_name: str, submission: dict[str, Any]
) -> tuple[str, bool]:
    return await asyncio.to_thread(_save_tilda_submission, database_name, submission)


async def read_tilda_submission_identity(database_name: str, submission_id: str):
    """Check a supplied restore ID without returning another project's order data."""
    def lookup():
        row = _with_database_retry(database_name, lambda conn: conn.execute(
            f"SELECT site,webhook_key,payload FROM {TILDA_SUBMISSIONS_TABLE} WHERE id=%s", (submission_id,)).fetchone())
        return (row[0], row[1] or _webhook_key(row[2])) if row else None
    return await asyncio.to_thread(lookup)


async def has_pending_tilda_cdek_request(database_name: str, site: str, submission_id: str, request_id: str) -> bool:
    def lookup(conn):
        return conn.execute(
            f"""SELECT 1 FROM {TILDA_SUBMISSIONS_TABLE}
                WHERE site = %s AND id = %s AND cdek_order->>'request_id' = %s
                  AND cdek_order->>'status' = 'pending'""",
            (site, submission_id, request_id),
        ).fetchone() is not None

    return await asyncio.to_thread(_with_database_retry, database_name, lookup)


def _read_tilda_submissions(
    database_name: str,
    site: str,
    limit: int | None,
) -> list[dict[str, Any]]:
    query = f"""
        SELECT
            id,
            site,
            created_at,
            payload_type,
            payload,
            cookies,
            client,
            headers,
            im_number,
            cdek_order,
            COALESCE(
                (
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'id', messages.id,
                            'created_at', messages.created_at,
                            'message_type', messages.message_type,
                            'to_email', messages.to_email,
                            'subject', messages.subject,
                            'body', messages.body,
                            'status', messages.status
                        )
                        ORDER BY messages.created_at DESC
                    )
                    FROM {TILDA_EMAIL_MESSAGES_TABLE} AS messages
                    WHERE messages.submission_id = {TILDA_SUBMISSIONS_TABLE}.id
                ),
                '[]'::jsonb
            ) AS email_messages
        FROM {TILDA_SUBMISSIONS_TABLE}
        WHERE site = %(site)s
        ORDER BY created_at DESC
        {"LIMIT %(limit)s" if limit is not None else ""}
    """
    
    def fetch_rows(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query, {"site": site, "limit": limit})
            return cur.fetchall()
        
    rows = _with_database_retry(database_name, fetch_rows)

    submissions: list[dict[str, Any]] = []
    for row in rows:
        created_at = row.get("created_at")
        if isinstance(created_at, datetime):
            row["created_at"] = created_at.isoformat()
        email_messages = row.get("email_messages") or []
        for message in email_messages:
            message_created_at = message.get("created_at")
            if isinstance(message_created_at, datetime):
                message["created_at"] = message_created_at.isoformat()
        submissions.append(dict(row))
    return submissions


async def read_tilda_submissions(
    database_name: str,
    site: str,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return await asyncio.to_thread(_read_tilda_submissions, database_name, site, limit)


async def update_tilda_submission(
    database_name: str,
    site: str,
    submission_id: str,
    original: dict[str, Any],
    record: dict[str, Any],
    *,
    cdek_request_id: str | None = None,
) -> str:
    def execute_update(conn):
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                f"""SELECT created_at, payload_type, payload, cookies, client, headers, im_number, cdek_order
                    FROM {TILDA_SUBMISSIONS_TABLE} WHERE site = %s AND id = %s FOR UPDATE""",
                (site, submission_id),
            )
            current = cursor.fetchone()
        if current is None:
            return "not_found"
        cdek_order = current["cdek_order"]
        if cdek_request_id and cdek_order.get("request_id") == cdek_request_id:
            return "updated"
        if cdek_order.get("status") == "pending":
            return "cdek_in_progress"
        if cdek_request_id:
            if cdek_order and cdek_order.get("status") != "failed":
                return "cdek_already_linked"
            cdek_order = {"status": "pending", "request_id": cdek_request_id}
        keys = ("payload_type", "payload", "cookies", "client", "headers", "im_number")
        if current["created_at"] != datetime.fromisoformat(original["created_at"]) or any(
            current[key] != original[key] for key in keys
        ):
            return "record_changed"
        conn.execute(
            f"""UPDATE {TILDA_SUBMISSIONS_TABLE}
                SET created_at = %(created_at)s, payload_type = %(payload_type)s,
                    payload = %(payload)s, cookies = %(cookies)s, client = %(client)s,
                    headers = %(headers)s, im_number = %(im_number)s, webhook_key = %(webhook_key)s,
                    cdek_order = %(cdek_order)s
                WHERE site = %(site)s AND id = %(id)s""",
            {
                **record,
                **{key: Jsonb(record[key]) for key in ("payload", "cookies", "client", "headers")},
                "webhook_key": _webhook_key(record["payload"]),
                "cdek_order": Jsonb(cdek_order),
                "site": site,
                "id": submission_id,
            },
        )
        return "updated"

    return await asyncio.to_thread(_with_database_retry, database_name, execute_update)


async def save_tilda_cdek_order(
    database_name: str,
    site: str,
    submission_id: str,
    request_id: str,
    cdek_order: dict[str, Any],
    *,
    im_number: str | None = None,
) -> None:
    def update(conn):
        conn.execute(
            f"""UPDATE {TILDA_SUBMISSIONS_TABLE}
                SET cdek_order = %(cdek_order)s,
                    im_number = COALESCE(%(im_number)s, im_number),
                    payload = CASE WHEN jsonb_typeof(payload->'payment') = 'object'
                      THEN jsonb_set(payload, '{{payment}}', (payload->'payment') || %(delivery)s)
                      ELSE payload END
                WHERE site = %(site)s AND id = %(id)s AND cdek_order->>'request_id' = %(request_id)s""",
            {
                "cdek_order": Jsonb({**cdek_order, "request_id": request_id}),
                "im_number": im_number,
                "delivery": Jsonb({
                    key: cdek_order[field]
                    for key, field in (("delivery_id", "uuid"), ("delivery_track_number", "tracking_number"))
                    if cdek_order.get(field) and cdek_order["status"] == "registered"
                }),
                "site": site,
                "id": submission_id,
                "request_id": request_id,
            },
        )

    await asyncio.to_thread(_with_database_retry, database_name, update)


async def has_tilda_order_notification(database_name: str, site: str, submission_id: str) -> bool:
    def lookup(conn):
        return conn.execute(
            f"""SELECT 1 FROM {TILDA_EMAIL_MESSAGES_TABLE}
                WHERE site = %s AND submission_id = %s
                  AND message_type = 'order_notification' AND status = 'sent'
                LIMIT 1""",
            (site, submission_id),
        ).fetchone() is not None

    return await asyncio.to_thread(_with_database_retry, database_name, lookup)


def _update_tilda_submission_im_number(
    database_name: str,
    site: str,
    submission_id: str,
    order_id: str,
    im_number: str,
) -> bool:
    query = f"""
        UPDATE {TILDA_SUBMISSIONS_TABLE}
        SET im_number = %(im_number)s
        WHERE site = %(site)s
          AND (
              (%(submission_id)s <> '' AND id = %(submission_id)s)
              OR (%(submission_id)s = '' AND %(order_id)s <> '' AND (
                 (payload #>> '{{payment,orderid}}' = %(order_id)s)
              OR (payload #>> '{{payment,order_id}}' = %(order_id)s)
              OR (payload #>> '{{Payment,orderid}}' = %(order_id)s)
              OR (payload #>> '{{Payment,order_id}}' = %(order_id)s)
              OR (payload #>> '{{Оплата,orderid}}' = %(order_id)s)
              OR (payload #>> '{{Оплата,order_id}}' = %(order_id)s)
              OR (payload ->> 'orderid' = %(order_id)s)
              OR (payload ->> 'order_id' = %(order_id)s)
              OR (payload ->> 'Order ID' = %(order_id)s)
              OR (payload ->> 'Номер заказа' = %(order_id)s)
              OR (payload ->> 'lead_id' = %(order_id)s AND COALESCE(payload ->> 'order_id', '') = '')
              ))
          )
    """

    def execute_update(conn):
        result = conn.execute(
            query,
            {
                "site": site,
                "submission_id": submission_id,
                "order_id": order_id,
                "im_number": im_number,
            },
        )
        return bool(result.rowcount)

    return _with_database_retry(database_name, execute_update)


async def update_tilda_submission_im_number(
    database_name: str,
    site: str,
    submission_id: str,
    order_id: str,
    im_number: str,
) -> bool:
    return await asyncio.to_thread(
        _update_tilda_submission_im_number,
        database_name,
        site,
        submission_id,
        order_id,
        im_number,
    )
    
def _save_tilda_email_message(
    database_name: str, message: dict[str, Any]
) -> dict[str, Any]:
    query = f"""
        INSERT INTO {TILDA_EMAIL_MESSAGES_TABLE} (
            id, submission_id, site, created_at, message_type, to_email, subject, body, body_html, status
        ) VALUES (
            %(id)s, %(submission_id)s, %(site)s, %(created_at)s, %(message_type)s,
            %(to_email)s, %(subject)s, %(body)s, %(body_html)s, %(status)s
        )
        ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id
        RETURNING id, submission_id, site, created_at, message_type, to_email, subject, body, status
    """

    def execute_insert(conn):
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(query, message)
            return cur.fetchone()

    row = _with_database_retry(database_name, execute_insert)
    if isinstance(row.get("created_at"), datetime):
        row["created_at"] = row["created_at"].isoformat()
    return dict(row)


async def save_tilda_email_message(
    database_name: str, message: dict[str, Any]
) -> dict[str, Any]:
    return await asyncio.to_thread(_save_tilda_email_message, database_name, message)
