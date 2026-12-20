"""Antigravity 本地采集器（经 agy-powertools 数据源）。

网关原来的 `antigravity_sqlite` 采集器读的是 Antigravity Tools 的
`~/.antigravity_tools/token_stats.db`，那份数据在 2026-11-11 之后就不再更新，
而且只覆盖 Tools 代理走的流量。

这里改读 Antigravity 本体自己的数据，不依赖任何反代：

  用量  conversations/<id>.db 的 gen_metadata（protobuf，含模型名、token、
        首字延迟）配合 steps.metadata（步骤时间戳）算出一条请求。
        这正是 agy-powertools 面板显示的同一份数据。

  额度  Antigravity 自带的 language server hub：
        ~/.gemini/antigravity/daemon/hub_<port>.json 给出 httpPort + csrfToken，
        POST :<port>/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary
        返回每个额度桶的 remainingFraction 和 resetTime。
        GetUserStatus 返回账号邮箱，用来把额度归到人头上。

两条都是只读的：数据库只读打开，hub 只发查询请求。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Iterable

from ..models import QuotaSnapshot, UsageRecord
from .base import Collector

RPC_QUOTA = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
RPC_USER = "/exa.language_server_pb.LanguageServerService/GetUserStatus"
# The language server rejects every other header name with a bare
# "missing CSRF token", so this exact spelling matters.
CSRF_HEADER = "x-codeium-csrf-token"


def default_data_dir() -> Path:
    return Path(os.path.expanduser("~/.gemini/antigravity"))


# ---------- protobuf ----------
# Antigravity stores generation metadata as protobuf blobs. Only a handful of
# fields matter here, so this is a minimal wire-format reader rather than a
# generated schema.


def _varint(buf: bytes, i: int):
    shift = 0
    value = 0
    while i < len(buf):
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            return None, i
    return None, i


def _fields(buf: bytes) -> dict[int, list]:
    out: dict[int, list] = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        if key is None:
            break
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
            if value is None:
                break
            out.setdefault(number, []).append(value)
        elif wire == 2:
            length, i = _varint(buf, i)
            if length is None or i + length > len(buf):
                break
            out.setdefault(number, []).append(buf[i : i + length])
            i += length
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break
    return out


def _nested(message: dict, number: int) -> dict:
    values = message.get(number)
    if not values or not isinstance(values[0], (bytes, bytearray)):
        return {}
    return _fields(values[0])


def _text(message: dict, number: int) -> str:
    values = message.get(number)
    if not values or not isinstance(values[0], (bytes, bytearray)):
        return ""
    return values[0].decode("utf-8", "replace")


def _millis(message: dict, number: int) -> float | None:
    """Duration {seconds:1, nanos:2} -> milliseconds."""
    inner = _nested(message, number)
    if not inner:
        return None
    seconds = (inner.get(1) or [0])[0]
    nanos = (inner.get(2) or [0])[0]
    if not seconds and not nanos:
        return None
    return seconds * 1000 + nanos / 1e6


def decode_generation(blob: bytes) -> dict:
    generation = _fields(blob)
    chat = _nested(generation, 1)
    usage = _nested(chat, 4)
    start = _nested(chat, 9)
    context = _nested(start, 10)

    def first(message: dict, number: int) -> int:
        values = message.get(number)
        return values[0] if values else 0

    return {
        "model_name": _text(chat, 21) or _text(chat, 19),
        "input_tokens": first(usage, 2),
        "cache_read_tokens": first(usage, 5),
        "output_tokens": first(usage, 3),
        "thinking_tokens": first(usage, 9),
        "ttft_ms": _millis(chat, 11),
        "streaming_ms": _millis(chat, 12),
        "used_context": first(context, 1),
        "max_context": first(context, 4),
        "request_id": _text_from_entries(chat),
    }


def _text_from_entries(chat: dict) -> str:
    for entry in chat.get(20) or []:
        if not isinstance(entry, (bytes, bytearray)):
            continue
        fields = _fields(entry)
        if _text(fields, 1) == "request_id":
            return _text(fields, 2)
    return ""


def _iso_to_ts(value) -> int | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return None


def normalize_model(display_name: str) -> str:
    """`Gemini 3.8 Flash (Low)` -> `gemini-3.8-flash-low`.

    Antigravity stores a human label; the gateway keys on a compact id. Two
    conventions coexist in pricing.yaml: Gemini keeps its version dot (`3.8`)
    while Claude spells it with a dash (`5-5`). Emit the dotted form and add the
    dashed variant where it differs — the gateway's `_model_candidates` widens
    a dashed id but never re-dots it, so the dotted form has to be exact.
    """
    if not display_name:
        return ""
    text = display_name.strip().lower()
    text = re.sub(r"[()]", " ", text)
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-")
    return text


def model_aliases(display_name: str) -> list[str]:
    """Dotted id first, dashed variant second, so either pricing style hits."""
    base = normalize_model(display_name)
    if not base:
        return []
    dashed = re.sub(r"(\d)\.(\d)", r"\1-\2", base)
    return [base] if dashed == base else [base, dashed]


class AgyPowertoolsCollector(Collector):
    """从 Antigravity 本体数据里取用量和额度。"""

    name = "antigravity"

    def __init__(self, data_dir: str | Path | None = None, hub_timeout: float = 5.0):
        self.data_dir = Path(os.path.expanduser(str(data_dir))) if data_dir else default_data_dir()
        self.conversations_dir = self.data_dir / "conversations"
        self.daemon_dir = self.data_dir / "daemon"
        self.hub_timeout = hub_timeout
        # Filled by collect_quota so the scheduler can drop accounts that this
        # source no longer reports (see Store.prune_quota_accounts).
        self._active_accounts: set[str] = set()
        self._scanned: dict[Path, tuple[tuple[int, int, int, int], int]] = {}

    def active_accounts(self) -> set[str]:
        return set(self._active_accounts)

    # ---------- hub ----------

    def _live_hub(self) -> dict | None:
        """挑一个还活着的 hub。daemon/ 里堆着历史端口，只看文件时间会选中已退出的进程。"""
        if not self.daemon_dir.exists():
            return None
        candidates = []
        for path in self.daemon_dir.glob("hub_*.json"):
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        for _, path in sorted(candidates, reverse=True)[:6]:
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            port = record.get("httpPort")
            token = record.get("csrfToken")
            if not isinstance(port, int) or not 0 < port < 65536 or not token:
                continue
            hub = {"port": port, "token": token, "pid": record.get("pid")}
            if self._rpc(hub, RPC_USER) is not None:
                return hub
        return None

    def _rpc(self, hub: dict, method: str) -> dict | None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{hub['port']}{method}",
            data=b"{}",
            headers={"content-type": "application/json", CSRF_HEADER: hub["token"]},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.hub_timeout) as response:
                if response.status != 200:
                    return None
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def _account(self, hub: dict) -> tuple[str | None, dict]:
        payload = self._rpc(hub, RPC_USER) or {}
        status = payload.get("userStatus") or {}
        email = status.get("email")
        plan = ((status.get("planStatus") or {}).get("planInfo") or {}).get("planName")
        return (
            email if isinstance(email, str) and email else None,
            {"name": status.get("name"), "plan": plan},
        )

    # ---------- 额度 ----------

    def collect_quota(self) -> Iterable[QuotaSnapshot]:
        hub = self._live_hub()
        if hub is None:
            # Leave _active_accounts alone: an unreachable client is not
            # evidence that the account disappeared.
            return []
        payload = self._rpc(hub, RPC_QUOTA) or {}
        response = payload.get("response") or {}
        groups = response.get("groups")
        if not isinstance(groups, list):
            return []
        account, meta = self._account(hub)
        # This source only ever reports the account the running client is signed
        # into, so anything else in the table came from an older collector.
        self._active_accounts = {account} if account else set()
        now = int(time.time())
        snapshots: list[QuotaSnapshot] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_name = (group.get("displayName") or "").strip()
            for bucket in group.get("buckets") or []:
                if not isinstance(bucket, dict):
                    continue
                fraction = bucket.get("remainingFraction")
                if not isinstance(fraction, (int, float)) or not 0 <= float(fraction) <= 1:
                    continue
                window = bucket.get("window") or "unknown"
                label = f"{group_name}:{window}" if group_name else window
                snapshots.append(
                    QuotaSnapshot(
                        ts=now,
                        source=self.name,
                        account=account,
                        window=label,
                        remaining_pct=round(float(fraction) * 100, 2),
                        resets_at=_iso_to_ts(bucket.get("resetTime")),
                        raw={
                            "bucketId": bucket.get("bucketId"),
                            "group": group_name,
                            "plan": meta.get("plan"),
                        },
                    )
                )
        return snapshots

    # ---------- 用量 ----------

    def _conversation_dbs(self) -> list[Path]:
        if not self.conversations_dir.exists():
            return []
        found = []
        for path in self.conversations_dir.glob("*.db"):
            if not path.name.endswith(".db"):
                continue
            try:
                found.append((path.stat().st_mtime, path))
            except OSError:
                continue
        return [path for _, path in sorted(found, reverse=True)]

    @staticmethod
    def _cold_stamp(path: Path) -> tuple[int, int, int, int] | None:
        # A writer can reuse WAL frames without changing the main file or
        # even the WAL length. Never cache a database with a live journal.
        try:
            for suffix in ("-wal", "-journal"):
                try:
                    if path.with_name(path.name + suffix).stat().st_size:
                        return None
                except FileNotFoundError:
                    pass
            st = path.stat()
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
        except OSError:
            return None

    def collect_usage(self, since_ts: int) -> Iterable[UsageRecord]:
        paths = self._conversation_dbs()
        for removed in self._scanned.keys() - set(paths):
            del self._scanned[removed]
        for path in paths:
            # Even a read-only SQLite open can touch the WAL shared-memory
            # index. Skip unchanged files only after their rows are accounted
            # for by the caller's watermark, never just because we read them.
            stamp = self._cold_stamp(path)
            previous = self._scanned.get(path)
            if previous and previous[0] == stamp and since_ts >= previous[1]:
                continue
            self._scanned.pop(path, None)
            try:
                records = self._read_conversation(path, since_ts)
            except sqlite3.OperationalError as exc:
                # The scheduler advances a shared watermark only after consuming
                # the whole batch. Retry a busy batch next tick, without skipping
                # an older record in the locked conversation.
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise
                continue
            except (sqlite3.Error, OSError):
                continue
            if stamp is not None and stamp == self._cold_stamp(path):
                through = max((r.ts for r in records), default=since_ts)
                self._scanned[path] = (stamp, through)
            yield from records

    def _read_conversation(self, path: Path, since_ts: int) -> list[UsageRecord]:
        # Keep steps and generations on the same committed snapshot. SQLite
        # reads the live WAL itself; immutable=1 would miss uncheckpointed rows.
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("BEGIN")
            return self._extract(connection, path.stem, since_ts)

    def _extract(self, connection: sqlite3.Connection, conversation_id: str, since_ts: int) -> list[UsageRecord]:
        step_times = self._step_times(connection)
        if not any(int(ms / 1000) > since_ts for ms in step_times.values()):
            return []
        rows = connection.execute("SELECT idx, data FROM gen_metadata ORDER BY idx").fetchall()
        records: list[UsageRecord] = []
        for index, blob in rows:
            if not isinstance(blob, (bytes, bytearray)):
                continue
            try:
                generation = decode_generation(blob)
            except Exception:
                continue
            if not (generation["input_tokens"] or generation["output_tokens"] or generation["cache_read_tokens"]):
                continue
            # The generation's step indices are not in the fields we decode, but
            # request_id ends with ":<idx>", and steps.metadata carries the
            # created timestamp keyed by step index. Fall back to no time rather
            # than inventing one.
            created = None
            for step_index in self._steps_for(connection, index):
                timing = step_times.get(step_index)
                if timing:
                    created = timing
                    break
            # `created` is epoch milliseconds (the step metadata stores it that
            # way) while `since_ts` is epoch seconds. Comparing them directly
            # makes the filter always true — every row looks newer than the
            # waterline — so convert before the check.
            if created is None:
                continue
            ts = int(created / 1000)
            if ts <= since_ts:
                continue
            ttft = generation["ttft_ms"]
            streaming = generation["streaming_ms"]
            latency = None
            if ttft is not None or streaming is not None:
                latency = (ttft or 0) + (streaming or 0)
            aliases = model_aliases(generation["model_name"])
            records.append(
                UsageRecord(
                    ts=ts,
                    source=self.name,
                    # The first alias is the canonical id; the rest ride along in
                    # raw so a future pricing change can re-resolve without a
                    # re-collect.
                    model=aliases[0] if aliases else None,
                    requested_model=None,
                    input_tokens=generation["input_tokens"],
                    output_tokens=generation["output_tokens"],
                    cache_read=generation["cache_read_tokens"],
                    reasoning=generation["thinking_tokens"],
                    ttft_ms=ttft,
                    latency_ms=latency,
                    # No request_id field survives in the fields we decode, so
                    # build a stable key from the conversation and generation.
                    raw={
                        "request_id": generation["request_id"]
                        or f"agy-{conversation_id}-{index}",
                        "conversation_id": conversation_id,
                        "generation_index": index,
                        "source": "gen_metadata",
                        "model_display": generation["model_name"],
                        "model_aliases": aliases,
                        "context_used": generation["used_context"],
                        "context_max": generation["max_context"],
                    },
                )
            )
        return records

    def _step_times(self, connection: sqlite3.Connection) -> dict[int, float]:
        """steps.metadata 的 field 1 = created, 6 = viewable, 7 = finished (Duration, ms)."""
        times: dict[int, float] = {}
        rows = connection.execute("SELECT idx, metadata FROM steps ORDER BY idx")
        for index, metadata in rows:
            if not isinstance(metadata, (bytes, bytearray)):
                continue
            try:
                fields = _fields(metadata)
            except Exception:
                continue
            for number in (1, 6, 7, 8):
                millis = _millis(fields, number)
                if millis is not None and millis > 0:
                    times[index] = millis
                    break
        return times

    def _steps_for(self, connection: sqlite3.Connection, generation_index: int) -> list[int]:
        # gen_metadata.idx -> steps is not directly stored; the payload's field 2
        # holds step indices. Re-read the row and pull them.
        row = connection.execute(
            "SELECT data FROM gen_metadata WHERE idx = ?", (generation_index,)
        ).fetchone()
        if not row or not isinstance(row[0], (bytes, bytearray)):
            return []
        generation = _fields(row[0])
        indices: list[int] = []
        for value in generation.get(2) or []:
            if isinstance(value, int):
                indices.append(value)
            elif isinstance(value, (bytes, bytearray)):
                # packed varints
                i = 0
                while i < len(value):
                    number, i = _varint(value, i)
                    if number is None:
                        break
                    indices.append(number)
        return indices


# 兼容旧名字，让 config 里两种 type 都能指过来
AntigravityLocalCollector = AgyPowertoolsCollector
