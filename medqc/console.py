"""质控复核派单台。

调取校验服务给出的院区综合一致度（精确 Fraction）、可比状态与版本序号，
再核验本侧两类资源锁：
- 影像设备停机校准锁 ``calibration_locked``：锁定期间一律 ``校准暂停``；
- 可用主任复核专家席位 ``available_experts``：为 0 时 ``无专家待排``。

裁决优先级（低一致局面已确认时）：
  不可比(缺层) -> 不可比拒评（绝不造分）
  分数 >= 0.85 -> 免检放行
  分数 < 0.85  -> 设备锁优先：校准暂停
                  否则席位为 0：无专家待排
                  否则：派发质控复核单（工单固化当时分数/版本原貌）
资源状态只作用于本院区裁决；邻院未停机且有空余专家时照旧派单，互不连坐。
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Callable

from .engine import ConsistencyEngine
from .model import (
    RED_LINE,
    VERDICT_CAL_PAUSED,
    VERDICT_DISPATCH,
    VERDICT_EXEMPT,
    VERDICT_INCOMPARABLE,
    VERDICT_NO_EXPERT,
    CampusView,
)
from .orders import WorkOrderStore


@dataclass(frozen=True)
class CampusEnvironment:
    """派单台本侧核验到的院区资源状态。"""

    campus: str
    calibration_locked: bool = False   # 影像设备停机校准锁是否合上
    available_experts: int = 3          # 可用主任复核专家席位数


@dataclass(frozen=True)
class DispatchDecision:
    campus: str
    verdict: str
    comparable: bool
    score_num: int | None
    score_den: int | None
    score_text: str
    version_seq: int
    revision: int
    reason: str
    order_id: str | None = None
    blockers: tuple[str, ...] = ()
    strata: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "campus": self.campus,
            "verdict": self.verdict,
            "comparable": self.comparable,
            "score_num": self.score_num,
            "score_den": self.score_den,
            "score_text": self.score_text,
            "version_seq": self.version_seq,
            "revision": self.revision,
            "reason": self.reason,
            "order_id": self.order_id,
            "blockers": list(self.blockers),
            "strata": list(self.strata),
        }


class DispatchConsole:
    """质控复核派单台。"""

    def __init__(
        self,
        engine: ConsistencyEngine,
        store: WorkOrderStore | None = None,
        red_line: Fraction = RED_LINE,
        clock: Callable[[], str] | None = None,
    ):
        self.engine = engine
        self.red_line = red_line
        self.store = store or WorkOrderStore(clock=clock)
        self.clock = self.store.clock
        #: 本次会话全部裁决留痕（含免检/暂停/待排/拒评）
        self.decisions: list[DispatchDecision] = []

    def classify(
        self,
        score: Fraction | None,
        env: CampusEnvironment,
        comparable: bool = True,
    ) -> tuple[str, tuple[str, ...], str]:
        """纯策略函数：给定精确分数与资源环境 -> (裁决态, 阻断项, 说明)。"""
        red_text = f"{self.red_line.numerator}/{self.red_line.denominator}"
        if not comparable or score is None:
            return (
                VERDICT_INCOMPARABLE,
                ("MISSING_REQUIRED_STRATUM",),
                "院区缺少必填病种分层，校验服务标记不可比；拒绝生拼分数与派单，"
                "退回数据治理补层后再评。",
            )
        if score >= self.red_line:
            return (
                VERDICT_EXEMPT, (),
                f"综合一致度 {score.numerator}/{score.denominator} "
                f"≥ 红线 {red_text}，维持免检放行。",
            )
        # 已确认跌破红线
        if env.calibration_locked:
            return (
                VERDICT_CAL_PAUSED,
                ("DEVICE_CALIBRATION_LOCK",),
                f"综合一致度 {score.numerator}/{score.denominator} < {red_text} "
                "已跌破红线，但影像设备处于停机校准锁定期，质控复核转入校准暂停，"
                "待校准解锁后自动重裁。",
            )
        if env.available_experts <= 0:
            return (
                VERDICT_NO_EXPERT,
                ("NO_AVAILABLE_DIRECTOR_EXPERT",),
                f"综合一致度 {score.numerator}/{score.denominator} < {red_text} "
                "已跌破红线，但可用主任复核专家席位为 0，转入无专家待排队列。",
            )
        return (
            VERDICT_DISPATCH, (),
            f"综合一致度 {score.numerator}/{score.denominator} < {red_text} "
            "跌破 0.85 红线，且设备未停机、有空余主任专家席位，派发质控复核单。",
        )

    def _build_order_payload(self, view: CampusView, env: CampusEnvironment,
                             reason: str) -> dict[str, Any]:
        assert view.score is not None
        return {
            "campus": env.campus,
            "issued_at": self.clock(),
            "version_seq": view.watermark_version,
            "revision": view.revision,
            "comparable": view.comparable,
            "score_num": view.score.numerator,
            "score_den": view.score.denominator,
            "score_text": view.score_text(),
            "red_line_num": self.red_line.numerator,
            "red_line_den": self.red_line.denominator,
            "trigger": "CAMPUS_STRATIFIED_CONSISTENCY_BELOW_RED_LINE",
            "environment": {
                "device_calibration_locked": env.calibration_locked,
                "available_experts": env.available_experts,
            },
            "strata": list(view.strata_summary()),
            "reason": reason,
            "status": "ISSUED",
        }

    def evaluate(self, env: CampusEnvironment) -> DispatchDecision:
        """调取服务当前院区视图并完成一次派单裁决。"""
        view = self.engine.campus_view(env.campus)
        verdict, blockers, reason = self.classify(
            view.score, env, comparable=view.comparable
        )

        order_id: str | None = None
        if verdict == VERDICT_DISPATCH:
            payload = self._build_order_payload(view, env, reason)
            order_id = self.store.issue_order(payload)
            reason = reason + f" 质控单号 {order_id} 已签发并上哈希链台账。"

        decision = DispatchDecision(
            campus=env.campus,
            verdict=verdict,
            comparable=view.comparable,
            score_num=view.score_num,
            score_den=view.score_den,
            score_text=view.score_text(),
            version_seq=view.watermark_version,
            revision=view.revision,
            reason=reason,
            order_id=order_id,
            blockers=blockers,
            strata=view.strata_summary(),
        )
        self.decisions.append(decision)
        return decision

    def evaluate_snapshot(
        self,
        campus: str,
        version_seq: int,
        env: CampusEnvironment,
    ) -> DispatchDecision:
        """对校验服务留存的历史版本快照做裁决对照（读取滞后老版本场景）。"""
        snap = self.engine.get_snapshot(campus, version_seq)
        verdict, blockers, reason = self.classify(
            snap.score, env, comparable=snap.comparable
        )
        return DispatchDecision(
            campus=campus,
            verdict=verdict,
            comparable=snap.comparable,
            score_num=snap.num,
            score_den=snap.den,
            score_text=snap.score_text() if snap.score is not None else "N/A（不可比）",
            version_seq=snap.version_seq,
            revision=snap.revision,
            reason=f"[历史版本 v{version_seq} 对照] {reason}",
            order_id=None,
            blockers=blockers,
            strata=(),
        )

    def get_order(self, order_id: str) -> dict[str, Any]:
        return self.store.get_order(order_id)
