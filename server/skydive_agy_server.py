#!/usr/bin/env python3
"""Authenticated HTTP + WebSocket bridge server routing Skydive iOS requests to `agy acp`."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import secrets
import socket
import sys
import uuid
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server.acp_bridge import (
    DEFAULT_MODEL,
    SUPPORTED_MODELS,
    AntigravityPlanner,
    BridgeError,
    PlannedDecision,
    SanitizedStep,
    login_status,
    make_action_command,
    make_ink_command,
    resolve_model,
)
from server.ws_proto import (
    HttpRequest,
    ProtocolError,
    WebSocketConnection,
    read_http_request,
    send_json_response,
)

MAX_STEPS_PER_TURN = 14


def load_or_create_token(explicit: str | None = None, state_dir: Path | None = None) -> str:
    env_tok = (explicit or os.environ.get("SKYDIVE_TOKEN") or "").strip()
    if env_tok:
        if len(env_tok) < 16:
            raise ValueError("SKYDIVE_TOKEN must be at least 16 characters")
        return env_tok
    folder = state_dir or (Path.home() / ".skydive-agy")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    token_file = folder / "token"
    if token_file.is_file():
        existing = token_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 24:
            return existing
    fresh = secrets.token_urlsafe(32)
    token_file.write_text(fresh + "\n", encoding="utf-8")
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    return fresh


def verify_bearer(req: HttpRequest, expected_token: str) -> bool:
    auth = req.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    supplied = auth[7:].strip()
    if not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8"))


def local_lan_addresses() -> list[str]:
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    return ips


@dataclass
class PendingConfirmation:
    confirm_id: str
    decision: PlannedDecision
    summary: str
    reason: str


@dataclass
class LiveTurnState:
    turn_id: str
    goal: str
    history: list[SanitizedStep] = field(default_factory=list)
    awaiting_command_id: str | None = None
    pending_confirm: PendingConfirmation | None = None
    steps_executed: int = 0


class LiveSessionHandler:
    """Drives one authenticated iPhone live session over WebSocket."""

    def __init__(self, ws: WebSocketConnection, planner: AntigravityPlanner, default_model: str = DEFAULT_MODEL):
        self.ws = ws
        self.planner = planner
        self.model = default_model
        self.allow_quick_launch = True
        self.allow_alarm_shortcut = False
        self.judge_mode = "smart"
        self.turn: LiveTurnState | None = None
        self._plan_task: asyncio.Task[None] | None = None

    async def run(self) -> None:
        try:
            while True:
                msg = await self.ws.recv_json()
                if msg is None:
                    break
                await self._handle_message(msg)
        except ProtocolError as exc:
            await self.ws.send_json({"type": "error", "error": {"code": "invalid_event", "message": str(exc)}})
        finally:
            self._cancel_plan()
            await self.ws.close()

    def _cancel_plan(self) -> None:
        if self._plan_task is not None and not self._plan_task.done():
            self._plan_task.cancel()
        self._plan_task = None

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        mtype = str(msg.get("type") or "")

        if mtype == "session.start":
            if raw_model := msg.get("model"):
                try:
                    self.model = resolve_model(str(raw_model))
                except ValueError as exc:
                    await self.ws.send_json({"type": "error", "error": {"code": "invalid_parameter", "message": str(exc)}})
                    return
            self.allow_quick_launch = bool(msg.get("quick_launch", True))
            self.allow_alarm_shortcut = bool(msg.get("alarm_shortcut", False))
            raw_judge = str(msg.get("judge_mode") or "smart").strip().lower()
            self.judge_mode = raw_judge if raw_judge in ("smart", "strict", "off") else "smart"
            try:
                await self.planner.warm_pool(self.model)
            except BridgeError as exc:
                await self.ws.send_json({"type": "error", "error": {"code": "authentication_error", "message": str(exc)}})
                return
            await self.ws.send_json({"type": "session.ready", "model": self.model, "judge_mode": self.judge_mode})
            return

        if mtype in ("turn.cancel", "session.pause"):
            self._cancel_plan()
            self.turn = None
            await self.ws.send_json({"type": "computer.turn.completed", "cancelled": True})
            return

        if mtype == "turn.start":
            self._cancel_plan()
            goal = str(msg.get("goal") or "").strip()
            image = str(msg.get("image") or "")
            width = int(msg.get("width") or 0)
            height = int(msg.get("height") or 0)
            outside = bool(msg.get("outside", False))
            mime = str(msg.get("mime_type") or "image/jpeg")
            if not goal or not image or width <= 0 or height <= 0:
                await self.ws.send_json(
                    {"type": "error", "error": {"code": "invalid_request_error", "message": "turn.start requires goal, image, width, height"}}
                )
                return
            turn_id = str(msg.get("turn_id") or uuid.uuid4().hex[:12])
            print(f"[turn {turn_id}] start (outside={outside}, size={width}x{height}, goal_chars={len(goal)})", flush=True)
            self.turn = LiveTurnState(turn_id=turn_id, goal=goal)
            await self.ws.send_json({"type": "computer.label.updated", "title": "Thinking…"})
            self._plan_task = asyncio.create_task(
                self._plan_and_dispatch(self.turn, image=image, mime=mime, width=width, height=height, outside=outside)
            )
            return

        if mtype == "computer.command.acknowledged":
            cid = str(msg.get("command_id") or "")
            turn = self.turn
            if turn is None or turn.awaiting_command_id != cid:
                return
            turn.awaiting_command_id = None
            image = str(msg.get("image") or "")
            width = int(msg.get("width") or 0)
            height = int(msg.get("height") or 0)
            outside = bool(msg.get("outside", True))
            mime = str(msg.get("mime_type") or "image/jpeg")
            if not image or width <= 0 or height <= 0:
                # Non-action ink acknowledgement or missing frame
                return
            if turn.steps_executed >= MAX_STEPS_PER_TURN:
                self.turn = None
                await self.ws.send_json(make_ink_command("[help] Reached the 14-step safety limit for one request. Say what to do next."))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
                return
            await self.ws.send_json({"type": "computer.label.updated", "title": "Checking screen…"})
            self._plan_task = asyncio.create_task(
                self._plan_and_dispatch(turn, image=image, mime=mime, width=width, height=height, outside=outside)
            )
            return

        if mtype == "turn.confirm_response":
            turn = self.turn
            confirm_id = str(msg.get("confirm_id") or "")
            approved = bool(msg.get("approved", False))
            if turn is None or turn.pending_confirm is None or turn.pending_confirm.confirm_id != confirm_id:
                return
            pending = turn.pending_confirm
            turn.pending_confirm = None
            if not approved:
                self.turn = None
                await self.ws.send_json(make_ink_command(f"[help] Cancelled: {pending.summary}."))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id, "cancelled": True})
                return
            await self._dispatch_approved_action(turn, pending.decision)
            return

    async def _plan_and_dispatch(
        self,
        turn: LiveTurnState,
        *,
        image: str,
        mime: str,
        width: int,
        height: int,
        outside: bool,
    ) -> None:
        try:
            decision = await self.planner.plan_step(
                goal=turn.goal,
                image_b64=image,
                mime_type=mime,
                width=width,
                height=height,
                outside_skydive=outside,
                history=turn.history,
                model=self.model,
                allow_quick_launch=self.allow_quick_launch,
                allow_alarm_shortcut=self.allow_alarm_shortcut,
                judge_mode=self.judge_mode,
            )
        except asyncio.CancelledError:
            return
        except (BridgeError, ValueError) as exc:
            if self.turn is turn:
                self.turn = None
                await self.ws.send_json(make_ink_command(f"[help] {exc}"))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id, "error": True})
            return

        if self.turn is not turn:
            return

        step_desc = (
            decision.sanitized_step.summary(turn.steps_executed + 1)
            if decision.sanitized_step
            else f"{turn.steps_executed + 1}. {decision.action}"
        )
        print(
            f"[turn {turn.turn_id}] {step_desc} "
            f"(planner={decision.planner_ms}ms, judge={decision.judge_ms}ms, confirm={decision.requires_confirmation})",
            flush=True,
        )

        if decision.note_text is not None:
            self.turn = None
            await self.ws.send_json(make_ink_command(decision.note_text))
            await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
            return

        if decision.requires_confirmation:
            confirm_id = f"cfm_{uuid.uuid4().hex[:12]}"
            summary = decision.confirm_summary or "Perform sensitive action"
            reason = decision.confirm_reason or "This action requires explicit confirmation on your iPhone."
            turn.pending_confirm = PendingConfirmation(
                confirm_id=confirm_id,
                decision=decision,
                summary=summary,
                reason=reason,
            )
            await self.ws.send_json(
                {
                    "type": "computer.confirm_request",
                    "turn_id": turn.turn_id,
                    "confirm_id": confirm_id,
                    "summary": summary,
                    "reason": reason,
                }
            )
            return

        await self._dispatch_approved_action(turn, decision)

    async def _dispatch_approved_action(self, turn: LiveTurnState, decision: PlannedDecision) -> None:
        if decision.command is None:
            return
        if decision.status:
            await self.ws.send_json({"type": "computer.label.updated", "title": decision.status})
        if decision.sanitized_step is not None:
            turn.history.append(decision.sanitized_step)
        turn.steps_executed += 1
        cid, payload = make_action_command(decision.command)
        turn.awaiting_command_id = cid
        await self.ws.send_json(payload)


class SkydiveBridgeServer:
    """Async HTTP + WebSocket bridge server."""

    def __init__(
        self,
        *,
        token: str,
        planner: AntigravityPlanner,
        host: str = "0.0.0.0",
        port: int = 8765,
        default_model: str = DEFAULT_MODEL,
    ):
        self.token = token
        self.planner = planner
        self.host = host
        self.port = port
        self.default_model = resolve_model(default_model)
        self._server: asyncio.Server | None = None

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        bind_host: str | None = None if self.host in ("", "0.0.0.0", "::") else self.host
        self._server = await asyncio.start_server(self._handle_client, bind_host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.planner.close()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await read_http_request(reader)
            if req is None:
                writer.close()
                return

            path = req.path.split("?", 1)[0]
            peer = writer.get_extra_info("peername")
            peer_ip = peer[0] if isinstance(peer, tuple) and peer else "client"
            if req.method == "GET" and path == "/health":
                await send_json_response(writer, HTTPStatus.OK, {"ok": True})
                writer.close()
                await writer.wait_closed()
                return

            if not verify_bearer(req, self.token):
                print(f"[auth] 401 rejected {req.method} {path} from {peer_ip}", flush=True)
                await send_json_response(
                    writer,
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Unauthorized. Provide a valid Authorization: Bearer <token> header."},
                    extra_headers={"WWW-Authenticate": 'Bearer realm="skydive-agy"'},
                )
                writer.close()
                await writer.wait_closed()
                return

            if req.method == "GET" and path == "/v1/status":
                print(f"[http] GET /v1/status from {peer_ip}", flush=True)
                exe = self.planner.resolved_agy_bin()
                signed_in = True
                if self.planner._transport_factory is None:
                    signed_in = bool(exe) and (await asyncio.to_thread(login_status, exe) == "signed-in")
                await send_json_response(
                    writer,
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "agy_found": exe is not None or self.planner._transport_factory is not None,
                        "signed_in": signed_in,
                        "default_model": self.default_model,
                        "models": SUPPORTED_MODELS,
                    },
                )
                writer.close()
                await writer.wait_closed()
                return

            if req.method == "POST" and path == "/v1/agent/step":
                await self._handle_agent_step(req, writer)
                writer.close()
                await writer.wait_closed()
                return

            if path == "/v1/live" and req.is_websocket_upgrade:
                print(f"[live] WebSocket session connected from {peer_ip}", flush=True)
                ws = await WebSocketConnection.accept(req, reader, writer)
                handler = LiveSessionHandler(ws, self.planner, default_model=self.default_model)
                await handler.run()
                print(f"[live] WebSocket session closed from {peer_ip}", flush=True)
                return

            await send_json_response(writer, HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown route {path}"})
            writer.close()
            await writer.wait_closed()
        except ProtocolError as exc:
            try:
                await send_json_response(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except OSError:
                pass
            writer.close()
        except Exception as exc:
            try:
                await send_json_response(writer, HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
            except OSError:
                pass
            writer.close()

    async def _handle_agent_step(self, req: HttpRequest, writer: asyncio.StreamWriter) -> None:
        try:
            body = json.loads(req.body.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except ValueError as exc:
            await send_json_response(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        goal = str(body.get("goal") or "").strip()
        image = str(body.get("image") or "")
        mime = str(body.get("mime_type") or "image/png")
        width = int(body.get("width") or 1179)
        height = int(body.get("height") or 2556)
        raw_hist = body.get("history") if isinstance(body.get("history"), list) else []
        history = [s for item in raw_hist if (s := SanitizedStep.from_wire(item)) is not None]
        model = str(body.get("model") or self.default_model)
        judge_mode = str(body.get("judge_mode") or "smart")

        try:
            decision = await self.planner.plan_step(
                goal=goal,
                image_b64=image,
                mime_type=mime,
                width=width,
                height=height,
                outside_skydive=bool(body.get("outside", True)),
                history=history,
                model=model,
                allow_quick_launch=False,
                allow_alarm_shortcut=False,
                judge_mode=judge_mode,
            )
        except (BridgeError, ValueError) as exc:
            await send_json_response(writer, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return

        step_payload = dict(decision.legacy_agent_step)
        if decision.requires_confirmation:
            step_payload = {
                "action": "confirm",
                "summary": decision.confirm_summary or "Confirm sensitive action",
                "reason": decision.confirm_reason or "Sensitive action requires confirmation.",
                "proposed": decision.legacy_agent_step,
            }
        await send_json_response(writer, HTTPStatus.OK, {"ok": True, "step": step_payload, "status": decision.status})


async def _amain(args: argparse.Namespace) -> int:
    token = load_or_create_token(args.token)
    planner = AntigravityPlanner(agy_bin=args.agy_bin)
    exe = planner.resolved_agy_bin()
    auth_state = login_status(exe) if exe else "not-found"

    srv = SkydiveBridgeServer(
        token=token,
        planner=planner,
        host=args.host,
        port=args.port,
        default_model=args.model,
    )
    await srv.start()
    lans = local_lan_addresses()
    urls = [f"http://{ip}:{srv.bound_port}" for ip in lans] or [f"http://127.0.0.1:{srv.bound_port}"]

    print("============================================================")
    print(" Skydive Antigravity Bridge Server")
    print("============================================================")
    print(f" Default model : {srv.default_model}")
    print(f" agy binary    : {exe or 'NOT FOUND (install Antigravity CLI)'}")
    print(f" agy sign-in   : {auth_state}")
    for u in urls:
        print(f" Server URL    : {u}")
    print(f" Bearer Token  : {token}")
    print("============================================================")
    print("Enter the Server URL and Bearer Token in Skydive Settings on your iPhone.")
    print("Press Ctrl+C to stop.\n")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        import signal

        if hasattr(signal, sig_name):
            try:
                loop.add_signal_handler(getattr(signal, sig_name), stop_event.set)
            except NotImplementedError:
                pass
    await stop_event.wait()
    print("\nShutting down Skydive Antigravity Bridge Server...")
    await srv.stop()
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Skydive Antigravity (`agy acp`) bridge server.")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Default Antigravity model (default: {DEFAULT_MODEL})")
    parser.add_argument("--token", default=None, help="Bearer token (or set SKYDIVE_TOKEN; auto-generated in ~/.skydive-agy/token)")
    parser.add_argument("--agy-bin", default=None, help="Absolute path to agy binary (or set SKYDIVE_AGY_BIN)")
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(_amain(args)))
    except KeyboardInterrupt:
        raise SystemExit(0)


if __name__ == "__main__":
    main()
