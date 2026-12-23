from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import yaml

from openmail_plugin.__init__ import register


def test_manifest_declares_every_registered_tool():
    """Hermes admission rejects tools registered without a manifest declaration."""
    ctx = SimpleNamespace(register_platform=Mock(), register_tool=Mock(), register_skill=Mock())
    register(ctx)

    manifest_path = Path(__file__).resolve().parents[1] / "plugin.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    registered = {call.args[0] for call in ctx.register_tool.call_args_list}
    assert registered
    assert set(manifest["provides_tools"]) == registered


def test_platform_registers_email_display_defaults():
    """Heartbeats, progress and retry banners would each become an email to whoever wrote in. Hermes'
    own email platform registers ``minimal`` too."""
    import pytest

    pytest.importorskip("gateway.platform_registry", reason="Hermes not installed")
    from dataclasses import fields

    from gateway.platform_registry import PlatformEntry

    ctx = SimpleNamespace(register_platform=Mock(), register_tool=Mock(), register_skill=Mock())
    register(ctx)
    kwargs = ctx.register_platform.call_args.kwargs
    assert kwargs["display_tier"] == "minimal"
    assert kwargs["display_overrides"] == {"suppress_warning_notifications": True}
    # The real entry accepts everything register() passes (unknown keys raise TypeError).
    names = {f.name for f in fields(PlatformEntry)}
    assert set(kwargs) <= names | {"name", "label", "adapter_factory", "check_fn", "validate_config",
                                   "required_env", "install_hint"}
