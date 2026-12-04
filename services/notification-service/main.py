"""notification-service: consumes bank events from RabbitMQ and records notifications. Owns the `notifications` DB.

Queue `notification.events` (durable) is bound to `transfer.completed` and `user.login` on exchange `bank.events`.
Delivery is at-least-once; the UNIQUE event key makes processing idempotent. Malformed messages go to a dead-letter
queue. Each notification is also appended to a file log (/app/data/notifications.log) to simulate "sending".
"""
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

import aio_pika
from fastapi import Depends, Query

from core import correlation_id_var, create_app, current_user, log_event, make_pool

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
EXCHANGE, QUEUE, DLX = "bank.events", "notification.events", "bank.events.dlx"
LOG_FILE = "/app/data/notifications.log"
pool = None
consumer_state = {"connected": False, "processed": 0, "last_error": None}

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id              BIGSERIAL PRIMARY KEY,
    notification_key TEXT UNIQUE NOT NULL,
    event_id        TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    type            TEXT NOT NULL,
    title           TEXT NOT NULL,
    message         TEXT NOT NULL,
    channel         TEXT NOT NULL DEFAULT 'IN_APP',
    correlation_id  TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, created_at DESC);
"""


def build_notifications(event: dict) -> list[dict]:
    etype = event["event_type"]
    if etype == "transfer.completed":
        amount = f"INR {float(event['amount']):,.2f}"
        src, dst = event["source"], event["destination"]
        items = [{"key": f"{event['event_id']}:debit", "user_id": src["user_id"], "type": "TRANSFER_SENT",
                  "title": "Transfer completed",
                  "message": f"{amount} sent from account {src['account_masked']} to {dst['account_masked']} (ref {event['request_id']})."}]
        items.append({"key": f"{event['event_id']}:credit", "user_id": dst["user_id"], "type": "TRANSFER_RECEIVED",
                      "title": "Money received",
                      "message": f"{amount} received in account {dst['account_masked']} from {src['account_masked']}."})
        return items
    if etype == "user.login":
        return [{"key": f"{event['event_id']}:login", "user_id": event["user_id"], "type": "LOGIN",
                 "title": "New sign-in", "message": "A new sign-in to your Aurora Bank profile was recorded. If this wasn't you, contact the bank."}]
    return []


def store(event: dict) -> int:
    created = 0
    with pool.connection() as conn:
        for n in build_notifications(event):
            row = conn.execute(
                """INSERT INTO notifications(notification_key,event_id,user_id,type,title,message,correlation_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (notification_key) DO NOTHING RETURNING id""",
                (n["key"], event["event_id"], n["user_id"], n["type"], n["title"], n["message"], event.get("correlation_id")),
            ).fetchone()
            if row:
                created += 1
                with open(LOG_FILE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"to_user": n["user_id"], "type": n["type"], "message": n["message"],
                                         "event_id": event["event_id"], "correlation_id": event.get("correlation_id")}) + "\n")
    return created


async def consume_forever():
    while True:
        try:
            connection = await aio_pika.connect_robust(RABBITMQ_URL, timeout=5)
            async with connection:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=20)
                exchange = await channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True)
                dlx = await channel.declare_exchange(DLX, aio_pika.ExchangeType.FANOUT, durable=True)
                dlq = await channel.declare_queue(f"{QUEUE}.dead", durable=True)
                await dlq.bind(dlx)
                queue = await channel.declare_queue(QUEUE, durable=True, arguments={"x-dead-letter-exchange": DLX})
                for key in ("transfer.completed", "user.login"):
                    await queue.bind(exchange, routing_key=key)
                consumer_state.update(connected=True, last_error=None)
                log_event("consumer_started", queue=QUEUE)
                async with queue.iterator() as messages:
                    async for message in messages:
                        try:
                            event = json.loads(message.body)
                            token = correlation_id_var.set(event.get("correlation_id") or "-")
                            created = await asyncio.to_thread(store, event)
                            consumer_state["processed"] += 1
                            log_event("event_consumed", event_type=event.get("event_type"), event_id=event.get("event_id"), notifications_created=created)
                            correlation_id_var.reset(token)
                            await message.ack()
                        except (json.JSONDecodeError, KeyError) as exc:
                            log_event("event_rejected", level=logging.ERROR, error=exc.__class__.__name__)
                            await message.reject(requeue=False)  # -> dead-letter queue
                        except Exception as exc:
                            log_event("event_retry", level=logging.WARNING, error=exc.__class__.__name__)
                            await message.nack(requeue=True)
                            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            consumer_state.update(connected=False, last_error=exc.__class__.__name__)
            log_event("consumer_reconnecting", level=logging.WARNING, error=exc.__class__.__name__)
            await asyncio.sleep(3)


@asynccontextmanager
async def lifespan(_):
    global pool
    pool = make_pool()
    with pool.connection() as conn:
        conn.execute(SCHEMA)
    task = asyncio.create_task(consume_forever())
    yield
    task.cancel()
    pool.close()


app = create_app("Aurora Notification Service", lifespan)


@app.get("/health")
def health():
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        db = "up"
    except Exception:
        db = "down"
    ok = db == "up" and consumer_state["connected"]
    return {"status": "healthy" if ok else "degraded", "service": "notification-service", "database": db,
            "broker_consumer": "connected" if consumer_state["connected"] else "reconnecting",
            "events_processed": consumer_state["processed"]}


@app.get("/notifications")
def list_notifications(user: dict = Depends(current_user), scope: str = Query("mine", pattern="^(mine|all)$"),
                       limit: int = Query(50, ge=1, le=200)):
    with pool.connection() as conn:
        if scope == "all" and user["role"] == "ADMIN":
            rows = conn.execute("SELECT id,user_id,type,title,message,event_id,correlation_id,created_at FROM notifications ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
        else:
            rows = conn.execute("SELECT id,user_id,type,title,message,event_id,correlation_id,created_at FROM notifications WHERE user_id=%s ORDER BY id DESC LIMIT %s",
                                (user["user_id"], limit)).fetchall()
    keys = ["id", "user_id", "type", "title", "message", "event_id", "correlation_id", "created_at"]
    return {"notifications": [dict(zip(keys, r)) for r in rows]}
