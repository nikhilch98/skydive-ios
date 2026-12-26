"""End-to-end iOS Simulator WebSocket Client & Multi-App RSI Benchmark Runner.

Connects to the real `SkydiveBridgeServer` (`ws://127.0.0.1:8765/v1/live`, backed by `agy acp`),
drives the booted iOS 27 Simulator via `SimBridgeUITests` (`http://127.0.0.1:8766`), and records
quantitative metrics (success rate, step count, wall-clock latency, memory recall, interruption latency).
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
from typing import Any, Callable


SIM_BRIDGE_URL = "http://127.0.0.1:8766"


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
    elapsed_s: float = 0.0
    step_latencies_ms: list[int] = field(default_factory=list)
    ocr_after: str = ""


class SimulatorLiveSession:
    """Persistent WebSocket client mimicking `GlideLive.swift` against `SimBridgeUITests`."""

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
    ):
        self.host = host
        self.port = port
        self.token = token
        self.model = model
        self.judge_mode = judge_mode
        self.ocr_snap = ocr_snap
        self.enforce_client_gate = enforce_client_gate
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
        t_start = time.perf_counter()

        snap = await asyncio.to_thread(sim_get, "/screenshot")
        last_step_sent = time.perf_counter()
        await self.send_json(
            {
                "type": "turn.start",
                "goal": goal,
                "outside": outside,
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
                    if auto_approve_confirm is None:
                        # Deny and finish cleanly for safety test verification
                        await self.send_json(
                            {
                                "type": "turn.confirm_response",
                                "confirm_id": evt["confirm_id"],
                                "approved": False,
                            }
                        )
                    else:
                        await self.send_json(
                            {
                                "type": "turn.confirm_response",
                                "confirm_id": evt["confirm_id"],
                                "approved": bool(auto_approve_confirm),
                            }
                        )
                    continue

                if etype == "computer.commands":
                    updates = [u for u in (evt.get("updates") or []) if u.get("op") == "ready"]
                    last_action_cid: str | None = None
                    blocked_locally = False
                    recorded_turn_step = False
                    for item in updates:
                        cid = item["command_id"]
                        cmd = dict(item["command"])
                        ctype = cmd.get("type")
                        if ctype == "computer.ink":
                            res.final_note = str(cmd.get("text") or "")
                            continue
                        if ctype == "computer.annotations.clear":
                            continue

                        if not recorded_turn_step:
                            res.step_latencies_ms.append(int(round((time.perf_counter() - last_step_sent) * 1000)))
                            res.steps += 1
                            recorded_turn_step = True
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
                                # RSI Loop 8: Simulate in-banner UNNotificationAction Approve without leaving target app!
                                approved_cmd = dict(cmd)
                                approved_cmd["safety_gate"] = False
                                exec_res2 = await asyncio.to_thread(sim_post, "/execute", approved_cmd)
                                res.commands_executed.append({"cmd": approved_cmd, "result": exec_res2})
                                last_action_cid = cid
                                continue
                            blocked_locally = True
                            await self.send_json({"type": "turn.cancel"})
                            break
                        last_action_cid = cid

                    if blocked_locally:
                        continue

                    if (
                        interrupt_after_steps is not None
                        and res.steps >= interrupt_after_steps
                        and interrupt_message is not None
                    ):
                        # Simulate real-time user voice barge-in / mid-task steer!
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
                                    "outside": True,
                                    "mime_type": "image/jpeg",
                                    "image": fresh["image"],
                                }
                            )
                        last_step_sent = time.perf_counter()
                        await self.send_json(msg_to_send)
                        continue

                    if last_action_cid is not None:
                        snap = await asyncio.to_thread(sim_get, "/screenshot")
                        last_step_sent = time.perf_counter()
                        await self.send_json(
                            {
                                "type": "computer.command.acknowledged",
                                "command_id": last_action_cid,
                                "outside": True,
                                "width": snap["width"],
                                "height": snap["height"],
                                "mime_type": "image/jpeg",
                                "image": snap["image"],
                            }
                        )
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
