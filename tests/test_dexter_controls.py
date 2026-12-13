"""Defaults and early guards for dexter_act's capture controls."""

from __future__ import annotations

import inspect

import pytest

from wincontrol_mcp import server


def test_dexter_act_control_defaults():
    params = inspect.signature(server.dexter_act).parameters
    assert params["anchor"].default == "auto"
    assert params["dry_run"].default is False
    assert params["move_cursor"].default is True
    assert params["restore_cursor"].default is True
    assert params["fail_fast_steps"].default == 8


def test_dexter_act_rejects_unknown_anchor():
    # Validation must happen before the 35-55s dexter cold start.
    with pytest.raises(Exception, match="anchor"):
        server.dexter_act(instruction="x", anchor="middle")
