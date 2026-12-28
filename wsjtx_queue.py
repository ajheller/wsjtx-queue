#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""WSJT-X caller queue for SES and contest pileup handling.

Listens to WSJT-X-compatible UDP packets and ranks stations that appear to be
calling your callsign. This intentionally does not transmit or control WSJT-X.

Aaron Heller <AK6IM@ARRL.net>
10 April 2026
"""

from __future__ import annotations

import argparse
import configparser
import curses
import dataclasses
import datetime as dt
import math
import os
import pathlib
import re
from fnmatch import fnmatchcase
import socket
import struct
import sys
import time
from typing import Callable, Iterable

MAGIC = 0xADBCCBDA
SCHEMA = 3
MAX_U32 = 0xFFFFFFFF
TYPE_HEARTBEAT = 0
TYPE_STATUS = 1
TYPE_DECODE = 2
TYPE_CLEAR = 3
TYPE_REPLY = 4
TYPE_QSO_LOGGED = 5
TYPE_LOGGED_ADIF = 12
TYPE_CONFIGURE = 15
NULL_STRING = 0xFFFFFFFF
DEFAULT_MAX_UDP_BATCH = 100
CONFIG_BASENAME = "config.ini"
DEFAULT_ACTIVATION_BOOST = 150.0
DEFAULT_ACTIVATION_TAGS = "POTA,SOTA"


def parse_activation_tags(value: str) -> frozenset[str]:
    return frozenset(tag.strip().upper() for tag in value.split(",") if tag.strip())


PACKET_NAMES = {
    TYPE_HEARTBEAT: "heartbeat",
    TYPE_STATUS: "status",
    TYPE_DECODE: "decode",
    TYPE_CLEAR: "clear",
    TYPE_QSO_LOGGED: "qso-logged",
    TYPE_LOGGED_ADIF: "logged-adif",
    TYPE_CONFIGURE: "configure",
}

CALL_RE = re.compile(
    r"^(?:(?:[A-Z0-9]{1,3}/)?[A-Z0-9]{1,3}[0-9][A-Z0-9]{1,4}"
    r"(?:/[A-Z0-9]{1,4})?|[A-Z0-9]{1,4}/[A-Z0-9]{1,3}[0-9][A-Z0-9]{1,4})$"
)
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}(?:[A-X]{2})?$")
ADIF_CALL_RE = re.compile(r"<CALL:(\d+)[^>]*>([^<\s]+)", re.IGNORECASE)


class PacketError(ValueError):
    pass


class Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def _take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise PacketError("truncated packet")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def u32(self) -> int:
        return struct.unpack(">I", self._take(4))[0]

    def u64(self) -> int:
        return struct.unpack(">Q", self._take(8))[0]

    def i32(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def f64(self) -> float:
        return struct.unpack(">d", self._take(8))[0]

    def bool(self) -> bool:
        return bool(struct.unpack(">?", self._take(1))[0])

    def utf8(self) -> str:
        length = self.u32()
        if length == NULL_STRING:
            return ""
        return self._take(length).decode("utf-8", errors="replace")


def qutf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">I", len(raw)) + raw


def qbool(value: bool) -> bytes:
    return struct.pack(">?", value)


def qu32(value: int) -> bytes:
    return struct.pack(">I", value)


@dataclasses.dataclass(frozen=True)
class ClientMessage:
    client_id: str


@dataclasses.dataclass(frozen=True)
class Status:
    client_id: str
    dx_call: str
    dx_grid: str
    rx_df: int
    tx_df: int


@dataclasses.dataclass(frozen=True)
class Decode:
    client_id: str
    is_new: bool
    time_ms: int
    snr: int
    dt_seconds: float
    audio_hz: int
    mode: str
    message: str
    low_confidence: bool = False
    off_air: bool = False
    original: str = dataclasses.field(default="", compare=False)


@dataclasses.dataclass(frozen=True)
class LoggedCall:
    call: str


@dataclasses.dataclass
class Caller:
    call: str
    first_seen: float
    last_seen: float
    snr: int
    dt_seconds: float
    audio_hz: int
    message: str
    grid: str = ""
    distance_km: float | None = None
    heard_count: int = 1
    decode: Decode | None = None
    peer: tuple[str, int] | None = None
    activation_boost: float = DEFAULT_ACTIVATION_BOOST
    activation_tags: frozenset[str] = dataclasses.field(
        default_factory=lambda: parse_activation_tags(DEFAULT_ACTIVATION_TAGS)
    )


@dataclasses.dataclass
class CqStation:
    call: str
    first_seen: float
    last_seen: float
    snr: int
    dt_seconds: float
    audio_hz: int
    message: str
    grid: str = ""
    distance_km: float | None = None
    heard_count: int = 1
    decode: Decode | None = None
    peer: tuple[str, int] | None = None
    activation_boost: float = DEFAULT_ACTIVATION_BOOST
    activation_tags: frozenset[str] = dataclasses.field(
        default_factory=lambda: parse_activation_tags(DEFAULT_ACTIVATION_TAGS)
    )


@dataclasses.dataclass
class RecentDecode:
    audio_hz: int
    snr: int
    last_seen: float


@dataclasses.dataclass
class CompletedCall:
    call: str
    completed_at: float
    reason: str


@dataclasses.dataclass
class WorkedStation:
    call: str
    worked_at: float
    count: int = 1


@dataclasses.dataclass(frozen=True)
class TxCandidate:
    hz: int
    score: float
    clearance: int | None
    edge_clearance: int
    occupied_count: int
    target_call: str = ""
    target_hz: int | None = None
    target_delta: int | None = None


def parse_packet(data: bytes) -> tuple[int, object | None]:
    r = Reader(data)
    magic = r.u32()
    if magic != MAGIC:
        raise PacketError(f"bad magic 0x{magic:08x}")

    schema = r.u32()
    msg_type = r.u32()

    if msg_type == TYPE_HEARTBEAT:
        return msg_type, ClientMessage(r.utf8())

    if msg_type == TYPE_CLEAR:
        return msg_type, ClientMessage(r.utf8()) if r.pos < len(data) else None

    if msg_type == TYPE_STATUS:
        client_id = r.utf8()
        r.u64()  # Dial frequency.
        r.utf8()  # Mode.
        dx_call = r.utf8().upper()
        r.utf8()  # Report.
        r.utf8()  # Tx mode.
        r.bool()  # Tx enabled.
        r.bool()  # Transmitting.
        r.bool()  # Decoding.
        rx_df = r.u32()
        tx_df = r.u32()
        r.utf8()  # Station call.
        r.utf8()  # Station grid.
        dx_grid = r.utf8().upper()
        return msg_type, Status(client_id, dx_call, dx_grid, rx_df, tx_df)

    if msg_type == TYPE_LOGGED_ADIF:
        client_id = r.utf8()
        call = call_from_adif(r.utf8())
        return msg_type, LoggedCall(call) if call else ClientMessage(client_id)

    if msg_type == TYPE_QSO_LOGGED:
        call = call_from_qso_logged_payload(data[r.pos :])
        return msg_type, LoggedCall(call) if call else None

    if msg_type != TYPE_DECODE:
        return msg_type, None

    decode = Decode(
        client_id=r.utf8(),
        is_new=r.bool(),
        time_ms=r.u32(),
        snr=r.i32(),
        dt_seconds=r.f64(),
        audio_hz=r.u32(),
        mode=r.utf8(),
        message=normalize_message(original := r.utf8()),
        original=original,
        low_confidence=r.bool() if r.pos < len(data) else False,
        off_air=r.bool() if schema >= 3 and r.pos < len(data) else False,
    )
    return msg_type, decode


def configure_packet(
    client_id: str,
    *,
    rx_df: int = MAX_U32,
    dx_call: str = "",
    dx_grid: str = "",
    generate_messages: bool = False,
) -> bytes:
    """Build a WSJT-X Configure packet, leaving unspecified fields unchanged."""
    return b"".join(
        [
            struct.pack(">III", MAGIC, SCHEMA, TYPE_CONFIGURE),
            qutf8(client_id),
            qutf8(""),
            qu32(MAX_U32),
            qutf8(""),
            qbool(False),
            qu32(MAX_U32),
            qu32(rx_df),
            qutf8(dx_call),
            qutf8(dx_grid),
            qbool(generate_messages),
        ]
    )


def configure_rx_df_packet(client_id: str, rx_df: int) -> bytes:
    """Build a WSJT-X Configure packet that changes only Rx DF."""
    return configure_packet(client_id, rx_df=rx_df)


def configure_dx_packet(client_id: str, station: Caller | CqStation) -> bytes:
    """Build a WSJT-X Configure packet that sets DX fields for a station."""
    return configure_packet(
        client_id,
        rx_df=station.audio_hz,
        dx_call=station.call,
        dx_grid=station.grid,
        generate_messages=True,
    )


def normalize_message(message: str) -> str:
    return " ".join(message.upper().replace("<", "").replace(">", "").split())


def call_from_adif(adif: str) -> str:
    match = ADIF_CALL_RE.search(adif)
    if not match:
        return ""
    length = int(match.group(1))
    return match.group(2)[:length].upper()


def qstring_candidates(data: bytes) -> list[str]:
    """Extract plausible Qt length-prefixed strings from a mixed payload.

    QSO Logged packets include non-string fields before the DX call. This keeps
    the parser tolerant without needing every field in the packet schema.
    """
    found: list[str] = []
    for pos in range(0, max(0, len(data) - 4)):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        if length == NULL_STRING or length == 0 or length > 64:
            continue
        start = pos + 4
        end = start + length
        if end > len(data):
            continue
        raw = data[start:end]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if text and all(32 <= ord(ch) <= 126 for ch in text):
            found.append(text.upper())
    return found


def call_from_qso_logged_payload(payload: bytes) -> str:
    candidates = qstring_candidates(payload)
    for text in candidates:
        if CALL_RE.match(text):
            return text
    return ""


def base_call(call: str) -> str:
    parts = call.upper().split("/")
    calls = [p for p in parts if CALL_RE.match(p)]
    return max(calls or parts, key=len)


def valid_call_pattern(pattern: str) -> bool:
    if "*" in pattern or "?" in pattern:
        return bool(re.fullmatch(r"[A-Z0-9/*?]+", pattern))
    return bool(CALL_RE.fullmatch(pattern))


def candidate_from_decode(my_call: str, decode: Decode, call_match: str = "") -> tuple[str, str] | None:
    """Return caller and grid when the decoded text appears directed at my_call."""
    if decode.low_confidence or decode.off_air:
        return None

    tokens = decode.message.split()
    if len(tokens) < 2:
        return None

    pattern = (call_match or my_call).upper()
    first = normalize_message(tokens[0])
    second = normalize_message(tokens[1])

    if not CALL_RE.fullmatch(first) or not fnmatchcase(first, pattern) or not CALL_RE.fullmatch(second):
        return None

    grid = ""
    for token in tokens[2:]:
        if GRID_RE.match(token):
            grid = token[:6]
            break

    return second, grid


def cq_from_decode(decode: Decode) -> tuple[str, str] | None:
    """Return station and grid for CQ/QRZ-style decodes."""
    if decode.low_confidence or decode.off_air:
        return None

    tokens = decode.message.split()
    if not tokens or tokens[0] not in {"CQ", "QRZ"}:
        return None

    call = ""
    grid = ""
    for token in tokens[1:]:
        if not call and CALL_RE.match(token):
            call = token
            continue
        if GRID_RE.match(token):
            grid = token[:6]

    if not call:
        return None
    return call, grid


def is_completion_decode(decode: Decode) -> bool:
    tokens = decode.message.split()
    return any(token in {"73", "RR73"} for token in tokens[2:])


def load_wanted_calls(path: str) -> set[str]:
    wanted = set()
    with open(path, encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            call = line.split()[0].upper()
            if not valid_call_pattern(call):
                raise ValueError(f"{path}:{line_number}: invalid callsign {call!r}")
            wanted.add(call)
    return wanted


def maidenhead_center(grid: str) -> tuple[float, float] | None:
    grid = grid.strip().upper()
    if not GRID_RE.match(grid):
        return None

    lon = (ord(grid[0]) - ord("A")) * 20 - 180
    lat = (ord(grid[1]) - ord("A")) * 10 - 90
    lon += int(grid[2]) * 2
    lat += int(grid[3])

    lon_width = 2.0
    lat_height = 1.0
    if len(grid) >= 6:
        lon += (ord(grid[4]) - ord("A")) * (5.0 / 60.0)
        lat += (ord(grid[5]) - ord("A")) * (2.5 / 60.0)
        lon_width = 5.0 / 60.0
        lat_height = 2.5 / 60.0

    return lat + lat_height / 2.0, lon + lon_width / 2.0


def distance_km(a_grid: str, b_grid: str) -> float | None:
    a = maidenhead_center(a_grid)
    b = maidenhead_center(b_grid)
    if not a or not b:
        return None

    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    hav = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(hav), math.sqrt(1 - hav))


def score_ses(c: Caller, now: float) -> float:
    age = now - c.last_seen
    return c.heard_count * 15 + c.snr - min(age, 180) / 6 - abs(c.dt_seconds) * 8


def score_arrl_digital(c: Caller, now: float) -> float:
    dist = c.distance_km or 0
    age = now - c.last_seen
    return dist / 100 + c.snr / 6 - min(age, 180) / 9 - abs(c.dt_seconds) * 4


def score_field_day(c: Caller, now: float) -> float:
    age = now - c.last_seen
    snr_bonus = max(min(c.snr, 20), -30)
    dt_penalty = abs(c.dt_seconds) * 15
    easy_audio_bonus = 6 if 300 <= c.audio_hz <= 2600 else -10
    return snr_bonus + easy_audio_bonus - dt_penalty - min(age, 120) / 5


def activation_message_bonus(
    message: str,
    boost: float = DEFAULT_ACTIVATION_BOOST,
    tags: frozenset[str] = parse_activation_tags(DEFAULT_ACTIVATION_TAGS),
) -> float:
    tokens = message.split()
    return boost if len(tokens) >= 2 and tokens[0] == "CQ" and any(token in tags for token in tokens[1:]) else 0.0


def score_pota(c: Caller, now: float) -> float:
    age = now - c.last_seen
    dist = c.distance_km or 0
    snr_bonus = max(min(c.snr, 20), -30) / 1.5
    easy_audio_bonus = 4 if 300 <= c.audio_hz <= 2600 else -8
    return (
        c.heard_count * 18
        + snr_bonus
        + dist / 500
        + easy_audio_bonus
        + activation_message_bonus(c.message, c.activation_boost, c.activation_tags)
        - min(age, 180) / 4
        - abs(c.dt_seconds) * 10
    )


SCORERS: dict[str, Callable[[Caller, float], float]] = {
    "ses": score_ses,
    "arrl-digital": score_arrl_digital,
    "field-day": score_field_day,
    "pota": score_pota,
}


class QueueState:
    def __init__(
        self,
        my_call: str,
        my_grid: str,
        max_age: int,
        tx_min_hz: int,
        tx_max_hz: int,
        tx_step_hz: int,
        tx_guard_hz: int,
        tx_window: int,
        complete_on: str,
        completed_suppress: int,
        wanted_calls: set[str] | None = None,
        wanted_boost: float = 0.0,
        activation_boost: float = DEFAULT_ACTIVATION_BOOST,
        activation_tags: frozenset[str] = parse_activation_tags(DEFAULT_ACTIVATION_TAGS),
        call_match: str = "",
    ) -> None:
        self.call_match = call_match.upper()
        self.my_call = my_call.upper()
        self.my_grid = my_grid.upper()
        self.max_age = max_age
        self.tx_min_hz = tx_min_hz
        self.tx_max_hz = tx_max_hz
        self.tx_step_hz = tx_step_hz
        self.tx_guard_hz = tx_guard_hz
        self.tx_window = tx_window
        self.complete_on = complete_on
        self.completed_suppress = completed_suppress
        self.wanted_calls = wanted_calls or set()
        self.wanted_boost = wanted_boost
        self.activation_boost = activation_boost
        self.activation_tags = activation_tags
        self.callers: dict[str, Caller] = {}
        self.cqs: dict[str, CqStation] = {}
        self.selected_caller_call = ""
        self.selected_caller_index = 0
        self.selected_cq_call = ""
        self.selected_cq_index = 0
        self.worked: dict[str, WorkedStation] = {}
        self.recent_decodes: list[RecentDecode] = []
        self.completed: dict[str, CompletedCall] = {}
        self.last_packet = 0.0
        self.last_packet_name = "none"
        self.last_packet_detail = "waiting for WSJT-X UDP"
        self.client_id = ""
        self.allow_tx = False
        self.screen_rows: dict[int, Caller | CqStation] = {}
        self.last_click = None
        self.focus_caller = False
        self.last_peer: tuple[str, int] | None = None
        self.status_dx_call = ""
        self.status_dx_grid = ""
        self.status_rx_df: int | None = None
        self.status_tx_df: int | None = None
        self.status_updated = 0.0
        self.control_message = "control disabled"
        self.control_message_until = 0.0
        self.control_baseline = "control disabled"
        self.packet_count = 0
        self.decode_count = 0
        self.logged_count = 0
        self.ignored_count = 0
        self.last_done = ""
        self.last_error = ""

    def note_packet(self, msg_type: int, detail: str = "") -> None:
        self.last_packet = time.time()
        self.last_packet_name = PACKET_NAMES.get(msg_type, f"type-{msg_type}")
        self.last_packet_detail = detail
        self.packet_count += 1

    def note_client(self, payload: object | None, peer: tuple[str, int]) -> None:
        self.last_peer = peer
        if isinstance(payload, Decode):
            self.client_id = payload.client_id
        elif isinstance(payload, Status):
            self.client_id = payload.client_id
        elif isinstance(payload, ClientMessage):
            self.client_id = payload.client_id

    def note_status(self, status: Status) -> None:
        self.status_dx_call = status.dx_call
        self.status_dx_grid = status.dx_grid
        self.status_rx_df = status.rx_df if 0 < status.rx_df < MAX_U32 else None
        self.status_tx_df = status.tx_df if 0 < status.tx_df < MAX_U32 else None
        self.status_updated = time.time()
        if self.status_dx_call and self.status_rx_df is not None:
            grid = f" {self.status_dx_grid}" if self.status_dx_grid else ""
            self.last_packet_detail = f"DX {self.status_dx_call}{grid} Rx {self.status_rx_df} Hz"
        elif self.status_dx_call:
            self.last_packet_detail = f"DX {self.status_dx_call}"
        else:
            self.last_packet_detail = "status no DX"

    def set_control_enabled(self, enabled: bool) -> None:
        self.control_baseline = "control enabled" if enabled else "control disabled"
        self.control_message = self.control_baseline
        self.control_message_until = 0.0

    def set_control_message(self, message: str, ttl: float = 5.0) -> None:
        self.control_message = message
        self.control_message_until = time.time() + ttl if ttl > 0 else 0.0

    def current_control_message(self) -> str:
        if self.control_message_until and time.time() > self.control_message_until:
            self.control_message = self.control_baseline
            self.control_message_until = 0.0
        return self.control_message

    def add_decode(self, decode: Decode) -> None:
        self.decode_count += 1
        self.last_packet_detail = decode.message
        self.add_recent_decode(decode)
        cq_seen = self.add_cq_decode(decode)

        candidate = candidate_from_decode(self.my_call, decode, self.call_match)
        if not candidate:
            if not cq_seen:
                self.ignored_count += 1
            return

        call, grid = candidate
        if is_completion_decode(decode):
            if self.complete_on in {"73-only", "log-or-73"}:
                self.remove_completed_call(call, decode.message)
            return

        if self.is_suppressed(call):
            self.ignored_count += 1
            self.last_packet_detail = f"suppressed {call}: {decode.message}"
            return

        now = time.time()
        existing = self.callers.get(call)
        dist = distance_km(self.my_grid, grid) if grid and self.my_grid else None

        if existing:
            existing.last_seen = now
            existing.snr = decode.snr
            existing.dt_seconds = decode.dt_seconds
            existing.audio_hz = decode.audio_hz
            existing.message = decode.message
            existing.decode = decode
            existing.peer = self.last_peer
            existing.activation_boost = self.activation_boost
            existing.activation_tags = self.activation_tags
            existing.heard_count += 1
            if grid:
                existing.grid = grid
                existing.distance_km = dist
        else:
            self.callers[call] = Caller(
                call=call,
                first_seen=now,
                last_seen=now,
                snr=decode.snr,
                dt_seconds=decode.dt_seconds,
                audio_hz=decode.audio_hz,
                message=decode.message,
                decode=decode,
                peer=self.last_peer,
                grid=grid,
                distance_km=dist,
                activation_boost=self.activation_boost,
                activation_tags=self.activation_tags,
            )

    def add_cq_decode(self, decode: Decode) -> bool:
        cq = cq_from_decode(decode)
        if not cq:
            return False

        call, grid = cq
        now = time.time()
        existing = self.cqs.get(call)
        dist = distance_km(self.my_grid, grid) if grid and self.my_grid else None

        if existing:
            existing.last_seen = now
            existing.snr = decode.snr
            existing.dt_seconds = decode.dt_seconds
            existing.audio_hz = decode.audio_hz
            existing.message = decode.message
            existing.decode = decode
            existing.peer = self.last_peer
            existing.activation_boost = self.activation_boost
            existing.activation_tags = self.activation_tags
            existing.heard_count += 1
            if grid:
                existing.grid = grid
                existing.distance_km = dist
        else:
            self.cqs[call] = CqStation(
                call=call,
                first_seen=now,
                last_seen=now,
                snr=decode.snr,
                dt_seconds=decode.dt_seconds,
                audio_hz=decode.audio_hz,
                message=decode.message,
                decode=decode,
                peer=self.last_peer,
                grid=grid,
                distance_km=dist,
                activation_boost=self.activation_boost,
                activation_tags=self.activation_tags,
            )
        return True

    def add_recent_decode(self, decode: Decode) -> None:
        if decode.low_confidence or decode.off_air or decode.audio_hz <= 0:
            return
        self.recent_decodes.append(RecentDecode(decode.audio_hz, decode.snr, time.time()))
        self.prune_recent_decodes()

    def prune_recent_decodes(self) -> None:
        now = time.time()
        self.recent_decodes = [d for d in self.recent_decodes if now - d.last_seen <= self.tx_window]

    def prune_completed(self) -> None:
        now = time.time()
        self.completed = {
            call: done for call, done in self.completed.items() if now - done.completed_at <= self.completed_suppress
        }

    def is_suppressed(self, call: str) -> bool:
        self.prune_completed()
        keys = {call.upper(), base_call(call)}
        return any(done.call in keys or base_call(done.call) in keys for done in self.completed.values())

    def mark_completed(self, call: str, reason: str) -> None:
        call = call.upper()
        self.prune_completed()
        self.completed[call] = CompletedCall(call, time.time(), reason)

    def mark_worked(self, call: str) -> None:
        call = call.upper()
        existing = self.worked.get(call)
        if existing:
            existing.worked_at = time.time()
            existing.count += 1
        else:
            self.worked[call] = WorkedStation(call, time.time())

    def is_worked(self, call: str) -> bool:
        keys = {call.upper(), base_call(call)}
        return any(worked.call in keys or base_call(worked.call) in keys for worked in self.worked.values())

    def is_wanted(self, call: str) -> bool:
        if not self.wanted_calls:
            return False
        keys = {call.upper(), base_call(call)}
        return any(key in self.wanted_calls for key in keys) or any(
            fnmatchcase(call.upper(), pattern) for pattern in self.wanted_calls if "*" in pattern or "?" in pattern
        )

    def tx_candidates(
        self,
        target_hz: int | None = None,
        target_call: str = "",
        limit: int = 10,
    ) -> list[TxCandidate]:
        self.prune_recent_decodes()
        if self.tx_max_hz < self.tx_min_hz:
            return []

        occupied = [d.audio_hz for d in self.recent_decodes if self.tx_min_hz <= d.audio_hz <= self.tx_max_hz]
        passband_center = (self.tx_min_hz + self.tx_max_hz) / 2
        candidates = []
        for hz in range(self.tx_min_hz, self.tx_max_hz + 1, self.tx_step_hz):
            edge_clearance = min(hz - self.tx_min_hz, self.tx_max_hz - hz)
            clearance = min(abs(hz - other) for other in occupied) if occupied else None
            clearance_cap = self.tx_guard_hz if target_hz is not None else self.tx_guard_hz * 4
            local_clearance = clearance_cap if clearance is None else min(clearance, clearance_cap)
            tight_penalty = max(0, self.tx_guard_hz - (clearance or self.tx_guard_hz * 4)) * 4
            edge_score = min(edge_clearance, self.tx_guard_hz) * 0.5
            target_delta = abs(hz - target_hz) if target_hz is not None else None
            target_bonus = max(0.0, 80.0 - target_delta / 10.0) if target_delta is not None else 0.0
            mid_passband_bonus = max(0.0, 20.0 - abs(hz - passband_center) / 100.0)
            score = local_clearance + edge_score + target_bonus + mid_passband_bonus - tight_penalty
            candidates.append(
                TxCandidate(
                    hz=hz,
                    score=score,
                    clearance=clearance,
                    edge_clearance=edge_clearance,
                    occupied_count=len(occupied),
                    target_call=target_call,
                    target_hz=target_hz,
                    target_delta=target_delta,
                )
            )

        preferred = [
            candidate
            for candidate in candidates
            if candidate.clearance is None or candidate.clearance >= self.tx_guard_hz
        ]
        candidates_to_rank = preferred or candidates
        candidates_to_rank.sort(
            key=lambda candidate: (
                candidate.score,
                candidate.clearance if candidate.clearance is not None else 9999,
            ),
            reverse=True,
        )
        chosen = []
        min_spacing = max(self.tx_guard_hz, self.tx_step_hz * 3)
        for candidate in candidates_to_rank:
            if all(abs(candidate.hz - other.hz) >= min_spacing for other in chosen):
                chosen.append(candidate)
                if len(chosen) >= limit:
                    break
        return chosen

    def suggested_tx(self) -> tuple[int | None, int | None, int]:
        candidates = self.tx_candidates(limit=1)
        if candidates:
            candidate = candidates[0]
            return candidate.hz, candidate.clearance, candidate.occupied_count
        return None, None, len(self.recent_decodes)

    def remove_logged_call(self, call: str) -> None:
        self.logged_count += 1
        self.mark_worked(call)
        if self.complete_on in {"log-only", "log-or-73"}:
            self.last_done = call.upper()
            self.last_packet_detail = f"logged {self.last_done}"
            self.mark_completed(self.last_done, "logged")
            self.remove_call(self.last_done)
        else:
            self.last_packet_detail = f"logged {call.upper()} ignored by --complete-on {self.complete_on}"

    def remove_completed_call(self, call: str, message: str) -> None:
        self.last_done = call.upper()
        self.last_packet_detail = f"completed {self.last_done}: {message}"
        self.mark_completed(self.last_done, "73")
        self.remove_call(self.last_done)

    def remove_call(self, call: str) -> None:
        call = call.upper()
        call_keys = {call, base_call(call)}
        for queued_call in list(self.callers):
            if queued_call in call_keys or base_call(queued_call) in call_keys:
                del self.callers[queued_call]
        for cq_call in list(self.cqs):
            if cq_call in call_keys or base_call(cq_call) in call_keys:
                del self.cqs[cq_call]

    def clear_stale(self) -> None:
        now = time.time()
        stale = [call for call, c in self.callers.items() if now - c.last_seen > self.max_age]
        for call in stale:
            del self.callers[call]
        stale_cqs = [call for call, c in self.cqs.items() if now - c.last_seen > self.max_age]
        for call in stale_cqs:
            del self.cqs[call]

    def ranked(self, profile: str) -> list[tuple[float, Caller]]:
        self.clear_stale()
        now = time.time()
        scorer = SCORERS[profile]
        rows = [
            (scorer(c, now) + (self.wanted_boost if self.is_wanted(c.call) else 0), c) for c in self.callers.values()
        ]
        rows.sort(key=lambda item: item[0], reverse=True)
        return rows

    def ranked_cqs(self, profile: str) -> list[tuple[float, CqStation]]:
        self.clear_stale()
        now = time.time()
        scorer = SCORERS[profile]
        rows = [(scorer(c, now) + (self.wanted_boost if self.is_wanted(c.call) else 0), c) for c in self.cqs.values()]
        rows.sort(key=lambda item: item[0], reverse=True)
        return rows

    def sync_caller_selection(self, rows: list[tuple[float, Caller]]) -> int | None:
        if not rows:
            self.selected_caller_call = ""
            self.selected_caller_index = 0
            return None

        if self.selected_caller_call:
            for idx, (_, caller) in enumerate(rows):
                if caller.call == self.selected_caller_call:
                    self.selected_caller_index = idx
                    return idx

        self.selected_caller_index = max(0, min(self.selected_caller_index, len(rows) - 1))
        self.selected_caller_call = rows[self.selected_caller_index][1].call
        return self.selected_caller_index

    def move_caller_selection(self, profile: str, delta: int) -> None:
        rows = self.ranked(profile)
        selected = self.sync_caller_selection(rows)
        if selected is None:
            return

        self.selected_caller_index = max(0, min(selected + delta, len(rows) - 1))
        self.selected_caller_call = rows[self.selected_caller_index][1].call

    def selected_caller(self, profile: str) -> Caller | None:
        rows = self.ranked(profile)
        selected = self.sync_caller_selection(rows)
        if selected is None:
            return None
        return rows[selected][1]

    def sync_cq_selection(self, rows: list[tuple[float, CqStation]]) -> int | None:
        if not rows:
            self.selected_cq_call = ""
            self.selected_cq_index = 0
            return None

        if self.selected_cq_call:
            for idx, (_, cq) in enumerate(rows):
                if cq.call == self.selected_cq_call:
                    self.selected_cq_index = idx
                    return idx

        self.selected_cq_index = max(0, min(self.selected_cq_index, len(rows) - 1))
        self.selected_cq_call = rows[self.selected_cq_index][1].call
        return self.selected_cq_index

    def move_cq_selection(self, profile: str, delta: int) -> None:
        rows = self.ranked_cqs(profile)
        selected = self.sync_cq_selection(rows)
        if selected is None:
            return

        self.selected_cq_index = max(0, min(selected + delta, len(rows) - 1))
        self.selected_cq_call = rows[self.selected_cq_index][1].call

    def selected_cq(self, profile: str) -> CqStation | None:
        rows = self.ranked_cqs(profile)
        selected = self.sync_cq_selection(rows)
        if selected is None:
            return None
        return rows[selected][1]

    def ranked_worked(self) -> list[WorkedStation]:
        return sorted(self.worked.values(), key=lambda worked: worked.worked_at, reverse=True)


def parse_udp_port(text: str) -> int:
    try:
        port = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid UDP port {text!r}") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"UDP port out of range: {port}")
    return port


def parse_port_list(text: str) -> list[int]:
    ports = []
    for raw_port in text.split(","):
        raw_port = raw_port.strip()
        if not raw_port:
            continue
        ports.append(parse_udp_port(raw_port))

    if not ports:
        raise argparse.ArgumentTypeError("at least one UDP port is required")
    return ports


def default_config_path() -> pathlib.Path:
    if os.name == "nt":
        base = pathlib.Path(os.environ.get("APPDATA", pathlib.Path.home() / "AppData" / "Roaming"))
        return base / "wsjtx-queue" / CONFIG_BASENAME
    return pathlib.Path.home() / ".config" / "wsjtx-queue" / CONFIG_BASENAME


def config_get(config: configparser.ConfigParser, section: str, option: str) -> str | None:
    if config.has_option(section, option):
        value = config.get(section, option).strip()
        return value or None
    return None


def config_bool(config: configparser.ConfigParser, section: str, option: str) -> bool | None:
    if not config.has_option(section, option):
        return None
    return config.getboolean(section, option)


def config_value(
    config: configparser.ConfigParser,
    section: str,
    option: str,
    convert: Callable[[str], object] = str,
) -> object | None:
    value = config_get(config, section, option)
    if value is None:
        return None
    return convert(value)


def load_config_defaults(path: pathlib.Path, explicit: bool = False) -> dict[str, object]:
    if not path.exists():
        if explicit:
            raise FileNotFoundError(path)
        return {}

    config = configparser.ConfigParser()
    with path.open(encoding="utf-8") as handle:
        config.read_file(handle)

    defaults: dict[str, object] = {"config": str(path)}
    mappings: tuple[tuple[str, str, str, Callable[[str], object]], ...] = (
        ("station", "call", "call", str),
        ("station", "call_match", "call_match", str),
        ("station", "grid", "grid", str),
        ("udp", "host", "host", str),
        ("udp", "port", "port", parse_udp_port),
        ("udp", "ports", "ports", parse_port_list),
        ("queue", "profile", "profile", str),
        ("queue", "view", "view", str),
        ("queue", "complete_on", "complete_on", str),
        ("queue", "completed_suppress", "completed_suppress", int),
        ("queue", "wanted", "wanted", str),
        ("queue", "wanted_boost", "wanted_boost", float),
        ("queue", "activation_boost", "activation_boost", float),
        ("queue", "activation_tags", "activation_tags", parse_activation_tags),
        ("queue", "max_age", "max_age", int),
        ("tx", "min", "tx_min", int),
        ("tx", "max", "tx_max", int),
        ("tx", "step", "tx_step", int),
        ("tx", "guard", "tx_guard", int),
        ("tx", "window", "tx_window", int),
        ("ui", "refresh", "refresh", float),
        ("ui", "max_udp_batch", "max_udp_batch", int),
    )
    for section, option, arg_name, convert in mappings:
        value = config_value(config, section, option, convert)
        if value is not None:
            defaults[arg_name] = value

    control = config_bool(config, "control", "enabled")
    if control is not None:
        defaults["control"] = control

    return defaults


def write_config(args: argparse.Namespace, path: pathlib.Path) -> None:
    config = configparser.ConfigParser()
    config["station"] = {
        "call": args.call,
        "call_match": args.call_match,
        "grid": args.grid,
    }
    config["udp"] = {
        "host": args.host,
        "ports": ",".join(str(port) for port in args.ports),
    }
    if args.port is not None:
        config["udp"]["port"] = str(args.port)

    config["queue"] = {
        "profile": args.profile,
        "view": args.view,
        "complete_on": args.complete_on,
        "completed_suppress": str(args.completed_suppress),
        "wanted_boost": str(args.wanted_boost),
        "activation_boost": str(args.activation_boost),
        "activation_tags": ",".join(sorted(args.activation_tags)),
        "max_age": str(args.max_age),
    }
    if args.wanted:
        config["queue"]["wanted"] = args.wanted

    config["tx"] = {
        "min": str(args.tx_min),
        "max": str(args.tx_max),
        "step": str(args.tx_step),
        "guard": str(args.tx_guard),
        "window": str(args.tx_window),
    }
    config["control"] = {"enabled": "yes" if args.control else "no"}
    config["ui"] = {
        "refresh": str(args.refresh),
        "max_udp_batch": str(args.max_udp_batch),
    }

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        config.write(handle)


def udp_socket(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((host, port))
    sock.setblocking(False)
    return sock


def udp_socket_from_ports(host: str, ports: Iterable[int]) -> tuple[socket.socket, int]:
    failures = []
    for port in ports:
        try:
            sock = udp_socket(host, port)
            return sock, sock.getsockname()[1]
        except OSError as exc:
            failures.append(f"{port}: {exc.strerror or exc}")

    raise OSError(f"could not bind UDP listener on {host}; tried {', '.join(failures)}")


def next_view(view: str) -> str:
    views = ["queue", "cqs", "both", "worked", "tx"]
    return views[(views.index(view) + 1) % len(views)]


def render_station_row(
    stdscr: curses.window,
    y: int,
    width: int,
    idx: int,
    score: float,
    station: Caller | CqStation,
    now: float,
    worked: bool = False,
    wanted: bool = False,
    attr: int = curses.A_NORMAL,
) -> None:
    age = now - station.last_seen
    dist = "-" if station.distance_km is None else f"{station.distance_km:.0f}"
    marks = f"{'!' if wanted else ' '}{'*' if worked else ' '}"
    line = (
        f"{idx:>2}{marks} {score:>7.1f} {station.call:<12} {station.grid or '-':<6} {dist:>6} "
        f"{station.snr:>4} {station.dt_seconds:>5.1f} {station.audio_hz:>5} "
        f"{station.heard_count:>5} {age:>5.0f}  {station.message}"
    )
    stdscr.addnstr(y, 0, line, width - 1, attr)


def render_table_header(stdscr: curses.window, y: int, width: int, label: str) -> int:
    stdscr.addnstr(y, 0, label, width - 1, curses.A_BOLD)
    y += 1
    stdscr.addnstr(
        y,
        0,
        # Two blank columns over the rows' wanted (!) and worked (*) marks.
        f"{'#':>2}{'':2} {'Score':>7} {'Call':<12} {'Grid':<6} {'km':>6} "
        f"{'SNR':>4} {'DT':>5} {'Hz':>5} {'Heard':>5} {'Age':>5}  Message",
        width - 1,
        curses.A_UNDERLINE,
    )
    return y + 1


def tx_bias_target(state: QueueState, profile: str) -> tuple[str, int | None]:
    if state.status_dx_call and state.status_rx_df is not None:
        return state.status_dx_call, state.status_rx_df

    cq = state.selected_cq(profile)
    if cq:
        return cq.call, cq.audio_hz

    callers = state.ranked(profile)
    if callers:
        caller = callers[0][1]
        return caller.call, caller.audio_hz

    return "", None


def render_tx_header(stdscr: curses.window, y: int, width: int, label: str) -> int:
    stdscr.addnstr(y, 0, label, width - 1, curses.A_BOLD)
    y += 1
    stdscr.addnstr(
        y,
        0,
        f"{'#':>2} {'Score':>7} {'TX Hz':>5} {'Clear':>7} {'Edge':>5} {'Target':<20} Why",
        width - 1,
        curses.A_UNDERLINE,
    )
    return y + 1


def render_tx_candidate(
    stdscr: curses.window,
    y: int,
    width: int,
    idx: int,
    candidate: TxCandidate,
    guard_hz: int,
    attr: int = curses.A_NORMAL,
) -> None:
    clear_text = "open" if candidate.clearance is None else str(candidate.clearance)
    if candidate.target_call and candidate.target_hz is not None and candidate.target_delta is not None:
        target_text = f"{candidate.target_call} {candidate.target_hz} d{candidate.target_delta}"
    else:
        target_text = "-"

    if candidate.clearance is None:
        why = "no recent decodes"
    else:
        status = "clear" if candidate.clearance >= guard_hz else "tight"
        why = f"{status}; nearest decode {candidate.clearance} Hz"
    if candidate.target_delta is not None:
        why += f"; near target {candidate.target_delta} Hz"
    if candidate.edge_clearance < guard_hz:
        why += f"; edge {candidate.edge_clearance} Hz"

    line = (
        f"{idx:>2} {candidate.score:>7.1f} {candidate.hz:>5} {clear_text:>7} "
        f"{candidate.edge_clearance:>5} {target_text:<20} {why}"
    )
    stdscr.addnstr(y, 0, line, width - 1, attr)


def render(
    stdscr: curses.window,
    state: QueueState,
    profile: str,
    view: str,
    host: str,
    port: int,
) -> None:
    state.screen_rows.clear()
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    now = time.time()
    status_age = "-" if not state.last_packet else f"{now - state.last_packet:4.1f}s"
    title = (
        f"WSJT-X Queue  call={state.my_call} grid={state.my_grid or '-'} "
        f"profile={profile} view={view} complete={state.complete_on} udp={host}:{port} last={status_age}"
    )
    if state.allow_tx:
        title = "F6 Reply (TX) | " + title
    stdscr.addnstr(0, 0, title, width - 1, curses.A_BOLD)
    stdscr.addnstr(
        1,
        0,
        "Keys: 1 SES  2 ARRL Digital  3 Field Day  4 POTA  v view  Up/Down select row  "
        "Enter set DX  T set Rx DF  c clear  q quit  tx view  ! wanted  * worked",
        width - 1,
        curses.A_DIM,
    )
    stdscr.addnstr(
        2,
        0,
        f"Packets {state.packet_count}  Decodes {state.decode_count}  Ignored {state.ignored_count}  "
        f"Queued {len(state.callers)}  CQs {len(state.cqs)}  Worked {len(state.worked)}",
        width - 1,
        curses.A_DIM,
    )
    if state.last_done:
        stdscr.addnstr(
            3,
            0,
            f"Last done: {state.last_done}  Logged packets: {state.logged_count}",
            width - 1,
            curses.A_DIM,
        )
    if state.last_error:
        stdscr.addnstr(3, 0, state.last_error, width - 1, curses.A_REVERSE)

    target_call, target_hz = tx_bias_target(state, profile)
    tx_candidates = state.tx_candidates(target_hz, target_call)
    tx_candidate = tx_candidates[0] if tx_candidates else None
    if tx_candidate is None:
        tx_line = "TX suggestion: unavailable; check --tx-min/--tx-max"
    elif tx_candidate.clearance is None:
        tx_line = f"TX suggestion: {tx_candidate.hz} Hz  no recent decodes in {state.tx_min_hz}-{state.tx_max_hz} Hz"
    else:
        status = "clear" if tx_candidate.clearance >= state.tx_guard_hz else "tight"
        tx_line = (
            f"TX suggestion: {tx_candidate.hz} Hz  nearest decode {tx_candidate.clearance} Hz  "
            f"{status}  window {state.tx_window}s  seen {tx_candidate.occupied_count}"
        )
    if tx_candidate and tx_candidate.target_call and tx_candidate.target_delta is not None:
        tx_line += f"  target {tx_candidate.target_call} d{tx_candidate.target_delta}"
    stdscr.addnstr(4, 0, tx_line, width - 1, curses.A_BOLD)

    y = 5
    if view in {"queue", "both"}:
        y = render_table_header(stdscr, y, width, "Callers")
        callers = state.ranked(profile)
        selected_caller_index = state.sync_caller_selection(callers)
        for idx, (score, caller) in enumerate(callers, start=1):
            if y >= height - 2:
                break
            attr = (
                curses.A_REVERSE | curses.A_BOLD
                if idx - 1 == selected_caller_index and (view != "both" or state.focus_caller)
                else curses.A_NORMAL
            )
            state.screen_rows[y] = caller
            render_station_row(
                stdscr,
                y,
                width,
                idx,
                score,
                caller,
                now,
                state.is_worked(caller.call),
                state.is_wanted(caller.call),
                attr,
            )
            y += 1
        if view == "both" and y < height - 2:
            y += 1

    if view in {"cqs", "both"} and y < height - 2:
        y = render_table_header(stdscr, y, width, "CQs / QRZs")
        cqs = state.ranked_cqs(profile)
        selected_cq_index = state.sync_cq_selection(cqs)
        for idx, (score, cq) in enumerate(cqs, start=1):
            if y >= height - 2:
                break
            attr = (
                curses.A_REVERSE | curses.A_BOLD
                if idx - 1 == selected_cq_index and (view != "both" or not state.focus_caller)
                else curses.A_NORMAL
            )
            state.screen_rows[y] = cq
            render_station_row(
                stdscr, y, width, idx, score, cq, now, state.is_worked(cq.call), state.is_wanted(cq.call), attr
            )
            y += 1

    if view == "worked" and y < height - 2:
        stdscr.addnstr(y, 0, "Worked", width - 1, curses.A_BOLD)
        y += 1
        stdscr.addnstr(
            y,
            0,
            f"{'#':>2} {'Call':<12} {'Count':>5} {'Age':>6}",
            width - 1,
            curses.A_UNDERLINE,
        )
        y += 1
        for idx, worked in enumerate(state.ranked_worked(), start=1):
            if y >= height - 2:
                break
            age = now - worked.worked_at
            line = f"{idx:>2} {worked.call:<12} {worked.count:>5} {age:>6.0f}"
            stdscr.addnstr(y, 0, line, width - 1)
            y += 1

    if view == "tx" and y < height - 2:
        if target_call and target_hz is not None:
            target_line = f"Target bias: near {target_call} at {target_hz} Hz"
        else:
            target_line = "Target bias: none; ranking uses local clear space and passband edges"
        stdscr.addnstr(y, 0, target_line, width - 1, curses.A_DIM)
        y += 1
        if y < height - 2:
            y = render_tx_header(stdscr, y, width, "TX Frequency Candidates")
        if not tx_candidates and y < height - 2:
            stdscr.addnstr(y, 0, "No TX candidates; check --tx-min/--tx-max.", width - 1, curses.A_REVERSE)
            y += 1
        for idx, candidate in enumerate(tx_candidates, start=1):
            if y >= height - 2:
                break
            attr = curses.A_BOLD if idx == 1 else curses.A_NORMAL
            render_tx_candidate(stdscr, y, width, idx, candidate, state.tx_guard_hz, attr)
            y += 1

    if state.last_packet:
        packet_age = f"{now - state.last_packet:4.1f}s ago"
    else:
        packet_age = "never"
    footer = f"WSJT-X last packet: {state.last_packet_name} {packet_age}" f" | {state.last_packet_detail or '-'}"
    if state.last_error:
        footer += f" | error: {state.last_error}"
    control_message = state.current_control_message()
    if control_message:
        footer = control_message + " | " + footer
    stdscr.addnstr(height - 1, 0, footer, width - 1, curses.A_REVERSE)
    stdscr.refresh()


def send_suggested_rx_df(sock: socket.socket, state: QueueState, profile: str, control_enabled: bool) -> None:
    if not control_enabled:
        state.set_control_message("control disabled; restart with --control")
        return

    target_call, target_hz = tx_bias_target(state, profile)
    candidates = state.tx_candidates(target_hz, target_call, limit=1)
    if not candidates:
        state.set_control_message("control not sent; no suggested frequency")
        return
    tx_hz = candidates[0].hz
    if not state.client_id:
        state.set_control_message("control not sent; no WSJT-X client id yet")
        return
    if not state.last_peer:
        state.set_control_message("control not sent; no WSJT-X peer address yet")
        return

    packet = configure_rx_df_packet(state.client_id, tx_hz)
    sock.sendto(packet, state.last_peer)
    state.set_control_message(
        f"sent Rx DF {tx_hz} Hz to {state.client_id} at {state.last_peer[0]}:{state.last_peer[1]}"
    )


def reply_packet(decode: Decode) -> bytes:
    """WSJT-X Reply (type 4), with the original decode and no keyboard modifiers."""
    return b"".join(
        (
            struct.pack(">III", MAGIC, SCHEMA, TYPE_REPLY),
            qutf8(decode.client_id),
            struct.pack(">IidI", decode.time_ms, decode.snr, decode.dt_seconds, decode.audio_hz),
            qutf8(decode.mode),
            qutf8(decode.original or decode.message),
            qbool(decode.low_confidence),
            b"\x00",
        )
    )


def send_reply(sock, state: QueueState, station: Caller | CqStation | None) -> None:
    if not state.allow_tx or sock is None:
        state.set_control_message("Reply disabled. Use --control --allow-tx in live mode")
        return
    if station is None or station.decode is None:
        state.set_control_message("No selected live decode")
        return
    rows = state.callers if isinstance(station, Caller) else state.cqs
    d = station.decode
    if (
        rows.get(station.call) is not station
        or time.time() - station.last_seen > state.max_age
        or not d.is_new
        or d.off_air
        or d.low_confidence
        or not station.peer
        or station.peer != state.last_peer
        or not d.client_id
        or d.client_id != state.client_id
    ):
        state.set_control_message("Reply blocked. Wait for a fresh decode from the current client")
        return
    try:
        sock.sendto(reply_packet(d), station.peer)
    except OSError as exc:
        state.set_control_message(f"Reply failed: {exc}")
        return
    state.set_control_message(f"Reply sent for {station.call}. Check Enable Tx in WSJT-X")


def station_click(state, station, x, y, timestamp):
    """Require two clicks on the same station even while rows re-rank."""
    previous = state.last_click
    if previous and previous[0] is station and previous[1:3] == (x, y) and 0 <= timestamp - previous[3] <= 0.45:
        state.last_click = None
        return True
    state.last_click = (station, x, y, timestamp)
    return False


def send_selected_dx(
    sock: socket.socket,
    state: QueueState,
    profile: str,
    view: str,
    control_enabled: bool,
) -> None:
    if not control_enabled:
        state.set_control_message("control disabled; restart with --control")
        return

    if view == "queue":
        station: Caller | CqStation | None = state.selected_caller(profile)
        station_kind = "caller"
    else:
        station = state.selected_cq(profile)
        station_kind = "CQ/QRZ station"

    if station is None:
        state.set_control_message(f"control not sent; no {station_kind} available")
        return
    if not state.client_id:
        state.set_control_message("control not sent; no WSJT-X client id yet")
        return
    if not state.last_peer:
        state.set_control_message("control not sent; no WSJT-X peer address yet")
        return

    packet = configure_dx_packet(state.client_id, station)
    sock.sendto(packet, state.last_peer)
    grid = f" {station.grid}" if station.grid else ""
    state.set_control_message(f"sent DX {station.call}{grid} at {station.audio_hz} Hz to {state.client_id}")


def process_udp_packet(state: QueueState, data: bytes, peer: tuple[str, int]) -> None:
    try:
        msg_type, payload = parse_packet(data)
        state.note_client(payload, peer)
        state.note_packet(msg_type)
        if msg_type == TYPE_STATUS and isinstance(payload, Status):
            state.note_status(payload)
        elif msg_type == TYPE_DECODE and isinstance(payload, Decode):
            state.add_decode(payload)
        elif msg_type in (TYPE_LOGGED_ADIF, TYPE_QSO_LOGGED) and isinstance(payload, LoggedCall):
            state.remove_logged_call(payload.call)
        elif msg_type == TYPE_CLEAR:
            state.callers.clear()
            state.cqs.clear()
            state.last_packet_detail = "cleared"
    except PacketError as exc:
        state.last_error = str(exc)


def process_pending_udp(sock: socket.socket, state: QueueState, max_packets: int) -> int:
    processed = 0
    while processed < max_packets:
        try:
            data, peer = sock.recvfrom(65535)
        except BlockingIOError:
            break
        process_udp_packet(state, data, peer)
        processed += 1
    return processed


def handle_key(
    key: int,
    sock: socket.socket,
    state: QueueState,
    profile: str,
    view: str,
    control_enabled: bool,
) -> tuple[str, str, bool]:
    keep_running = True
    if key == getattr(curses, "KEY_MOUSE", -2):
        try:
            _, x, y, _, buttons = curses.getmouse()
        except curses.error:
            return profile, view, True
        station = state.screen_rows.get(y)
        if station and buttons & curses.BUTTON1_PRESSED:
            state.focus_caller = isinstance(station, Caller)
            if state.focus_caller:
                state.selected_caller_call = station.call
            else:
                state.selected_cq_call = station.call
            if station_click(state, station, x, y, time.monotonic()):
                send_reply(sock, state, station)
        return profile, view, True
    state.last_click = None
    target_view = "queue" if view == "both" and state.focus_caller else view
    if key == curses.KEY_F6 or key == getattr(curses, "KEY_SENTER", -3):
        call = state.selected_caller_call if target_view == "queue" else state.selected_cq_call
        rows = state.callers if target_view == "queue" else state.cqs
        station = rows.get(call)
        if station and any(row is station for row in state.screen_rows.values()):
            send_reply(sock, state, station)
        else:
            state.set_control_message("Select a visible station first")
    elif key in (ord("q"), ord("Q")):
        keep_running = False
    elif key == ord("1"):
        profile = "ses"
    elif key == ord("2"):
        profile = "arrl-digital"
    elif key == ord("3"):
        profile = "field-day"
    elif key == ord("4"):
        profile = "pota"
    elif key in (ord("v"), ord("V")):
        state.screen_rows.clear()
        state.focus_caller = False
        view = next_view(view)
    elif key == curses.KEY_UP and target_view == "queue":
        state.move_caller_selection(profile, -1)
    elif key == curses.KEY_DOWN and target_view == "queue":
        state.move_caller_selection(profile, 1)
    elif key == curses.KEY_UP and target_view in {"cqs", "both"}:
        state.move_cq_selection(profile, -1)
    elif key == curses.KEY_DOWN and target_view in {"cqs", "both"}:
        state.move_cq_selection(profile, 1)
    elif key in (ord("t"), ord("T")):
        send_suggested_rx_df(sock, state, profile, control_enabled)
    elif key in (curses.KEY_ENTER, 10, 13):
        send_selected_dx(sock, state, profile, target_view, control_enabled)
    elif key in (ord("c"), ord("C")):
        state.callers.clear()
        state.cqs.clear()
    return profile, view, keep_running


def read_key(window):
    """Recognize Shift+Enter in CSI u and xterm modifyOtherKeys terminals."""
    key = window.getch()
    if key != 27:
        return key
    window.nodelay(True)
    sequences = ("[13;2u", "[27;2;13~")
    suffix = ""
    while any(seq.startswith(suffix) for seq in sequences):
        if suffix in sequences:
            return curses.KEY_F6
        code = window.getch()
        if code == -1:
            break
        suffix += chr(code)
    for char in reversed(suffix):
        curses.ungetch(ord(char))
    return key


def run_curses(stdscr: curses.window, args: argparse.Namespace) -> None:
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.nodelay(True)
    if hasattr(curses, "mousemask"):
        curses.mousemask(curses.BUTTON1_PRESSED)
        curses.mouseinterval(0)
    state = QueueState(
        args.call,
        args.grid,
        args.max_age,
        args.tx_min,
        args.tx_max,
        args.tx_step,
        args.tx_guard,
        args.tx_window,
        args.complete_on,
        args.completed_suppress,
        args.wanted_calls,
        args.wanted_boost,
        args.activation_boost,
        args.activation_tags,
        call_match=args.call_match,
    )
    state.set_control_enabled(args.control)
    state.allow_tx = args.allow_tx and args.control and not args.demo
    ports = [args.port] if args.port is not None else args.ports
    sock, bound_port = udp_socket_from_ports(args.host, ports)
    profile = args.profile
    view = args.view
    keep_running = True

    while keep_running:
        process_pending_udp(sock, state, args.max_udp_batch)

        render(stdscr, state, profile, view, args.host, bound_port)
        stdscr.timeout(max(1, int(args.refresh * 1000)))
        key = read_key(stdscr)
        if key != -1:
            profile, view, keep_running = handle_key(key, sock, state, profile, view, args.control)


def demo_packets(my_call: str) -> Iterable[Decode]:
    samples = [
        f"{my_call} W6S DM04",
        f"{my_call} K1ABC FN42",
        f"{my_call} JA1NUT PM95",
        f"{my_call} N6XYZ CM98",
        "CQ K7ZZZ CN87",
        "CQ POTA 7M2VAP QM05",
        "QRZ VE7DX CN89",
        f"{my_call} VE7DX CN89",
    ]
    for i, msg in enumerate(samples):
        yield Decode(
            "WSJT-X",
            True,
            0,
            [-3, -14, -20, 10, 1, -17, -8, -8][i],
            0.1 + i / 10,
            500 + i * 260,
            "FT8",
            msg,
        )


def run_demo(args: argparse.Namespace) -> None:
    state = QueueState(
        args.call,
        args.grid,
        args.max_age,
        args.tx_min,
        args.tx_max,
        args.tx_step,
        args.tx_guard,
        args.tx_window,
        args.complete_on,
        args.completed_suppress,
        args.wanted_calls,
        args.wanted_boost,
        args.activation_boost,
        args.activation_tags,
        call_match=args.call_match,
    )
    for decode in demo_packets(args.call):
        state.add_decode(decode)
    tx_hz, clearance, occupied_count = state.suggested_tx()
    clear_text = "open band" if clearance is None else f"nearest decode {clearance} Hz"
    print(f"TX suggestion: {tx_hz} Hz ({clear_text}, {occupied_count} decodes in passband)")
    for profile in SCORERS:
        print(f"\n{profile}")
        for score, caller in state.ranked(profile):
            dist = "-" if caller.distance_km is None else f"{caller.distance_km:.0f} km"
            print(f"{score:6.1f} {caller.call:8} {caller.grid:6} {dist:>8} {caller.snr:>4} dB  {caller.message}")
    print("\ncqs")
    for score, cq in state.ranked_cqs(args.profile):
        dist = "-" if cq.distance_km is None else f"{cq.distance_km:.0f} km"
        print(f"{score:6.1f} {cq.call:8} {cq.grid:6} {dist:>8} {cq.snr:>4} dB  {cq.message}")


def build_parser(defaults: dict[str, object]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rank stations calling you from WSJT-X UDP decodes.")
    parser.add_argument(
        "--config",
        default=str(default_config_path()),
        help="Config file path; default is the platform user config location",
    )
    parser.add_argument("--save-config", action="store_true", help="Write the current settings to --config and exit")
    parser.add_argument("--call-match", default="", help="Destination pattern (* or ?), defaults to exact --call")
    parser.add_argument("--call", help="Your callsign, e.g. AK6IM or K6C")
    parser.add_argument(
        "--grid",
        default="CM87um",
        help="Your Maidenhead grid, used for distance scoring",
    )
    parser.add_argument("--host", default="127.0.0.1", help="UDP bind host")
    parser.add_argument("--port", type=parse_udp_port, help="Single UDP port to bind; overrides --ports")
    parser.add_argument(
        "--ports",
        type=parse_port_list,
        default=parse_port_list("2237,2238"),
        help="Comma-separated UDP ports to try when --port is not set; default 2237,2238",
    )
    parser.add_argument("--profile", choices=sorted(SCORERS), default="ses")
    parser.add_argument(
        "--view",
        choices=("queue", "cqs", "both", "worked", "tx"),
        default="queue",
        help="Initial table view",
    )
    parser.add_argument(
        "--complete-on",
        choices=("log-or-73", "log-only", "73-only"),
        default="log-or-73",
        help="When to remove completed callers from the queue",
    )
    parser.add_argument(
        "--completed-suppress",
        type=int,
        default=600,
        help="Seconds to suppress re-adding calls after they complete",
    )
    parser.add_argument("--wanted", help="File of wanted callsigns to mark and boost in rankings")
    parser.add_argument("--wanted-boost", type=float, default=1000.0, help="Score boost for calls in --wanted")
    parser.add_argument(
        "--activation-boost",
        type=float,
        default=DEFAULT_ACTIVATION_BOOST,
        help="Score boost for activation-tagged CQ rows when using the pota profile",
    )
    parser.add_argument(
        "--activation-tags",
        type=parse_activation_tags,
        default=parse_activation_tags(DEFAULT_ACTIVATION_TAGS),
        help="Comma-separated CQ tags to boost in the pota profile; default POTA,SOTA",
    )
    parser.add_argument("--max-age", type=int, default=180, help="Drop callers after this many seconds")
    parser.add_argument("--tx-min", type=int, default=300, help="Lowest TX audio frequency to suggest")
    parser.add_argument(
        "--tx-max",
        type=int,
        default=2600,
        help="Highest TX audio frequency to suggest; use 2400 for older rigs",
    )
    parser.add_argument("--tx-step", type=int, default=10, help="TX suggestion frequency step")
    parser.add_argument("--tx-guard", type=int, default=80, help="Desired spacing from nearby decodes")
    parser.add_argument(
        "--tx-window",
        type=int,
        default=120,
        help="Seconds of recent decodes used for TX hole finding",
    )
    parser.add_argument(
        "--control",
        "--command",
        action="store_true",
        help="Enable WSJT-X UDP control hotkeys, including T to set Rx DF",
    )
    parser.add_argument("--refresh", type=float, default=0.25, help="UI refresh interval")
    parser.add_argument(
        "--max-udp-batch",
        type=int,
        default=DEFAULT_MAX_UDP_BATCH,
        help="Maximum UDP packets to process before checking keyboard input",
    )
    parser.add_argument("--demo", action="store_true", help="Print demo rankings and exit")
    parser.add_argument(
        "--allow-tx", action="store_true", help="Allow manual UDP Reply (may enable TX), requires --control"
    )
    parser.set_defaults(**defaults)
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.allow_tx and not args.control:
        parser.error("--allow-tx requires --control")
    if not args.call:
        parser.error("--call is required unless it is set in the config file")
    args.call = args.call.upper()
    if "*" in args.call or "?" in args.call:
        parser.error("Use --call-match for wildcards and --call for your station callsign")
    args.call_match = args.call_match.upper()
    if args.call_match and not valid_call_pattern(args.call_match):
        parser.error("Invalid --call-match pattern")
    args.grid = args.grid.upper()
    if args.profile not in SCORERS:
        parser.error(f"invalid profile {args.profile!r}; choose from {', '.join(sorted(SCORERS))}")
    if args.view not in {"queue", "cqs", "both", "worked", "tx"}:
        parser.error("invalid view; choose from queue, cqs, both, worked, tx")
    if args.complete_on not in {"log-or-73", "log-only", "73-only"}:
        parser.error("invalid complete_on; choose from log-or-73, log-only, 73-only")
    if args.max_udp_batch < 1:
        parser.error("--max-udp-batch must be at least 1")


def main() -> None:
    config_probe = argparse.ArgumentParser(add_help=False)
    config_probe.add_argument("--config", default=str(default_config_path()))
    config_args, _ = config_probe.parse_known_args()
    config_path = pathlib.Path(config_args.config).expanduser()
    explicit_config = any(arg == "--config" or arg.startswith("--config=") for arg in sys.argv[1:])

    try:
        defaults = load_config_defaults(config_path, explicit=explicit_config)
    except (OSError, configparser.Error, ValueError, argparse.ArgumentTypeError) as exc:
        config_probe.error(f"could not read config {config_path}: {exc}")

    parser = build_parser(defaults)
    args = parser.parse_args()
    validate_args(parser, args)

    if args.save_config:
        try:
            write_config(args, pathlib.Path(args.config).expanduser())
        except OSError as exc:
            parser.error(f"could not write config {args.config}: {exc}")
        print(f"Wrote config: {pathlib.Path(args.config).expanduser()}")
        return

    try:
        args.wanted_calls = load_wanted_calls(args.wanted) if args.wanted else set()
    except OSError as exc:
        parser.error(f"could not read --wanted file: {exc}")
    except ValueError as exc:
        parser.error(str(exc))

    if args.demo:
        run_demo(args)
        return

    curses.wrapper(run_curses, args)


if __name__ == "__main__":
    main()
