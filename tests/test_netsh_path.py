"""The non-administrator path: changes made through netsh.

A standard account in Network Configuration Operators changes IP settings
through netsh. CI runs elevated, so these tests force that path with the
script's test-only switches:

* ``netshDryRun`` records each netsh argument list instead of running it, so
  the exact commands are checked without touching a real adapter.
* ``forceNetsh`` runs netsh for real; it is only used against an interface
  index that cannot exist, so nothing on the machine is changed.

These run the real PowerShell script, so they need Windows.
"""

from __future__ import annotations

import sys

import pytest

from app.network.powershell import PowerShellRunner, translate_error

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="runs the real Windows PowerShell script"
)

IDX = 7
NO_SUCH_INTERFACE = 99999

DELETE_ROUTES = [
    f"interface ipv4 delete route prefix=0.0.0.0/0 interface={IDX} store=active",
    f"interface ipv4 delete route prefix=0.0.0.0/0 interface={IDX} store=persistent",
]


@pytest.fixture(scope="module")
def runner():
    runner = PowerShellRunner(timeout=60)
    yield runner
    runner._cleanup()


def dry_run(runner, op, **params):
    """Run one operation in dry-run mode; return (result, netsh calls)."""
    result = runner.run(op, ifIndex=IDX, netshDryRun=True, **params)
    calls = list((result.data or {}).get("netsh") or [])
    return result, calls


def static_params(**overrides):
    params = {
        "ipAddress": "192.168.10.20",
        "prefixLength": 24,
        "subnetMask": "255.255.255.0",
        "gateway": "192.168.10.1",
        "additional": [],
    }
    params.update(overrides)
    return params


# ------------------------------------------------------------ static address
def test_static_with_gateway(runner):
    result, calls = dry_run(runner, "set_static", **static_params())
    assert result.ok, result.error
    assert calls == DELETE_ROUTES + [
        f"interface ipv4 set address name={IDX} source=static "
        "address=192.168.10.20 mask=255.255.255.0 "
        "gateway=192.168.10.1 gwmetric=1"
    ]
    assert "Applying through netsh" in result.steps


def test_static_without_gateway_clears_it(runner):
    result, calls = dry_run(runner, "set_static", **static_params(gateway=None))
    assert result.ok, result.error
    assert calls[-1] == (
        f"interface ipv4 set address name={IDX} source=static "
        "address=192.168.10.20 mask=255.255.255.0 gateway=none"
    )


def test_static_keeps_additional_addresses_as_secondary(runner):
    extra = [
        {"address": "10.0.0.5", "prefixLength": 8, "subnetMask": "255.0.0.0"},
        {"address": "172.16.1.1", "prefixLength": 16, "subnetMask": "255.255.0.0"},
    ]
    result, calls = dry_run(runner, "set_static", **static_params(additional=extra))
    assert result.ok, result.error
    assert calls[-2:] == [
        f"interface ipv4 add address name={IDX} address=10.0.0.5 "
        "mask=255.0.0.0 skipassource=true",
        f"interface ipv4 add address name={IDX} address=172.16.1.1 "
        "mask=255.255.0.0 skipassource=true",
    ]


# ---------------------------------------------------------------------- DHCP
def test_dhcp(runner):
    result, calls = dry_run(runner, "set_dhcp")
    assert result.ok, result.error
    assert calls == DELETE_ROUTES + [
        f"interface ipv4 set address name={IDX} source=dhcp"
    ]


# ------------------------------------------------------------------ rollback
def test_restore_static_uses_the_first_gateway(runner):
    result, calls = dry_run(
        runner,
        "restore",
        dhcpEnabled=False,
        addresses=[
            {"address": "192.168.1.10", "prefixLength": 24, "subnetMask": "255.255.255.0"},
            {"address": "192.168.1.11", "prefixLength": 24, "subnetMask": "255.255.255.0"},
        ],
        gateways=["192.168.1.1", "192.168.1.254"],
    )
    assert result.ok, result.error
    assert calls == DELETE_ROUTES + [
        f"interface ipv4 set address name={IDX} source=static "
        "address=192.168.1.10 mask=255.255.255.0 gateway=192.168.1.1 gwmetric=1",
        f"interface ipv4 add address name={IDX} address=192.168.1.11 "
        "mask=255.255.255.0 skipassource=true",
    ]
    assert "Restoring through netsh" in result.steps


def test_restore_dhcp(runner):
    result, calls = dry_run(
        runner, "restore", dhcpEnabled=True, addresses=[], gateways=[]
    )
    assert result.ok, result.error
    assert calls[-1] == f"interface ipv4 set address name={IDX} source=dhcp"


def test_restore_static_with_no_addresses_falls_back_to_dhcp(runner):
    """There is nothing static to put back, so DHCP is the only safe state."""
    result, calls = dry_run(
        runner, "restore", dhcpEnabled=False, addresses=[], gateways=[]
    )
    assert result.ok, result.error
    assert calls[-1] == f"interface ipv4 set address name={IDX} source=dhcp"


# ------------------------------------------------------------- hostile input
@pytest.mark.parametrize(
    "field,value",
    [
        ("ipAddress", "192.168.10.20 store=active"),
        ("ipAddress", "999.1.1.1"),
        ("ipAddress", "192.168.10"),
        ("ipAddress", "::1"),
        ("subnetMask", "255.255.255.0 gateway=none"),
        ("gateway", "192.168.10.1 gwmetric=9"),
    ],
)
def test_values_that_are_not_ipv4_never_reach_netsh(runner, field, value):
    """An extra netsh parameter cannot be smuggled in through a value."""
    result, calls = dry_run(runner, "set_static", **static_params(**{field: value}))
    assert not result.ok
    assert "Invalid IPv4 value" in result.error
    assert not any("set address" in call for call in calls)
    assert not any(value in call for call in calls)
    assert "not a valid IPv4 address" in translate_error(result.error, result.code)


def test_a_hostile_additional_address_is_skipped_not_applied(runner):
    hostile = "10.0.0.5 store=active"
    extra = [{"address": hostile, "prefixLength": 8, "subnetMask": "255.0.0.0"}]
    result, calls = dry_run(runner, "set_static", **static_params(additional=extra))
    # The primary address is applied; the bad secondary is reported, not run.
    assert result.ok, result.error
    assert not any(hostile in call for call in calls)
    assert any(step.startswith(f"Could not restore {hostile}") for step in result.steps)


# --------------------------------------------------------------- real netsh
@pytest.mark.parametrize(
    "op,params",
    [
        ("set_static", static_params()),
        ("set_dhcp", {}),
        (
            "restore",
            {
                "dhcpEnabled": False,
                "addresses": [
                    {"address": "10.0.0.5", "prefixLength": 8, "subnetMask": "255.0.0.0"}
                ],
                "gateways": [],
            },
        ),
    ],
)
def test_real_netsh_failure_is_reported_readably(runner, op, params):
    """netsh runs for real against an interface that cannot exist.

    Nothing is changed. The operation must fail with netsh's own message, and
    that message must reach the operator as something they can act on.
    """
    result = runner.run(op, ifIndex=NO_SUCH_INTERFACE, forceNetsh=True, **params)
    assert not result.ok
    assert result.error
    message = translate_error(result.error, result.code)
    assert "could not find the network interface" in message or (
        "Administrator" in message
    ), message
