"""Unit tests: hostname-defaulted agent-key names.

Behavior: when ``uaeg generate`` runs without ``--name`` (or with a blank
value), the key's display name defaults to the server hostname instead of
the static "Unnamed agent" label. The dashboard key-creation endpoint
shares the same default. Resolution: ``socket.gethostname()`` ->
``os.uname().nodename`` -> static fallback (also Windows-portable: on
Windows ``os.uname`` does not exist and only the first source applies).

All cmd_generate paths here also render the netinfo address block
(2026-12-18); ``_current_netinfo`` is monkeypatched to ``None`` so these
tests stay hermetic (no network probes) and assert only the key-name
behavior.
"""

from __future__ import annotations

import argparse
import types

import pytest

from uaeg import paths, security
from uaeg.cli import build_parser, cmd_generate
from uaeg.db import Store


# ----------------------------------------------------------------------
# security.default_agent_name()
# ----------------------------------------------------------------------
def test_default_agent_name_prefers_gethostname(monkeypatch):
    monkeypatch.setattr(security.socket, "gethostname", lambda: "web-prod-01")
    assert security.default_agent_name() == "web-prod-01"


def test_default_agent_name_strips_whitespace(monkeypatch):
    monkeypatch.setattr(security.socket, "gethostname", lambda: "  \nweb-prod-01 \t")
    assert security.default_agent_name() == "web-prod-01"


def test_default_agent_name_falls_back_to_uname(monkeypatch):
    monkeypatch.setattr(security.socket, "gethostname", lambda: "")
    monkeypatch.setattr(
        security.os, "uname", lambda: types.SimpleNamespace(nodename=" posix-node ")
    )
    assert security.default_agent_name() == "posix-node"


def test_default_agent_name_survives_gethostname_oserror(monkeypatch):
    def _boom():
        raise OSError("hostname unavailable")

    monkeypatch.setattr(security.socket, "gethostname", _boom)
    monkeypatch.setattr(
        security.os, "uname", lambda: types.SimpleNamespace(nodename="fallback-node")
    )
    assert security.default_agent_name() == "fallback-node"


def test_default_agent_name_static_fallback(monkeypatch):
    monkeypatch.setattr(security.socket, "gethostname", lambda: "")
    monkeypatch.setattr(security.os, "uname", lambda: types.SimpleNamespace(nodename=""))
    assert security.default_agent_name() == security.FALLBACK_AGENT_NAME
    assert security.default_agent_name() == "Unnamed agent"


def test_default_agent_name_is_never_empty():
    # On any real host (POSIX or Windows) this must be a usable label.
    assert security.default_agent_name()


# ----------------------------------------------------------------------
# CLI wiring: parser default + cmd_generate end-to-end
# ----------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _hermetic_netinfo(monkeypatch):
    # Key-name tests must not probe the network for the address block.
    monkeypatch.setattr("uaeg.cli._current_netinfo", lambda: None)


def test_generate_parser_name_defaults_to_none():
    # None means "resolve from the hostname at run time", not a static label.
    args = build_parser().parse_args(["generate"])
    assert args.name is None


def test_generate_without_name_uses_hostname(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(security.socket, "gethostname", lambda: "web-prod-01")

    rc = cmd_generate(argparse.Namespace(name=None, permissions="all"))

    assert rc == 0
    keys = Store(paths.database_path()).list_keys()
    assert len(keys) == 1
    assert keys[0]["name"] == "web-prod-01"
    assert "Agent key created: web-prod-01" in capsys.readouterr().out


def test_generate_with_explicit_name_still_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(security.socket, "gethostname", lambda: "web-prod-01")

    rc = cmd_generate(argparse.Namespace(name="Claude", permissions="all"))

    assert rc == 0
    keys = Store(paths.database_path()).list_keys()
    assert keys[0]["name"] == "Claude"


def test_generate_with_blank_name_uses_hostname(monkeypatch, tmp_path):
    monkeypatch.setenv("UAEG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(security.socket, "gethostname", lambda: "web-prod-01")

    rc = cmd_generate(argparse.Namespace(name="   ", permissions="all"))

    assert rc == 0
    keys = Store(paths.database_path()).list_keys()
    assert keys[0]["name"] == "web-prod-01"
