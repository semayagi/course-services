"""Transactional Outbox relay service."""

from __future__ import annotations

import logging

from src.domain.ports import OutboxPublisher, UnitOfWorkFactory

logger = logging.getLogger(__name__)


class OutboxRelay:
    """Publishes pending Transactional Outbox events with at-least-once semantics."""

    def __init__(self, uow_factory: UnitOfWorkFactory, publisher: OutboxPublisher) -> None:
        self.uow_factory = uow_factory
        self.publisher = publisher

    async def relay_once(self, *, batch_size: int = 50) -> int:
        dispatched = 0
        async with self.uow_factory() as uow:
            events = await uow.outbox.list_pending(limit=batch_size)
            for event in events:
                try:
                    await self.publisher.publish(event)
                except Exception as error:  # noqa: BLE001
                    logger.warning("Failed to publish outbox event %s: %s", event.id, error)
                    await uow.outbox.mark_failed(event, str(error))
                else:
                    await uow.outbox.mark_processed(event)
                    dispatched += 1
            await uow.commit()
        return dispatched
