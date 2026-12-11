"""一致性度量：整数交叉频数累加器与各类精确分数。

关键设计（对应验收硬指标）：
1. ``Cohen's Kappa`` 是旧质控套用的“常规纠偏一致度算法”。在正常片占比 >95%、
   两位医生几乎全员一致的高度偏斜筛查里，机会一致率 Pe 被极端边际推高，
   Kappa 会暴跌到 0.3 出头 —— 本模块保留它仅用于失真对照证明。
2. 新服务官方指标为**分层精确一致率**，再对必填分层做**固定等权宏观聚合**：
   每层一票、权重只取决于分层定标，与该层阅片总量无关，因此任一层扩量 10 倍
   （同分布复制）时院区综合分纹丝不动；标签整体对调不改变相等格计数；
   双人彻底一致时恒为 1（包括全员同一标签的退化情形，Kappa 此时未定义）。
3. ``pooled_fraction`` 是被否决的“合池微权”算法：按片数加权，普查大科室
   上万张会把疑难专科小组的滑坡彻底掩盖，且会被十倍扩量拽偏，仅用于对照。
"""
from __future__ import annotations

from fractions import Fraction
from typing import Mapping

from .model import (
    DEFAULT_REQUIRED_STRATA,
    RED_LINE,
    CampusView,
    StratumView,
)


class CrossCounts:
    """2x2 定标整数交叉频数累加器（常驻内存，单条改判 O(1) 差量维护）。

    对外四格顺序采用阅片一致性标准布局 ``(aa, ab, ba, bb)``：
    行=医生 A、列=医生 B，且码 1=正/异常、码 0=负/正常：
      aa = (A正,B正) 双正；ab = (A正,B负)；
      ba = (A负,B正)；bb = (A负,B负) 双负。
    一致格为 aa+bb。
    """

    __slots__ = ("aa", "ab", "ba", "bb")

    def __init__(self, aa: int = 0, ab: int = 0, ba: int = 0, bb: int = 0):
        self.aa = aa
        self.ab = ab
        self.ba = ba
        self.bb = bb

    @classmethod
    def from_tuple(cls, cells: tuple[int, int, int, int]) -> "CrossCounts":
        return cls(*cells)

    def apply(self, code_a: int, code_b: int, delta: int) -> None:
        """对一条胶片的交叉格做 +1（采信）或 -1（旧版本差量回滚）。"""
        if code_a == 1 and code_b == 1:
            self.aa += delta
        elif code_a == 1 and code_b == 0:
            self.ab += delta
        elif code_a == 0 and code_b == 1:
            self.ba += delta
        else:  # code_a == 0 and code_b == 0
            self.bb += delta

    def cell_tuple(self) -> tuple[int, int, int, int]:
        return (self.aa, self.ab, self.ba, self.bb)

    def agree(self) -> int:
        return self.aa + self.bb

    def total(self) -> int:
        return self.aa + self.ab + self.ba + self.bb

    def __eq__(self, other: object) -> bool:
        return isinstance(other, CrossCounts) and self.cell_tuple() == other.cell_tuple()

    def __repr__(self) -> str:
        return f"CrossCounts(aa={self.aa}, ab={self.ab}, ba={self.ba}, bb={self.bb})"


def agreement_fraction(cells: CrossCounts) -> Fraction:
    """该层两位医生判读一致的精确比率（既约分数）。"""
    n = cells.total()
    if n == 0:
        return Fraction(0, 1)
    return Fraction(cells.agree(), n)


def kappa_fraction(cells: CrossCounts) -> Fraction | None:
    """Cohen's Kappa（精确有理数）。

    返回 ``None`` 表示退化未定义：两位医生彻底一致且全部落在同一标签
    （Po=Pe=1，分母 1-Pe=0）。旧系统在这种情形下要么无法出分、要么
    靠约定凑分，这正是“高一致反得低分/不出分”怪象的根源之一。
    """
    n = cells.total()
    if n == 0:
        return None
    aa, ab, ba, bb = cells.cell_tuple()
    po = Fraction(aa + bb, n)
    a_pos = aa + ab          # 医生 A 判正总数
    b_pos = aa + ba          # 医生 B 判正总数
    a_neg = ba + bb
    b_neg = ab + bb
    pe = Fraction(a_pos * b_pos + a_neg * b_neg, n * n)
    denom = 1 - pe
    if denom == 0:
        return None
    return (po - pe) / denom


def macro_fraction(
    layer_scores: Mapping[str, Fraction],
    required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
    weights: Mapping[str, int] | None = None,
) -> Fraction:
    """跨层固定定权宏观综合一致度：Σ w_k·s_k / Σ w_k。

    权重默认每层 1（等权），且只由分层配置决定、与各层片量无关 ——
    这是“十倍扩量零漂移”的结构性保证。
    """
    w = weights or {s: 1 for s in required_strata}
    weighted = sum((Fraction(w.get(s, 1), 1) * layer_scores[s] for s in required_strata),
                   Fraction(0, 1))
    weight_sum = sum(w.get(s, 1) for s in required_strata)
    return weighted / weight_sum


def pooled_fraction(cells_by_stratum: Mapping[str, CrossCounts]) -> Fraction:
    """合池微权一致度（被否决的旧做法）：所有层交叉格直接相加后求一致率。

    权重天然等于各层片量，体量悬殊时大科室会主导结果。
    """
    agree = sum(c.agree() for c in cells_by_stratum.values())
    total = sum(c.total() for c in cells_by_stratum.values())
    return Fraction(agree, total) if total else Fraction(0, 1)


def is_below_redline(score: Fraction, red_line: Fraction = RED_LINE) -> bool:
    """是否跌破 0.85 红线（精确比较，边界 0.85 不算跌破）。"""
    return score < red_line


def build_campus_view(
    campus: str,
    layer_cells: Mapping[str, CrossCounts],
    required_strata: tuple[str, ...] = DEFAULT_REQUIRED_STRATA,
    weights: Mapping[str, int] | None = None,
    revision: int = 0,
    watermark_version: int = 0,
) -> CampusView:
    """由各层交叉累加器构造院区精确视图；缺任一必填层 -> comparable=False。"""
    w = weights or {s: 1 for s in required_strata}
    strata: list[StratumView] = []
    missing: list[str] = []
    for stratum in required_strata:
        cells = layer_cells.get(stratum)
        if cells is None or cells.total() == 0:
            missing.append(stratum)
            continue
        strata.append(StratumView(
            stratum=stratum,
            cells=cells.cell_tuple(),
            agree=cells.agree(),
            total=cells.total(),
            score=agreement_fraction(cells),
        ))
    if missing:
        return CampusView(
            campus=campus, comparable=False, score=None,
            strata=tuple(strata), missing=tuple(missing),
            revision=revision, watermark_version=watermark_version,
            weights=tuple(sorted(w.items())),
        )
    score = macro_fraction({sv.stratum: sv.score for sv in strata}, required_strata, w)
    return CampusView(
        campus=campus, comparable=True, score=score,
        strata=tuple(strata), missing=(),
        revision=revision, watermark_version=watermark_version,
        weights=tuple(sorted(w.items())),
    )
