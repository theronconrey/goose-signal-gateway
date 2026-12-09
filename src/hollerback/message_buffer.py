import asyncio
import time
from collections import deque

_MAX_PER_CONTACT = 500
_MAX_SENDERS = 1000
INBOUND_CONTACT_MAX_AGE_S = 24 * 3600


class MessageBuffer:
    """In-memory inbound messages, per sender. Bounded in both directions:
    500 messages per sender and 1000 senders (least recently active evicted)."""

    def __init__(self, max_senders: int = _MAX_SENDERS):
        self._lock = asyncio.Lock()
        self._store: dict[str, deque[dict]] = {}
        self._last_seen: dict[str, float] = {}  # sender -> time.time() of last append
        self._max_senders = max_senders

    async def append(self, phone_number: str, text: str, timestamp: int) -> None:
        async with self._lock:
            if phone_number not in self._store:
                if len(self._store) >= self._max_senders:
                    oldest = min(self._last_seen, key=self._last_seen.get)
                    del self._store[oldest]
                    del self._last_seen[oldest]
                self._store[phone_number] = deque(maxlen=_MAX_PER_CONTACT)
            self._store[phone_number].append(
                {"phone_number": phone_number, "text": text, "timestamp": timestamp}
            )
            self._last_seen[phone_number] = time.time()

    async def senders(self, max_age_s: float = INBOUND_CONTACT_MAX_AGE_S) -> list[str]:
        """Senders who have messaged within max_age_s."""
        cutoff = time.time() - max_age_s
        async with self._lock:
            return sorted(n for n, t in self._last_seen.items() if t >= cutoff and self._store.get(n))

    async def get(self, phone_number: str | None = None, since: int = 0) -> list[dict]:
        async with self._lock:
            if phone_number is not None:
                msgs = list(self._store.get(phone_number, []))
            else:
                msgs = [m for q in self._store.values() for m in q]
            if since:
                msgs = [m for m in msgs if m["timestamp"] > since]
            return msgs
