"""领域模型：流水记录、标签词表归一化、精确有理数视图。

官方综合一致度一律使用 ``fractions.Fraction`` 精确分数，禁止浮点参与裁决，
从而保证乱序分批后与独立有理数基准 ``零偏差`` 吻合。
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any, NamedTuple

# ---- 必填病种分层（法定报告的两个层，缺任一层即不可比，绝不生拼假分） ----
STRATUM_CENSUS = "普查大科室"
STRATUM_SPECIALTY = "疑难专科小组"
DEFAULT_REQUIRED_STRATA: tuple[str, ...] = (STRATUM_CENSUS, STRATUM_SPECIALTY)

# 质控红线：综合一致度严格低于 0.85 才翻为派发；恰等于 0.85 仍免检放行
RED_LINE: Fraction = Fraction(17, 20)  # 0.85

# ---- 派单台裁决态 ----
VERDICT_EXEMPT = "EXEMPT_PASS"               # 免检放行
VERDICT_DISPATCH = "DISPATCH_QC"            # 派发质控复核单
VERDICT_CAL_PAUSED = "CALIBRATION_PAUSED"    # 设备停机校准锁 -> 校准暂停
VERDICT_NO_EXPERT = "NO_EXPERT_QUEUED"       # 专家席位占满 -> 无专家待排
VERDICT_INCOMPARABLE = "INCOMPARABLE_HOLD"    # 缺必填分层 -> 不可比拒评

# ---- 流水采纳原因 ----
REASON_APPLIED = "APPLIED"                       # 采纳（新片或更新版本）
REASON_DUP = "DUPLICATE_RETRANSMIT"              # 同版本重复上报，幂等滤除
REASON_STALE = "STALE_VERSION"                   # 过时老版本，直接丢弃

NEG_LABEL = "正常"   # 负向 / 正常判读 -> 编码 0
POS_LABEL = "异常"   # 正向 / 异常判读 -> 编码 1

# 终端可能出现的各种判读词表 -> 统一 0/1 编码
_LABEL_TO_CODE: dict[Any, int] = {}
for _tok in ("阴性", "正常", "负", "N", "n", "0", 0, False):
    _LABEL_TO_CODE[_tok] = 0
for _tok in ("阳性", "异常", "正", "P", "p", "1", 1, True):
    _LABEL_TO_CODE[_tok] = 1

_STRING_SWAP = {
    "阴性": "阳性", "阳性": "阴性",
    "正常": "异常", "异常": "正常",
    "负": "正", "正": "负",
    "N": "P", "P": "N", "n": "p", "p": "n",
    "0": "1", "1": "0",
}


class LabelCodec:
    """把两位阅片医生的原始判读结论归一为 0（负/正常）/ 1（正/异常）。"""

    __slots__ = ()

    def encode(self, value: Any) -> int:
        key = value.strip() if isinstance(value, str) else value
        try:
            return _LABEL_TO_CODE[key]
        except KeyError:
            raise ValueError(f"未知判读结论标签，无法定标: {value!r}") from None


def swap_raw_label(value: Any) -> Any:
    """把正负判读标签整体对调（保持原词表风格），用于标签对调不变性检验。"""
    if isinstance(value, str):
        return _STRING_SWAP.get(value.strip(), value)
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return 1 - value
    return value


def swap_code(code: int) -> int:
    return 1 - code


class ReadingRecord(NamedTuple):
    """原始流水一行：胶片 ID、版本序号、院区、病种分层、两位医生结论。"""

    film_id: int
    version: int
    campus: str
    stratum: str
    label_a: Any   # 医生 A 判读（原始词表或 0/1 码）
    label_b: Any   # 医生 B 判读


class IngestOutcome(NamedTuple):
    accepted: bool
    reason: str
    film_id: int
    campus: str
    revision: int


class BatchStats(NamedTuple):
    total: int
    applied: int
    duplicate: int
    stale: int

    def as_dict(self) -> dict[str, int]:
        return {"total": self.total, "applied": self.applied,
                "duplicate": self.duplicate, "stale": self.stale}


@dataclass(frozen=True)
class StratumView:
    """单个病种分层的精确一致性视图。cells=(aa,ab,ba,bb)，行=医生A，列=医生B。"""

    stratum: str
    cells: tuple[int, int, int, int]
    agree: int
    total: int
    score: Fraction  # 该层一致率（精确既约分数）


@dataclass(frozen=True)
class CampusView:
    """院区跨层综合一致度视图。"""

    campus: str
    comparable: bool
    score: Fraction | None                 # 分层等权宏观综合一致度（精确）
    strata: tuple[StratumView, ...]
    missing: tuple[str, ...]               # 缺失的必填分层
    revision: int                          # 该院区已采纳的增量修订序号
    watermark_version: int                 # 已采信记录中的最大胶片版本序号
    weights: tuple[tuple[str, int], ...]   # 各层固定定标权重（与体量无关）

    @property
    def score_num(self) -> int | None:
        return None if self.score is None else self.score.numerator

    @property
    def score_den(self) -> int | None:
        return None if self.score is None else self.score.denominator

    def score_text(self, digits: int = 4) -> str:
        if self.score is None:
            return "N/A（不可比）"
        return f"{self.score.numerator}/{self.score.denominator} ≈ {float(self.score):.{digits}f}"

    def strata_summary(self) -> tuple[dict[str, Any], ...]:
        out = []
        for sv in self.strata:
            out.append({
                "stratum": sv.stratum,
                "cells": list(sv.cells),
                "agree": sv.agree,
                "total": sv.total,
                "num": sv.score.numerator,
                "den": sv.score.denominator,
                "rate": f"{float(sv.score):.4f}",
            })
        return tuple(out)


@dataclass(frozen=True)
class Snapshot:
    """某院区在某个版本序号上的不可变分数快照（供滞后老版本对照）。"""

    campus: str
    version_seq: int
    revision: int
    comparable: bool
    num: int | None
    den: int | None
    note: str = ""
    created_at: str | None = None

    @property
    def score(self) -> Fraction | None:
        return None if self.num is None or self.den is None else Fraction(self.num, self.den)

    def score_text(self, digits: int = 4) -> str:
        if self.num is None or self.den is None:
            return "N/A（不可比）"
        value = Fraction(self.num, self.den)
        return f"{self.num}/{self.den} ≈ {float(value):.{digits}f}"
