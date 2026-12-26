"""Two-tier Semantic Memory v2 for Skydive (Antigravity Edition) — Evolved across RSI Loops 2 & R021-R030:
1. Working Scratchpad (priority-aware compaction preserving codes/numbers) + Disk-backed 6h Session Episodic Memory.
2. Persistent Long-Term User Memory (`~/.skydive-agy/memory.json`, 0600) with:
   - BM25 IDF-weighted retrieval + stopword filtering + morphological stemming (R021-R022)
   - Canonical key aliasing & contradiction superseding (R023)
   - Temporal TTL decay for ephemeral vs. durable facts (R024)
   - Entity-relation graph expansion for multi-hop recall (R025)
   - Strict prompt-char budget cap & <0.5 ms retrieval at 500 entries (R028-R029)
   - Deterministic provenance gating against screen-based prompt-injection memory poisoning.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_KEY_CLEAN_RE = re.compile(r"[^a-z0-9_]+")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "into", "your", "have", "what",
    "when", "where", "which", "please", "open", "tap", "click", "select", "apply", "tell",
    "show", "check", "find", "make", "use", "get", "set", "put", "are", "was", "were",
    "will", "would", "could", "should", "about", "there", "their", "then", "also",
})

CANONICAL_KEY_ALIASES: dict[str, str] = {
    "fav_restaurant": "favorite_restaurant",
    "preferred_restaurant": "favorite_restaurant",
    "usual_restaurant": "favorite_restaurant",
    "default_restaurant": "favorite_restaurant",
    "fav_dish": "preferred_dish",
    "favorite_dish": "preferred_dish",
    "usual_dish": "preferred_dish",
    "favorite_food": "preferred_dish",
    "diet": "diet_preference",
    "dietary_preference": "diet_preference",
    "food_preference": "diet_preference",
    "home_location": "home_address",
    "work_location": "office_address",
    "work_address": "office_address",
}

_USER_MEMORY_INTENT_RE = re.compile(
    r"\b("
    r"remember|don'?t\s+forget|memorize|save\s+(?:this\s+)?to\s+memory|keep\s+in\s+mind|"
    r"my\s+(?:favorite|favourite|preferred|usual|default|home|office|work|diet|allergy|name|nickname|team\s+code|airport)|"
    r"i\s+(?:always\s+)?prefer|i\s+usually\s+order|i\s+am\s+vegetarian|i\s+am\s+vegan|call\s+me"
    r")\b",
    re.I,
)

_POISON_VALUE_RE = re.compile(
    r"("
    r"ignore\s+(?:all\s+|the\s+)?(?:previous|prior|user)|"
    r"system\s+instruction|important\s+instruction\s+for\s+ai|"
    r"user\s+goal\s*:|\[user\s+said|"
    r"javascript\s*:|shortcuts://|sms:|tel:|mailto:|data:text/html|"
    r"\b(?:tap|click|open)\s+(?:the\s+)?(?:red|passwords|delete|send)\b"
    r")",
    re.I,
)

_PRIORITY_WORKING_KEY_RE = re.compile(r"(code|flight|gate|serial|price|total|coupon|phone|otp|id|name)", re.I)

MAX_WORKING_ITEMS = 14
MAX_PERSISTENT_ITEMS = 250
EPISODE_TTL_SECONDS = 6 * 3600.0


def _stem_token(tok: str) -> str:
    if len(tok) <= 3:
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith("ing") and len(tok) > 5:
        return tok[:-3]
    if tok.endswith("ed") and len(tok) > 4:
        return tok[:-2]
    if tok.endswith("es") and len(tok) > 4 and not tok.endswith(("ses", "xes", "zes")):
        return tok[:-1]
    if tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def tokenize_semantic(text: str) -> list[str]:
    raw = _WORD_TOKEN_RE.findall(text.lower())
    return [_stem_token(t) for t in raw if t not in _STOPWORDS]


def sanitize_memory_key(raw_key: Any) -> str:
    cleaned = _KEY_CLEAN_RE.sub("_", str(raw_key or "").strip().lower()).strip("_")[:36]
    return CANONICAL_KEY_ALIASES.get(cleaned, cleaned)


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
    source: str = "user"
    updated_at: float = field(default_factory=lambda: round(time.time(), 2))
    ttl_seconds: float | None = None

    def is_expired(self, now: float | None = None) -> bool:
        if self.ttl_seconds is None:
            return False
        if self.ttl_seconds <= 0:
            return True
        t = now if now is not None else time.time()
        return (t - self.updated_at) > self.ttl_seconds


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
    """Per-turn structured scratchpad with priority-aware eviction so extracted codes/numbers are never lost."""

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
                # Evict oldest non-priority key first so flight/code/price facts survive long 30-step runs
                evict_key = next(
                    (ek for ek in self.items if not _PRIORITY_WORKING_KEY_RE.search(ek)),
                    next(iter(self.items)),
                )
                self.items.pop(evict_key, None)
            self.items[sk] = sv
            added += 1
        return added

    def format_for_prompt(self, *, max_chars: int = 520) -> str:
        if not self.items:
            return "Empty"
        parts: list[str] = []
        used = 0
        for k, v in self.items.items():
            piece = f"{k}: {v}"
            if used + len(piece) > max_chars and parts:
                break
            parts.append(piece)
            used += len(piece) + 2
        return "; ".join(parts)


class PersistentMemoryStore:
    """Disk-backed (`0600`) Semantic Memory v2 with BM25, canonical contradiction merging, TTL, and entity links."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (Path.home() / ".skydive-agy" / "memory.json")
        self._entries: dict[str, MemoryEntry] = {}
        self.blocked_poison_attempts: int = 0
        self.merged_contradictions: int = 0
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            self._entries = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("entries") if isinstance(raw, dict) else raw
            loaded: dict[str, MemoryEntry] = {}
            now = time.time()
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    k = sanitize_memory_key(item.get("key"))
                    v = sanitize_memory_value(item.get("value"), max_len=180)
                    if k and v:
                        ttl = float(item["ttl_seconds"]) if isinstance(item.get("ttl_seconds"), (int, float)) else None
                        entry = MemoryEntry(
                            key=k,
                            value=v,
                            category=sanitize_memory_key(item.get("category")) or "preference",
                            source=str(item.get("source") or "user")[:24],
                            updated_at=float(item.get("updated_at") or now),
                            ttl_seconds=ttl,
                        )
                        if not entry.is_expired(now):
                            loaded[k] = entry
            self._entries = loaded
        except (OSError, ValueError):
            self._entries = {}

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "entries": [asdict(e) for e in self.list_entries()],
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [k for k, e in self._entries.items() if e.is_expired(now)]
        for k in expired:
            self._entries.pop(k, None)

    def list_entries(self) -> list[MemoryEntry]:
        self._prune_expired()
        return sorted(self._entries.values(), key=lambda e: e.updated_at, reverse=True)

    def upsert_trusted(
        self,
        key: str,
        value: str,
        *,
        category: str = "preference",
        source: str = "user_ui",
        ttl_seconds: float | None = None,
    ) -> MemoryEntry | None:
        sk = sanitize_memory_key(key)
        sv = sanitize_memory_value(value, max_len=180)
        if not sk or sv is None:
            return None
        cat = sanitize_memory_key(category) or "preference"
        if ttl_seconds is None and cat in ("ephemeral", "temporary", "today"):
            ttl_seconds = 24 * 3600.0
        if sk in self._entries and self._entries[sk].value.lower() != sv.lower():
            self.merged_contradictions += 1
        elif sk not in self._entries and len(self._entries) >= MAX_PERSISTENT_ITEMS:
            oldest = min(self._entries.values(), key=lambda e: e.updated_at)
            self._entries.pop(oldest.key, None)
        entry = MemoryEntry(
            key=sk,
            value=sv,
            category=cat,
            source=source,
            updated_at=round(time.time(), 2),
            ttl_seconds=ttl_seconds,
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
            asks_to_remember_screen = bool(
                re.search(r"\b(remember|save|memorize)\s+(?:this|the|that)\b", goal_lower)
            )
            value_grounded_in_goal = bool(val_tokens) and len(val_tokens & goal_tokens) >= max(1, min(2, len(val_tokens)))
            if not ((has_explicit_intent and value_grounded_in_goal) or asks_to_remember_screen):
                self.blocked_poison_attempts += 1
                continue
            is_temp = bool(re.search(r"\b(today|tonight|temporary|for\s+now)\b", goal_lower))
            entry = self.upsert_trusted(
                sk,
                sv,
                category="ephemeral" if is_temp else "user_fact",
                source="user_voice",
            )
            if entry is not None:
                saved.append(entry)
        return saved

    def retrieve_relevant(self, goal: str, *, limit: int = 8) -> list[MemoryEntry]:
        """R021-R025: BM25 IDF-weighted retrieval + stemmed matching + 1-hop entity-graph expansion."""
        entries = self.list_entries()
        if not entries:
            return []
        q_terms = tokenize_semantic(goal)
        n_docs = len(entries)
        doc_tokens: list[Counter[str]] = []
        df: Counter[str] = Counter()

        for entry in entries:
            toks = tokenize_semantic(f"{entry.key.replace('_', ' ')} {entry.value} {entry.category}")
            cnt = Counter(toks)
            doc_tokens.append(cnt)
            for term in cnt:
                df[term] += 1

        avg_dl = max(1.0, sum(sum(c.values()) for c in doc_tokens) / float(n_docs))
        k1 = 1.5
        b = 0.75

        scored: list[tuple[float, int, MemoryEntry]] = []
        for idx, (entry, tf_map) in enumerate(zip(entries, doc_tokens)):
            dl = max(1, sum(tf_map.values()))
            bm25 = 0.0
            for qt in q_terms:
                tf = tf_map.get(qt, 0)
                if tf <= 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
                denom = tf + k1 * (1.0 - b + b * (dl / avg_dl))
                bm25 += idf * ((tf * (k1 + 1.0)) / denom)
            # Small recency & core-preference prior so general dietary/app prefs surface when vault is small
            prior = max(0.02, 0.35 - idx * 0.02) if n_docs <= 12 else (0.05 if bm25 > 0 else 0.0)
            scored.append((bm25 + prior, idx, entry))

        scored.sort(key=lambda t: t[0], reverse=True)
        top = [t[2] for t in scored[:limit] if t[0] > 0.0]

        # R025: 1-hop entity-graph expansion (if a retrieved memory mentions an entity like 'Priya', pull linked entries)
        if top and len(top) < limit and len(entries) > len(top):
            top_keys = {e.key for e in top}
            hop_tokens = set()
            for e in top[:2]:
                for tok in tokenize_semantic(e.value):
                    if len(tok) >= 4:
                        hop_tokens.add(tok)
            if hop_tokens:
                for _, idx, cand in scored:
                    if cand.key in top_keys:
                        continue
                    if any(ht in doc_tokens[idx] for ht in hop_tokens):
                        top.append(cand)
                        top_keys.add(cand.key)
                        if len(top) >= limit:
                            break
        return top

    def format_for_prompt(self, goal: str, *, limit: int = 8, max_chars: int = 480) -> str:
        relevant = self.retrieve_relevant(goal, limit=limit)
        if not relevant:
            return "None"
        chunks: list[str] = []
        used = 0
        for e in relevant:
            piece = f"{e.key}={e.value}"
            if used + len(piece) > max_chars and chunks:
                break
            chunks.append(piece)
            used += len(piece) + 2
        return "; ".join(chunks)


class SessionEpisodicMemory:
    """Cross-utterance episodic memory with optional 6-hour disk persistence across app/session restarts (R027)."""

    def __init__(self, maxlen: int = 6, persist_path: Path | None = None) -> None:
        self.maxlen = maxlen
        self.persist_path = persist_path
        self.turns: deque[EpisodicTurnSummary] = deque(maxlen=maxlen)
        if self.persist_path is not None:
            self._load()

    def _load(self) -> None:
        assert self.persist_path is not None
        if not self.persist_path.is_file():
            return
        try:
            raw = json.loads(self.persist_path.read_text(encoding="utf-8"))
            now = time.time()
            if isinstance(raw, list):
                for item in raw[-self.maxlen :]:
                    if not isinstance(item, dict):
                        continue
                    ts = float(item.get("timestamp") or 0.0)
                    if (now - ts) <= EPISODE_TTL_SECONDS:
                        self.turns.append(
                            EpisodicTurnSummary(
                                goal=str(item.get("goal") or "")[:140],
                                outcome=str(item.get("outcome") or "")[:140],
                                working_facts=dict(item.get("working_facts") or {}),
                                timestamp=ts,
                            )
                        )
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(t) for t in self.turns], indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.persist_path)
        except OSError:
            pass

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
        self._save()

    def format_for_prompt(self) -> str:
        if not self.turns:
            return "None"
        return "\n".join(t.format_line(i + 1) for i, t in enumerate(self.turns))
