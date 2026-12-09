import asyncio
import pytest
from pathlib import Path
from click.testing import CliRunner

from hollerback.cli import cli
from hollerback.config import Config, save_config
from hollerback.pairing import PairingStore


def make_runner():
    return CliRunner()


def write_config(tmp_path) -> Path:
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.dm_policy = "pairing"
    cfg.home_conversation = "+10000000000"
    cfg.access.allowed_users = ["+10000000000"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    return cfg_path


# ── version ───────────────────────────────────────────────────────────────────

def test_version():
    runner = make_runner()
    result = runner.invoke(cli, ["version"])
    assert result.exit_code == 0
    assert result.output.strip()  # something printed


# ── doctor: missing config ────────────────────────────────────────────────────

def test_doctor_missing_config(tmp_path):
    runner = make_runner()
    result = runner.invoke(cli, [
        "--config", str(tmp_path / "nonexistent.yaml"),
        "doctor",
    ])
    assert result.exit_code != 0
    assert "0/1" in result.output or "not found" in result.output.lower() or "0/" in result.output


# ── doctor: good config (network checks will fail, but config check passes) ───

def test_doctor_config_check_passes(tmp_path):
    cfg_path = write_config(tmp_path)
    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "doctor"])
    # Config check should show ✓ even if network checks fail
    assert "✓" in result.output


# ── pairing ───────────────────────────────────────────────────────────────────

def test_pairing_list_empty(tmp_path):
    cfg_path = write_config(tmp_path)
    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 0
    assert "No pending" in result.output


def test_pairing_approve_deny_cycle(tmp_path):
    cfg_path = write_config(tmp_path)

    from hollerback.config import load_config
    cfg = load_config(cfg_path)
    store = PairingStore(cfg.pairing.storage)
    code = store.request_code("+9999")

    runner = make_runner()

    # approve
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "approve", code])
    assert result.exit_code == 0
    assert "+9999" in result.output

    # revoke
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "revoke", "+9999"])
    assert result.exit_code == 0

    # deny nonexistent
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "deny", "XXXXXX"])
    assert result.exit_code != 0


def test_pairing_approve_expired(tmp_path):
    import time
    from datetime import timedelta
    cfg_path = write_config(tmp_path)

    from hollerback.config import load_config
    cfg = load_config(cfg_path)
    store = PairingStore(cfg.pairing.storage, code_ttl=timedelta(seconds=1))
    code = store.request_code("+8888")
    # manually expire
    p = store._pending[code]
    store._pending[code] = p.__class__(
        code=p.code, source=p.source, issued_at=p.issued_at, expires_at=time.time() - 1
    )
    store._flush()  # persist the expired timestamp so the CLI sees it

    runner = make_runner()
    result = runner.invoke(cli, ["--config", str(cfg_path), "pairing", "approve", code])
    assert result.exit_code != 0


def test_revoke_warns_when_number_is_in_allowed_users(tmp_path):
    # G1.7 F2: revoking a config-allowlisted number must not claim success
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.allowed_users = ["+15550001111"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "revoke", "+15550001111"])
    assert result.exit_code == 1
    assert "still trusted" in result.output
    assert "Revoked" not in result.output


def test_pairing_list_shows_approvals_and_config_overlap(tmp_path):
    # G1.7 F5: approvals copied from allowed_users by 0.1.x must be visible
    import json
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.access.allowed_users = ["+15550001111"]
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text(json.dumps({"approved": ["+15550001111", "+15550002222"], "pending": []}))
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 0, result.output
    assert "+15550001111" in result.output and "+15550002222" in result.output
    assert "yes" in result.output


def test_doctor_lists_pairing_approvals(tmp_path):
    import json
    from hollerback.cli import _run_doctor
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text(json.dumps({"approved": ["+15550002222"], "pending": []}))
    rows = {label: (ok, detail) for label, ok, detail in _run_doctor(cfg_path)}
    assert "+15550002222" in rows["pairing approvals"][1]


def test_pairing_commands_report_corrupt_file_cleanly(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    cfg.pairing.storage = tmp_path / "pairing.json"
    save_config(cfg, cfg_path)
    (tmp_path / "pairing.json").write_text("{not json")
    result = CliRunner().invoke(cli, ["--config", str(cfg_path), "pairing", "list"])
    assert result.exit_code == 1
    assert "Pairing store error" in result.output
    assert not isinstance(result.exception, Exception) or isinstance(result.exception, SystemExit)


def test_doctor_has_no_goosed_checks(tmp_path):
    from hollerback.cli import _run_doctor
    cfg_path = tmp_path / "config.yaml"
    cfg = Config()
    cfg.daemon.account = "+10000000000"
    save_config(cfg, cfg_path)
    labels = " ".join(label.lower() for label, _, _ in _run_doctor(cfg_path))
    assert "goose" not in labels and "acp" not in labels


# ── G2.7: setup prints client config that works as printed ───────────────────

import json as _json


def run_setup(tmp_path, monkeypatch):
    import hollerback.cli as cli_mod
    import httpx
    monkeypatch.setattr(cli_mod.shutil, "which", lambda name: f"/opt/bin/{name}")

    def no_daemon(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", no_daemon)
    cfg_path = tmp_path / "conf" / "config.yaml"
    # number, signal-cli host, port, dm policy, home conversation
    answers = "+10000000000\n\n\npairing\n\n"
    result = make_runner().invoke(cli, ["--config", str(cfg_path), "setup"], input=answers)
    assert result.exit_code == 0, result.output
    from hollerback.config import load_config
    return result.output, cfg_path, load_config(cfg_path)


def json_block(output: str, after: str) -> dict:
    """The JSON object printed right after the line containing `after`."""
    lines = output.splitlines()
    start = next(i for i, ln in enumerate(lines) if after in ln) + 1
    depth, block = 0, []
    for ln in lines[start:]:
        block.append(ln)
        depth += ln.count("{") - ln.count("}")
        if depth == 0:
            break
    return _json.loads("\n".join(block))


def test_setup_prints_channel_config(tmp_path, monkeypatch):
    out, cfg_path, cfg = run_setup(tmp_path, monkeypatch)
    server = json_block(out, ".mcp.json")["mcpServers"]["hollerback"]
    assert server["command"] == "/opt/bin/hollerback"
    # non-default config path is passed through, as a group option before the subcommand
    assert server["args"] == ["--config", str(cfg_path.resolve()), "channel"]
    assert "claude --dangerously-load-development-channels server:hollerback" in out
    # the relay only fires when Claude Code prompts (G2.5 live run)
    assert "--permission-mode default" in out and "access.owner" in out


def test_setup_prints_channel_config_args_parse(tmp_path, monkeypatch):
    # the printed args are accepted by the real CLI (help exits before any I/O)
    out, cfg_path, _ = run_setup(tmp_path, monkeypatch)
    args = json_block(out, ".mcp.json")["mcpServers"]["hollerback"]["args"]
    result = make_runner().invoke(cli, args + ["--help"])
    assert result.exit_code == 0 and "channel" in result.output.lower()


def test_setup_prints_channel_config_default_path_has_no_flag(tmp_path, monkeypatch):
    from hollerback.cli import client_instructions
    from hollerback.config import DEFAULT_CONFIG_PATH
    lines = client_instructions(Config(), DEFAULT_CONFIG_PATH, tmp_path / "k.key", "secret")
    args = json_block("\n".join(lines), ".mcp.json")["mcpServers"]["hollerback"]["args"]
    assert args == ["channel"]


def test_setup_prints_channel_config_clients_work_as_printed(tmp_path, monkeypatch):
    # G1.6 review: claude mcp add lacked --transport http; Goose's GUI header
    # field can't expand $(cat ...)
    out, _, cfg = run_setup(tmp_path, monkeypatch)
    assert "claude mcp add --transport http hollerback http://127.0.0.1:7322/mcp" in out
    goose = out[out.index("Goose Desktop"):]
    goose = goose[:goose.index("To add more agents")]
    assert "$(" not in goose
    assert f"Header value: Bearer {cfg.mcp.agents[0].key}" in goose


def test_setup_prints_reply_allow_rule(tmp_path, monkeypatch):
    out, _, _ = run_setup(tmp_path, monkeypatch)
    settings = json_block(out, ".claude/settings.json")
    # tool names are mcp__<server>__<tool>; the server is named hollerback above
    assert settings == {"permissions": {"allow": ["mcp__hollerback__reply"]}}
    assert "hollerback" in json_block(out, ".mcp.json")["mcpServers"]
