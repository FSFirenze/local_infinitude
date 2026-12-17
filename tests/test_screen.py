import asyncio

from local_infinitude.screen import RingHandler, describe_write, render
from local_infinitude import registers as R

from .helpers import stack, wait_for


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


def test_screen_shows_values_ages_and_last_writes():
    async def go():
        async with stack() as (sim, bus, ctl):
            await wait_for(lambda: "odu_superheat_actual_f" in ctl.equip and ctl.zonestate and ctl.sysstate)
            text = "\n".join(render(ctl, bus, log_lines=["12:00:00 I x: hello"]))
            for name in ("odu_outdoor_temp_f", "odu_subcooling_actual_f", "zone1_current_temp",
                         "zone1_target_temp_low", "zone1_target_temp_high", "idu_furnace_stage"):
                assert name in text
            row = next(l for l in text.splitlines() if l.startswith("zone1_target_temp_high"))
            assert "Thermostat 3B03" in row and " 20 " in row and "78" in row and row.rstrip().endswith("s")
            row = next(l for l in text.splitlines() if l.startswith("odu_superheat_actual_f"))
            assert "13.8" in row and "5-8" in row
            assert "(none yet)" in text and "hello" in text
            await ctl.set_temp_high(1, 81)
            text = "\n".join(render(ctl, bus))
            w = next(l for l in text.splitlines() if l.startswith("3B03 x1"))
            assert "ok" in w and "zone1" in w and "high=81" in w
            assert all(len(l) <= 100 for l in render(ctl, bus, width=100))
    run(go())


def test_never_polled_rows_and_ring_handler():
    async def go():
        async with stack(emulate_sam=False, poll_thermostat=0, poll_equipment=0) as (sim, bus, ctl):
            text = "\n".join(render(ctl, bus))
            assert "never" in text and "zone1_current_temp" in text
    run(go())
    import logging
    h = RingHandler(size=2)
    lg = logging.getLogger("t_ring"); lg.addHandler(h); lg.setLevel(logging.INFO)
    for i in range(3):
        lg.info("line %d", i)
    assert len(h.lines) == 2 and h.lines[-1].endswith("line 2")


def test_describe_write():
    pl = bytes([0, 0x3B, 0x03, 0, 0, 0x0C]) + bytes(150 - 3)
    assert "flags=0x0C" in describe_write(R.R_ZONES, pl)


def test_floats_always_show_a_decimal():
    from local_infinitude.screen import _fmt
    assert [_fmt(x) for x in (14.0, 53.5, 68.81, 191.0, 0.0, 13.8, -5.25)] == \
        ["14.0", "53.5", "68.81", "191.0", "0.0", "13.8", "-5.25"]
    assert _fmt(1800) == "1800" and _fmt(None) == "-" and _fmt("heat") == "heat"
