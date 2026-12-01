# SPDX-License-Identifier: GPL-3.0-or-later
"""X6100 profile tests, using a simulated serial device only."""

from dataclasses import replace
from pathlib import Path

import pytest

from guard_helpers import CTRL, IDENTITY_QUERY, RADIO, Harness, hardware_config, make_config
from remoteg90ctl.civ import build_frame
from remoteg90ctl.config import ConfigError, PttLine, parse_config
from remoteg90ctl.serial_port import INACTIVE
from server_helpers import running_system
from test_config import config_with
from test_web import OURS, ask, start_logged_in


def test_x6100_config_selects_profile() -> None:
    config = parse_config(config_with(radio={"model": "x6100", "ptt_line": "civ"}))
    assert config.radio.model == "x6100"


@pytest.mark.parametrize("switch", ["allow_transmit", "allow_atu_tune"])
def test_x6100_config_rejects_transmit_switch(switch: str) -> None:
    with pytest.raises(ConfigError, match=switch):
        parse_config(
            config_with(radio={"model": "x6100", "ptt_line": "civ"}, safety={switch: True})
        )


@pytest.mark.parametrize(
    ("command", "body"),
    [
        (0x1C, b"\x00\x01"),
        (0x1C, b"\x01\x02"),
        (0x14, b"\x0a\x02\x55"),
        (0x0F, b"\x01"),
        (0x15, b"\x11"),
        (0x03, b"\x00"),
    ],
)
def test_x6100_guard_rejects_non_profile_frames(tmp_path: Path, command: int, body: bytes) -> None:
    config = make_config(tmp_path)
    config = replace(config, radio=replace(config.radio, model="x6100"))
    harness = Harness(config)
    harness.core.start()
    try:
        result = harness.send("civ", frame=build_frame(RADIO, CTRL, command, data=body).hex())
        assert result["error"] == "command_not_allowed"
        assert harness.port.radio.received == [IDENTITY_QUERY]
    finally:
        harness.core.shutdown(clean=True)


@pytest.mark.parametrize("ptt_line", [PttLine.CIV, PttLine.RTS])
def test_x6100_guard_refuses_rf_requests_even_if_configuration_is_bypassed(
    tmp_path: Path, ptt_line: PttLine
) -> None:
    config = make_config(tmp_path, ptt_line=ptt_line, allow_transmit=True, allow_atu_tune=True)
    config = replace(config, radio=replace(config.radio, model="x6100"))
    harness = Harness(config)
    harness.core.start()
    try:
        assert harness.tx_request()["error"] == "tx_blocked"
        tune = harness.send("atu_tune", source="test", frequency_hz=7_074_000)
        assert tune["error"] == "tx_blocked"
        assert not harness.ptt_active
    finally:
        harness.core.shutdown(clean=True)
    assert harness.port.written == [IDENTITY_QUERY]
    assert all(event.state == INACTIVE for event in harness.port.history)


async def test_x6100_cat_round_trip_with_guard_and_server(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config = replace(config, radio=replace(config.radio, model="x6100"))
    async with running_system(config) as system:
        client = await system.client()
        try:
            assert (await client.request("status"))["radio_model"] == "x6100"
            assert (await client.request("set_frequency", hz=50_125_000))["ok"]
            assert (await client.request("get_frequency"))["hz"] == 50_125_000
            assert (await client.request("set_mode", mode="CW"))["ok"]
            assert (await client.request("get_mode"))["mode"] == "CW"
            assert (await client.request("set_mode", mode="U-D"))["ok"]
            assert (await client.request("get_mode"))["mode"] == "U-D"
            assert (await client.request("get_s_meter"))["s_meter"]["level"] == 106
            assert not (await client.request("set_frequency", hz=42_000_000))["ok"]
            assert (await client.request("tx_request"))["error"] == "forbidden"
            assert (await client.request("set_split", on=True))["error"] == "forbidden"
        finally:
            await client.close()


def test_unconfirmed_x6100_hardware_identity_blocks_cat(tmp_path: Path) -> None:
    config = hardware_config(tmp_path, identity=b"\x19\x61\x00")
    config = replace(config, radio=replace(config.radio, model="x6100"))
    # The fixture serial device intentionally answers as G90.
    harness = Harness(config)
    harness.core.start()
    try:
        result = harness.send("civ", frame=build_frame(RADIO, CTRL, 0x03).hex())
        assert not result["ok"]
        assert harness.port.radio.received == [IDENTITY_QUERY]
    finally:
        harness.core.shutdown(clean=True)


async def test_x6100_web_profile_and_authenticated_cat(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    config = replace(config, radio=replace(config.radio, model="x6100"))
    async with running_system(config) as system:
        browser = await start_logged_in(system)
        try:
            response = await browser.get("/", headers=OURS)
            assert response.status == 200
            page = await response.text()
            assert '<html lang="en" data-radio-profile="x6100">' in page
            assert "<title>remoteX6100ctl</title>" in page
            async with browser.ws_connect("/ws", headers=OURS) as ws:
                assert (await ask(ws, "get_frequency"))["hz"] == 7_074_000
                assert (await ask(ws, "set_frequency", hz=50_125_000))["ok"]
                assert (await ask(ws, "get_frequency"))["hz"] == 50_125_000
                assert (await ask(ws, "tx_request"))["error"] == "forbidden"
        finally:
            await browser.close()
