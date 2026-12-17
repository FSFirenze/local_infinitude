import struct
from pathlib import Path

import pytest

from local_infinitude import registers as R
from local_infinitude.config import Config
from local_infinitude.frame import READ, REPLY, FrameExtractor, build_frame, crc16, read_payload

FIX = Path(__file__).parent / "fixtures" / "golden_writes.txt"


# ---- frames ---------------------------------------------------------------

def test_crc_matches_known_frame():
    raw = build_frame(0x20, 0x93, READ, read_payload(0x3B03))
    assert raw[:8] == bytes([0x20, 1, 0x93, 1, 3, 0, 0, 0x0B])
    assert crc16(raw[:-2]) == raw[-2] | raw[-1] << 8
    assert crc16(b"123456789") == 0xBB3D          # CRC-16/ARC check value


def test_extractor_split_chunks_garbage_and_two_frames():
    a = build_frame(0x92, 0x20, READ, read_payload(0x0104))
    b = build_frame(0x20, 0x40, REPLY, read_payload(0x0316) + bytes(range(14)))
    stream = b"\xff\x00\x13" + a + b"\x55" + b
    ext = FrameExtractor()
    got = []
    for i in range(0, len(stream), 5):                   # arrives in 5-byte dribbles
        got += ext.feed(stream[i:i + 5])
    assert [f.raw for f in got] == [a, b]
    assert got[1].reg == 0x0316 and got[1].data == bytes(range(14))


def test_extractor_drops_bad_crc_and_recovers():
    good = build_frame(0x20, 0x93, READ, read_payload(0x3B02))
    bad = bytearray(good)
    bad[-1] ^= 0xFF
    ext = FrameExtractor()
    assert [f.raw for f in ext.feed(bytes(bad) + good)] == [good]
    assert ext.crc_errors >= 1


# ---- config ---------------------------------------------------------------

def test_config_from_compose_style_env():
    cfg = Config.from_env({"SERIAL_TTY": "/dev/ttyRS485", "POLL_THERMOSTAT": "3",
                           "EMULATE_SAM": "1", "MQTT_BROKER": "192.168.1.100:1883",
                           "MQTT_TOPIC": "infinitude/", "APP_SECRET": "x", "PASS_REQS": "300",
                           "SAM_ADDRESS": "0x92"})
    assert cfg.poll_thermostat == 3 and cfg.emulate_sam and cfg.sam_address == 0x92
    assert cfg.mqtt_host_port == ("192.168.1.100", 1883) and cfg.mqtt_topic == "infinitude"
    assert cfg._ignored == ["APP_SECRET", "PASS_REQS"]


@pytest.mark.parametrize("env", [{"POLL_THERMOSTAT": "0.1"}, {"ZONES": "9"},
                                 {"SAM_UNKNOWN_READ": "loud"}, {"MQTT_INSTANCE_ID": "a b"}])
def test_config_rejects_bad_values(env):
    with pytest.raises(ValueError):
        Config.from_env(env)


# ---- write builders vs Infinitude's own Perl output -----------------------

def _golden():
    g = {}
    for line in FIX.read_text().splitlines():
        if line and not line.startswith("#"):
            k, v = line.split()
            g[k] = bytes.fromhex(v)
    return g


@pytest.mark.parametrize("name,changes", [
    ("heat70", dict(heat=70)), ("both68_80", dict(heat=68, cool=80)), ("cool75z1", dict(cool=75)),
    ("fan_high", dict(fan=3)), ("fan_low", dict(fan=1)), ("hold_perm", dict(hold="permanent")),
    ("hold_off", dict(hold="cancel")), ("hold_60", dict(hold=60)), ("hold_100", dict(hold=100)),
    ("hold_5", dict(hold=5)),
])
def test_zone_writes_match_infinitude(name, changes):
    g = _golden()
    payload, _ = R.build_zone_write(g["BASE03"], 1, **changes)
    assert payload == g[name]


@pytest.mark.parametrize("name,mode", [("mode_heat", R.MODE_HEAT), ("mode_cool", R.MODE_COOL),
                                       ("mode_auto", R.MODE_AUTO), ("mode_off", R.MODE_OFF)])
def test_mode_write_matches_infinitude(name, mode):
    g = _golden()
    notify, write = R.build_mode_writes(g["BASE02"], g["BASE03"], mode)
    assert write == g[name]
    assert notify[:6] == bytes([0, 0x3B, 0x03, 0, 0, 0x10]) and len(notify) == 153


def test_non_hold_write_zeroes_echoed_timers_but_hold_write_keeps_them():
    base = bytearray(_golden()["BASE03"])
    struct.pack_into(">H", base, 38, 644)                # a running timer echoed in the image
    p, _ = R.build_zone_write(bytes(base), 1, heat=70)
    assert p[3 + 38:3 + 54] == bytes(16)
    p, _ = R.build_zone_write(bytes(base), 2, hold="permanent")
    assert struct.unpack_from(">H", p, 3 + 38)[0] == 644


def test_write_refusals():
    base = _golden()["BASE03"]
    with pytest.raises(ValueError):
        R.build_zone_write(base, 1)                       # nothing to write
    with pytest.raises(ValueError):
        R.build_zone_write(base[:100], 1, heat=70)
    with pytest.raises(ValueError):
        R.build_mode_writes(_golden()["BASE02"], base, R.MODE_HEATPUMP)   # experimental, refused


# ---- decoders, using values captured on a real system ---------------------

def test_decode_idu_from_real_capture():
    # 0316 reply data captured at idle: "00 00 00 00 00 00 02 00 01 5a 01 00 03 6b"
    d = bytes.fromhex("0000000000000200015a0100036b")
    assert R.decode_equipment("idu", 0x0316, d) == {
        "idu_furnace_stage": 0, "idu_airflow_cfm": 0, "_idu_cooling": False}
    running = bytes([2, 0, 0, 0, 0x03, 0x20]) + bytes(8)        # stage 2, 800 cfm
    out = R.decode_equipment("idu", 0x0316, running)
    assert out["idu_furnace_stage"] == 2 and out["idu_airflow_cfm"] == 800
    assert R.decode_equipment("idu", 0x0316, bytes([0, 0, 2, 0, 0, 0] + [0] * 8))["_idu_cooling"]


def test_decode_odu_0302_and_friends():
    d = (struct.pack(">Hh", 0x0111, 862) + struct.pack(">Hh", 0x0112, 857)
         + struct.pack(">Hh", 0x0130, 860) + struct.pack(">Hh", 0x014A, 0)
         + struct.pack(">Hh", 0x0120, 1120) + struct.pack(">Hh", 0x0145, 1467))
    out = R.decode_equipment("odu", 0x0302, d)
    assert out["odu_outdoor_temp_f"] == 53.875 and out["odu_coil_temp_f"] == 53.5625
    assert out["odu_suction_temp_f"] == 53.75 and out["odu_discharge_temp_f"] == 91.6875
    assert out["odu_subcooling_degf_int"] == 0.0
    assert R.decode_equipment("odu", 0x0303, bytes([1, 0x30]) + struct.pack(">H", 1664)) == {
        "odu_suction_pressure_psi": 104.0}
    assert R.decode_equipment("odu", 0x0604, struct.pack(">HH", 1500, 1480)) == {
        "odu_compressor_target_rpm": 1500, "odu_compressor_speed_rpm": 1480}
    assert R.decode_equipment("odu", 0x0608, bytes(5) + struct.pack(">H", 520)) == {
        "odu_compressor_frequency_hz": 52.0}
    assert R.decode_equipment("odu", 0x060E, bytes([3]) + bytes(124)) == {"odu_compressor_stage": 3}
    f = bytes(1) + struct.pack(">ffffff", 7.5, 13.8, 14.0, 15.8, -5, 0.039)
    out = R.decode_equipment("odu", 0x061F, f)
    assert out["odu_superheat_actual_f"] == 13.8 and out["odu_subcooling_actual_f"] == 15.8
    assert R.decode_equipment("odu", 0x0302, bytes(24)) == {}           # all-zero reply: no data


def test_parse_state_and_zones():
    g = _golden()
    s = R.parse_state(g["BASE02"])
    assert s["mode"] == R.MODE_OFF and s["metric"] is False and len(s["temperature"]) == 8
    z = R.parse_zones(g["BASE03"])
    assert z["heat"][0] == 68 and z["cool"][0] == 76 and z["names"][0] == "Zone 1"
    assert R.parse_state(g["BASE02"], from_write=True).get("metric") is None
    assert R.parse_state(b"short") is None and R.parse_zones(b"short") is None


def test_back_to_back_chunks_do_not_count_false_crc_errors():
    """The tail of an already-parsed frame must not be glued onto the next chunk: it used to
    look like a header and produce phantom CRC errors (seen on the simulated bus)."""
    a = build_frame(0x93, 0x52, 0x15, bytes([0, 0x3E, 0x01, 0x04]))   # tail ...00 00 15 00 3e 01 04 01 cd
    b = build_frame(0x93, 0x52, 0x15, bytes([0, 0x3E, 0x02, 0x04]))
    c = build_frame(0x93, 0x20, 0x06, bytes([0, 0x3B, 0x03]) + bytes(150))
    ex = FrameExtractor()
    got = [f for fr in (a, b, a, c, b) for f in ex.feed(fr)]
    assert len(got) == 5 and ex.crc_errors == 0


def test_hold_and_mode_writes_do_not_echo_timed_hold_bit():
    from local_infinitude import registers as R
    base = bytearray(R.ZONES_SIZE); base[37] = 1; base[38:40] = (1, 0xA6)
    for hold in ("cancel", "permanent"):
        payload, _ = R.build_zone_write(bytes(base), 1, hold=hold)
        assert payload[3 + 37] == 0
    z = R.build_mode_writes(bytes(R.STATE_SIZE), bytes(base), R.MODE_AUTO)[0]
    assert z[3 + 37] == 0
