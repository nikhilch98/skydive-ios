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
import time
import uuid
from dataclasses import asdict, dataclass, field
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
    make_action_commands,
    make_ink_command,
    resolve_model,
)
from server.decisions_engine import DEFAULT_DECISION_MODEL
from server.keyboard_awareness import KeyboardState, detect_ios_keyboard
from server.vision_ocr import warm_vision_ocr
from server.local_reflex import try_local_reflex
from server.memory_store import (
    PersistentMemoryStore,
    SessionEpisodicMemory,
    WorkingScratchpad,
)
from server.screen_diff import (
    build_step_feedback,
    compute_screen_fingerprint,
    diff_fingerprints,
)
from server.scroll_tracker import analyze_scroll_and_loading
from server.ws_proto import (
    HttpRequest,
    ProtocolError,
    WebSocketConnection,
    read_http_request,
    send_json_response,
)

MAX_STEPS_PER_TURN = 32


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
    started_at: float = field(default_factory=time.perf_counter)
    history: list[SanitizedStep] = field(default_factory=list)
    awaiting_command_id: str | None = None
    pending_confirm: PendingConfirmation | None = None
    steps_executed: int = 0
    last_fingerprint: bytes | None = None
    scratchpad: WorkingScratchpad = field(default_factory=WorkingScratchpad)
    steer_notice: str | None = None
    subgoals: list[dict[str, str]] = field(default_factory=list)
    completion_verified: bool = False
    approved_sensitive_points: list[tuple[int, int]] = field(default_factory=list)
    approved_typed_texts: set[str] = field(default_factory=set)
    just_executed_confirmed: bool = False
    keyboard_state: KeyboardState = field(default_factory=lambda: KeyboardState(False, 1000, 0.0))
    reflex_completion_msg: str | None = None

    def format_subgoals(self) -> str:
        if not self.subgoals:
            return ""
        marks = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
        return " | ".join(
            f"{marks.get(sg.get('status', 'pending'), '[ ]')} {i + 1}. {sg.get('goal', '')}"
            for i, sg in enumerate(self.subgoals)
        )

    def incomplete_subgoals(self) -> list[str]:
        return [sg["goal"] for sg in self.subgoals if sg.get("status") != "done"]


class LiveSessionHandler:
    """Drives one authenticated iPhone live session over WebSocket."""

    def __init__(
        self,
        ws: WebSocketConnection,
        planner: AntigravityPlanner,
        memory_store: PersistentMemoryStore,
        default_model: str = DEFAULT_MODEL,
        *,
        session_id: str | None = None,
        peer_ip: str = "client",
    ):
        self.ws = ws
        self.planner = planner
        self.memory_store = memory_store
        ep_path = memory_store.path.parent / "episodes.json"
        self.episodic = SessionEpisodicMemory(maxlen=6, persist_path=ep_path)
        self.model = default_model
        self.session_id = session_id or uuid.uuid4().hex[:10]
        self.peer_ip = peer_ip
        self.connected_at = time.time()
        self.allow_quick_launch = True
        self.allow_alarm_shortcut = False
        self.judge_mode = "smart"
        self.turn: LiveTurnState | None = None
        self.suspended_turn: LiveTurnState | None = None
        self.active_app: str | None = self._infer_recent_app()
        self.last_turn_result: dict[str, Any] | None = None
        self._turn_done_waiters: list[asyncio.Future[dict[str, Any]]] = []
        self._plan_task: asyncio.Task[None] | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "peer_ip": self.peer_ip,
            "connected_at": round(self.connected_at, 2),
            "model": self.model,
            "judge_mode": self.judge_mode,
            "active_app": self.active_app,
            "turn_busy": self.turn is not None,
            "active_goal": self.turn.goal if self.turn is not None else None,
            "steps_executed": self.turn.steps_executed if self.turn is not None else 0,
            "pending_confirmation": (
                self.turn.pending_confirm.summary
                if self.turn is not None and self.turn.pending_confirm is not None
                else None
            ),
            "last_turn_result": self.last_turn_result,
        }

    def _notify_turn_finished(
        self,
        turn: LiveTurnState | None,
        *,
        reply: str = "",
        cancelled: bool = False,
        interrupted: bool = False,
        paused_task: bool = False,
        error: bool = False,
    ) -> None:
        result = {
            "ok": not error,
            "session_id": self.session_id,
            "turn_id": turn.turn_id if turn is not None else "",
            "goal": turn.goal if turn is not None else "",
            "steps": turn.steps_executed if turn is not None else 0,
            "history": [s.summary(i + 1) for i, s in enumerate(turn.history)] if turn is not None else [],
            "reply": reply,
            "active_app": self.active_app,
            "working_facts": dict(turn.scratchpad.items) if turn is not None else {},
            "elapsed_s": round(time.perf_counter() - turn.started_at, 2) if turn is not None else 0.0,
            "cancelled": cancelled,
            "interrupted": interrupted,
            "paused_task": paused_task,
            "error": error,
        }
        self.last_turn_result = result
        waiters = self._turn_done_waiters
        self._turn_done_waiters = []
        for fut in waiters:
            if not fut.done():
                fut.set_result(result)

    async def inject_test_goal(
        self,
        goal: str,
        *,
        wait: bool = False,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        clean = goal.strip()
        if not clean:
            raise ValueError("goal must not be empty")
        waiter: asyncio.Future[dict[str, Any]] | None = None
        if wait:
            waiter = asyncio.get_running_loop().create_future()
            self._turn_done_waiters.append(waiter)
        print(f"[test {self.session_id}] injecting goal ({len(clean)} chars, wait={wait}) -> {self.peer_ip}", flush=True)
        try:
            await self.ws.send_json({"type": "test.inject_goal", "goal": clean})
        except Exception:
            if waiter is not None and waiter in self._turn_done_waiters:
                self._turn_done_waiters.remove(waiter)
            raise
        if waiter is None:
            return {
                "ok": True,
                "dispatched": True,
                "session_id": self.session_id,
                "peer_ip": self.peer_ip,
                "goal": clean,
            }
        try:
            async with asyncio.timeout(max(1.0, min(600.0, float(timeout_s)))):
                return await waiter
        except TimeoutError:
            if waiter in self._turn_done_waiters:
                self._turn_done_waiters.remove(waiter)
            return {
                "ok": False,
                "timed_out": True,
                "session_id": self.session_id,
                "goal": clean,
                "snapshot": self.snapshot(),
            }

    def _infer_recent_app(self) -> str | None:
        from server.acp_bridge import DIRECT_LAUNCH_APPS

        for ep in reversed(self.episodic.turns):
            low = str(ep.goal or "").lower()
            for app in DIRECT_LAUNCH_APPS:
                if app in low:
                    return app
        return None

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
            waiters = self._turn_done_waiters
            self._turn_done_waiters = []
            for fut in waiters:
                if not fut.done():
                    fut.set_result({"ok": False, "disconnected": True, "session_id": self.session_id})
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

        if mtype == "turn.pause_task":
            self._cancel_plan()
            if self.turn is not None:
                paused = self.turn
                paused.awaiting_command_id = None
                self.suspended_turn = paused
                self.turn = None
                msg_txt = "Paused current task. Say 'continue' when ready to resume."
                await self.ws.send_json(make_ink_command(msg_txt))
                await self.ws.send_json({"type": "computer.turn.completed", "paused_task": True})
                self._notify_turn_finished(paused, reply=msg_txt, paused_task=True)
            return

        if mtype == "turn.resume_task":
            self._cancel_plan()
            image = str(msg.get("image") or "")
            width = int(msg.get("width") or 0)
            height = int(msg.get("height") or 0)
            outside = bool(msg.get("outside", True))
            mime = str(msg.get("mime_type") or "image/jpeg")
            if self.suspended_turn is None or not image or width <= 0 or height <= 0:
                await self.ws.send_json(make_ink_command("[help] No paused task to resume. Tell me what you'd like to do."))
                await self.ws.send_json({"type": "computer.turn.completed"})
                return
            turn = self.suspended_turn
            self.suspended_turn = None
            turn.steer_notice = "TASK_RESUMED: User resumed this paused task on the current screen. Continue from WORKING_SCRATCHPAD and SUBGOAL_CHECKLIST."
            self.turn = turn
            await self.ws.send_json({"type": "computer.label.updated", "title": "Resuming task…"})
            self._plan_task = asyncio.create_task(
                self._plan_and_dispatch(turn, image=image, mime=mime, width=width, height=height, outside=outside)
            )
            return

        if mtype == "turn.status_query":
            active = self.turn or self.suspended_turn
            if active is None:
                summary = "No task is currently active."
            else:
                facts = active.scratchpad.format_for_prompt(max_chars=220)
                sgs = active.format_subgoals() or f"Step {active.steps_executed} of '{active.goal[:70]}'"
                summary = f"Progress: {sgs}. Facts collected: {facts}."
            await self.ws.send_json(make_ink_command(summary))
            if self.turn is None:
                await self.ws.send_json({"type": "computer.turn.completed"})
                self._notify_turn_finished(active, reply=summary)
            return

        if mtype in ("turn.cancel", "turn.interrupt", "session.pause"):
            self._cancel_plan()
            prev = self.turn
            self.turn = None
            if prev is not None and mtype == "turn.interrupt":
                self.episodic.record_turn(prev.goal, "[interrupted by user]", prev.scratchpad.items)
                print(f"[turn {prev.turn_id}] interrupted by user at step {prev.steps_executed}", flush=True)
            await self.ws.send_json(
                {
                    "type": "computer.turn.completed",
                    "turn_id": prev.turn_id if prev else "",
                    "cancelled": True,
                    "interrupted": mtype == "turn.interrupt",
                }
            )
            self._notify_turn_finished(
                prev,
                reply="[interrupted by user]" if mtype == "turn.interrupt" else "[cancelled]",
                cancelled=True,
                interrupted=mtype == "turn.interrupt",
            )
            return

        if mtype == "turn.steer":
            self._cancel_plan()
            new_goal = str(msg.get("goal") or "").strip()
            image = str(msg.get("image") or "")
            width = int(msg.get("width") or 0)
            height = int(msg.get("height") or 0)
            outside = bool(msg.get("outside", True))
            mime = str(msg.get("mime_type") or "image/jpeg")
            if not new_goal or not image or width <= 0 or height <= 0:
                await self.ws.send_json(
                    {"type": "error", "error": {"code": "invalid_request_error", "message": "turn.steer requires goal, image, width, height"}}
                )
                return
            if self.turn is not None:
                prev_goal = self.turn.goal
                self.episodic.record_turn(prev_goal, f"[steered mid-task to: {new_goal}]", self.turn.scratchpad.items)
                turn = self.turn
                turn.goal = new_goal
                turn.awaiting_command_id = None
                turn.pending_confirm = None
                turn.steps_executed = 0
                turn.subgoals = []
                turn.completion_verified = False
                turn.steer_notice = (
                    f"USER_INTERRUPT_STEER: User interrupted PREVIOUS_GOAL ('{prev_goal[:110]}') "
                    f"and updated to NEW_GOAL ('{new_goal[:110]}'). Resolve any relative words ('instead', 'that one', "
                    "'skip that') against PREVIOUS_GOAL and WORKING_SCRATCHPAD, and pivot immediately from the current screen."
                )
                print(
                    f"[turn {turn.turn_id}] steered mid-flight -> '{new_goal[:80]}' "
                    f"(preserved {len(turn.scratchpad.items)} scratchpad items)",
                    flush=True,
                )
            else:
                turn_id = str(msg.get("turn_id") or uuid.uuid4().hex[:12])
                turn = LiveTurnState(turn_id=turn_id, goal=new_goal)
                self.turn = turn
            await self.ws.send_json({"type": "computer.label.updated", "title": "Redirecting…"})
            self._plan_task = asyncio.create_task(
                self._plan_and_dispatch(turn, image=image, mime=mime, width=width, height=height, outside=outside)
            )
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
            if turn.reflex_completion_msg:
                done_msg = turn.reflex_completion_msg
                turn.reflex_completion_msg = None
                self.episodic.record_turn(turn.goal, done_msg, turn.scratchpad.items)
                self.turn = None
                await self.ws.send_json(make_ink_command(done_msg))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
                self._notify_turn_finished(turn, reply=done_msg)
                return
            if turn.steps_executed >= MAX_STEPS_PER_TURN:
                limit_msg = f"[help] Reached the {MAX_STEPS_PER_TURN}-step safety limit for one request. Say what to do next."
                self.turn = None
                await self.ws.send_json(make_ink_command(limit_msg))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
                self._notify_turn_finished(turn, reply=limit_msg)
                return
            if msg.get("failed"):
                fail_reason = str(msg.get("failure_reason") or "delivery_failed")[:48]
                if fail_reason == "paused_in_skydive" or not outside:
                    turn.steer_notice = (
                        "ACTION_NOT_DELIVERED (still inside Skydive UI): Call open_app(<app>) or press home first "
                        "to switch to the target app before tapping or typing."
                    )
                else:
                    turn.steer_notice = (
                        f"ACTION_FAILED (reason={fail_reason}): The previous command did not complete cleanly. "
                        "Inspect the current screenshot and retry cleanly (use clear_first:true if text looks partial)."
                    )
                print(f"[turn {turn.turn_id}] client reported failed batch (reason={fail_reason}, outside={outside})", flush=True)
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
                cancel_msg = f"[help] Cancelled: {pending.summary}."
                self.turn = None
                await self.ws.send_json(make_ink_command(cancel_msg))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id, "cancelled": True})
                self._notify_turn_finished(turn, reply=cancel_msg, cancelled=True)
                return
            if pending.decision.target_px is not None and pending.decision.target_py is not None:
                turn.approved_sensitive_points.append((pending.decision.target_px, pending.decision.target_py))
            turn.just_executed_confirmed = True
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
            import base64 as _b64

            step_feedback = "Initial frame."
            try:
                raw_img = _b64.b64decode(image, validate=False)
                curr_fp = compute_screen_fingerprint(raw_img)
            except Exception:
                curr_fp = None
            if turn.steer_notice:
                step_feedback = turn.steer_notice
                turn.steer_notice = None
            elif turn.just_executed_confirmed:
                turn.just_executed_confirmed = False
                diff = diff_fingerprints(turn.last_fingerprint, curr_fp)
                diff_txt = diff.summary() if diff is not None else "delivered"
                step_feedback = (
                    f"CONFIRMED_ACTION_DELIVERED ({diff_txt}): Your user-approved sensitive action WAS executed. "
                    "Do NOT tap the same pay/send/submit button again (prevents duplicate submission) — proceed to the next step."
                )
            elif turn.history:
                diff = diff_fingerprints(turn.last_fingerprint, curr_fp)
                step_feedback = build_step_feedback(turn.history, diff, width=width, height=height)
                scroll_rep = analyze_scroll_and_loading(turn.last_fingerprint, curr_fp, turn.history)
                scroll_fb = scroll_rep.format_feedback()
                if scroll_fb:
                    step_feedback = f"{step_feedback} {scroll_fb}".strip()
            kb_state = detect_ios_keyboard(curr_fp, turn.last_fingerprint, turn.history)
            turn.keyboard_state = kb_state
            if curr_fp is not None:
                turn.last_fingerprint = curr_fp

            # Epoch 4 (R031-R040): < 1 ms Deterministic Local Reflex & Step-1 App Pre-Execution!
            if not turn.completion_verified and turn.steps_executed == 0:
                reflex = try_local_reflex(
                    turn.goal,
                    outside_skydive=outside,
                    steps_executed=turn.steps_executed,
                    allow_quick_launch=self.allow_quick_launch,
                )
                if reflex is not None:
                    print(f"[turn {turn.turn_id}] 0ms local reflex ({reflex.reflex_kind})", flush=True)
                    rdec = reflex.decision
                    if rdec.save_user_memory:
                        self.memory_store.try_record_from_model_turn(
                            rdec.save_user_memory,
                            trusted_user_goal=turn.goal,
                        )
                    if rdec.note_text is not None:
                        self.episodic.record_turn(turn.goal, rdec.note_text, turn.scratchpad.items)
                        self.turn = None
                        await self.ws.send_json(make_ink_command(rdec.note_text))
                        await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
                        self._notify_turn_finished(turn, reply=rdec.note_text)
                        return
                    turn.reflex_completion_msg = reflex.completion_message if reflex.complete_after_ack else None
                    await self._dispatch_approved_action(turn, rdec)
                    return

            decision = await self.planner.plan_step(
                goal=turn.goal,
                image_b64=image,
                mime_type=mime,
                width=width,
                height=height,
                outside_skydive=outside,
                history=turn.history,
                step_feedback=step_feedback,
                working_memory_context=turn.scratchpad.format_for_prompt(),
                episodic_context=self.episodic.format_for_prompt(),
                user_memory_context=self.memory_store.format_for_prompt(turn.goal),
                subgoals_context=turn.format_subgoals(),
                extra_flags=kb_state.format_flag(),
                recent_app=self.active_app,
                approved_typed_texts=turn.approved_typed_texts,
                keyboard_open=kb_state.visible,
                model=self.model,
                allow_quick_launch=self.allow_quick_launch,
                allow_alarm_shortcut=self.allow_alarm_shortcut,
                judge_mode=self.judge_mode,
            )
        except asyncio.CancelledError:
            return
        except (BridgeError, ValueError) as exc:
            if self.turn is turn:
                err_msg = f"[help] {exc}"
                self.turn = None
                await self.ws.send_json(make_ink_command(err_msg))
                await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id, "error": True})
                self._notify_turn_finished(turn, reply=err_msg, error=True)
            return

        if self.turn is not turn:
            return

        if decision.remember_working:
            turn.scratchpad.update_from_model(decision.remember_working)
        if decision.subgoals:
            turn.subgoals = decision.subgoals
        if decision.save_user_memory:
            saved_entries = self.memory_store.try_record_from_model_turn(
                decision.save_user_memory,
                trusted_user_goal=turn.goal,
            )
            if saved_entries:
                print(
                    f"[turn {turn.turn_id}] saved user memory keys={[e.key for e in saved_entries]}",
                    flush=True,
                )

        step_desc = (
            decision.sanitized_step.summary(turn.steps_executed + 1)
            if decision.sanitized_step
            else f"{turn.steps_executed + 1}. {decision.action}"
        )
        j_tag = f" [{decision.judge_source}]" if decision.judge_source else ""
        print(
            f"[turn {turn.turn_id}] {step_desc} "
            f"(planner={decision.planner_ms}ms [{decision.planner_source}], "
            f"judge={decision.judge_ms}ms{j_tag}, confirm={decision.requires_confirmation})",
            flush=True,
        )

        if decision.note_text is not None:
            # RSI Loop 7: Pre-completion self-verification guard!
            # If the planner tries to emit done/reply while tracked subgoals remain incomplete, re-audit once automatically!
            unfinished = turn.incomplete_subgoals()
            if (
                decision.action in ("done", "reply")
                and unfinished
                and not turn.completion_verified
                and turn.steps_executed < MAX_STEPS_PER_TURN - 2
            ):
                turn.completion_verified = True
                turn.steer_notice = (
                    f"PRE_COMPLETION_AUDIT: You attempted to finish early, but these subgoals are still incomplete: "
                    f"{unfinished}. Verify against the current screen and WORKING_SCRATCHPAD: if any subgoal still needs "
                    "an action, execute that action now; only emit done/reply once ALL subgoals are genuinely completed."
                )
                print(
                    f"[turn {turn.turn_id}] pre-completion audit triggered for unfinished subgoals={unfinished}",
                    flush=True,
                )
                await self._plan_and_dispatch(
                    turn,
                    image=image,
                    mime=mime,
                    width=width,
                    height=height,
                    outside=outside,
                )
                return

            self.episodic.record_turn(turn.goal, decision.note_text, turn.scratchpad.items)
            self.turn = None
            await self.ws.send_json(make_ink_command(decision.note_text))
            await self.ws.send_json({"type": "computer.turn.completed", "turn_id": turn.turn_id})
            self._notify_turn_finished(turn, reply=decision.note_text)
            return

        if decision.requires_confirmation:
            # Anti-Double-Submit Guard (RSI Loop 8/9): prevent re-clicking an already-approved Pay/Send/Submit coordinate!
            if (
                decision.action == "click"
                and decision.target_px is not None
                and decision.target_py is not None
                and any(
                    ((decision.target_px - ax) / float(max(1, width))) ** 2
                    + ((decision.target_py - ay) / float(max(1, height))) ** 2
                    <= 0.045 ** 2
                    for ax, ay in turn.approved_sensitive_points
                )
            ):
                turn.steer_notice = (
                    f"ANTI_DOUBLE_SUBMIT_GUARD: You already received user approval and clicked ({decision.target_px},{decision.target_py}). "
                    "Never click a confirmed submit/pay/send control twice! Move immediately to the next clause of USER GOAL."
                )
                print(
                    f"[turn {turn.turn_id}] blocked duplicate click on already-confirmed sensitive target ({decision.target_px},{decision.target_py})",
                    flush=True,
                )
                await self._plan_and_dispatch(
                    turn,
                    image=image,
                    mime=mime,
                    width=width,
                    height=height,
                    outside=outside,
                )
                return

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
        cmds = decision.commands or ([decision.command] if decision.command is not None else [])
        if not cmds:
            return
        if decision.action in ("open_app", "quick_launch") and decision.app_name:
            self.active_app = decision.app_name.lower()
        if turn.keyboard_state.visible:
            for c in cmds:
                if c.get("type") == "computer.click":
                    c["keyboard_open"] = True
        if decision.status:
            done_cnt = sum(1 for sg in turn.subgoals if sg.get("status") == "done")
            progress_prefix = f"{done_cnt}/{len(turn.subgoals)} · " if len(turn.subgoals) >= 2 else ""
            await self.ws.send_json({"type": "computer.label.updated", "title": f"{progress_prefix}{decision.status}"[:80]})
        if decision.sanitized_step is not None:
            turn.history.append(decision.sanitized_step)
        turn.steps_executed += 1
        cid, payload = make_action_commands(cmds)
        turn.awaiting_command_id = cid
        await self.ws.send_json(payload)


class SkydiveBridgeServer:
    """Async HTTP + WebSocket bridge server."""

    def __init__(
        self,
        *,
        token: str,
        planner: AntigravityPlanner,
        memory_store: PersistentMemoryStore | None = None,
        host: str = "0.0.0.0",
        port: int = 8765,
        default_model: str = DEFAULT_MODEL,
    ):
        self.token = token
        self.planner = planner
        self.memory_store = memory_store or PersistentMemoryStore()
        self.host = host
        self.port = port
        self.default_model = resolve_model(default_model)
        self._server: asyncio.Server | None = None
        self._live_sessions: dict[str, LiveSessionHandler] = {}

    @property
    def bound_port(self) -> int:
        if self._server and self._server.sockets:
            return int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def start(self) -> None:
        bind_host: str | None = None if self.host in ("", "0.0.0.0", "::") else self.host
        self._server = await asyncio.start_server(self._handle_client, bind_host, self.port)
        # Pre-warm ACP planner & judge session pools at server boot when using real agy CLI!
        if self.planner._transport_factory is None and self.planner.resolved_agy_bin():
            asyncio.create_task(self._prewarm_quietly())

    async def _prewarm_quietly(self) -> None:
        try:
            await self.planner.warm_pool(self.default_model)
        except Exception:
            pass
        if self.planner.decisions_engine is not None and self.planner.decisions_engine.fast_tap_enabled:
            try:
                await asyncio.to_thread(warm_vision_ocr)
            except Exception:
                pass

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
                        "decisions_api": self.planner.decisions_status(),
                    },
                )
                writer.close()
                await writer.wait_closed()
                return

            if req.method == "POST" and path == "/v1/decisions/test":
                if self.planner.decisions_engine is None:
                    res = {"ok": False, "enabled": False, "error": "Decisions API is disabled on this server."}
                else:
                    res = await self.planner.decisions_engine.self_test()
                await send_json_response(writer, HTTPStatus.OK if res.get("ok") else HTTPStatus.SERVICE_UNAVAILABLE, res)
                writer.close()
                await writer.wait_closed()
                return

            if path == "/v1/memory" and req.method in ("GET", "POST", "DELETE"):
                await self._handle_memory_http(req, writer)
                writer.close()
                await writer.wait_closed()
                return

            if req.method == "GET" and path == "/v1/test/sessions":
                sessions = [h.snapshot() for h in self._live_sessions.values()]
                await send_json_response(writer, HTTPStatus.OK, {"ok": True, "sessions": sessions})
                writer.close()
                await writer.wait_closed()
                return

            if req.method == "POST" and path == "/v1/test/goal":
                await self._handle_test_goal(req, writer)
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
                handler = LiveSessionHandler(
                    ws,
                    self.planner,
                    self.memory_store,
                    default_model=self.default_model,
                    peer_ip=peer_ip,
                )
                self._live_sessions[handler.session_id] = handler
                try:
                    await handler.run()
                finally:
                    self._live_sessions.pop(handler.session_id, None)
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

    async def _handle_memory_http(self, req: HttpRequest, writer: asyncio.StreamWriter) -> None:
        if req.method == "GET":
            entries = [asdict(e) for e in self.memory_store.list_entries()]
            await send_json_response(
                writer,
                HTTPStatus.OK,
                {
                    "ok": True,
                    "entries": entries,
                    "blocked_poison_attempts": self.memory_store.blocked_poison_attempts,
                },
            )
            return

        try:
            body = json.loads(req.body.decode("utf-8")) if req.body else {}
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except ValueError as exc:
            await send_json_response(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        if req.method == "POST":
            key = str(body.get("key") or "")
            value = str(body.get("value") or "")
            category = str(body.get("category") or "preference")
            entry = self.memory_store.upsert_trusted(key, value, category=category, source="user_ui")
            if entry is None:
                await send_json_response(
                    writer,
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "Invalid or disallowed memory key/value."},
                )
                return
            await send_json_response(writer, HTTPStatus.OK, {"ok": True, "entry": asdict(entry)})
            return

        if req.method == "DELETE":
            if body.get("clear_all"):
                cleared = self.memory_store.clear_all()
                await send_json_response(writer, HTTPStatus.OK, {"ok": True, "cleared": cleared})
                return
            key = str(body.get("key") or "")
            deleted = self.memory_store.delete(key)
            await send_json_response(writer, HTTPStatus.OK, {"ok": True, "deleted": deleted})
            return

    async def _handle_test_goal(self, req: HttpRequest, writer: asyncio.StreamWriter) -> None:
        try:
            body = json.loads(req.body.decode("utf-8")) if req.body else {}
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except ValueError as exc:
            await send_json_response(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return

        goal = str(body.get("goal") or "").strip()
        if not goal:
            await send_json_response(writer, HTTPStatus.BAD_REQUEST, {"ok": False, "error": "goal must not be empty"})
            return

        target_sid = str(body.get("session_id") or "").strip()
        handler: LiveSessionHandler | None = None
        if target_sid:
            handler = self._live_sessions.get(target_sid)
        elif self._live_sessions:
            handler = list(self._live_sessions.values())[-1]

        if handler is None:
            await send_json_response(
                writer,
                HTTPStatus.CONFLICT,
                {
                    "ok": False,
                    "error": "No live iPhone WebSocket session connected. Open Skydive on your iPhone and tap Start session first.",
                },
            )
            return

        wait = bool(body.get("wait", False))
        timeout_s = float(body.get("timeout_s") or 120.0)
        try:
            result = await handler.inject_test_goal(goal, wait=wait, timeout_s=timeout_s)
        except Exception as exc:
            await send_json_response(writer, HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
            return
        status = HTTPStatus.GATEWAY_TIMEOUT if result.get("timed_out") else HTTPStatus.OK
        await send_json_response(writer, status, result)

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
    planner = AntigravityPlanner(
        agy_bin=args.agy_bin,
        enable_decisions=not args.no_decisions,
        decisions_model=args.decisions_model,
        decisions_fast_tap=not args.no_decisions_fast_tap,
    )
    exe = planner.resolved_agy_bin()
    auth_state = login_status(exe) if exe else "not-found"
    d_stat = planner.decisions_status()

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

    d_state_str = (
        f"{d_stat['model']} (ENABLED via {d_stat['key_source']}, fast_tap={d_stat['fast_tap_enabled']})"
        if d_stat.get("enabled")
        else f"{d_stat.get('model') or 'off'} (waiting for GEMINI_API_KEY or ~/.skydive-agy/gemini_api_key)"
    )
    print("============================================================")
    print(" Skydive Antigravity Bridge Server")
    print("============================================================")
    print(f" Default model : {srv.default_model}")
    print(f" Decisions API : {d_state_str}")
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
    parser.add_argument("--decisions-model", default=DEFAULT_DECISION_MODEL, help=f"Gemini Decisions API model (default: {DEFAULT_DECISION_MODEL})")
    parser.add_argument("--no-decisions", action="store_true", help="Disable Gemini Decisions API fast paths")
    parser.add_argument("--no-decisions-fast-tap", action="store_true", help="Keep Decisions API judge + loading gate, disable OCR fast-tap routing")
    args = parser.parse_args()
    try:
        raise SystemExit(asyncio.run(_amain(args)))
    except KeyboardInterrupt:
        raise SystemExit(0)


if __name__ == "__main__":
    main()
