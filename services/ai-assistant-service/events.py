"""RabbitMQ topic-exchange publisher (exchange `bank.events`, persistent messages, publisher confirms)."""
import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone

import aio_pika

from core import correlation_id_var, log_event

EXCHANGE = "bank.events"


def new_event(event_type: str, **data) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "correlation_id": correlation_id_var.get(),
        **data,
    }


class EventBus:
    def __init__(self, url: str | None = None):
        self.url = url or os.getenv("RABBITMQ_URL", "amqp://guest:guest@rabbitmq:5672/")
        self._connection = None
        self._channel = None
        self._exchange = None
        self._lock = asyncio.Lock()

    async def _exchange_ready(self):
        if self._exchange is not None and self._channel is not None and not self._channel.is_closed:
            return self._exchange
        async with self._lock:
            if self._exchange is None or self._channel is None or self._channel.is_closed:
                self._connection = await aio_pika.connect_robust(self.url, timeout=5)
                self._channel = await self._connection.channel(publisher_confirms=True)
                self._exchange = await self._channel.declare_exchange(EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True)
        return self._exchange

    async def publish(self, routing_key: str, payload: dict) -> None:
        exchange = await self._exchange_ready()
        message = aio_pika.Message(
            json.dumps(payload, default=str).encode(),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=payload.get("event_id"),
            correlation_id=payload.get("correlation_id"),
        )
        await exchange.publish(message, routing_key=routing_key)
        log_event("event_published", routing_key=routing_key, event_id=payload.get("event_id"))

    async def publish_best_effort(self, routing_key: str, payload: dict) -> bool:
        """Fire-and-forget publish used for non-critical events (login, document uploads)."""
        try:
            await asyncio.wait_for(self.publish(routing_key, payload), timeout=5)
            return True
        except Exception as exc:
            log_event("event_publish_failed", level=logging.WARNING, routing_key=routing_key, error=exc.__class__.__name__)
            return False

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
