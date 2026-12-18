"""The service freezes money (VDH_MONEY_FREEZE=1 in the app's environment) only on deterministic gate
evidence: a failing template check whose base passed. Model-written checks never freeze money."""

from __future__ import annotations

import types

from harness.orders.service import OrderService, _unsafe


def test_unsafe_only_on_template_evidence():
    assert _unsafe({"unsafe": ["C-X-DOUBLE-PAY"], "money_passed": True})
    assert not _unsafe({"unsafe": [], "money_passed": False, "verdict": "release_degraded"})  # advisory only
    assert not _unsafe(None)  # no gate result: the kernel's own guards still hold
    assert _unsafe({"money_passed": False})  # an older gate record without the "unsafe" list
    assert not _unsafe({"passed": True})


def test_frozen_product_gets_the_freeze_flag_in_its_environment(tmp_path):
    fake = types.SimpleNamespace(
        workdir=tmp_path, _frozen={"p-frozen"}, _order_llm_env={}, llm_env={}, router=None, sup=None
    )
    world = {"mcp_url": "http://w", "factory_token": "t", "app_token": "a"}
    try:
        frozen = OrderService._app_env(fake, "p-frozen", world, tmp_path)
        free = OrderService._app_env(fake, "p-free", world, tmp_path)
    except AttributeError as e:  # _app_env grew a new dependency: fail loudly so this test is updated
        raise AssertionError(f"update the stand-in: {e}") from e
    assert frozen.get("VDH_MONEY_FREEZE") == "1"
    assert "VDH_MONEY_FREEZE" not in free
