import asyncio
import time
import types
from unittest.mock import AsyncMock

from helpers import FakeState, make_hass


def _care(start=35, stop=80, presence=None):
    from custom_components.ha_mqtt_dash import battery_care as bc

    bc.mqtt.async_publish = AsyncMock()
    bc.POWER_GAP = 0
    charger = {"state": "on", "calls": []}
    others = {}
    hass, states = make_hass()
    hass.states.get = lambda e: FakeState(charger["state"]) if e == "switch.charger" else others.get(e)

    async def svc(domain, service, data, blocking=False):
        charger["state"] = "on" if service == "turn_on" else "off"
        charger["calls"].append(service)
    hass.services.async_call = svc
    tasks = []
    hass.async_create_task = tasks.append
    store = {}

    class Helper:
        async def update_device_settings(self, dev, patch):
            store.setdefault(dev, {}).update(patch)
            return store[dev]

    bridge = types.SimpleNamespace(cfg={"devices": [{"device_id": "kitchen"}]}, _telemetry={"kitchen": {}},
                                   _storage_helper=Helper(), get_device_settings=lambda d: store.get(d, {}))
    care = bc.BatteryCare(hass, bridge)
    asyncio.run(care.async_update_settings("kitchen", {"enabled": True, "charger": "switch.charger", "start": start,
                                                       "stop": stop, "presence": presence or []}))
    care._tasks, care._others = tasks, others
    return bc, care, bridge, charger


def _run_tasks(care):
    while care._tasks:
        asyncio.run(care._tasks.pop(0))


def _published(bc):
    return [c.args[2] for c in bc.mqtt.async_publish.call_args_list]


def _report(care, bridge, battery):
    bridge._telemetry["kitchen"]["battery"] = battery
    care._last_report["kitchen"] = time.monotonic()
    asyncio.run(care.async_evaluate("kitchen"))
    return care.status("kitchen")


def test_hysteresis():
    _, care, bridge, charger = _care()
    assert _report(care, bridge, 85)["state"] == "resting" and charger["state"] == "off"
    assert _report(care, bridge, 60)["state"] == "resting"          # holds between the levels
    assert _report(care, bridge, 35)["state"] == "charging" and charger["state"] == "on"
    assert _report(care, bridge, 60)["state"] == "charging"         # keeps charging up to stop
    assert _report(care, bridge, 80)["state"] == "resting"


def test_fail_safe_charges_when_reports_stop():
    bc, care, bridge, charger = _care()
    _report(care, bridge, 90)
    assert charger["state"] == "off"
    care._last_report["kitchen"] = time.monotonic() - bc.STALE_AFTER - 60
    care._started -= 3600  # past the startup grace period
    asyncio.run(care.async_evaluate("kitchen"))
    assert charger["state"] == "on"
    assert "charging to be safe" in care.status("kitchen")["reason"]


def _due(bc, care):
    """Make a battery reading due (long enough ago that the battery may have
    reached either level) and leave the startup grace period."""
    care._last_report["kitchen"] = time.monotonic() - 3 * 3600
    care._started -= bc.STARTUP_GRACE + 1


def _settle(bc, care):
    """The charger has been on long enough to judge the panel."""
    care._charger_since["kitchen"] = time.monotonic() - bc.CHARGE_SETTLE


def test_reachable_panel_is_asked_over_mqtt_only():
    bc, care, bridge, charger = _care()
    _report(care, bridge, 60)
    charger["state"], charger["calls"] = "off", []
    care.note_link("kitchen", "sleeping")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    assert _published(bc)[-1] == '{"action": "report"}'
    assert charger["calls"] == [] and care._pending["kitchen"]["kind"] == "report"


def test_unanswered_report_wakes_with_charger_then_restores_and_sleeps():
    bc, care, bridge, charger = _care()
    _report(care, bridge, 60)
    charger["state"], charger["calls"] = "off", []
    care.note_link("kitchen", "sleeping")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    care._pending["kitchen"]["since"] -= bc.REPORT_TIMEOUT
    asyncio.run(care._tick_device("kitchen"))
    assert charger["state"] == "on" and care.status("kitchen")["state"] == "checking"
    # the panel wakes up on power and reports: charger back off, screen back to sleep
    bridge._telemetry["kitchen"]["battery"] = 61
    care.note_report("kitchen")
    _run_tasks(care)
    assert charger["state"] == "off"
    assert '{"action": "sleep"}' in _published(bc)
    assert care.diagnostics("kitchen")["last_charger_wake_result"] == "answered"


def test_unreachable_panel_is_woken_but_rate_limited():
    bc, care, bridge, charger = _care()
    _report(care, bridge, 60)
    charger["state"], charger["calls"] = "on", []
    care.note_link("kitchen", "offline")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    assert charger["calls"] == ["turn_off", "turn_on"]   # power cycled: connecting it wakes the iPad
    care.note_report("kitchen")
    _run_tasks(care)
    charger["calls"] = []
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    assert charger["calls"] == []                          # next automatic wake not due yet


def test_no_answer_keeps_charging():
    bc, care, bridge, charger = _care()
    _report(care, bridge, 60)
    charger["state"] = "off"
    care.note_link("kitchen", "offline")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    care._pending["kitchen"]["since"] -= bc.WAKE_TIMEOUT
    asyncio.run(care._tick_device("kitchen"))
    assert charger["state"] == "on"
    assert "didn't answer" in care.status("kitchen")["reason"]


def test_reporting_again_after_no_answer_ends_the_fail_safe():
    bc, care, bridge, charger = _care()
    care._last_wake_result["kitchen"] = "no answer"
    bridge._telemetry["kitchen"]["battery"] = 85
    care.note_report("kitchen")
    _run_tasks(care)
    assert care._last_wake_result["kitchen"] == "answered later"
    assert charger["state"] == "off"


def test_presence_pauses_battery_care():
    bc, care, bridge, charger = _care(presence=["person.a", "person.b"])
    care._others.update({"person.a": FakeState("not_home"), "person.b": FakeState("work")})
    charger["state"], charger["calls"] = "off", []
    care.note_link("kitchen", "offline")
    _due(bc, care)
    bridge._telemetry["kitchen"]["battery"] = 20
    asyncio.run(care._tick_device("kitchen"))
    assert care.status("kitchen")["state"] == "away"
    assert charger["calls"] == [] and not bc.mqtt.async_publish.called
    care._others["person.b"] = FakeState("home")
    _report(care, bridge, 20)
    assert charger["state"] == "on"


def test_unavailable_trackers_do_not_pause():
    _, care, *_ = _care(presence=["person.a"])
    care._others["person.a"] = FakeState("unavailable")
    assert care.someone_home(care.settings("kitchen"))


def test_waits_for_first_report_during_grace():
    _, care, bridge, charger = _care()
    charger["state"] = "off"
    asyncio.run(care.async_evaluate("kitchen"))
    assert charger["state"] == "off"


def test_levels_are_clamped():
    bc, *_ = _care()
    assert bc.clamp_levels(75, 70) == (60, 70)
    assert bc.clamp_levels(5, 200) == (10, 100)
    assert bc.clamp_levels("x", None) == (35, 80)


def _not_charging(bc, care, bridge, battery=50):
    bc.POWER_GAP = 0
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = False
    _settle(bc, care)
    return _report(care, bridge, battery)


def test_a_charger_the_panel_refuses_is_replugged_at_most_hourly():
    bc, care, bridge, charger = _care()
    st = _not_charging(bc, care, bridge)
    assert "not charging" in st["warning"]
    _run_tasks(care)
    assert charger["calls"][-2:] == ["turn_off", "turn_on"] and charger["state"] == "on"
    calls = len(charger["calls"])
    _settle(bc, care)
    _report(care, bridge, 50)                  # still not charging, but re-plugged a moment ago
    _run_tasks(care)
    assert len(charger["calls"]) == calls


def test_replugging_gives_up_and_a_gaining_panel_resets_it():
    bc, care, bridge, charger = _care()
    charger["calls"] = []
    _not_charging(bc, care, bridge)
    _run_tasks(care)
    for _ in range(bc.REPLUG_TRIES - 1):
        care._last_replug.pop("kitchen", None)
        _settle(bc, care)
        _report(care, bridge, 50)
        _run_tasks(care)
    assert charger["calls"].count("turn_off") == bc.REPLUG_TRIES == care._replug_tries["kitchen"]
    care._last_replug.pop("kitchen", None)
    _settle(bc, care)
    st = _report(care, bridge, 50)
    _run_tasks(care)
    assert charger["calls"].count("turn_off") == bc.REPLUG_TRIES and "10 W" in st["warning"]   # gave up
    bridge._telemetry["kitchen"]["charging"] = True
    _report(care, bridge, 55)                  # gaining again
    assert "kitchen" not in care._replug_tries


def test_the_lift_after_power_on_does_not_reset_the_replug_tries():
    # Dead panel on a charger it refuses: each re-plug boots it and it reads
    # 5 % (or 10) for a few minutes, still "not charging", then 0 again. That
    # re-plugged it every hour forever; now it gives up after REPLUG_TRIES.
    bc, care, bridge, charger = _care()
    charger["calls"] = []
    _not_charging(bc, care, bridge, battery=0)
    _run_tasks(care)
    for _ in range(bc.REPLUG_TRIES + 2):
        care._last_replug["kitchen"] -= bc.REPLUG_EVERY
        _report(care, bridge, 5)                   # just after power on
        _settle(bc, care)
        _report(care, bridge, 5)
        _report(care, bridge, 0)
        _run_tasks(care)
    assert charger["calls"].count("turn_off") == bc.REPLUG_TRIES
    assert "10 W" in care.status("kitchen")["warning"]


def test_a_panel_read_only_through_charger_wakes_resets_its_replug_tries():
    # Each reading follows a charger wake, which restarts the settle time: a
    # higher reading than at the re-plug still shows the charger works.
    bc, care, bridge, charger = _care()
    _not_charging(bc, care, bridge, battery=40)
    _run_tasks(care)
    assert care._replug_tries["kitchen"] == 1
    bridge._telemetry["kitchen"]["charging"] = True
    care.note_link("kitchen", "offline")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))
    assert charger["calls"][-2:] == ["turn_off", "turn_on"]          # woken with the charger
    bridge._telemetry["kitchen"]["battery"] = 55
    care.note_report("kitchen")
    _run_tasks(care)
    assert "kitchen" not in care._replug_tries


def test_falling_is_seen_across_charger_wakes():
    bc, care, bridge, charger = _care()
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = True
    _settle(bc, care)
    assert "warning" not in _report(care, bridge, 60)
    care.note_link("kitchen", "offline")
    _due(bc, care)
    asyncio.run(care._tick_device("kitchen"))                         # power-cycled to wake it
    bridge._telemetry["kitchen"]["battery"] = 50
    care.note_report("kitchen")
    _run_tasks(care)
    _settle(bc, care)
    assert "fell from 60% to 50%" in _report(care, bridge, 50)["warning"]
    _run_tasks(care)
    assert charger["calls"][-2:] == ["turn_off", "turn_on"] and care._replug_tries["kitchen"] == 1


def test_a_pause_forgets_the_charge_history():
    # Disabled while charging at 70 %, used on battery, enabled again at 40 %:
    # not a battery that "fell while charging".
    bc, care, bridge, charger = _care()
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = True
    _settle(bc, care)
    _report(care, bridge, 70)
    asyncio.run(care.async_update_settings("kitchen", {"enabled": False}))
    _report(care, bridge, 40)
    asyncio.run(care.async_update_settings("kitchen", {"enabled": True}))
    _settle(bc, care)
    assert "warning" not in _report(care, bridge, 40)


def test_an_unavailable_charger_blip_keeps_the_history():
    bc, care, bridge, charger = _care()
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = True
    _settle(bc, care)
    _report(care, bridge, 50)
    charger["state"] = "unavailable"
    _report(care, bridge, 45)
    charger["state"] = "on"
    assert "fell from 50% to 40%" in _report(care, bridge, 40)["warning"]
    _run_tasks(care)
    assert charger["calls"][-2:] == ["turn_off", "turn_on"] and care._replug_tries["kitchen"] == 1


def test_charger_just_switched_on_is_not_replugged():
    # At the start level the panel still says "not charging" from before: that
    # is no reason to cut the power again right away.
    bc, care, bridge, charger = _care()
    _report(care, bridge, 60)
    charger["state"], charger["calls"] = "off", []
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = False
    st = _report(care, bridge, 35)
    _run_tasks(care)
    assert charger["calls"] == ["turn_on"] and "warning" not in st
    _settle(bc, care)
    assert "not charging" in _report(care, bridge, 35)["warning"]   # still not charging once settled
    _run_tasks(care)
    assert charger["calls"][-2:] == ["turn_off", "turn_on"]


def test_battery_falling_while_charging_is_replugged():
    # The iPad says "charging" but the screen draws more than the charger gives.
    bc, care, bridge, charger = _care()
    care._started -= bc.STARTUP_GRACE
    bridge._telemetry["kitchen"]["charging"] = True
    _settle(bc, care)
    assert "warning" not in _report(care, bridge, 35)
    assert "warning" not in _report(care, bridge, 30)
    st = _report(care, bridge, 25)
    assert "fell from 35% to 25%" in st["warning"]
    _run_tasks(care)
    assert charger["calls"][-2:] == ["turn_off", "turn_on"] and care._replug_tries["kitchen"] == 1
    _settle(bc, care)
    assert "warning" not in _report(care, bridge, 25)               # judged afresh after the re-plug


def test_no_charger_wake_before_a_level_can_have_been_reached():
    # Charging from 10 % with the panel offline: power-cycling it every 30 min
    # only lights the screen and costs charge time.
    bc, care, bridge, charger = _care()
    _report(care, bridge, 10)
    charger["calls"] = []
    care.note_link("kitchen", "offline")
    care._started -= bc.STARTUP_GRACE + 1
    care._last_report["kitchen"] = time.monotonic() - 3600
    asyncio.run(care._tick_device("kitchen"))
    assert charger["calls"] == []
    care._last_report["kitchen"] = time.monotonic() - (80 - 10) * 3600 / bc.FASTEST_CHANGE
    asyncio.run(care._tick_device("kitchen"))
    assert charger["calls"] == ["turn_off", "turn_on"]
