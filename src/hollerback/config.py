"""
Gateway configuration model.

Config is stored as YAML at ~/.config/hollerback/config.yaml.
Atomic writes. Missing keys fall back to defaults.
"""

import ipaddress
import re
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx
import yaml

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "hollerback" / "config.yaml"
_STATE = Path.home() / ".local" / "state" / "hollerback"
_SHARE = Path.home() / ".local" / "share" / "hollerback"

DEFAULT_SIGNAL_CLI_HOST = "127.0.0.1"
DEFAULT_SIGNAL_CLI_PORT = 8080


def normalize_signal_cli_host(host) -> str:
    """Validate daemon.signal_cli_host: a bare hostname or IP, no scheme/path/port.

    Empty or missing falls back to the default. IPv6 may be given with or
    without brackets and is returned without them.
    """
    if host is None or host == "":
        return DEFAULT_SIGNAL_CLI_HOST
    if not isinstance(host, str):
        raise ValueError(f"daemon.signal_cli_host must be a string, got {host!r}")
    h = host.strip()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    bad = ("://" in h or any(ch in h for ch in "/?#@") or any(ch.isspace() for ch in h))
    if not h or bad:
        raise ValueError(
            f"daemon.signal_cli_host must be a bare hostname or IP address "
            f"(no scheme, path or port), got {host!r}"
        )
    if ":" in h:
        try:
            ipaddress.IPv6Address(h)
        except ValueError:
            raise ValueError(
                f"daemon.signal_cli_host {host!r} looks like host:port; "
                f"put the port in daemon.signal_cli_port"
            ) from None
    # final authority: the host must survive the same URL building the client uses
    try:
        httpx.URL(scheme="http", host=h, port=1, path="/")
    except Exception:
        raise ValueError(f"daemon.signal_cli_host {host!r} is not a valid hostname or IP address") from None
    return h


def normalize_signal_cli_port(port) -> int:
    """Validate daemon.signal_cli_port: an integer 1-65535; empty falls back to default."""
    if port is None or port == "":
        return DEFAULT_SIGNAL_CLI_PORT
    if isinstance(port, bool) or isinstance(port, float):
        raise ValueError(f"daemon.signal_cli_port must be an integer, got {port!r}")
    try:
        p = int(port)
    except (TypeError, ValueError):
        raise ValueError(f"daemon.signal_cli_port must be an integer, got {port!r}") from None
    if not 1 <= p <= 65535:
        raise ValueError(f"daemon.signal_cli_port must be between 1 and 65535, got {p}")
    return p


DM_POLICIES = ("pairing", "allowlist", "open")


def _dm_policy(value) -> str:
    """access.dm_policy; missing means 'pairing'. Typos fail loudly instead of
    silently changing who can reach the agent."""
    if value is None or value == "":
        return "pairing"
    if value not in DM_POLICIES:
        raise ValueError(f"access.dm_policy must be one of {', '.join(DM_POLICIES)}, got {value!r}")
    return value


def parse_allowed_users(value) -> list[str]:
    """Public alias used by `hollerback setup` to validate typed input."""
    return _allowed_users(value)


def _allowed_users(value) -> list[str]:
    """access.allowed_users: a list of phone-number strings. Anything else
    would fail closed but lock the owner out without saying why."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(
            f"access.allowed_users must be a list of phone numbers, got {type(value).__name__}: {value!r}"
        )
    out = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(
                f"access.allowed_users entry {item!r} is not a string; quote phone numbers "
                f'in config.yaml, e.g. - "+15551234567"'
            )
        item = item.strip()
        if not _E164.fullmatch(item):
            raise ValueError(
                f"access.allowed_users entry {item!r} is not an E.164 number "
                f'(a + followed by 7-15 digits, no spaces or dashes, e.g. "+15551234567")'
            )
        out.append(item)
    return out


# signal-cli reports senders in this form, so trust checks compare exact strings
_E164 = re.compile(r"\+[1-9][0-9]{6,14}")  # 7-15 digits; e.g. Niue +6837012


def is_loopback_host(host: str) -> bool:
    """True for localhost and loopback IPs. Names that merely resolve to loopback
    are treated as remote, so the warning errs on the side of showing."""
    h = host.lower()
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


SIGNAL_CLI_REMOTE_WARNING = (
    "signal-cli is configured at a non-loopback address. The connection is plain "
    "HTTP with no authentication: message text, phone numbers and the inbound "
    "stream cross the network in the clear, and anyone who can reach signal-cli "
    "controls the Signal account. Only use this through an SSH tunnel or VPN."
)


@dataclass
class DaemonConfig:
    account: str = ""
    signal_cli_host: str = DEFAULT_SIGNAL_CLI_HOST
    signal_cli_port: int = DEFAULT_SIGNAL_CLI_PORT


@dataclass
class AgentEntry:
    name: str
    key: str


@dataclass
class AcpConfig:
    enabled: bool = True
    url: str | None = None           # None = auto-discover via /proc
    manage_goosed: bool = False


@dataclass
class AccessConfig:
    dm_policy: Literal["pairing", "allowlist", "open"] = "pairing"
    allowed_users: list[str] = field(default_factory=list)


@dataclass
class PairingConfig:
    storage: Path = field(default_factory=lambda: _STATE / "pairing.json")
    code_ttl_minutes: int = 60
    max_pending: int = 3


@dataclass
class SessionsConfig:
    storage: Path = field(default_factory=lambda: _SHARE / "sessions.json")


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file: Path = field(default_factory=lambda: _STATE / "gateway.log")


@dataclass
class StreamConfig:
    edit_interval_ms: int = 500
    edit_char_threshold: int = 80


@dataclass
class McpConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 7322
    agents: list[AgentEntry] = field(default_factory=list)


@dataclass
class SignalConfig:
    style_prompt: str | None = None
    # Optional overrides for the ACP auto-reply path. When unset, hollerback
    # mirrors whatever goosed was launched with (GOOSE_PROVIDER / GOOSE_MODEL).
    provider: str | None = None
    model: str | None = None


@dataclass
class Config:
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    acp: AcpConfig = field(default_factory=AcpConfig)
    access: AccessConfig = field(default_factory=AccessConfig)
    pairing: PairingConfig = field(default_factory=PairingConfig)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    stream: StreamConfig = field(default_factory=StreamConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    signal: SignalConfig = field(default_factory=SignalConfig)
    home_conversation: str | None = None


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Config:
    if not path.exists():
        raise FileNotFoundError(f"Config not found: {path}")
    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    def _path(val: str | None, default: Path) -> Path:
        return Path(os.path.expanduser(val)) if val else default

    d = raw.get("daemon", {})
    a = raw.get("acp", {})
    ac = raw.get("access", {})
    p = raw.get("pairing", {})
    s = raw.get("sessions", {})
    lo = raw.get("logging", {})
    st = raw.get("stream", {})
    mc = raw.get("mcp", {})
    sg = raw.get("signal", {})

    agents_raw = mc.get("agents", [])
    if agents_raw:
        agents = [AgentEntry(name=e["name"], key=e["key"]) for e in agents_raw]
    elif mc.get("secret"):
        agents = [AgentEntry(name="default", key=mc["secret"])]
    else:
        agents = []

    return Config(
        daemon=DaemonConfig(
            account=d.get("account", ""),
            signal_cli_host=normalize_signal_cli_host(d.get("signal_cli_host")),
            signal_cli_port=normalize_signal_cli_port(d.get("signal_cli_port")),
        ),
        acp=AcpConfig(
            enabled=a.get("enabled", True),
            url=a.get("url"),
            manage_goosed=a.get("manage_goosed", False),
        ),
        access=AccessConfig(
            dm_policy=_dm_policy(ac.get("dm_policy")),
            allowed_users=_allowed_users(ac.get("allowed_users")),
        ),
        pairing=PairingConfig(
            storage=_path(p.get("storage"), _STATE / "pairing.json"),
            code_ttl_minutes=p.get("code_ttl_minutes", 60),
            max_pending=p.get("max_pending", 3),
        ),
        sessions=SessionsConfig(
            storage=_path(s.get("storage"), _SHARE / "sessions.json"),
        ),
        logging=LoggingConfig(
            level=lo.get("level", "INFO"),
            file=_path(lo.get("file"), _STATE / "gateway.log"),
        ),
        stream=StreamConfig(
            edit_interval_ms=st.get("edit_interval_ms", 500),
            edit_char_threshold=st.get("edit_char_threshold", 80),
        ),
        mcp=McpConfig(
            enabled=mc.get("enabled", True),
            host=mc.get("host", "127.0.0.1"),
            port=mc.get("port", 7322),
            agents=agents,
        ),
        signal=SignalConfig(
            style_prompt=sg.get("style_prompt"),
            provider=sg.get("provider"),
            model=sg.get("model"),
        ),
        home_conversation=raw.get("home_conversation"),
    )


def save_config(config: Config, path: Path = DEFAULT_CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = {
        "daemon": {
            "account": config.daemon.account,
            "signal_cli_host": config.daemon.signal_cli_host,
            "signal_cli_port": config.daemon.signal_cli_port,
        },
        "acp": {
            "enabled": config.acp.enabled,
            "url": config.acp.url,
            "manage_goosed": config.acp.manage_goosed,
        },
        "access": {
            "dm_policy": config.access.dm_policy,
            "allowed_users": config.access.allowed_users,
        },
        "pairing": {
            "storage": str(config.pairing.storage),
            "code_ttl_minutes": config.pairing.code_ttl_minutes,
            "max_pending": config.pairing.max_pending,
        },
        "sessions": {"storage": str(config.sessions.storage)},
        "logging": {
            "level": config.logging.level,
            "file": str(config.logging.file),
        },
        "stream": {
            "edit_interval_ms": config.stream.edit_interval_ms,
            "edit_char_threshold": config.stream.edit_char_threshold,
        },
        "mcp": {
            "enabled": config.mcp.enabled,
            "host": config.mcp.host,
            "port": config.mcp.port,
            "agents": [{"name": e.name, "key": e.key} for e in config.mcp.agents],
        },
        "signal": {
            "style_prompt": config.signal.style_prompt,
            "provider": config.signal.provider,
            "model": config.signal.model,
        },
        "home_conversation": config.home_conversation,
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config_")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.dump(raw, f, default_flow_style=False)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
