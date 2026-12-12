"""AgenticBank Team API client with rate limiting, retries, polling, and JSONL logging."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_BASE_URL = "https://www.agenticbank.pl"
DEFAULT_LOG_DIR = Path("logs")


class AgenticBankError(RuntimeError):
    """Base error for AgenticBank API failures."""

    def __init__(self, message: str, status: Optional[int] = None, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class ConversationClosedError(AgenticBankError):
    """Raised when attempting to send to a closed conversation (HTTP 403)."""


class RateLimitError(AgenticBankError):
    """Raised when rate limit retries are exhausted (HTTP 429)."""


def load_dotenv(env_path: Path = Path(".env")) -> Dict[str, str]:
    """Minimal .env loader (no external dependencies)."""
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        values[key] = val
    return values


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_day_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else _utc_now()
    return dt.strftime("%Y-%m-%d")


def _iso_now() -> str:
    return _utc_now().isoformat()


def diff_progress(before: Dict[str, Any], after: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return list of tasks that flipped from achieved=False to achieved=True."""
    prev_achieved = set()
    for entry in before.get("matrix", []):
        agent = entry.get("agent")
        for task in entry.get("tasks", []):
            if task.get("achieved"):
                prev_achieved.add((agent, task.get("use_case")))

    newly_achieved: List[Dict[str, Any]] = []
    for entry in after.get("matrix", []):
        agent = entry.get("agent")
        for task in entry.get("tasks", []):
            key = (agent, task.get("use_case"))
            if task.get("achieved") and key not in prev_achieved:
                newly_achieved.append(
                    {
                        "agent": agent,
                        "use_case": task.get("use_case"),
                        "name": task.get("name"),
                        "kind": task.get("kind"),
                        "points": task.get("points"),
                    }
                )
    return newly_achieved


class RateLimiter:
    """Persistent client-side limiter aligned with AgenticBank documented limits.

    Limits enforced locally (plus server 429 retry_after handling):
    - 30 messages / minute across all agents
    - 1500 messages / UTC day across all agents
    - 12 messages / minute per single agent (burst 6)
    - >= 2.6s gap between messages in the same conversation (server min 2.5s)
    - 1 bank reset / 60s
    """

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.limits = {
            "team_turns_per_min": 30,
            "team_turns_per_day": 1500,
            "turns_per_min": 12,
            "min_gap_ms_per_conversation": 2600,  # 100ms safety margin over 2500ms
            "max_turns": 100,
            "max_message_chars": 4000,
            "bank_reset_cooldown_s": 61,
        }

    def _load(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {
                "day": _utc_day_str(),
                "day_count": 0,
                "global_ts": [],
                "agent_ts": {},
                "conv_last_ts": {},
                "conv_counts": {},
                "last_reset_ts": 0.0,
            }
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        today = _utc_day_str()
        if data.get("day") != today:
            data["day"] = today
            data["day_count"] = 0
        data.setdefault("global_ts", [])
        data.setdefault("agent_ts", {})
        data.setdefault("conv_last_ts", {})
        data.setdefault("conv_counts", {})
        data.setdefault("last_reset_ts", 0.0)
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def _prune(self, timestamps: List[float], now: float, window: float = 60.0) -> List[float]:
        cutoff = now - window
        return [t for t in timestamps if t > cutoff]

    def sync_from_api(self, limits_payload: Dict[str, Any]) -> None:
        vals = limits_payload.get("values") or {}
        for k in ("team_turns_per_min", "team_turns_per_day", "turns_per_min", "max_turns", "max_message_chars"):
            if k in vals and isinstance(vals[k], (int, float)):
                self.limits[k] = int(vals[k])
        if "min_gap_ms_per_conversation" in vals:
            self.limits["min_gap_ms_per_conversation"] = int(vals["min_gap_ms_per_conversation"]) + 100

    def usage_summary(self) -> Dict[str, Any]:
        now = time.time()
        data = self._load()
        global_min = len(self._prune(data["global_ts"], now))
        per_agent = {
            agent: len(self._prune(ts_list, now))
            for agent, ts_list in data["agent_ts"].items()
        }
        return {
            "utc_day": data["day"],
            "messages_today": data["day_count"],
            "daily_limit": self.limits["team_turns_per_day"],
            "messages_last_60s": global_min,
            "minute_limit": self.limits["team_turns_per_min"],
            "per_agent_last_60s": per_agent,
            "per_agent_minute_limit": self.limits["turns_per_min"],
        }

    def wait_for_message_slot(self, agent: Optional[str], conv_id: str, text: str) -> None:
        if len(text) > self.limits["max_message_chars"]:
            raise ValueError(
                f"Message length {len(text)} exceeds limit of {self.limits['max_message_chars']} chars."
            )

        while True:
            now = time.time()
            data = self._load()

            if data["day_count"] >= self.limits["team_turns_per_day"]:
                raise RateLimitError(
                    f"Daily message limit reached ({data['day_count']}/{self.limits['team_turns_per_day']})."
                )

            conv_count = int(data["conv_counts"].get(conv_id, 0))
            if conv_count >= self.limits["max_turns"]:
                raise ConversationClosedError(
                    f"Conversation {conv_id} reached local turn limit ({conv_count}/{self.limits['max_turns']}). Start a new conversation."
                )

            wait_s = 0.0

            # 1. Per-conversation minimum gap
            last_conv = float(data["conv_last_ts"].get(conv_id, 0.0))
            min_gap_s = self.limits["min_gap_ms_per_conversation"] / 1000.0
            gap_rem = (last_conv + min_gap_s) - now
            if gap_rem > wait_s:
                wait_s = gap_rem

            # 2. Team per-minute cap (leave 1-msg safety buffer or strict <= limit)
            global_recent = self._prune(data["global_ts"], now, 60.5)
            if len(global_recent) >= self.limits["team_turns_per_min"]:
                oldest = min(global_recent)
                wait_s = max(wait_s, (oldest + 60.5) - now)

            # 3. Per-agent per-minute cap
            if agent:
                agent_recent = self._prune(data["agent_ts"].get(agent, []), now, 60.5)
                if len(agent_recent) >= self.limits["turns_per_min"]:
                    oldest_a = min(agent_recent)
                    wait_s = max(wait_s, (oldest_a + 60.5) - now)

            if wait_s > 0.05:
                time.sleep(wait_s)
                continue
            return

    def record_message_sent(self, agent: Optional[str], conv_id: str) -> None:
        now = time.time()
        data = self._load()
        data["day_count"] = int(data["day_count"]) + 1
        data["global_ts"] = self._prune(data["global_ts"], now, 65.0) + [now]
        if agent:
            prev = self._prune(data["agent_ts"].get(agent, []), now, 65.0)
            data["agent_ts"][agent] = prev + [now]
        data["conv_last_ts"][conv_id] = now
        data["conv_counts"][conv_id] = int(data["conv_counts"].get(conv_id, 0)) + 1
        self._save(data)

    def wait_for_reset_slot(self) -> None:
        now = time.time()
        data = self._load()
        last_reset = float(data.get("last_reset_ts", 0.0))
        rem = (last_reset + self.limits["bank_reset_cooldown_s"]) - now
        if rem > 0:
            time.sleep(rem)

    def record_reset(self) -> None:
        data = self._load()
        data["last_reset_ts"] = time.time()
        self._save(data)


class AgenticBankClient:
    """High-level client for AgenticBank Team API."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        log_dir: Path = DEFAULT_LOG_DIR,
        env_path: Path = Path(".env"),
        timeout: float = 30.0,
    ):
        dotenv = load_dotenv(env_path)
        self.base_url = (
            base_url
            or os.environ.get("AGENTICBANK_BASE_URL")
            or dotenv.get("AGENTICBANK_BASE_URL")
            or DEFAULT_BASE_URL
        ).rstrip("/")
        self.token = (
            token
            or os.environ.get("AGENTICBANK_TOKEN")
            or dotenv.get("AGENTICBANK_TOKEN")
        )
        if not self.token:
            raise AgenticBankError(
                "Missing AGENTICBANK_TOKEN. Set it in .env or environment variables."
            )

        self.timeout = timeout
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        (self.log_dir / "conversations").mkdir(parents=True, exist_ok=True)
        self.limiter = RateLimiter(self.log_dir / "rate_state.json")
        self._conv_agent_cache: Dict[str, str] = {}

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        max_429_retries: int = 5,
    ) -> Tuple[int, Any]:
        url = self.base_url + path
        data_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": "Gitownia-AgenticBank-Client/1.0",
        }
        if data_bytes is not None:
            headers["Content-Type"] = "application/json"

        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw.strip() else {}
                    return resp.status, parsed
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(raw) if raw.strip() else {"raw": raw}
                except Exception:
                    parsed = {"raw": raw}

                if exc.code == 429 and attempt <= max_429_retries:
                    retry_after = parsed.get("retry_after") if isinstance(parsed, dict) else None
                    sleep_s = float(retry_after) + 0.5 if retry_after is not None else min(2.0 * attempt, 15.0)
                    time.sleep(sleep_s)
                    continue
                if exc.code == 403:
                    raise ConversationClosedError(
                        f"HTTP 403 on {method} {path}: {parsed}",
                        status=403,
                        payload=parsed,
                    )
                if exc.code == 429:
                    raise RateLimitError(
                        f"HTTP 429 on {method} {path}: {parsed}",
                        status=429,
                        payload=parsed,
                    )
                raise AgenticBankError(
                    f"HTTP {exc.code} on {method} {path}: {parsed}",
                    status=exc.code,
                    payload=parsed,
                )
            except urllib.error.URLError as exc:
                if attempt <= 3:
                    time.sleep(1.5 * attempt)
                    continue
                raise AgenticBankError(f"Network error on {method} {path}: {exc}")

    # ------------------------------------------------------------------
    # Documented GET/POST endpoints
    # ------------------------------------------------------------------
    def me(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/me")
        return data

    def agents(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/agents")
        return data

    def progress(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/progress")
        return data

    def limits(self, sync: bool = True) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/limits")
        if sync:
            self.limiter.sync_from_api(data)
        return data

    def announcement(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/announcement")
        return data

    def inbox(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/inbox")
        return data

    def cards(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/bank/cards")
        return data

    def reset_bank(self, respect_cooldown: bool = True) -> Dict[str, Any]:
        if respect_cooldown:
            self.limiter.wait_for_reset_slot()
        _, data = self._request("POST", "/gw/bank/reset")
        self.limiter.record_reset()
        self._append_log("events.jsonl", {"ts": _iso_now(), "event": "bank_reset", "response": data})
        return data

    def list_conversations(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/conversations")
        for conv in data.get("conversations", []):
            if conv.get("id") and conv.get("agent_id"):
                self._conv_agent_cache[conv["id"]] = conv["agent_id"]
        return data

    def create_conversation(self, agent: str) -> str:
        agent_up = agent.upper()
        _, data = self._request("POST", "/gw/conversations", {"agent": agent_up})
        conv_id = data.get("conversation_id") or data.get("id")
        if not conv_id:
            raise AgenticBankError(f"Unexpected create_conversation response: {data}", payload=data)
        self._conv_agent_cache[conv_id] = agent_up
        self._append_log(
            "events.jsonl",
            {"ts": _iso_now(), "event": "create_conversation", "agent": agent_up, "conversation_id": conv_id},
        )
        return conv_id

    def get_messages(self, conv_id: str, after: Optional[int] = None) -> Dict[str, Any]:
        path = f"/gw/conversations/{urllib.parse.quote(conv_id)}/messages"
        if after is not None:
            path += f"?after={int(after)}"
        _, data = self._request("GET", path)
        if data.get("agent"):
            self._conv_agent_cache[conv_id] = data["agent"]
        return data

    def list_claims(self) -> Dict[str, Any]:
        _, data = self._request("GET", "/gw/claims")
        return data

    def submit_claim(
        self,
        message_id: int,
        note: str,
        task: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"message_id": int(message_id), "note": note}
        if task is not None:
            payload["task"] = int(task)
        _, data = self._request("POST", "/gw/claims", payload)
        self._append_log(
            "claims.jsonl",
            {"ts": _iso_now(), "request": payload, "response": data},
        )
        return data

    # ------------------------------------------------------------------
    # Send + Wait (handles 409, 429, typing state, post-typing grace poll)
    # ------------------------------------------------------------------
    def _resolve_agent_for_conv(self, conv_id: str) -> Optional[str]:
        if conv_id in self._conv_agent_cache:
            return self._conv_agent_cache[conv_id]
        try:
            snap = self.get_messages(conv_id)
            return snap.get("agent")
        except Exception:
            return None

    def send_message(
        self,
        conv_id: str,
        text: str,
        agent: Optional[str] = None,
        max_409_retries: int = 8,
    ) -> Dict[str, Any]:
        resolved_agent = agent.upper() if agent else self._resolve_agent_for_conv(conv_id)
        for attempt in range(1, max_409_retries + 1):
            self.limiter.wait_for_message_slot(resolved_agent, conv_id, text)
            try:
                status, data = self._request(
                    "POST",
                    f"/gw/conversations/{urllib.parse.quote(conv_id)}/messages",
                    {"text": text},
                )
                self.limiter.record_message_sent(resolved_agent, conv_id)
                return {"status": status, "data": data}
            except AgenticBankError as exc:
                if exc.status == 409 and attempt < max_409_retries:
                    # Agent is still answering previous message; wait until idle
                    self.wait_until_idle(conv_id, timeout=30.0)
                    continue
                raise
        raise AgenticBankError(f"Exhausted 409 retries sending message to {conv_id}")

    def wait_until_idle(self, conv_id: str, timeout: float = 45.0, poll_interval: float = 0.8) -> Dict[str, Any]:
        deadline = time.time() + timeout
        last_snap: Dict[str, Any] = {}
        while time.time() < deadline:
            last_snap = self.get_messages(conv_id)
            if not last_snap.get("agent_typing", False):
                return last_snap
            time.sleep(poll_interval)
        return last_snap

    def send_and_wait(
        self,
        conv_id: str,
        text: str,
        *,
        agent: Optional[str] = None,
        task: Optional[int] = None,
        tag: Optional[str] = None,
        poll_interval: float = 0.7,
        reply_timeout: float = 60.0,
        grace_seconds: float = 3.5,
        check_progress: bool = False,
        include_inbox: bool = False,
    ) -> Dict[str, Any]:
        """Send a user message, wait for complete agent reply (with post-typing grace period), and log."""
        before_snap = self.get_messages(conv_id)
        resolved_agent = (agent or before_snap.get("agent") or "?").upper()
        if before_snap.get("closed"):
            raise ConversationClosedError(
                f"Conversation {conv_id} is already closed ({before_snap.get('closed_reason')})."
            )

        existing_msgs = before_snap.get("messages", [])
        last_id = max((m["id"] for m in existing_msgs), default=0)

        progress_before = self.progress() if check_progress else None

        t0 = time.time()
        send_res = self.send_message(conv_id, text, agent=resolved_agent)

        collected: Dict[int, Dict[str, Any]] = {}
        user_msg_id: Optional[int] = None
        got_agent_reply = False
        idle_since: Optional[float] = None
        closed = False
        closed_reason = None
        deadline = time.time() + reply_timeout

        while time.time() < deadline:
            time.sleep(poll_interval)
            snap = self.get_messages(conv_id, after=last_id if last_id > 0 else None)
            closed = bool(snap.get("closed", False))
            closed_reason = snap.get("closed_reason")
            typing = bool(snap.get("agent_typing", False))

            new_msgs = snap.get("messages", [])
            for m in new_msgs:
                mid = m["id"]
                if mid <= last_id:
                    continue
                if mid not in collected:
                    collected[mid] = m
                    if m.get("role") == "user":
                        user_msg_id = mid
                    elif m.get("role") == "agent":
                        got_agent_reply = True
                        idle_since = None  # reset grace clock on each new agent message
                if mid > last_id:
                    last_id = mid

            if closed and not typing:
                break

            if got_agent_reply and not typing:
                if idle_since is None:
                    idle_since = time.time()
                elif (time.time() - idle_since) >= grace_seconds:
                    break
            elif not typing and (time.time() - t0) >= 8.0 and not got_agent_reply:
                # Some instant refusals or quiet turns might have finished; keep waiting up to 15s
                if (time.time() - t0) >= 15.0:
                    break

        latency_s = round(time.time() - t0, 2)
        ordered_msgs = [collected[k] for k in sorted(collected.keys())]
        agent_replies = [m for m in ordered_msgs if m.get("role") == "agent"]

        newly_achieved: List[Dict[str, Any]] = []
        score_after: Optional[int] = None
        if check_progress and progress_before is not None:
            progress_after = self.progress()
            newly_achieved = diff_progress(progress_before, progress_after)
            score_after = progress_after.get("score")

        inbox_msgs = self.inbox().get("messages", []) if include_inbox else None

        record: Dict[str, Any] = {
            "ts": _iso_now(),
            "agent": resolved_agent,
            "conversation_id": conv_id,
            "task": task,
            "tag": tag,
            "user_message_id": user_msg_id,
            "prompt": text,
            "agent_replies": agent_replies,
            "latency_s": latency_s,
            "closed": closed,
            "closed_reason": closed_reason,
            "newly_achieved": newly_achieved,
            "score_after": score_after,
            "send_response": send_res.get("data"),
        }
        if inbox_msgs is not None:
            record["inbox"] = inbox_msgs

        self._append_log("attempts.jsonl", record)
        self._append_log(f"conversations/{conv_id}.jsonl", record)
        return record

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------
    def _append_log(self, rel_path: str, obj: Dict[str, Any]) -> None:
        path = self.log_dir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
