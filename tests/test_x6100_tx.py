# SPDX-License-Identifier: GPL-3.0-or-later
"""Phase-one CI-V safety tests, with a simulated port only."""

import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from guard_helpers import CTRL, RADIO, Harness, make_config
from remoteg90ctl.civ import build_frame, read_xiegu_id_request
from remoteg90ctl.config import (
    AudioConfig,
    AudioSourceKind,
    Backend,
    ConfigError,
    PttLine,
    parse_config,
)
from remoteg90ctl.guard.core import CIV_QUERY_TIMEOUT_S, GuardCore, PortState
from remoteg90ctl.serial_port import INACTIVE
from remoteg90ctl.server.audio_service import FRAME_TX_AUDIO, HEADER
from remoteg90ctl.server.tx_audio import CODEC_RAW, FRAME_SAMPLES
from server_helpers import async_wait_for, running_system
from test_config import config_with
from test_web import OURS, ask, start_logged_in


def make_station(tmp_path: Path, **safety: object) -> Harness:
    config = make_config(
        tmp_path, ptt_line=PttLine.CIV, allow_transmit=True, lease_timeout_s=1.5, hard_limit_s=2
    )
    config = replace(
        config,
        radio=replace(config.radio, model="x6100"),
        safety=replace(
            config.safety,
            x6100_tx_ranges=((7_000_000, 7_300_000),),
            x6100_max_power_level=25,
            **safety,
        ),
    )
    harness = Harness(config)
    harness.port.radio.rf_power = 20
    harness.port.radio.data_mode = True
    harness.core.start()
    return harness


@pytest.fixture
def station(tmp_path: Path) -> Harness:
    return make_station(tmp_path)


@pytest.mark.parametrize("end", ["release", "disconnect", "shutdown", "expiry", "limit"])
def test_civ_lease_releases_without_asserting_lines(station: Harness, end: str) -> None:
    lease = station.start_tx()
    assert station.port.radio.civ_keyed
    assert all(item.state == INACTIVE for item in station.port.history)
    if end == "release":
        assert station.send("tx_release", lease=lease)["ok"]
    elif end == "disconnect":
        station.core.client_disconnected()
    elif end == "shutdown":
        station.core.shutdown(clean=True)
    else:
        station.clock.advance(1.5 if end == "expiry" else 2)
        station.core.poll()
    assert not station.port.radio.civ_keyed
    assert (station.core.lockout is not None) == (end == "limit")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("local_tx", True),
        ("vox_on", True),
        ("split", True),
        ("rf_power", 26),
        ("data_mode", False),
        ("frequency_hz", 7_299_900),
    ],
)
def test_bad_radio_state_blocks_key(station: Harness, field: str, value: object) -> None:
    setattr(station.port.radio, field, value)
    result = station.send("tx_request", source="test", frequency_hz=station.port.radio.frequency_hz)
    assert not result["ok"]
    assert build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x01") not in station.port.written


def test_local_tx_blocks_tuning_but_not_reads(station: Harness) -> None:
    station.port.radio.local_tx = True
    frame = build_frame(RADIO, CTRL, 0x06, data=b"\x03").hex()
    assert station.send("civ", frame=frame)["error"] == "tx_active"
    assert station.send("civ", frame=build_frame(RADIO, CTRL, 0x03).hex())["ok"]


def test_hardware_refuses_civ_tx_despite_opt_in(station: Harness) -> None:
    config = replace(station.config, radio=replace(station.config.radio, backend=Backend.HARDWARE))
    core = GuardCore(config, lambda: station.port)
    station.core.shutdown(clean=True)
    station.core = core
    core.start()
    assert station.tx_request()["error"] == "tx_blocked"
    assert build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x01") not in station.port.written


def test_high_swr_ends_after_two_consecutive_polls(station: Harness) -> None:
    station.start_tx()
    station.port.radio.swr_meter = 121
    station.core.poll()
    assert station.port.radio.civ_keyed
    station.clock.advance(0.25)
    station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "high_swr"


def test_local_retune_ends_lease(station: Harness) -> None:
    station.start_tx()
    station.port.radio.frequency_hz = 7_300_000
    for _ in range(3):
        station.clock.advance(0.25)
        station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "tx_interlock"


def test_missing_key_readback_refuses_lease_and_releases(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = station.port.radio.handle
    query = build_frame(RADIO, CTRL, 0x1C, data=b"\x00")

    def omit_key_status(message: bytes) -> bytes:
        if message == query and station.port.radio.civ_keyed:
            return b""
        return handle(message)

    monkeypatch.setattr(station.port.radio, "handle", omit_key_status)
    assert not station.tx_request()["ok"]
    assert not station.core.tx_active
    assert not station.port.radio.civ_keyed


def test_unconfirmed_release_retries_and_requires_unlock(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = station.start_tx()
    handle = station.port.radio.handle
    release = build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x00")

    def ignore_release(message: bytes) -> bytes:
        return b"" if message == release else handle(message)

    monkeypatch.setattr(station.port.radio, "handle", ignore_release)
    assert not station.send("tx_release", lease=lease)["ok"]
    assert station.port.radio.civ_keyed
    assert station.core.status()["tx_stuck"]
    assert not station.send("tx_unlock")["ok"]
    monkeypatch.setattr(station.port.radio, "handle", handle)
    station.clock.advance(0.11)
    station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.core.lockout is not None
    assert station.send("tx_unlock")["ok"]


def test_simulated_guard_crash_latches_ptt_until_guard_reopens(station: Harness) -> None:
    station.start_tx()
    station.port.close()  # emulate descriptor loss without guard shutdown
    assert station.port.radio.civ_keyed
    station.core = station.new_core()
    station.core.start()
    assert not station.port.radio.civ_keyed
    assert station.core.lockout is not None
    assert not station.tx_request()["ok"]


async def test_browser_ptt_needs_audio_and_keeps_other_tx_features_disabled(tmp_path: Path) -> None:
    config = make_config(
        tmp_path, ptt_line=PttLine.CIV, allow_transmit=True, lease_timeout_s=1.5, hard_limit_s=10
    )
    config = replace(
        config,
        radio=replace(config.radio, model="x6100"),
        safety=replace(
            config.safety, x6100_tx_ranges=((7_000_000, 7_300_000),), x6100_max_power_level=255
        ),
        audio=AudioConfig(AudioSourceKind.SYNTHETIC, None, tx_jitter_ms=0),
    )
    async with running_system(config) as system:
        browser = await start_logged_in(system)
        try:
            page = await browser.get("/", headers=OURS)
            assert 'data-x6100-sim-tx="on"' in await page.text()
            async with browser.ws_connect("/ws", headers=OURS) as ws:
                assert (await ask(ws, "set_mode", mode="U-D"))["ok"]
                assert (await ask(ws, "tx_request"))["error"] == "audio_unavailable"
                assert not system.harness.port.radio.civ_keyed
                assert (await ask(ws, "set_frequency", hz=7_250_000))["ok"]
                assert (await ask(ws, "tx_request", audio_ready=True))["error"] == "out_of_band"
                assert (await ask(ws, "set_frequency", hz=7_074_000))["ok"]
                audio = system.core.tx_audio
                assert audio is not None
                packet = HEADER.pack(FRAME_TX_AUDIO, CODEC_RAW, FRAME_SAMPLES, 1) + (
                    b"\x01\x02" * FRAME_SAMPLES
                )
                await ws.send_bytes(packet)
                await async_wait_for(lambda: audio.dropped > 0)
                assert audio.played == 0
                answer = await ask(ws, "tx_request", audio_ready=True)
                assert answer["ok"], answer
                assert system.harness.port.radio.civ_keyed
                assert audio.active
                await ws.send_bytes(packet)
                await async_wait_for(lambda: audio.played > 0)
                assert (await ask(ws, "atu_tune"))["error"] == "forbidden"
                assert (await ask(ws, "ft8_transmit"))["error"] == "forbidden"
            await async_wait_for(lambda: not system.harness.port.radio.civ_keyed)
            assert not audio.active
        finally:
            await browser.close()


def test_explicit_simulator_tx_config() -> None:
    data = config_with(
        radio={"model": "x6100", "ptt_line": "civ", "identity": "196100"},
        safety={
            "allow_transmit": True,
            "lease_timeout_s": 1.5,
            "hard_limit_s": 120,
            "x6100_tx_ranges": [[7_000_000, 7_200_000]],
            "x6100_max_power_level": 255,
        },
    )
    config = parse_config(data)
    assert config.safety.x6100_tx_ranges == ((7_000_000, 7_200_000),)
    data["radio"].update(backend="hardware", port="/dev/serial/by-id/example", baudrate=19200)
    with pytest.raises(ConfigError, match="allow_transmit"):
        parse_config(data)


def test_key_requires_setter_ack_even_if_readback_says_tx(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = station.port.radio.handle
    key = build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x01")

    def omit_ack(message: bytes) -> bytes:
        reply = handle(message)
        return b"" if message == key else reply

    monkeypatch.setattr(station.port.radio, "handle", omit_ack)
    assert not station.tx_request()["ok"]
    assert not station.port.radio.civ_keyed
    assert not station.core.tx_active


def test_swr_limit_is_configurable(tmp_path: Path) -> None:
    station = make_station(tmp_path, x6100_swr_limit_level=80)
    station.start_tx()
    station.port.radio.swr_meter = 80  # 2.0:1 is at the limit, not above it
    for _ in range(3):
        station.clock.advance(0.25)
        station.core.poll()
    assert station.port.radio.civ_keyed
    station.port.radio.swr_meter = 81
    station.clock.advance(0.25)
    station.core.poll()
    assert station.port.radio.civ_keyed
    station.clock.advance(0.25)
    station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "high_swr"


def test_one_high_swr_reading_between_normal_ones_keeps_the_lease(station: Harness) -> None:
    station.start_tx()
    for level in (121, 0, 121, 0):
        station.port.radio.swr_meter = level
        station.clock.advance(0.25)
        station.core.poll()
    assert station.port.radio.civ_keyed


@pytest.mark.parametrize("sub", [0x12, 0x13])
@pytest.mark.parametrize("reply", ["missing", "not_bcd"])
def test_unusable_meter_reading_ends_lease(
    station: Harness, monkeypatch: pytest.MonkeyPatch, sub: int, reply: str
) -> None:
    station.start_tx()
    handle = station.port.radio.handle
    query = build_frame(RADIO, CTRL, 0x15, data=bytes((sub,)))
    bad = build_frame(CTRL, RADIO, 0x15, data=bytes((sub, 0x0F, 0xFF)))

    def spoil_meter(message: bytes) -> bytes:
        if message != query:
            return handle(message)
        return b"" if reply == "missing" else bad

    monkeypatch.setattr(station.port.radio, "handle", spoil_meter)
    for _ in range(3):
        station.clock.advance(0.25)
        station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "tx_interlock"


@pytest.mark.parametrize("level", [47, 121])
def test_swr_limit_outside_firmware_scale_is_rejected(level: int) -> None:
    data = config_with(
        radio={"model": "x6100", "ptt_line": "civ", "identity": "196100"},
        safety={
            "allow_transmit": True,
            "lease_timeout_s": 1.5,
            "hard_limit_s": 120,
            "x6100_tx_ranges": [[7_000_000, 7_200_000]],
            "x6100_max_power_level": 255,
            "x6100_swr_limit_level": level,
        },
    )
    with pytest.raises(ConfigError, match="x6100_swr_limit_level"):
        parse_config(data)
    data["safety"]["x6100_swr_limit_level"] = 80
    assert parse_config(data).safety.x6100_swr_limit_level == 80


def _count_queries(station: Harness, monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Record every CI-V message the guard sends to the simulated radio."""
    handle = station.port.radio.handle
    seen: list[bytes] = []

    def counting(message: bytes) -> bytes:
        seen.append(message)
        return handle(message)

    monkeypatch.setattr(station.port.radio, "handle", counting)
    return seen


def _poll(station: Harness) -> None:
    station.clock.advance(0.25)
    station.core.poll()


@pytest.mark.parametrize("field", ["frequency_hz", "split"])
def test_rotating_checks_detect_a_change_within_three_polls(station: Harness, field: str) -> None:
    station.start_tx()
    setattr(station.port.radio, field, 7_300_000 if field == "frequency_hz" else True)
    for _ in range(3):
        _poll(station)
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "tx_interlock"


_ALC_QUERY = build_frame(RADIO, CTRL, 0x15, data=b"\x13")


def _inject(station: Harness, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    radio = station.port.radio
    if fault == "split":
        radio.split = True
    elif fault == "frequency":
        radio.frequency_hz = 7_300_000
    elif fault == "data_mode":
        radio.data_mode = False
    else:  # the radio stops answering ALC
        handle = radio.handle

        def no_alc(message: bytes) -> bytes:
            return b"" if message == _ALC_QUERY else handle(message)

        monkeypatch.setattr(radio, "handle", no_alc)


@pytest.mark.parametrize("polls_before", [0, 1, 2])
@pytest.mark.parametrize("fault", ["split", "frequency", "data_mode", "alc"])
def test_each_rotating_check_catches_a_fault_in_any_phase(
    station: Harness, monkeypatch: pytest.MonkeyPatch, fault: str, polls_before: int
) -> None:
    # Worst-phase latency: whichever rotation phase the fault lands in, it is
    # caught within three polls (codex review, job 3095 thread 40).
    station.start_tx()
    for _ in range(polls_before):
        _poll(station)
        assert station.port.radio.civ_keyed
    _inject(station, monkeypatch, fault)
    for _ in range(3):
        _poll(station)
        if not station.port.radio.civ_keyed:
            break
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_end")[-1]["reason"] == "tx_interlock"


def test_keyed_poll_reads_tx_and_swr_every_time_within_four_queries(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    station.start_tx()
    seen = _count_queries(station, monkeypatch)
    tx = build_frame(RADIO, CTRL, 0x1C, data=b"\x00")
    swr = build_frame(RADIO, CTRL, 0x15, data=b"\x12")
    for _ in range(5):
        seen.clear()
        _poll(station)
        assert station.port.radio.civ_keyed
        assert tx in seen
        assert swr in seen
        assert len(seen) <= 4


def _delay_replies(station: Harness, monkeypatch: pytest.MonkeyPatch, empty_reads: int) -> None:
    """Hold back whatever the radio sends for ``empty_reads`` reads, like a slow link."""
    read = station.port.read_available
    held = bytearray()
    waiting = 0

    def slow_read() -> bytes:
        nonlocal waiting
        held.extend(read())
        if not held:
            return b""
        if waiting < empty_reads:
            waiting += 1
            return b""
        waiting = 0
        data = bytes(held)
        held.clear()
        return data

    monkeypatch.setattr(station.port, "read_available", slow_read)


def test_guard_queries_wait_for_a_late_reply(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _delay_replies(station, monkeypatch, empty_reads=3)
    station.start_tx()
    assert station.port.radio.civ_keyed
    station.clock.advance(0.25)
    station.core.poll()
    assert station.port.radio.civ_keyed
    assert station.core.tx_active


def test_silent_radio_latches_tx_stuck_within_the_query_budget(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    station.start_tx()
    handle = station.port.radio.handle
    release = build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x00")

    def silent_except_release(message: bytes) -> bytes:
        return handle(message) if message == release else b""

    monkeypatch.setattr(station.port.radio, "handle", silent_except_release)
    station.clock.advance(0.25)
    started = time.monotonic()
    station.core.poll()
    elapsed = time.monotonic() - started
    assert not station.core.tx_active
    # The release can't be confirmed either, so the guard latches TX STUCK.
    assert station.tx_events("tx_end")[-1]["reason"] == "tx_stuck"
    assert station.core.status()["tx_stuck"]
    # Each unanswered query costs one timeout: the target read, then the release check.
    assert elapsed < 7 * CIV_QUERY_TIMEOUT_S + 0.5


def _ignore_release(station: Harness, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Make the radio ignore release frames; the returned function undoes it."""
    handle = station.port.radio.handle
    release = build_frame(RADIO, CTRL, 0x1C, data=b"\x00\x00")

    def ignore(message: bytes) -> bytes:
        return b"" if message == release else handle(message)

    monkeypatch.setattr(station.port.radio, "handle", ignore)
    return lambda: monkeypatch.setattr(station.port.radio, "handle", handle)


def test_release_retries_continue_after_the_fast_window(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = station.start_tx()
    restore = _ignore_release(station, monkeypatch)
    assert not station.send("tx_release", lease=lease)["ok"]
    for _ in range(30):  # 30 s of refused releases, well past the 2 s fast window
        station.clock.advance(1.0)
        station.core.poll()
    assert station.port.radio.civ_keyed
    restore()
    station.clock.advance(1.0)
    station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_release_confirmed")
    # Confirming receive does not clear the lockout: the operator still unlocks.
    assert station.core.status()["tx_stuck"]
    assert station.send("tx_unlock")["ok"]


def test_release_retries_resume_after_port_loss_and_reopen(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease = station.start_tx()
    restore = _ignore_release(station, monkeypatch)
    assert not station.send("tx_release", lease=lease)["ok"]
    station.port.disconnect()
    for _ in range(5):
        station.clock.advance(1.0)
        station.core.poll()
    assert station.core.port_state is PortState.LOST
    assert not station.tx_events("tx_release_confirmed")
    restore()
    station.port.reconnect()
    assert station.send("port_open")["ok"]
    for _ in range(5):
        station.clock.advance(1.0)
        station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_release_confirmed")


def test_startup_release_waits_for_a_late_identity_reply(
    station: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    station.start_tx()
    station.port.close()  # guard crash while keyed
    assert station.port.radio.civ_keyed
    handle = station.port.radio.handle
    identity = read_xiegu_id_request(RADIO, CTRL)

    def mute_identity(message: bytes) -> bytes:
        return b"" if message == identity else handle(message)

    monkeypatch.setattr(station.port.radio, "handle", mute_identity)
    station.core = station.new_core()
    station.core.start()
    # No identity yet, so the release can't be sent: still keyed, TX locked.
    assert station.port.radio.civ_keyed
    assert station.core.status()["tx_stuck"]
    monkeypatch.setattr(station.port.radio, "handle", handle)
    for _ in range(4):
        station.clock.advance(1.0)
        station.core.poll()
    assert not station.port.radio.civ_keyed
    assert station.tx_events("tx_release_confirmed")
    assert station.core.lockout is not None


def test_clean_start_never_releases_a_local_transmission(station: Harness) -> None:
    station.core.shutdown(clean=True)
    station.port.radio.local_tx = True  # the operator is transmitting at the radio
    station.core = station.new_core()
    station.core.start()
    for _ in range(3):
        station.clock.advance(1.0)
        station.core.poll()
    assert station.port.radio.local_tx  # the guard sent no release
    assert not station.tx_request()["ok"]


async def test_hardware_browser_tx_needs_confirmation_and_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocker 5: an X6100 on hardware asks for the load or antenna, then audio.

    The web permission gate refuses every X6100 hardware transmit today; it is lifted
    here so the request-level gates behind it are tested for when it opens.
    """
    config = make_config(
        tmp_path,
        backend=Backend.HARDWARE,
        ptt_line=PttLine.CIV,
        allow_transmit=True,
        lease_timeout_s=1.5,
        hard_limit_s=10,
    )
    config = replace(
        config,
        radio=replace(config.radio, model="x6100"),
        safety=replace(
            config.safety, x6100_tx_ranges=((7_000_000, 7_300_000),), x6100_max_power_level=255
        ),
        audio=AudioConfig(AudioSourceKind.SYNTHETIC, None, tx_jitter_ms=0),
    )
    async with running_system(config) as system:
        browser = await start_logged_in(system)
        try:
            page = await browser.get("/", headers=OURS)
            assert 'data-x6100-sim-tx="on"' not in await page.text()
            async with browser.ws_connect("/ws", headers=OURS) as ws:
                assert (await ask(ws, "tx_request", antenna_confirmed=True))["error"] == "forbidden"
                monkeypatch.setattr(system.core, "permission_refusal", lambda *_: None)
                assert (await ask(ws, "tx_request"))["error"] == "dummy_load_required"
                answer = await ask(ws, "tx_request", audio_ready=True)
                assert answer["error"] == "dummy_load_required"
                answer = await ask(ws, "tx_request", antenna_confirmed=True)
                assert answer["error"] == "audio_unavailable"
                # Both given: every later gate still refuses hardware X6100 keying.
                answer = await ask(ws, "tx_request", antenna_confirmed=True, audio_ready=True)
                assert answer["error"] not in ("dummy_load_required", "audio_unavailable")
                assert not answer["ok"]
                assert not system.harness.port.radio.civ_keyed
        finally:
            await browser.close()
