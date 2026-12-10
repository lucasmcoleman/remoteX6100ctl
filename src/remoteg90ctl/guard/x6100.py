# SPDX-License-Identifier: GPL-3.0-or-later
"""Interlocks for the X6100 simulator. The hardware transmit path is disabled."""

from collections.abc import Callable
from dataclasses import dataclass

from remoteg90ctl.civ import (
    CivError,
    Command,
    Frame,
    Mode,
    data_mode_from_frame,
    frequency_from_frame,
)
from remoteg90ctl.config import SafetyConfig

Read = Callable[[Command, bytes, int], Frame | None]
PTT = b"\x00"
VOX = b"\x46"
POWER = b"\x0a"
SWR = b"\x12"
ALC = b"\x13"
POLL_INTERVAL_S = 0.25
TX_STUCK = "x6100_tx_stuck"


def tx_status(read: Read) -> bool | None:
    frame = read(Command.TX_CONTROL, PTT, 2)
    return None if frame is None else frame.body[1] != 0


def raw_level(read: Read, command: Command, sub: bytes) -> int | None:
    frame = read(command, sub, 3)
    if frame is None:
        return None
    digits = frame.body[1:].hex()
    return int(digits) if digits.isdecimal() and int(digits) <= 255 else None


@dataclass(frozen=True, slots=True)
class TxTarget:
    frequency_hz: int
    mode: Mode


SPLIT_DETAIL = "split state unavailable or split is on"


def split_off(read: Read) -> bool:
    """True only when the radio answers that split is off (one query)."""
    split = read(Command.SPLIT, b"", 1)
    return split is not None and split.body == b"\x00"


def read_target(read: Read, safety: SafetyConfig) -> tuple[TxTarget | None, str]:
    if not split_off(read):
        return None, SPLIT_DETAIL
    return target_from_radio(read, safety)


def target_from_radio(read: Read, safety: SafetyConfig) -> tuple[TxTarget | None, str]:
    """The transmit target from frequency and data mode (two queries)."""
    frequency = read(Command.READ_FREQUENCY, b"", 5)
    mode_frame = read(Command.DATA_MODE, b"\x00", 4)
    if frequency is None or mode_frame is None:
        return None, "frequency or mode unavailable"
    try:
        hz = frequency_from_frame(frequency)
        mode, data, _ = data_mode_from_frame(mode_frame)
    except CivError:
        return None, "invalid frequency or mode"
    if mode not in (Mode.USB, Mode.LSB) or not data:
        return None, "USB audio requires U-D or L-D"
    low, high = (hz, hz + 3000) if mode is Mode.USB else (hz - 3000, hz)
    if not any(lo <= low <= high <= hi for lo, hi in safety.x6100_tx_ranges):
        return None, "transmit signal outside configured X6100 ranges"
    return TxTarget(hz, mode), ""


def preflight(read: Read, safety: SafetyConfig) -> tuple[TxTarget | None, str]:
    vox = read(Command.FUNCTION, VOX, 2)
    if vox is None or vox.body != VOX + b"\x00":
        return None, "VOX on or unavailable"
    power = raw_level(read, Command.LEVEL, POWER)
    cap = safety.x6100_max_power_level
    if power is None or cap is None or power > cap:
        return None, "X6100 power exceeds cap or is unavailable"
    target, detail = read_target(read, safety)
    if target is None:
        return None, detail
    if tx_status(read) is not False:
        return None, "local TX or transmit state unavailable"
    return target, ""
