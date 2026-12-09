"""
Pairing handshake for unknown Signal senders.

Unknown senders receive a one-time code; an operator must run
`hollerback pairing approve <code>` before the bot will process
their messages. Approved senders are persisted across restarts.
"""

import json
import os
import secrets
import string
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path


@dataclass
class PendingCode:
    code: str
    source: str       # E.164 phone number
    issued_at: float  # time.time()
    expires_at: float


class PairingStore:
    def __init__(
        self,
        path: Path,
        code_ttl: timedelta = timedelta(minutes=60),
        max_pending: int = 3,
    ) -> None:
        # Holds only approvals made through pairing. access.allowed_users are
        # trusted by TrustPolicy directly and never written here, so removing a
        # number from config really removes its trust.
        self._path = path
        self._ttl = code_ttl.total_seconds()
        self._max_pending = max_pending
        self._approved: set[str] = set()
        self._pending: dict[str, PendingCode] = {}  # code → PendingCode
        self._disk_sig: tuple | None = None
        self._load()

    # ── public API ────────────────────────────────────────────────────────────

    def is_approved(self, source: str) -> bool:
        self._refresh()
        self._expire()
        return source in self._approved

    def request_code(self, source: str) -> str | None:
        """
        Issue a new pairing code for source.

        Returns the code, or None if source already has a pending code
        (caller should send the "already issued" reply).
        """
        self._refresh()
        self._expire()
        existing = self._pending_for(source)
        if existing:
            return None

        if len(self._pending) >= self._max_pending:
            # Evict oldest to stay within cap
            oldest = min(self._pending.values(), key=lambda p: p.issued_at)
            del self._pending[oldest.code]

        code = _generate_code()
        now = time.time()
        self._pending[code] = PendingCode(
            code=code,
            source=source,
            issued_at=now,
            expires_at=now + self._ttl,
        )
        self._flush()
        return code

    def approve(self, code: str) -> str | None:
        """
        Approve the sender associated with code. Returns the source, or None if
        the code is unknown or expired.
        """
        self._refresh()
        self._expire()
        pending = self._pending.pop(code.upper(), None)
        if pending is None:
            return None
        self._approved.add(pending.source)
        self._flush()
        return pending.source

    def list_pending(self) -> list[PendingCode]:
        self._refresh()
        self._expire()
        return sorted(self._pending.values(), key=lambda p: p.issued_at)

    def deny(self, code: str) -> bool:
        """Remove a pending code without approving. Returns True if found."""
        self._refresh()
        self._expire()
        if code.upper() in self._pending:
            del self._pending[code.upper()]
            self._flush()
            return True
        return False

    def revoke_approval(self, source: str) -> bool:
        """Remove an approved sender. Returns True if they were approved."""
        self._refresh()
        if source in self._approved:
            self._approved.discard(source)
            self._flush()
            return True
        return False

    @property
    def ttl_minutes(self) -> int:
        return int(self._ttl // 60)

    # ── internals ─────────────────────────────────────────────────────────────

    def _pending_for(self, source: str) -> PendingCode | None:
        for p in self._pending.values():
            if p.source == source:
                return p
        return None

    def _expire(self) -> None:
        now = time.time()
        expired = [c for c, p in self._pending.items() if p.expires_at <= now]
        if expired:
            for c in expired:
                del self._pending[c]
            self._flush()

    def _signature(self) -> tuple | None:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _refresh(self) -> None:
        """Pick up changes another process (the CLI) made to the file, so a
        running gateway honours `hollerback pairing revoke` and never writes a
        revoked approval back."""
        if self._signature() != self._disk_sig:
            self._load()

    def _load(self) -> None:
        self._approved = set()
        self._pending = {}
        self._disk_sig = self._signature()
        if self._disk_sig is None:
            return
        with open(self._path) as f:
            data = json.load(f)
        self._approved = set(data.get("approved", []))
        for p in data.get("pending", []):
            pc = PendingCode(**p)
            self._pending[pc.code] = pc

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "approved": sorted(self._approved),
            "pending": [asdict(p) for p in self._pending.values()],
        }
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".pairing_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._path)
            self._disk_sig = self._signature()
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


_ALPHABET = ''.join(c for c in (string.ascii_uppercase + string.digits) if c not in 'OILS10')


def _generate_code() -> str:
    return ''.join(secrets.choice(_ALPHABET) for _ in range(6))


PAIRING_MESSAGE_TEMPLATE = (
    "This bot requires pairing. Ask the operator to run:\n\n"
    "    hollerback pairing approve {code}\n\n"
    "Your pairing code expires in {ttl_minutes} minutes."
)

ALREADY_PENDING_MESSAGE = (
    "A pairing code was already issued for your number. "
    "Ask the operator to run `hollerback pairing list` to find it."
)
