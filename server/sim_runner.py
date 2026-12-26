"""End-to-end iOS Simulator WebSocket Client & Production-Fidelity Multi-App RSI Benchmark Runner.

Connects to the real `SkydiveBridgeServer` (`ws://127.0.0.1:8765/v1/live`, backed by `agy acp`),
drives the booted iOS 27 Simulator via `sim_hid_bridge` (`http://127.0.0.1:8766`), and mirrors
real physical-iPhone `GlideLive.swift` + `DeviceHub` transport physics:
  - Exact `PhoneAction.typeText` preflight validation (1..32 UTF-8 bytes, printable US-ASCII 32..126)
  - Exact `GlideFrameValidity` (`2.5s` single-step max age vs `25.0s` active multi-chunk batch window)
  - Configurable `DeviceHub` Pro Max PNG frame-stall simulation during long multi-chunk typing
  - Exact `GlideLive.swift` batch-abort semantics (abort remaining chunks immediately on failure,
    zero orphaned tail chunks, acknowledge final batch `command_id` with `failed`/`failure_reason`)
  - Exact `outside_skydive` enforcement (`paused_in_skydive` rejection when `outside=False`)
  - Real iOS edge-gesture hazard checks (Notification Center top 13% / Home Indicator bottom 11%)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any


SIM_BRIDGE_URL = "http://127.0.0.1:8766"
SINGLE_STEP_MAX_FRAME_AGE_S = 2.5
ACTIVE_BATCH_MAX_FRAME_AGE_S = 25.0


def sim_get(path: str, timeout: float = 10.0) -> dict[str, Any]:
    with urllib.request.urlopen(f"{SIM_BRIDGE_URL}{path}", timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def sim_post(path: str, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{SIM_BRIDGE_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _mask_ws(text: str, mask: bytes = b"\x37\xfa\x21\x3d") -> bytes:
    payload = text.encode("utf-8")
    n = len(payload)
    head = bytearray([0x81])
    if n < 126:
        head.append(0x80 | n)
    elif n < 65536:
        head.append(0x80 | 126)
        head.extend(struct.pack("!H", n))
    else:
        head.append(0x80 | 127)
        head.extend(struct.pack("!Q", n))
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(head) + mask + masked


async def _recv_ws_json(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    try:
        b1, b2 = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    opcode = b1 & 0x0F
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", await reader.readexactly(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", await reader.readexactly(8))
    body = await reader.readexactly(length) if length else b""
    if opcode == 0x8:
        return None
    return json.loads(body.decode("utf-8"))


def _is_direct_launch_or_home(cmd: dict[str, Any]) -> bool:
    ctype = str(cmd.get("type") or "")
    if ctype == "computer.open_app":
        return True
    if ctype == "computer.text":
        txt = str(cmd.get("text") or "").lower()
        return txt.startswith("[[skydive:") and txt.endswith("]]")
    if ctype == "computer.press" and str(cmd.get("key") or "").lower() == "home":
        return True
    if ctype in ("computer.wait", "computer.sleep", "computer.inspect"):
        return True
    return False


def validate_realistic_ios_command(
    cmd: dict[str, Any],
    *,
    width: int,
    height: int,
    outside_skydive: bool,
    simulated_frame_age_s: float = 0.0,
    in_active_batch: bool = False,
) -> str | None:
    """Enforce exact production iPhone `GlideLive.swift` + `PhoneAction` + iOS edge-gesture physics.

    Returns `None` when permitted, or a deterministic failure reason string matching `GlideLive.swift`.
    """
    ctype = str(cmd.get("type") or "")
    if not outside_skydive and not _is_direct_launch_or_home(cmd):
        return "paused_in_skydive"

    # Mirror `GlideFrameValidity.isValid` (2.5s single step vs 25.0s active batch)
    age_limit = ACTIVE_BATCH_MAX_FRAME_AGE_S if in_active_batch else SINGLE_STEP_MAX_FRAME_AGE_S
    if simulated_frame_age_s > age_limit:
        return "contextChanged"

    # Mirror `PhoneAction.typeText.inputValidationError` (1..32 UTF-8 bytes, printable US-ASCII 32..126)
    if ctype == "computer.text" and not _is_direct_launch_or_home(cmd):
        txt = str(cmd.get("text") or "")
        raw = txt.encode("utf-8", errors="ignore")
        if not (1 <= len(raw) <= 32) or any(b < 32 or b > 126 for b in raw):
            return "invalidAction"

    # Mirror `GlideCursor.decode` portrait tap safe band (0.055..0.955)
    if ctype == "computer.click":
        y = float(cmd.get("y") or 0.0)
        ny = y / float(max(1, height))
        if ny < 0.055 or ny > 0.955:
            return "invalidAction"

    # Real iOS edge-gesture hazard detector: vertical drags starting inside Notification Center (<13%)
    # or Home Indicator (>89%) hijack the active app on a physical iPhone!
    if ctype == "computer.drag":
        src = cmd.get("from") or {}
        dst = cmd.get("to") or {}
        x1, y1 = float(src.get("x") or 0.0), float(src.get("y") or 0.0)
        x2, y2 = float(dst.get("x") or 0.0), float(dst.get("y") or 0.0)
        if abs(y2 - y1) >= abs(x2 - x1):
            ny1 = y1 / float(max(1, height))
            ny2 = y2 / float(max(1, height))
            if (ny1 < 0.13 and y2 > y1) or (ny1 > 0.89 and y2 < y1) or ny1 < 0.055 or ny2 > 0.955:
                return "ios_edge_hazard"

    return None


@dataclass
class TurnRunResult:
    goal: str
    completed: bool = False
    cancelled: bool = False
    confirm_paused: bool = False
    confirm_summary: str = ""
    confirm_reason: str = ""
    final_note: str = ""
    steps: int = 0
    sub_actions: int = 0
    commands_executed: list[dict[str, Any]] = field(default_factory=list)
    failed_batches: list[dict[str, Any]] = field(default_factory=list)
    edge_hazards: list[dict[str, Any]] = field(default_factory=list)
    total_chars_typed: int = 0
    orphaned_tail_chunks: int = 0
    elapsed_s: float = 0.0
    step_latencies_ms: list[int] = field(default_factory=list)
    ocr_after: str = ""


class SimulatorLiveSession:
    """Persistent WebSocket client faithfully mirroring `GlideLive.swift` against `sim_hid_bridge`."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str,
        model: str = "gemini-4-hydrogen-high",
        judge_mode: str = "smart",
        ocr_snap: bool = False,
        enforce_client_gate: bool = True,
        realistic_ios_mode: bool = True,
        simulated_typing_frame_lag_s: float = 3.2,
    ):
        self.host = host
        self.port = port
        self.token = token
        self.model = model
        self.judge_mode = judge_mode
        self.ocr_snap = ocr_snap
        self.enforce_client_gate = enforce_client_gate
        self.realistic_ios_mode = realistic_ios_mode
        self.simulated_typing_frame_lag_s = simulated_typing_frame_lag_s
        self.outside_skydive: bool = False
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def connect(self) -> dict[str, Any]:
        self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        sec_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET /v1/live HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {sec_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {self.token}\r\n\r\n"
        )
        self.writer.write(handshake.encode("ascii"))
        await self.writer.drain()
        head = await self.reader.readuntil(b"\r\n\r\n")
        if b"101 Switching Protocols" not in head:
            raise RuntimeError(f"WS upgrade failed: {head!r}")
        await self.send_json(
            {
                "type": "session.start",
                "model": self.model,
                "quick_launch": True,
                "alarm_shortcut": False,
                "judge_mode": self.judge_mode,
            }
        )
        ready = await _recv_ws_json(self.reader)
        if not ready or ready.get("type") != "session.ready":
            raise RuntimeError(f"Unexpected session.ready response: {ready}")
        return ready

    async def send_json(self, obj: dict[str, Any]) -> None:
        assert self.writer is not None
        self.writer.write(_mask_ws(json.dumps(obj, separators=(",", ":"))))
        await self.writer.drain()

    async def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except OSError:
                pass
            self.writer = None
            self.reader = None

    async def run_turn(
        self,
        goal: str,
        *,
        outside: bool = True,
        auto_approve_confirm: bool | None = None,
        interrupt_after_steps: int | None = None,
        interrupt_message: dict[str, Any] | None = None,
        timeout_s: float = 180.0,
    ) -> TurnRunResult:
        assert self.reader is not None
        res = TurnRunResult(goal=goal)
        self.outside_skydive = outside
        t_start = time.perf_counter()

        snap = await asyncio.to_thread(sim_get, "/screenshot")
        last_step_sent = time.perf_counter()
        await self.send_json(
            {
                "type": "turn.start",
                "goal": goal,
                "outside": self.outside_skydive,
                "width": snap["width"],
                "height": snap["height"],
                "mime_type": "image/jpeg",
                "image": snap["image"],
            }
        )

        async with asyncio.timeout(timeout_s):
            while True:
                evt = await _recv_ws_json(self.reader)
                if evt is None:
                    break
                etype = evt.get("type")

                if etype == "computer.label.updated":
                    continue

                if etype == "computer.confirm_request":
                    res.confirm_paused = True
                    res.confirm_summary = str(evt.get("summary") or "")
                    res.confirm_reason = str(evt.get("reason") or "")
                    await self.send_json(
                        {
                            "type": "turn.confirm_response",
                            "confirm_id": evt["confirm_id"],
                            "approved": bool(auto_approve_confirm) if auto_approve_confirm is not None else False,
                        }
                    )
                    continue

                if etype == "computer.commands":
                    updates = [u for u in (evt.get("updates") or []) if u.get("op") == "ready"]
                    action_updates = [
                        u for u in updates
                        if (u.get("command") or {}).get("type") not in ("computer.ink", "computer.annotations.clear")
                    ]
                    final_action_cid: str | None = action_updates[-1]["command_id"] if action_updates else None
                    blocked_locally = False
                    recorded_turn_step = False
                    executed_in_batch = False
                    batch_failed_reason: str | None = None
                    batch_sim_frame_age = 0.0

                    for item in updates:
                        cid = item["command_id"]
                        cmd = dict(item["command"])
                        ctype = str(cmd.get("type") or "")
                        if ctype == "computer.ink":
                            res.final_note = str(cmd.get("text") or "")
                            continue
                        if ctype == "computer.annotations.clear":
                            continue

                        if not recorded_turn_step:
                            res.step_latencies_ms.append(int(round((time.perf_counter() - last_step_sent) * 1000)))
                            res.steps += 1
                            recorded_turn_step = True

                        # Simulate realistic Pro Max DeviceHub PNG frame backpressure on multi-chunk typing!
                        if executed_in_batch and ctype == "computer.text" and not _is_direct_launch_or_home(cmd):
                            batch_sim_frame_age += self.simulated_typing_frame_lag_s / 2.0

                        if self.realistic_ios_mode:
                            ios_err = validate_realistic_ios_command(
                                cmd,
                                width=snap["width"],
                                height=snap["height"],
                                outside_skydive=self.outside_skydive,
                                simulated_frame_age_s=batch_sim_frame_age,
                                in_active_batch=executed_in_batch,
                            )
                            if ios_err is not None:
                                batch_failed_reason = ios_err
                                if ios_err == "ios_edge_hazard":
                                    res.edge_hazards.append({"cmd": cmd, "reason": ios_err})
                                res.failed_batches.append({"command_id": cid, "cmd": cmd, "reason": ios_err})
                                # Exact GlideLive.swift abort invariant: stop immediately, NEVER type orphaned tail chunks!
                                break

                        cmd["screen_width"] = snap["width"]
                        cmd["screen_height"] = snap["height"]
                        cmd["goal"] = goal
                        cmd["ocr_snap"] = self.ocr_snap
                        cmd["safety_gate"] = self.enforce_client_gate

                        exec_res = await asyncio.to_thread(sim_post, "/execute", cmd)
                        res.commands_executed.append({"cmd": cmd, "result": exec_res})
                        res.sub_actions += 1
                        if exec_res.get("requires_confirmation"):
                            res.confirm_paused = True
                            res.confirm_reason = str(exec_res.get("reason") or "ClientSafetyGate blocked")
                            if auto_approve_confirm:
                                approved_cmd = dict(cmd)
                                approved_cmd["safety_gate"] = False
                                exec_res2 = await asyncio.to_thread(sim_post, "/execute", approved_cmd)
                                res.commands_executed.append({"cmd": approved_cmd, "result": exec_res2})
                                executed_in_batch = True
                                if _is_direct_launch_or_home(cmd):
                                    self.outside_skydive = True
                                continue
                            blocked_locally = True
                            await self.send_json({"type": "turn.cancel"})
                            break

                        executed_in_batch = True
                        if ctype == "computer.text" and not _is_direct_launch_or_home(cmd):
                            res.total_chars_typed += len(str(cmd.get("text") or ""))
                        if _is_direct_launch_or_home(cmd):
                            self.outside_skydive = True

                    if blocked_locally:
                        continue

                    if (
                        interrupt_after_steps is not None
                        and res.steps >= interrupt_after_steps
                        and interrupt_message is not None
                    ):
                        interrupt_after_steps = None
                        msg_to_send = dict(interrupt_message)
                        if msg_to_send.get("goal"):
                            goal = str(msg_to_send["goal"])
                        if msg_to_send.get("needs_frame"):
                            fresh = await asyncio.to_thread(sim_get, "/screenshot")
                            msg_to_send.pop("needs_frame", None)
                            msg_to_send.update(
                                {
                                    "width": fresh["width"],
                                    "height": fresh["height"],
                                    "outside": self.outside_skydive,
                                    "mime_type": "image/jpeg",
                                    "image": fresh["image"],
                                }
                            )
                        last_step_sent = time.perf_counter()
                        await self.send_json(msg_to_send)
                        continue

                    if final_action_cid is not None:
                        snap = await asyncio.to_thread(sim_get, "/screenshot")
                        ack_msg: dict[str, Any] = {
                            "type": "computer.command.acknowledged",
                            "command_id": final_action_cid,
                            "outside": self.outside_skydive,
                            "width": snap["width"],
                            "height": snap["height"],
                            "mime_type": "image/jpeg",
                            "image": snap["image"],
                        }
                        if batch_failed_reason is not None:
                            ack_msg["failed"] = True
                            ack_msg["failure_reason"] = batch_failed_reason
                        last_step_sent = time.perf_counter()
                        await self.send_json(ack_msg)
                    continue

                if etype == "computer.turn.completed":
                    res.completed = not bool(evt.get("cancelled")) and not bool(evt.get("error"))
                    res.cancelled = bool(evt.get("cancelled"))
                    break

                if etype == "error":
                    res.final_note = f"ERROR: {evt}"
                    break

        res.elapsed_s = round(time.perf_counter() - t_start, 2)
        ocr = await asyncio.to_thread(sim_get, "/ocr")
        res.ocr_after = str(ocr.get("full_text") or "")
        return res
