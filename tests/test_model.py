"""Trace names for names as Control Center lists them, collisions and filters."""

from __future__ import annotations

import pytest

from zelos_extension_typhoon import model as mdl


def test_trace_names():
    names = {
        "Ia": ("signals", "Ia"),
        "HIL0 analog input 1": ("signals", "HIL0 analog input 1"),
        "machine 1.mechanical speed": ("machine 1", "mechanical speed"),
        "machine 1.Stator.i_a": ("machine 1/Stator", "i_a"),
        "3ph_inverter 1.Phase A.PWM_Modulator.BOT_1": (
            "3ph_inverter 1/Phase A/PWM_Modulator",
            "BOT_1",
        ),
        "HIL0 Capture/Scope Trigger": ("signals", "HIL0 Capture_Scope Trigger"),
        "HIL0 Capture or Scope Trigger": ("signals", "HIL0 Capture or Scope Trigger"),
        # A component named like the extension's own log event never lands in it.
        "log.level": ("log_2", "level"),
    }
    assert {n: mdl.trace_names(n) for n in names} == names


def test_collisions_keep_every_signal():
    # `x(1)` and `x[1]` are both field `x_1`; a digital twin of an analog name too.
    signals = mdl.to_signals([["a.x(1)", "a.x[1]"], ["Speed"]], [["Speed", "a.x_1"]])
    assert [(s.event, s.field, s.digital, s.device) for s in signals] == [
        ("a", "x_1", False, 0),
        ("a", "x_1_2", False, 0),
        ("signals", "Speed", False, 1),
        ("signals", "Speed_2", True, 0),
        ("a", "x_1_3", True, 0),
    ]
    assert list(mdl.layout(signals)) == ["a", "signals"]
    # A trace matches names without regard to case, and every row has a `time_ns`.
    signals = mdl.to_signals([["Bus.Vabc", "Bus.VABC", "BUS.Ia", "LOG.x", "time_ns"]], [])
    assert [(s.event, s.field) for s in signals] == [
        ("Bus", "Vabc"),
        ("Bus", "VABC_2"),
        ("Bus", "Ia"),
        ("LOG_2", "x"),
        ("signals", "time_ns_2"),
    ]


def test_include_exclude():
    names = [
        "Ia",
        "machine 1.mechanical speed",
        "machine 1.Stator.i_a",
        "3ph_inverter 1.Phase A.PWM_Modulator.BOT_1",
        "Probe1[0]",
        "Probe10",
    ]
    keep = mdl.NameFilter.parse(["machine 1.*", "Probe1[0]"], ["*.Stator.*"])
    # `*` crosses dots; brackets are literal, so a bracketed name is only itself.
    assert [n for n in names if keep.keeps(n)] == ["machine 1.mechanical speed", "Probe1[0]"]
    assert all(mdl.NameFilter.parse().keeps(n) for n in names)
    assert not mdl.NameFilter.parse(["ia"]).keeps("Ia")  # case-sensitive on every OS
    with pytest.raises(ValueError):
        mdl.NameFilter.parse([" "])


def test_unknown_name_suggests_the_closest():
    assert "did you mean 'Ia'? use list_signals" in str(mdl.unknown("signal", "ia", ["Ia", "Vdc"]))
    assert str(mdl.unknown("signal", "x", ["Ia"])) == "Unknown signal 'x'; use list_signals"


def test_new_value_has_the_variable_type_or_is_refused():
    ranged = {"att_value_type": "float", "att_access_rights": "read_write"}
    ranged["att_allowed_value_range"] = [0.0, 100.0]
    switch = {"att_value_type": "unsigned_int", "att_access_rights": "read_write"}
    switch["att_allowed_values"] = [0, 1]
    flag = {"att_value_type": "boolean", "att_access_rights": "write_only"}
    assert mdl.new_value("f", " 40 ", ranged) == 40.0
    assert mdl.new_value("f", "0x10", ranged) == 16.0
    one = mdl.new_value("s", "1.0", switch)
    assert one == 1 and isinstance(one, int)  # Control Center would store the float
    wide = {"att_value_type": "unsigned_int", "att_access_rights": "read_write"}
    assert mdl.new_value("w", "9007199254740993", wide) == 9007199254740993  # exact
    assert mdl.new_value("b", "False", flag) is False
    routed = {"att_value_type": "string", "att_access_rights": "read_write"}
    assert mdl.new_value("o", " machine 1.speed ", routed) == "machine 1.speed"
    harmonics = {"att_value_type": "list", "att_access_rights": "read_write"}
    assert mdl.new_value("h", "[[3, 0.1, 0]]", harmonics) == [[3, 0.1, 0]]
    # A caller's JSON value reads as its text: the same type and the same checks,
    # whether a whole number arrives as 1 or as 1.0.
    forty = mdl.new_value("f", 40, ranged)
    assert forty == 40.0 and isinstance(forty, float)
    assert [type(mdl.new_value("s", v, switch)) for v in (1, 1.0)] == [int, int]
    assert [mdl.new_value("b", v, flag) for v in (True, 1, 1.0, False)] == [True, True, True, False]
    assert mdl.new_value("h", [[3, 0.1, 0]], harmonics) == [[3, 0.1, 0]]
    for text, attributes in (
        (150, ranged),
        (True, ranged),
        (float("nan"), ranged),
        ([1], ranged),
        (True, switch),
        (0.5, switch),
        (2, flag),
        (40, routed),
        ([[3, float("inf"), 0]], harmonics),
        ({"a": 1}, harmonics),
        ("100.5", ranged),
        ("-1", ranged),
        ("inf", ranged),
        ("true", ranged),
        ("2", switch),
        ("0.5", switch),
        ("-1", switch),
        ("yes", flag),
        ("1", {**ranged, "att_access_rights": "read_only"}),
        ("1", harmonics),
        ("[[3, NaN, 0]]", harmonics),
        ("[[3, 1e999, 0]]", harmonics),
        ("1_0", ranged),
        ("１", ranged),
        ("1", {**ranged, "att_value_type": "matrix"}),
    ):
        with pytest.raises(ValueError):
            mdl.new_value("x", text, attributes)
