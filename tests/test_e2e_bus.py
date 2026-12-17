"""End-to-end: real Bus + Controller talking to a simulated thermostat over TCP."""

import asyncio
import time

import pytest

from local_infinitude.controller import CommandError

from .helpers import stack, wait_for
from .sim import SimThermostat


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def snap(ctl):
    return ctl.snapshot()


def test_polling_populates_every_value():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "sensor/odu_superheat_actual_f" in snap(ctl)
                           and "sensor/idu_airflow_cfm" in snap(ctl)
                           and "zone/1/preset" in snap(ctl))
            s = snap(ctl)
            assert s["zone/1/current_temp"] == "70" and s["zone/1/humidity"] == "45"
            assert s["zone/1/temp_low"] == "70" and s["zone/1/temp_high"] == "78"
            assert s["zone/1/mode"] == "heat_cool" and s["zone/1/fan"] == "auto"
            assert s["zone/1/preset"] == "schedule" and s["zone/1/temp"] == "None"
            assert s["sensor/outdoor_temp"] == "54"
            assert float(s["sensor/odu_outdoor_temp_f"]) == pytest.approx(53.875, abs=0.01)
            assert float(s["sensor/odu_discharge_temp_f"]) == pytest.approx(91.6875, abs=0.01)
            assert float(s["sensor/odu_suction_pressure_psi"]) == 120
            assert float(s["sensor/odu_superheat_actual_f"]) == 13.8
            assert float(s["sensor/odu_subcooling_actual_f"]) == 15.8
            assert s["sensor/idu_furnace_stage"] == "0" and s["zone/1/action"] == "idle"
            assert ctl.idu_addr == 0x40 and ctl.odu_addr == 0x52   # found by probing / learning
    run(go())


def test_setpoint_write_is_fast_acked_and_shown_immediately():
    async def go():
        async with stack(SimThermostat(adopt_delay=0.5)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_high" in snap(ctl))
            t0 = time.monotonic()
            await ctl.set_temp_high(1, 81)
            took = time.monotonic() - t0
            assert took < 0.25, f"write+ack took {took:.3f}s"
            assert snap(ctl)["zone/1/temp_high"] == "81"        # optimistic, thermostat not adopted yet
            assert sim.cool[0] == 78
            reg, flags, _ = sim.writes[-1]
            assert (reg, flags) == (0x3B03, 0x08)
            await wait_for(lambda: sim.cool[0] == 81)
            await asyncio.sleep(0.8)                            # polled value now agrees
            assert snap(ctl)["zone/1/temp_high"] == "81" and not ctl.pending
    run(go())


def test_commanded_value_reverts_if_thermostat_never_adopts():
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None                       # thermostat ignores the write
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            await ctl.set_temp_low(1, 66)
            assert snap(ctl)["zone/1/temp_low"] == "66"
            await wait_for(lambda: snap(ctl)["zone/1/temp_low"] == "70", timeout=10)
    run(go())


def test_fan_and_hold_presets():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/preset" in snap(ctl))
            await ctl.set_fan(1, "high")
            await wait_for(lambda: sim.fan[0] == 3)
            await ctl.set_preset(1, "hold")
            await wait_for(lambda: sim.holding & 1)
            await wait_for(lambda: snap(ctl)["zone/1/preset"] == "hold")
            ctl.set_hold_minutes(1, 90)
            await ctl.set_preset(1, "hold_until")
            await wait_for(lambda: sim.timed & 1 and sim.hold_minutes[0] == 90)
            await wait_for(lambda: snap(ctl)["zone/1/preset"] == "hold_until")
            assert not sim.holding & 1
            await wait_for(lambda: snap(ctl)["zone/1/hold_remaining"] == "90")
            await ctl.set_preset(1, "schedule")
            await wait_for(lambda: sim.holding == 0 and sim.timed == 0)
            await wait_for(lambda: snap(ctl)["zone/1/preset"] == "schedule")
    run(go())


def test_activity_preset_copies_comfort_row_and_is_detected_back():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: 1 in ctl.comfort and "zone/1/preset" in snap(ctl))
            await ctl.set_preset(1, "away")                     # row: heat 62, cool 82, fan auto
            await wait_for(lambda: sim.heat[0] == 62 and sim.cool[0] == 82 and sim.holding & 1)
            await wait_for(lambda: snap(ctl)["zone/1/preset"] == "away")
            await ctl.set_preset(1, "sleep")                    # row: 66 / 78, fan low
            await wait_for(lambda: sim.fan[0] == 1 and sim.heat[0] == 66)
            await wait_for(lambda: snap(ctl)["zone/1/preset"] == "sleep")
    run(go())


def test_mode_change_sends_notify_then_state_write():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("cool")
            assert [(r, f) for r, f, _ in sim.writes] == [(0x3B03, 0x10), (0x3B02, 0x10)]
            assert snap(ctl)["zone/1/mode"] == "cool"
            await wait_for(lambda: sim.mode == 1)
            await asyncio.sleep(0.8)
            assert snap(ctl)["zone/1/mode"] == "cool"
            assert snap(ctl)["zone/1/temp"] == "78"             # single setpoint = cool setpoint
            await ctl.set_temp(1, 79)
            await wait_for(lambda: sim.cool[0] == 79)
            with pytest.raises(CommandError):
                await ctl.set_mode("fan_only")
    run(go())


def test_lost_ack_is_retried():
    async def go():
        async with stack(SimThermostat(drop_acks=1)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            await ctl.set_temp_low(1, 68)
            assert len([w for w in sim.writes if w[0] == 0x3B03]) == 2
            await wait_for(lambda: sim.heat[0] == 68)
    run(go())


def test_no_ack_at_all_reports_failure_and_changes_nothing():
    async def go():
        async with stack(SimThermostat(drop_acks=99)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            with pytest.raises(CommandError):
                await ctl.set_temp_low(1, 68)
            assert snap(ctl)["zone/1/temp_low"] == "70"
    run(go())


def test_read_only_mode_refuses_writes_and_does_not_answer_as_sam():
    async def go():
        async with stack(SimThermostat(chatter=0.1), emulate_sam=False) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_high" in snap(ctl))
            with pytest.raises(CommandError, match="read-only"):
                await ctl.set_temp_high(1, 80)
            await asyncio.sleep(0.5)
            assert sim.writes == [] and sim.sam_replies == []
    run(go())


def test_adapter_echo_is_ignored():
    async def go():
        async with stack(SimThermostat(echo=True)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_high" in snap(ctl))
            await ctl.set_temp_high(1, 80)
            await wait_for(lambda: sim.cool[0] == 80)
            assert bus.stats["echo"] > 0
            assert snap(ctl)["zone/1/current_temp"] == "70"
    run(go())


def test_sam_emulation_answers_the_thermostat():
    async def go():
        async with stack(SimThermostat(chatter=0.1)) as (sim, bus, ctl):
            await wait_for(lambda: len(sim.sam_replies) >= 4, timeout=5)
            by_reg = {f.reg for f in sim.sam_replies}
            assert {0x0104, 0x030D, 0x3B0E} <= by_reg           # info, status, activity-write ack
            assert 0x1234 not in by_reg                         # unknown register: silence
            info = next(f for f in sim.sam_replies if f.reg == 0x0104)
            assert info.src == 0x92 and len(info.data) == 120 and b"SYSTEM ACCESS MODULE" in info.data
            assert ctl.sam.reads_served >= 2
            # the broadcast 3B02 / unsolicited IDU reply were also ingested passively
            assert ctl.idu_addr == 0x40
    run(go())


def test_unknown_sam_read_exception_mode():
    async def go():
        async with stack(SimThermostat(chatter=0.1), sam_unknown_read="exception") as (sim, bus, ctl):
            await wait_for(lambda: any(f.func == 0x15 for f in sim.sam_replies), timeout=5)
    run(go())


def test_celsius_bus():
    async def go():
        async with stack(SimThermostat(metric=True)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            assert ctl.unit == "C" and ctl.temp_limits == (5, 37)
            await ctl.set_temp_high(1, 500)                     # clamped to the unit's limit
            await wait_for(lambda: sim.cool[0] == 37)
    run(go())


def test_hvac_action_from_equipment():
    async def go():
        sim = SimThermostat()
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: snap(ctl).get("zone/1/action") == "idle")
            sim.furnace_stage = 2
            await wait_for(lambda: snap(ctl).get("zone/1/action") == "heating")
            sim.furnace_stage, sim.cooling_flag = 0, 2
            await wait_for(lambda: snap(ctl).get("zone/1/action") == "cooling")
            sim.cooling_flag, sim.comp_rpm = 0, 1800
            await wait_for(lambda: snap(ctl).get("zone/1/action") == "heating")   # heat pump
            sim.comp_rpm, sim.blower_rpm = 0, 900
            await wait_for(lambda: snap(ctl).get("zone/1/action") == "fan")
    run(go())


def test_auto_mode_is_not_flipped_by_running_direction():
    """While a stage runs the nibble shows heat/cool, not auto; heat_cool must hold."""
    async def go():
        sim = SimThermostat()
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: snap(ctl).get("zone/1/mode") == "heat_cool")
            sim.mode, sim.stage = 0, 1
            await asyncio.sleep(1.0)
            assert snap(ctl)["zone/1/mode"] == "heat_cool"
            sim.mode, sim.stage = 1, 0                            # idle again, genuinely cool
            await wait_for(lambda: snap(ctl).get("zone/1/mode") == "cool")
    run(go())


def test_reconnects_after_bus_loss():
    async def go():
        sim = SimThermostat()
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: bus.connected and "zone/1/temp_low" in snap(ctl))
            for w in list(sim._writers):
                w.close()
            await wait_for(lambda: not bus.connected, timeout=3)
            await wait_for(lambda: bus.connected, timeout=6)
            await ctl.set_temp_low(1, 69)
            await wait_for(lambda: sim.heat[0] == 69)
    run(go())


def test_two_stage_registers_are_not_polled_but_still_decoded_if_seen():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "odu_superheat_actual_f" in ctl.equip)
            await asyncio.sleep(1.5)
            assert 0x3E01 not in sim.reads and 0x3E02 not in sim.reads
            assert 0x061F in sim.reads
    run(go())


def test_unadopted_zone_write_is_reported(caplog):
    import logging
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None                       # ACKs but never applies
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            await ctl.set_temp_low(1, 66)
            await wait_for(lambda: any("NOT adopted" in r.message for r in caplog.records), timeout=10)
    with caplog.at_level(logging.WARNING):
        run(go())
    assert any("zone 1 heat" in r.message and "66" in r.message for r in caplog.records)


def test_unadopted_mode_change_is_reported(caplog, monkeypatch):
    import logging
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_PENDING_S", 0.6)
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.2)
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("cool")
            await wait_for(lambda: any("system mode" in r.message and "NOT adopted" in r.message
                                       for r in caplog.records), timeout=8)
            assert snap(ctl)["zone/1/mode"] == "heat_cool"      # falls back to what the thermostat says
    with caplog.at_level(logging.WARNING):
        run(go())


def test_write_debug_logging_shows_frames(caplog):
    import logging
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            await ctl.set_temp_low(1, 66)
    with caplog.at_level(logging.DEBUG, logger="local_infinitude.bus"):
        run(go())
    assert any("TX write 20 3B03" in r.message for r in caplog.records)
    assert any("write 3B03 result: ok" in r.message for r in caplog.records)


def test_sam_serves_the_commanded_mode_during_the_pending_window(monkeypatch):
    """The thermostat may read 3B02 back from the SAM after a mode write: it must see the new mode,
    even though our own polls keep returning the old one from a thermostat that has not adopted it."""
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_PENDING_S", 1.5)
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.2)
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None                       # never adopts
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            assert ctl.sam.regs[0x3B02][22] & 0x0F == 2         # thermostat's AUTO
            await ctl.set_mode("cool")
            assert ctl.sam.regs[0x3B02][22] & 0x0F == 1         # served immediately
            await asyncio.sleep(0.9)                            # several polls later, still in window
            assert ctl.sam.regs[0x3B02][22] & 0x0F == 1
            await wait_for(lambda: ctl.sam.regs[0x3B02][22] & 0x0F == 2, timeout=4)   # window over
    run(go())


def test_failed_mode_write_restores_state():
    async def go():
        async with stack(SimThermostat(drop_acks=99)) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            with pytest.raises(CommandError):
                await ctl.set_mode("cool")
            assert snap(ctl)["zone/1/mode"] == "heat_cool"
            assert ctl.sam.regs[0x3B02][22] & 0x0F == 2
    run(go())


def test_sam_mirror_mode_can_be_switched_off(monkeypatch):
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_PENDING_S", 1.5)
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.2)
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None
        async with stack(sim, sam_mirror_mode=False) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("cool")
            await asyncio.sleep(0.6)
            assert ctl.sam.regs[0x3B02][22] & 0x0F == 2         # old behaviour: thermostat's value
    run(go())


def test_frame_sniffer_logs_writes_and_changes_only(caplog):
    import logging
    async def go():
        async with stack(log_frames=True) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await asyncio.sleep(1.0)
            await ctl.set_mode("cool")
            await asyncio.sleep(0.5)
    with caplog.at_level(logging.INFO, logger="local_infinitude.bus"):
        run(go())
    lines = [r.message for r in caplog.records if r.message.startswith("FRAME")]
    assert any("WRITE 3B02" in l and "sent by us" in l for l in lines)   # our own mode write
    repeated = [l for l in lines if "REPLY 3B03" in l]
    assert 1 <= len(repeated) <= 3                        # not one per poll


def test_unadopted_mode_write_is_resent_and_adopted_the_second_time(monkeypatch):
    """Some firmware ACKs the first mode write and only applies a repeat; InfinitESP re-sends."""
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.4)
    async def go():
        sim = SimThermostat()
        orig = sim._adopt
        seen = {"n": 0}
        def adopt(reg, payload):
            if reg == 0x3B02 and payload[5] & 0x10:
                seen["n"] += 1
                if seen["n"] < 2:
                    return                              # ignore the first one
            orig(reg, payload)
        sim._adopt = adopt
        async with stack(sim) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("cool")
            await wait_for(lambda: sim.mode == 1, timeout=5)
            assert seen["n"] == 2
            await asyncio.sleep(1.0)
            assert snap(ctl)["zone/1/mode"] == "cool"
            assert [r for r, f, _ in sim.writes if r == 0x3B02] == [0x3B02, 0x3B02]   # no third send
    run(go())


def test_no_resend_when_the_first_write_is_adopted(monkeypatch):
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.3)
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("cool")
            await asyncio.sleep(1.2)
            assert len([1 for r, f, _ in sim.writes if r == 0x3B02]) == 1
    run(go())


def test_resend_can_be_disabled(monkeypatch):
    from local_infinitude import controller
    monkeypatch.setattr(controller, "MODE_RESEND_S", 0.2)
    async def go():
        sim = SimThermostat()
        sim._adopt = lambda *a, **k: None
        async with stack(sim, mode_resend=0) as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/mode" in snap(ctl))
            await ctl.set_mode("off")
            await asyncio.sleep(1.0)
            assert len([1 for r, f, _ in sim.writes if r == 0x3B02]) == 1
    run(go())


def test_sniffer_logs_the_thermostats_reads_of_the_sam(caplog):
    import logging
    async def go():
        async with stack(SimThermostat(chatter=0.1), log_frames=True) as (sim, bus, ctl):
            await asyncio.sleep(0.6)
    with caplog.at_level(logging.INFO, logger="local_infinitude.bus"):
        run(go())
    lines = [r.message for r in caplog.records if r.message.startswith("FRAME")]
    assert any("20->92 READ  0104" in l for l in lines)
    assert not any(" READ  " in l and "->40" in l for l in lines)       # no polling noise


def test_set_setpoints_is_one_bus_write():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "zone/1/temp_low" in snap(ctl))
            await ctl.set_setpoints(1, low=66, high=79)
            assert [(r, f) for r, f, _ in sim.writes] == [(0x3B03, 0x0C)]
            await wait_for(lambda: sim.heat[0] == 66 and sim.cool[0] == 79)
            await ctl.set_setpoints(1, low=65)
            assert sim.writes[-1][1] == 0x04
    run(go())
