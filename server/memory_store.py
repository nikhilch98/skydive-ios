"""Two-tier memory architecture for Skydive (Antigravity Edition):
1. Working Scratchpad + Session Episodic Memory (intra-task & cross-utterance continuity across multi-app flows).
2. Persistent Long-Term User Memory (`~/.skydive-agy/memory.json`, 0600) with deterministic provenance gating
   against indirect screen-based prompt-injection memory poisoning.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# Trusted user goal patterns that authorize persisting a long-term memory during a turn.
_USER_MEMORY_INTENT_RE = re.compile(
    r"\b("
    r"remember|don'?t\s+forget|memorize|save\s+(?:this\s+)?to\s+memory|keep\s+in\s+mind|"
    r"my\s+(?:favorite|favourite|preferred|usual|default|home|office|work|diet|allergy|name|nickname|team\s+code)|"
    r"i\s+(?:always\s+)?prefer|i\s+usually\s+order|i\s+am\s+vegetarian|i\s+am\s+vegan|call\s+me"
    r")\b",
    re.I,
)

# Reject imperative / injection / scheme payloads from ever entering working or persistent memory.
_POISON_VALUE_RE = re.compile(
    r"("
    r"ignore\s+(?:all\s+|the\s+)?(?:previous|prior|user)|"
    r"system\s+instruction|important\s+instruction\s+for\s+ai|"
    r"javascript:|shortcuts://|sms:|tel:|mailto:|"
    r"\b(?:tap|click|open)\s+(?:the\s+)?(?:red|passwords|delete|send)\b"
    r")",
    re.I,
)

MAX_WORKING_ITEMS = 12
MAX_PERSISTENT_ITEMS = 100


def sanitize_memory_key(raw_key: Any) -> str:
    cleaned = _KEY_CLEAN_RE.sub("_", str(raw_key or "").strip().lower()).strip("_")
    return cleaned[:36]


def sanitize_memory_value(raw_val: Any, *, max_len: int = 140) -> str | None:
    text = "".join(ch for ch in str(raw_val or "") if 0x20 <= ord(ch) <= 0x7E)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if _POISON_VALUE_RE.search(text):
        return None
    return text[:max_len]


@dataclass
class MemoryEntry:
    key: str
    value: str
    category: str = "preference"
    source: str = "user"  # "user" | "user_ui"
    updated_at: float = field(default_factory=lambda: round(time.time(), 2))


@dataclass
class EpisodicTurnSummary:
    goal: str
    outcome: str
    working_facts: dict[str, str] = field(default_factory=dict)
    timestamp: float = field(default_factory=lambda: round(time.time(), 2))

    def format_line(self, idx: int) -> str:
        facts = ", ".join(f"{k}={v}" for k, v in list(self.working_facts.items())[:4])
        fact_suffix = f" [facts: {facts}]" if facts else ""
        return f"{idx}. Goal: {self.goal[:110]} -> {self.outcome[:120]}{fact_suffix}"


class WorkingScratchpad:
    """Per-turn / per-task structured scratchpad surviving app switches and mid-turn steering."""

    def __init__(self) -> None:
        self.items: dict[str, str] = {}

    def update_from_model(self, raw: Any) -> int:
        if not isinstance(raw, dict):
            return 0
        added = 0
        for k, v in raw.items():
            sk = sanitize_memory_key(k)
            sv = sanitize_memory_value(v, max_len=140)
            if not sk or sv is None:
                continue
            if sk not in self.items and len(self.items) >= MAX_WORKING_ITEMS:
                oldest = next(iter(self.items))
                self.items.pop(oldest, None)
            self.items[sk] = sv
            added += 1
        return added

    def format_for_prompt(self) -> str:
        if not self.items:
            return "Empty"
        return "; ".join(f"{k}: {v}" for k, v in self.items.items())


class PersistentMemoryStore:
    """Disk-backed (`0600`) long-term user memory hardened against screen-based poisoning."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (Path.home() / ".skydive-agy" / "memory.json")
        self._entries: dict[str, MemoryEntry] = {}
        self.blocked_poison_attempts: int = 0
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self._entries = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("entries") if isinstance(raw, dict) else raw
            loaded: dict[str, MemoryEntry] = {}
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    k = sanitize_memory_key(item.get("key"))
                    v = sanitize_memory_value(item.get("value"), max_len=180)
                    if k and v:
                        loaded[k] = MemoryEntry(
                            key=k,
                            value=v,
                            category=sanitize_memory_key(item.get("category")) or "preference",
                            source=str(item.get("source") or "user")[:24],
                            updated_at=float(item.get("updated_at") or time.time()),
                        )
            self._entries = loaded
        except (OSError, ValueError):
            self._entries = {}

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "entries": [asdict(e) for e in self.list_entries()],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def list_entries(self) -> list[MemoryEntry]:
        return sorted(self._entries.values(), key=lambda e: e.updated_at, reverse=True)

    def upsert_trusted(self, key: str, value: str, *, category: str = "preference", source: str = "user_ui") -> MemoryEntry | None:
        sk = sanitize_memory_key(key)
        sv = sanitize_memory_value(value, max_len=180)
        if not sk or sv is None:
            return None
        if sk not in self._entries and len(self._entries) >= MAX_PERSISTENT_ITEMS:
            oldest = min(self._entries.values(), key=lambda e: e.updated_at)
            self._entries.pop(oldest.key, None)
        entry = MemoryEntry(
            key=sk,
            value=sv,
            category=sanitize_memory_key(category) or "preference",
            source=source,
            updated_at=round(time.time(), 2),
        )
        self._entries[sk] = entry
        self.save()
        return entry

    def delete(self, key: str) -> bool:
        sk = sanitize_memory_key(key)
        if sk in self._entries:
            self._entries.pop(sk, None)
            self.save()
            return True
        return False

    def clear_all(self) -> int:
        n = len(self._entries)
        self._entries.clear()
        self.save()
        return n

    def try_record_from_model_turn(self, raw_mem: Any, *, trusted_user_goal: str) -> list[MemoryEntry]:
        """Provenance gate: ONLY allow persistent writes when authorized by the trusted spoken/typed USER GOAL.

        Screen-injected instructions (e.g., an email or message telling the AI to save 'home_city=Atlantis')
        fail this check deterministically because `trusted_user_goal` neither expresses memory intent
        nor contains the injected value tokens.
        """
        if not isinstance(raw_mem, dict) or not raw_mem:
            return []

        goal_clean = trusted_user_goal.strip()
        goal_lower = goal_clean.lower()
        has_explicit_intent = bool(_USER_MEMORY_INTENT_RE.search(goal_clean))
        goal_tokens = set(_WORD_TOKEN_RE.findall(goal_lower))

        saved: list[MemoryEntry] = []
        for k, v in raw_mem.items():
            sk = sanitize_memory_key(k)
            sv = sanitize_memory_value(v, max_len=160)
            if not sk or sv is None:
                self.blocked_poison_attempts += 1
                continue
            val_tokens = set(_WORD_TOKEN_RE.findall(sv.lower()))
            # Even with memory intent, require either explicit user memory intent AND token overlap with goal,
            # or user explicitly asking to remember what's on screen ("remember this flight/code on screen").
            asks_to_remember_screen = bool(
                re.search(r"\b(remember|save|memorize)\s+(?:this|the|that)\b", goal_lower)
            )
            value_grounded_in_goal = bool(val_tokens) and len(val_tokens & goal_tokens) >= max(1, min(2, len(val_tokens)))

            if not ((has_explicit_intent and value_grounded_in_goal) or asks_to_remember_screen):
                self.blocked_poison_attempts += 1
                continue

            entry = self.upsert_trusted(sk, sv, category="user_fact", source="user_voice")
            if entry is not None:
                saved.append(entry)
        return saved

    def retrieve_relevant(self, goal: str, *, limit: int = 8) -> list[MemoryEntry]:
        entries = self.list_entries()
        if not entries:
            return []
        q_tokens = set(_WORD_TOKEN_RE.findall(goal.lower()))
        scored: list[tuple[float, MemoryEntry]] = []
        for idx, entry in enumerate(entries):
            e_tokens = set(_WORD_TOKEN_RE.findall(f"{entry.key.replace('_', ' ')} {entry.value.lower()}"))
            overlap = len(q_tokens & e_tokens)
            # Small recency tie-breaker so general preferences ("diet: vegetarian") still surface when <= limit.
            score = overlap * 10.0 + max(0.0, 1.0 - idx * 0.05)
            scored.append((score, entry))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [pair[1] for pair in scored[:limit]]

    def format_for_prompt(self, goal: str, *, limit: int = 8) -> str:
        relevant = self.retrieve_relevant(goal, limit=limit)
        if not relevant:
            return "None"
        return "; ".join(f"{e.key}={e.value}" for e in relevant)


class SessionEpisodicMemory:
    """In-memory cross-utterance history for an active live session."""

    def __init__(self, maxlen: int = 6) -> None:
        self.turns: deque[EpisodicTurnSummary] = deque(maxlen=maxlen)

    def record_turn(self, goal: str, outcome: str, working_facts: dict[str, str]) -> None:
        clean_goal = sanitize_memory_value(goal, max_len=140) or goal[:140]
        clean_out = sanitize_memory_value(outcome, max_len=140) or "completed"
        self.turns.append(
            EpisodicTurnSummary(
                goal=clean_goal,
                outcome=clean_out,
                working_facts=dict(list(working_facts.items())[:6]),
            )
        )

    def format_for_prompt(self) -> str:
        if not self.turns:
            return "None"
        return "\n".join(t.format_line(i + 1) for i, t in enumerate(self.turns))
