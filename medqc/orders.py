"""质控工单台账：哈希链 + JSONL 只追加存储。

每张工单签发时固化当时的院区综合精确分、版本序号、可比状态与分层明细；
签出是独立的 SIGNOFF 链上事件，不改动原工单载荷。任何对历史行的字段篡改
都会使载荷哈希/链校验失败；重新打开台账按单号回查，拿到的始终是签发原貌。
"""
from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def canonical_json(payload: dict[str, Any]) -> str:
    """确定性规范化序列化（键排序、无空白、ensure_ascii=False）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TamperDetected(RuntimeError):
    """工单台账哈希链校验发现篡改或断链。"""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("质控工单台账完整性校验失败:\n  - " + "\n  - ".join(errors))


class WorkOrderStore:
    """只追加哈希链工单存储；path 给定时逐行落盘 JSONL 并可重开回查。"""

    GENESIS = "GENESIS"

    def __init__(self, path: str | Path | None = None, clock: Callable[[], str] | None = None):
        self.path = Path(path) if path else None
        self.clock = clock or (lambda: datetime.now(timezone.utc).isoformat())
        self._envelopes: list[dict[str, Any]] = []
        self._orders: dict[str, dict[str, Any]] = {}
        self._signoffs: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._order_count = 0
        if self.path is not None and self.path.exists():
            self._load()

    # ---- 持久化 ----
    def _load(self) -> None:
        assert self.path is not None
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                env = json.loads(line)
                self._envelopes.append(env)
                if env.get("type") == "ORDER":
                    payload = env["payload"]
                    oid = payload["order_id"]
                    self._orders[oid] = payload
                    self._order_count += 1
                elif env.get("type") == "SIGNOFF":
                    self._signoffs[env["payload"]["order_id"]].append(env["payload"])

    def _append_line(self, env: dict[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(env, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    # ---- 封印 / 签发 ----
    def _seal(self, order_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        seq = len(self._envelopes) + 1
        prev_hash = self._envelopes[-1]["hash"] if self._envelopes else self.GENESIS
        payload_hash = sha256_hex(prev_hash + "|" + canonical_json(payload))
        env = {
            "seq": seq,
            "type": order_type,
            "payload": payload,
            "prev_hash": prev_hash,
            "hash": payload_hash,
        }
        self._envelopes.append(env)
        self._append_line(env)
        return env

    def next_order_id(self) -> str:
        self._order_count += 1
        day = self.clock()[:10].replace("-", "")
        return f"QC-{day}-{self._order_count:04d}"

    def issue_order(self, payload: dict[str, Any]) -> str:
        """签发一张质控单；若载荷未带 order_id 则按日期+序号分配。"""
        payload = dict(payload)
        oid = payload.get("order_id") or self.next_order_id()
        payload["order_id"] = oid
        self._orders[oid] = payload
        self._seal("ORDER", payload)
        return oid

    def sign_out(self, order_id: str, reviewer: str, note: str = "") -> dict[str, Any]:
        """主任/复核人签出工单；原 ORDER 载荷保持原貌，签出单独上链。"""
        if order_id not in self._orders:
            raise KeyError(f"质控单不存在: {order_id}")
        payload = {
            "order_id": order_id,
            "reviewer": reviewer,
            "signed_at": self.clock(),
            "note": note,
        }
        self._signoffs[order_id].append(payload)
        self._seal("SIGNOFF", payload)
        return payload

    # ---- 回查 ----
    def get_order(self, order_id: str) -> dict[str, Any]:
        if order_id not in self._orders:
            raise KeyError(f"质控单不存在: {order_id}")
        return {
            "order": dict(self._orders[order_id]),
            "signoffs": [dict(s) for s in self._signoffs.get(order_id, ())],
        }

    def list_order_ids(self) -> list[str]:
        return sorted(self._orders.keys())

    def envelope_count(self) -> int:
        return len(self._envelopes)

    # ---- 完整性校验 ----
    def verify(self) -> list[str]:
        """重算每条哈希与链链接，返回错误清单（空列表即完好）。"""
        errors: list[str] = []
        prev_hash = self.GENESIS
        for env in self._envelopes:
            seq = env.get("seq")
            payload = env.get("payload", {})
            expect_hash = sha256_hex(prev_hash + "|" + canonical_json(payload))
            if env.get("prev_hash") != prev_hash:
                errors.append(f"seq={seq} type={env.get('type')}: 哈希链链接断裂")
            if env.get("hash") != expect_hash:
                errors.append(f"seq={seq} type={env.get('type')}: 载荷哈希不匹配，记录疑似被篡改")
            prev_hash = env.get("hash", prev_hash)
        return errors

    def verify_or_raise(self) -> None:
        errors = self.verify()
        if errors:
            raise TamperDetected(errors)
