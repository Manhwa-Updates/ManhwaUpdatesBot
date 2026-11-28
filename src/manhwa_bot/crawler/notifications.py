"""Ordered crawler stream consumer — catch-up replay + live push handoff.

Owns the WS-level state machine that turns one crawler push/replay protocol
into an in-order stream of records delivered to a single ``dispatch`` callback.
The default protocol is chapter notifications; callers can supply another
protocol, such as operational alerts, while sharing the same replay guarantee.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from ..db.consumer_state import ConsumerStateStore
from .client import CrawlerClient
from .errors import CrawlerError, Disconnected, RequestTimeout

_log = logging.getLogger(__name__)

DispatchFn = Callable[[dict[str, Any]], Awaitable[None]]
BatchDispatchFn = Callable[[list[dict[str, Any]]], Awaitable[None]]
CanBatchFn = Callable[[dict[str, Any], dict[str, Any]], bool]

_LIVE_BATCH_SECONDS = 0.25


class NotificationConsumer:
    """Catch-up replay + live-push handoff for a crawler record stream.

    Designed to be created once per bot lifetime. ``start()`` is idempotent.
    The single ``dispatch`` callback is responsible for any per-target
    error isolation; if it raises, the consumer treats the record as failed
    and refrains from advancing the offset.
    """

    def __init__(
        self,
        *,
        client: CrawlerClient,
        store: ConsumerStateStore,
        consumer_key: str,
        dispatch: DispatchFn,
        dispatch_batch: BatchDispatchFn | None = None,
        can_batch: CanBatchFn | None = None,
        catchup_page_size: int = 200,
        push_type: str = "notification_event",
        list_request_type: str = "notifications_list",
        ack_request_type: str = "notifications_ack",
        records_key: str = "notifications",
        push_record_key: str = "notification",
        last_id_key: str = "last_notification_id",
    ) -> None:
        self._client = client
        self._store = store
        self._consumer_key = consumer_key
        self._dispatch = dispatch
        self._dispatch_batch = dispatch_batch
        self._can_batch = can_batch if dispatch_batch is not None else None
        self._catchup_page_size = max(1, min(int(catchup_page_size), 500))
        self._push_type = str(push_type)
        self._list_request_type = str(list_request_type)
        self._ack_request_type = str(ack_request_type)
        self._records_key = str(records_key)
        self._push_record_key = str(push_record_key)
        self._last_id_key = str(last_id_key)
        self._lock = asyncio.Lock()
        self._pending_live: deque[dict[str, Any]] = deque()
        self._catching_up = False
        self._collecting_live = False
        self._dispatch_failed = False
        self._last_acked = 0
        self._started = False
        self._initial_task: asyncio.Task[None] | None = None

    @property
    def last_acked(self) -> int:
        return self._last_acked

    @property
    def catching_up(self) -> bool:
        return self._catching_up

    async def start(self) -> None:
        """Register handlers and trigger first-run catch-up if already connected."""
        if self._started:
            return
        self._started = True
        self._last_acked = await self._store.get_last_acked(self._consumer_key)
        _log.info(
            "notification consumer starting (consumer_key=%s, last_acked=%d)",
            self._consumer_key,
            self._last_acked,
        )
        self._client.on_push(self._push_type, self._on_push)
        self._client.on_connect(self._on_connect)
        if self._client.connected:
            self._initial_task = asyncio.create_task(
                self._on_connect(),
                name="notif-consumer-initial-catchup",
            )

    async def stop(self) -> None:
        """Mark stopped. Pending live records are dropped (replayed on next start)."""
        self._started = False
        self._pending_live.clear()

    async def _on_connect(self) -> None:
        async with self._lock:
            if not self._started:
                return
            self._catching_up = True
            try:
                self._dispatch_failed = not await self._run_catchup()
                if not self._dispatch_failed:
                    await self._drain_queued_live()
            except Exception:
                self._dispatch_failed = True
                _log.exception("notification catch-up failed; will retry on next reconnect")
            finally:
                self._pending_live.clear()
                self._catching_up = False

    async def _run_catchup(self) -> bool:
        cursor = self._last_acked
        carry: list[dict[str, Any]] = []
        while self._started:
            try:
                data = await self._client.request(
                    self._list_request_type,
                    consumer_key=self._consumer_key,
                    since_id=cursor,
                    limit=self._catchup_page_size,
                )
            except (Disconnected, RequestTimeout, CrawlerError) as exc:
                _log.warning("%s failed: %s", self._list_request_type, exc)
                return False

            records = data.get(self._records_key) or []
            groups = self._ordered_groups([*carry, *records])
            tail_id = _record_id(groups[-1][-1]) if groups else None
            more = (
                len(records) >= self._catchup_page_size and tail_id is not None and tail_id > cursor
            )
            carry = []
            can_batch = self._can_batch
            if more and can_batch is not None and can_batch(groups[-1][0], groups[-1][0]):
                # The release at the end of a full page may continue on the next page.
                carry = groups.pop()
            if not await self._dispatch_groups(groups):
                return False
            if not more:
                _log.info("catch-up complete, last_acked=%d", self._last_acked)
                return True
            if tail_id is not None:
                cursor = tail_id
        return False

    def _ordered_groups(self, records: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        groups: list[list[dict[str, Any]]] = []
        last_seen = self._last_acked
        can_batch = self._can_batch
        for record in records:
            record_id = _record_id(record)
            if record_id is None or record_id <= last_seen:
                continue
            last_seen = record_id
            if groups and can_batch is not None and can_batch(groups[-1][0], record):
                groups[-1].append(record)
            else:
                groups.append([record])
        return groups

    async def _dispatch_groups(self, groups: list[list[dict[str, Any]]]) -> bool:
        before = self._last_acked
        succeeded = True
        dispatch_batch = self._dispatch_batch
        for group in groups:
            try:
                if len(group) > 1 and dispatch_batch is not None:
                    await dispatch_batch(group)
                else:
                    await self._dispatch(group[0])
            except Exception:
                _log.exception(
                    "dispatch raised for notification id=%s; will retry on next reconnect",
                    group[0]["id"],
                )
                succeeded = False
                break
            self._last_acked = int(group[-1]["id"])
        if self._last_acked > before:
            await self._persist_and_ack()
        return succeeded

    async def _drain_queued_live(self) -> None:
        while self._pending_live and self._started:
            groups = self._ordered_groups(list(self._pending_live))
            self._pending_live.clear()
            if not await self._dispatch_groups(groups):
                self._dispatch_failed = True
                self._pending_live.clear()
                return

    async def _on_push(self, envelope: dict[str, Any]) -> None:
        if not self._started:
            return
        data = envelope.get("data") or {}
        record = data.get(self._push_record_key)
        if not isinstance(record, dict):
            _log.debug("%s with no record payload; ignoring", self._push_type)
            return
        if self._catching_up or self._collecting_live:
            self._pending_live.append(record)
            return
        async with self._lock:
            if not self._started or self._dispatch_failed:
                return
            rid = _record_id(record)
            if rid is None or rid <= self._last_acked:
                return
            self._pending_live.append(record)
            can_batch = self._can_batch
            if can_batch is not None and can_batch(record, record):
                self._collecting_live = True
                try:
                    await asyncio.sleep(_LIVE_BATCH_SECONDS)
                finally:
                    self._collecting_live = False
            await self._drain_queued_live()

    async def _persist_and_ack(self) -> None:
        if self._last_acked <= 0:
            return
        try:
            await self._store.set_last_acked(self._consumer_key, self._last_acked)
        except Exception:
            _log.exception("failed to persist last_acked=%d locally", self._last_acked)
        try:
            await self._client.request(
                self._ack_request_type,
                consumer_key=self._consumer_key,
                **{self._last_id_key: self._last_acked},
            )
        except (Disconnected, RequestTimeout, CrawlerError) as exc:
            _log.warning(
                "%s(%d) failed: %s; offset stored locally, will retry on reconnect",
                self._ack_request_type,
                self._last_acked,
                exc,
            )


def _record_id(record: dict[str, Any]) -> int | None:
    raw = record.get("id")
    if raw is None:
        return None
    try:
        return int(raw)
    except TypeError, ValueError:
        return None
