"""时间序列研究切分（Chronological Evaluation Foundation）。

本模块只产出**切分清单**与**约束校验**，不执行任何模型训练或调参。

切分口径
--------
1. 2025–26 常规赛（1230 场）作为历史研究池，按时间顺序切成
   ``DEVELOPMENT`` 与 ``VALIDATION`` 两段，中间留 ``embargo_days`` 天的隔离带
   （隔离带内的比赛**不进入任何一段**，避免跨越边界的结果可用性污染）。
2. 2026–27 固定窗口（296 场）作为后续赛季评价窗口。

关于 2026–27 窗口的诚实分类
--------------------------
这 296 场已经在 Phase 7-E 被用于一次**无调参**的 Elo 重放（smoke check），
因此它**不是**完全未曾查看的全新测试集。清单里必须如实标注：

    PREVIOUSLY_INSPECTED_TEMPORAL_EVALUATION_WINDOW

``untouched_holdout_available = False``。真正的独立验证只能来自后续新到达的数据
或真实 prospective shadow evaluation。

禁止事项（清单里以布尔字段显式声明，测试会断言）
------------------------------------------------
- 随机打乱切分
- 用后续比赛结果拟合前序特征
- 用全量数据先算标准化参数再切分
- 用测试窗口做超参数搜索
- 依据测试标签做特征筛选
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

from research import SPLIT_POLICY_VERSION, canonical_digest
from research.availability import parse_aware
from research.errors import ResearchError

ROLE_DEVELOPMENT = "DEVELOPMENT"
ROLE_VALIDATION = "VALIDATION"
ROLE_EMBARGO = "EMBARGO_EXCLUDED"
ROLE_EVALUATION = "TEMPORAL_EVALUATION"

EVAL_WINDOW_PREVIOUSLY_INSPECTED = "PREVIOUSLY_INSPECTED_TEMPORAL_EVALUATION_WINDOW"

SCHEME_EXPANDING = "EXPANDING_WINDOW"
SCHEME_ROLLING = "ROLLING_WINDOW"


@dataclass(frozen=True)
class SplitPolicy:
    policy_version: str = SPLIT_POLICY_VERSION
    dev_fraction: float = 0.70
    embargo_days: int = 7
    warmup_games: int = 100
    scheme: str = SCHEME_EXPANDING
    rolling_window_days: int | None = None

    def __post_init__(self) -> None:
        if not 0.0 < self.dev_fraction < 1.0:
            raise ResearchError("invalid_dev_fraction", detail=str(self.dev_fraction))
        if self.embargo_days < 0:
            raise ResearchError("invalid_embargo_days", detail=str(self.embargo_days))
        if self.warmup_games < 0:
            raise ResearchError("invalid_warmup_games", detail=str(self.warmup_games))
        if self.scheme not in (SCHEME_EXPANDING, SCHEME_ROLLING):
            raise ResearchError("invalid_split_scheme", detail=self.scheme)
        if self.scheme == SCHEME_ROLLING and not self.rolling_window_days:
            raise ResearchError("rolling_scheme_requires_window_days")

    def describe(self) -> dict:
        return {
            "policy_version": self.policy_version,
            "scheme": self.scheme,
            "dev_fraction": self.dev_fraction,
            "embargo_days": self.embargo_days,
            "warmup_games": self.warmup_games,
            "rolling_window_days": self.rolling_window_days,
            "random_shuffle": False,
            "train_cutoff_rule": "training rows strictly precede the validation/test start",
            "validation_cutoff_rule": "validation rows end before the embargo band",
            "test_cutoff_rule": "evaluation window starts after the final historical row",
            "standardisation_scope": "none — no global statistics are fitted before splitting",
        }


def _kickoff(row: dict) -> datetime:
    moment = parse_aware(row["temporal"]["scheduled_start_utc"])
    if moment is None:
        raise ResearchError("split_row_without_kickoff",
                            detail=str(row["game"].get("provider_game_id")))
    return moment


def _window_record(window_id: str, role: str, rows: list[dict], note: str = "") -> dict:
    ids = [row["game"]["provider_game_id"] for row in rows]
    kickoffs = [_kickoff(row) for row in rows]
    record = {
        "window_id": window_id,
        "role": role,
        "row_count": len(rows),
        "first_kickoff_utc": min(kickoffs).isoformat() if kickoffs else None,
        "last_kickoff_utc": max(kickoffs).isoformat() if kickoffs else None,
        "provider_game_ids_digest": canonical_digest(sorted(ids)),
        "seasons": sorted({row["game"]["season"] for row in rows}),
    }
    if note:
        record["note"] = note
    return record


def build_split_manifest(
    rows: Iterable[dict],
    *,
    policy: SplitPolicy | None = None,
    evaluation_season: int | None = None,
) -> dict:
    """由研究特征行构造时间切分清单。"""
    policy = policy or SplitPolicy()
    rows = sorted(list(rows), key=lambda r: (_kickoff(r), r["game"]["provider_game_id"]))
    if not rows:
        raise ResearchError("no_rows_to_split")

    seasons = sorted({row["game"]["season"] for row in rows})
    if evaluation_season is None:
        evaluation_season = max(seasons)
    if evaluation_season not in seasons:
        raise ResearchError("evaluation_season_not_present", detail=str(evaluation_season))

    history = [row for row in rows if row["game"]["season"] < evaluation_season]
    evaluation = [row for row in rows if row["game"]["season"] == evaluation_season]
    if not history:
        raise ResearchError("no_history_season_rows")

    split_index = int(round(len(history) * policy.dev_fraction))
    split_index = max(1, min(split_index, len(history) - 1)) if len(history) > 1 else 1
    development = history[:split_index]
    tail = history[split_index:]

    embargo_cutoff = _kickoff(development[-1]) + timedelta(days=policy.embargo_days)
    embargo = [row for row in tail if _kickoff(row) < embargo_cutoff]
    validation = [row for row in tail if _kickoff(row) >= embargo_cutoff]

    windows = [
        _window_record("development", ROLE_DEVELOPMENT, development),
        _window_record("embargo", ROLE_EMBARGO, embargo,
                       note="excluded from every window to prevent cross-boundary result availability"),
        _window_record("validation", ROLE_VALIDATION, validation),
        _window_record("temporal_evaluation", ROLE_EVALUATION, evaluation,
                       note="previously inspected during an un-tuned deterministic replay"),
    ]

    ordered = [w for w in windows if w["row_count"]]
    overlap = _overlap(development, validation, evaluation, embargo)
    chronological = _chronological(development, embargo, validation, evaluation)

    manifest = {
        "dataset_kind": "BASKETBALL_CHRONOLOGICAL_SPLIT_MANIFEST",
        "policy_version": SPLIT_POLICY_VERSION,
        "policy": policy.describe(),
        "row_count": len(rows),
        "season_count": len(seasons),
        "seasons": seasons,
        "evaluation_season": evaluation_season,
        "windows": windows,
        "window_order": [w["window_id"] for w in ordered],
        "warmup_games": policy.warmup_games,
        "warmup_note": (
            "the first warmup_games rows of the development window are cold-start dominated and are "
            "intended for state warm-up, not for scoring"
        ),
        "temporal_evaluation_window_classification": EVAL_WINDOW_PREVIOUSLY_INSPECTED,
        "untouched_holdout_available": False,
        "untouched_holdout_note": (
            "the evaluation season was already replayed once without tuning during Phase 7-E, so it "
            "must not be described as a fully untouched holdout; independent final validation needs "
            "newly arriving data or a genuine prospective shadow run"
        ),
        "constraints": {
            "random_shuffle": False,
            "window_overlap_rows": overlap,
            "strictly_chronological": chronological,
            "global_standardisation_before_split": False,
            "test_window_used_for_tuning": False,
            "feature_selection_from_test_labels": False,
        },
        "walk_forward": {
            "scheme": policy.scheme,
            "training_cutoff_rule": "rows whose result_available_at < window start only",
            "validation_cutoff_rule": "validation rows are scored, never trained on",
            "test_cutoff_rule": "evaluation rows are scored, never trained on",
            "warmup_games": policy.warmup_games,
            "embargo_days": policy.embargo_days,
            "rolling_window_days": policy.rolling_window_days,
        },
        "formal_model_backtest_executed": False,
        "model_tuning_executed": False,
        "production_store_write": False,
    }
    manifest["split_manifest_digest"] = canonical_digest(manifest)
    if overlap:
        raise ResearchError("split_windows_overlap", detail=str(overlap))
    if not chronological:
        raise ResearchError("split_windows_not_chronological")
    return manifest


def _overlap(*groups: list[dict]) -> list[str]:
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    for index, group in enumerate(groups):
        for row in group:
            gid = row["game"]["provider_game_id"]
            if gid in seen:
                duplicates.append(gid)
            else:
                seen[gid] = index
    return sorted(set(duplicates))


def _chronological(*groups: list[dict]) -> bool:
    last: datetime | None = None
    for group in groups:
        if not group:
            continue
        first = min(_kickoff(row) for row in group)
        final = max(_kickoff(row) for row in group)
        if last is not None and first < last:
            return False
        last = final
    return True
