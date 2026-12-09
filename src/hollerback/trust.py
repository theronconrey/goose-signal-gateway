"""
Who may reach the gateway: one decision for every access.dm_policy.

    pairing    unknown senders get a one-time code; trusted once an operator
               approves it (access.allowed_users are pre-approved)
    allowlist  only access.allowed_users; everyone else is dropped silently
    open       everyone (an agent with tools is then reachable by anyone)

Every inbound path must ask TrustPolicy.is_trusted() before a message is
buffered, acknowledged, or shown to an agent.
"""

from __future__ import annotations

from .config import DM_POLICIES as POLICIES
from .pairing import PairingStore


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

    def is_trusted(self, sender: str) -> bool:
        if self.policy == "open":
            return True
        if self.policy == "allowlist":
            return sender in self._allowed
        return self.pairing.is_approved(sender)
