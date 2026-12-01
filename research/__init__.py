"""篮球历史研究基础设施（与生产运行期严格隔离）。

职责边界
--------
本包只做**离线、只读、确定性**的篮球历史研究准备：

- 读取已经认证的 NBA 历史数据集（显式路径 + SHA-256 + 认证绑定），
- 建立时间点可用性契约（真实观测 vs 回溯保守假设），
- 按可用时间顺序重放球队状态，生成赛前特征，
- 产出研究特征数据集、时间切分清单与评价接口。

本包**绝不**：

- 写入 ``data/*.json`` 七个受保护存储，
- 创建生产预测快照 / 结算 / 评估记录，
- 训练或晋升生产模型（``football-coldstart-1`` / ``basketball-margin-1``），
- 发起任何体育数据源网络请求，
- 把研究产物当作真实赛前预测成绩对外声明。

与生产代码的关系
----------------
球队编码、Elo 参数与更新规则、评估指标一律**复用**既有模块：

    utils.nba_schedule          -> 30 支球队编码与中文队名映射
    utils.nba_team_strength     -> NBA_STRENGTH_PARAMS / expected_home_win / game_end_utc
    utils.nba_model_evaluation  -> evaluate_rows（accuracy / Brier / LogLoss）

本包不重新实现上述任何等价能力，只在其上补「按事件时间增量推进的状态机」与
「特征数据集产出」这两项此前不存在的能力。

版本常量
--------
版本号进入研究产物，用于判定两次产物是否同源同策。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

RESEARCH_SCHEMA_VERSION = "basketball-research-1"
FEATURE_POLICY_VERSION = "basketball-research-features-1"
AVAILABILITY_POLICY_VERSION = "basketball-research-availability-1"
SPLIT_POLICY_VERSION = "basketball-research-splits-1"
STATE_POLICY_VERSION = "basketball-research-state-1"

#: 研究产物允许写入的根目录（相对仓库根）。CLI 会拒绝逃逸到该根之外的输出。
RESEARCH_OUTPUT_ROOT_NAME = "reports"


def canonical_digest(value: Any) -> str:
    """确定性内容摘要：排序键、紧凑分隔符、UTF-8。

    与 ``utils.nba_history._content_digest`` 同一口径，但本包不依赖该模块，
    以免把采集器（含 ``requests`` 依赖）拖进研究路径。
    """
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def sha256_file(path) -> str:
    """文件字节摘要（分块读取，避免一次性载入大文件）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
