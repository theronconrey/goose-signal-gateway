"""
Who may reach the gateway: one decision for every access.dm_policy.

    pairing    access.allowed_users, plus senders an operator approved via a
               one-time pairing code (stored in pairing.json)
    allowlist  only access.allowed_users; everyone else is dropped silently
    open       everyone (an agent with tools is then reachable by anyone)

Every inbound path must ask TrustPolicy.is_trusted() before a message is
buffered, acknowledged, or shown to an agent.
"""

from __future__ import annotations

import logging

from .config import DM_POLICIES as POLICIES
from .pairing import PairingStore

log = logging.getLogger(__name__)


class TrustPolicy:
    def __init__(
        self,
        policy: str,
        allowed_users: list[str] | None = None,
        pairing: PairingStore | None = None,
    ) -> None:
        if policy not in POLICIES:
            raise ValueError(f"access.dm_policy must be one of {', '.join(POLICIES)}, got {policy!r}")
        if policy == "pairing" and pairing is None:
            raise ValueError("dm_policy 'pairing' needs a PairingStore")
        self.policy = policy
        self._allowed = frozenset(allowed_users or [])
        # Only the pairing policy consults (or exposes) the pairing store, so a
        # stale pairing.json can never widen an allowlist.
        self.pairing = pairing if policy == "pairing" else None
        if self.pairing is not None and self._allowed:
            removed = self.pairing.drop_approvals(self._allowed)
            if removed:
                log.info("Removed %d pairing approval(s) duplicated in access.allowed_users "
                         "(trusted via config instead): %s", len(removed), ", ".join(removed))

    def contacts(self) -> list[tuple[str, str]]:
        """Trusted people an agent may message, as (number, source) pairs with
        source "config" or "pairing". Under open, this is only the config
        allowlist; callers add senders who have written in."""
        out = [(n, "config") for n in sorted(self._allowed)]
        if self.pairing is not None:
            out += [(n, "pairing") for n in self.pairing.list_approved() if n not in self._allowed]
        return out

    @property
    def allowed_users(self) -> frozenset[str]:
        return self._allowed

    def is_trusted(self, sender: str) -> bool:
        if self.policy == "open":
            return True
        if self.policy == "allowlist":
            return sender in self._allowed
        return sender in self._allowed or self.pairing.is_approved(sender)
