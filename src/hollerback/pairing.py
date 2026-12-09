"""
Pairing handshake for unknown Signal senders.

Unknown senders receive a one-time code; an operator must run
`hollerback pairing approve <code>` before the bot will process
their messages. Approved senders are persisted across restarts.
"""

import contextlib
import fcntl
import json
import logging
import os
import secrets
import string
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class PendingCode:
    code: str
    source: str       # E.164 phone number
    issued_at: float  # time.time()
    expires_at: float


class PairingFileError(RuntimeError):
    """pairing.json exists but can't be parsed; refuse to overwrite it."""


class PairingStore:
    """
    Pairing approvals and pending codes, persisted to pairing.json.

    The gateway and the CLI each hold a store on the same file. Every public
    method takes an exclusive flock on a sidecar lock file, re-reads the file
    if another process changed it, then makes its change and writes, so a CLI
    revoke can't be lost to a concurrent gateway write.
    """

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
        self._lock_path = path.with_name(path.name + ".lock")
        self._ttl = code_ttl.total_seconds()
        self._max_pending = max_pending
        self._approved: set[str] = set()
        self._pending: dict[str, PendingCode] = {}  # code → PendingCode
        self._disk_sig: tuple | None = None
        self._unreadable = False
        with self._locked():
            self._load(initial=True)

    # ── public API ────────────────────────────────────────────────────────────

    def is_approved(self, source: str) -> bool:
        with self._locked():
            self._refresh()
            self._expire()
            return source in self._approved

    def list_approved(self) -> list[str]:
        with self._locked():
            self._refresh()
            return sorted(self._approved)

    def request_code(self, source: str) -> str | None:
        """
        Issue a new pairing code for source.

        Returns the code, or None if source already has a pending code
        (caller should send the "already issued" reply).
        """
        with self._locked():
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
        with self._locked():
            self._refresh()
            self._expire()
            pending = self._pending.pop(code.upper(), None)
            if pending is None:
                return None
            self._approved.add(pending.source)
            self._flush()
            return pending.source

    def list_pending(self) -> list[PendingCode]:
        with self._locked():
            self._refresh()
            self._expire()
            return sorted(self._pending.values(), key=lambda p: p.issued_at)

    def deny(self, code: str) -> bool:
        """Remove a pending code without approving. Returns True if found."""
        with self._locked():
            self._refresh()
            self._expire()
            if code.upper() in self._pending:
                del self._pending[code.upper()]
                self._flush()
                return True
            return False

    def revoke_approval(self, source: str) -> bool:
        """Remove an approved sender. Returns True if they were approved."""
        with self._locked():
            self._refresh()
            if source in self._approved:
                self._approved.discard(source)
                self._flush()
                return True
            return False

    def drop_approvals(self, numbers) -> list[str]:
        """Remove approvals for these numbers; returns the ones removed.

        Used for numbers trusted through access.allowed_users: 0.1.x copied
        them into pairing.json, and a duplicate here would keep a number
        trusted after it is removed from config. Writes only if something
        changed."""
        with self._locked():
            self._refresh()
            removed = sorted(self._approved & set(numbers))
            if removed:
                self._approved -= set(removed)
                self._flush()
            return removed

    @property
    def ttl_minutes(self) -> int:
        return int(self._ttl // 60)

    # ── internals (callers hold the lock) ─────────────────────────────────────

    @contextlib.contextmanager
    def _locked(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the flock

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
            if not self._unreadable:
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
            self._load(initial=False)

    def _load(self, initial: bool) -> None:
        """Parse first, commit second: a file that can't be parsed leaves the
        last good state in memory and blocks writes until it is fixed."""
        sig = self._signature()
        if sig is None:
            self._approved, self._pending = set(), {}
            self._disk_sig, self._unreadable = None, False
            return
        try:
            with open(self._path) as f:
                data = json.load(f)
            approved = set(data.get("approved", []))
            pending = {}
            for p in data.get("pending", []):
                pc = PendingCode(**p)
                pending[pc.code] = pc
        except (OSError, ValueError, TypeError, AttributeError) as e:
            if initial:
                raise PairingFileError(f"cannot parse {self._path}: {e}") from e
            if not self._unreadable:
                log.error("%s is unreadable (%s); keeping last good state, not writing until fixed",
                          self._path, e)
            self._unreadable = True
            return
        self._approved, self._pending = approved, pending
        self._disk_sig, self._unreadable = sig, False

    def _flush(self) -> None:
        if self._unreadable:
            raise PairingFileError(f"{self._path} is unreadable; refusing to overwrite it")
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
