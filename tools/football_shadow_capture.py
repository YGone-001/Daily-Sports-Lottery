"""Football V2 前瞻影子捕获与配对评估（只写本机输出目录的不可变工件）。

用法
----
    # 捕获（默认拒绝：未显式启用即 DISABLED_PENDING_AUTHORIZATION，零写入）
    python -m tools.football_shadow_capture capture --data-dir data \
        --output-dir reports/phase7a/prospective-football/shadows \
        [--match-id <canonical_id> ...] [--max-captures N] [--enable]

    # 配对评估（赛果落定后；同样默认拒绝）
    python -m tools.football_shadow_capture evaluate --data-dir data \
        --shadow-dir reports/phase7a/prospective-football/shadows \
        --output-dir reports/phase7a/prospective-football/paired [--enable]

    # 校验既有工件内容摘要
    python -m tools.football_shadow_capture verify <artifact.json>

    # 只读状态
    python -m tools.football_shadow_capture status --shadow-dir … [--paired-dir …]

契约（Phase 7-A 聚焦完整性门）
------------------------------
- **逐目标真实时钟**：批内每个目标独立取一次带时区时钟
  （``get_beijing_now()``）；候选概率计算前校验该时刻；**提交不可变工件前
  再次取钟复核开赛**——批处理过程中越过开赛的目标被拒绝，绝不落盘；
  ``actual_candidate_generated_at`` 保留真实捕获时刻，绝不倒填为 V1 时间戳。
  生产用物理时钟；注入时钟仅限隔离测试（``override_beijing_now``）。
- **快照身份完整**：精确 Canonical ID、精确 V1 快照 ID、模型版本、sport、
  主客队名、竞赛身份、快照自带开赛时刻 vs 当前核验开赛时刻、生成时刻、
  快照内容摘要、完整概率类别——逐项一致才可捕获；开赛变更不可安全调和 →
  拒绝该目标；**Canonical ID 相同不足以证明完整快照身份**。
- **共享贡献者契约**：与 ``models.football_model_v2`` 走查共用
  ``validate_contributor_row`` / ``assemble_asof_contributors``
  （``prediction < kickoff < settled < 截点``；去重/冲突只按截点可得证据评估，
  绝不因更晚出现的冲突回溯压制更早合法贡献；保留贡献者评估行 id 与证据摘要）。
- **严格配对验证**：复用 ``utils.settlements.result_fingerprint`` /
  ``outcome_from_score``——重算指纹并与评估行+结算行比对；快照/结算/评估
  三向绑定、主客方向、结算时序、候选概率合法性逐项核验；配对评估身份
  ``paired_evaluation_id = sha256(shadow_prediction_id)``（稳定）：同一影子
  预测只允许一份已接受评估工件，指纹冲突 → 拒绝且不覆盖既有实验证据。
- **工件安全**：输出目录解析后进入 ``data/`` 或触及受保护存储名一律拒绝；
  文件名只允许受控摘要模式；原子独占创建（临时文件 + 硬链接 + fsync，
  崩溃不留半截正式工件）；重复捕获已记录目标返回
  ``ALREADY_CAPTURED``（保留原预测与原时间戳，不生成同 ID 冲突新时间戳）。
- **元数据分离**：``repository_commit_sha``（真实 Git 提交身份）与
  ``candidate_implementation_digest``（单模块字节摘要）分别记录，绝不混称；
  生效数学配置（α / 全局先验 / 缩放边界 / rho / 比分网格）与 Python 版本
  一并捕获。
- **读取一致性**：捕获前要求刷新标记可读且无活动写者
  （``status=COMPLETED``；``IN_PROGRESS`` 拒绝；缺标记不可判定 → 拒绝），
  记录 generation 与七库摘要，批后复核逐字节一致（不一致显式上报）。
- **默认拒绝**：捕获与评估都要求显式 ``--enable``（或环境变量
  ``DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED=true``）；软件开关是必要条件而非
  操作者批准——真实前瞻捕获仍需单独授权。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import config
from models.football_model_v2 import (
    GLOBAL_TOTAL_GOALS_PRIOR,
    LAPLACE_ALPHA,
    MODEL_VERSION,
    assemble_asof_contributors,
    league_environment_prior,
    parse_causal_datetime,
    physical_event_key,
    predict_v2_probabilities,
)
from utils.daily_loader import BEIJING_TZ, get_beijing_now, get_match_datetime
from utils.settlements import outcome_from_score, result_fingerprint

V1_MODEL_VERSION = "football-coldstart-1"
SHADOW_ARTIFACT_KIND = "FOOTBALL_PROSPECTIVE_SHADOW_PREDICTION"
PAIRED_EVALUATION_KIND = "FOOTBALL_V2_PAIRED_EXPERIMENTAL_EVALUATION"
SHADOW_SCHEMA_VERSION = "2.0.0"
ENABLE_ENV_VAR = "DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED"

#: 受保护存储与运行时旁车（输出路径绝不可触及）
PROTECTED_STORE_NAMES = (
    "team_strength.json", "calibrated.json", "prediction_snapshots.json",
    "odds_snapshots.json", "settlements.json", "evaluation_rows.json",
    "daily_matches.json", ".refresh_state.json", ".refresh.lock", ".snapshots.lock",
)
#: 工件文件名白名单（受控摘要 hex + 前缀）
_ARTIFACT_NAME_RE = re.compile(r"^(shadow|paired)-[0-9a-f]{64}\.json$")


class ShadowCaptureBlocked(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _digest(value) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: 参与内容摘要计算的字段之外的自指字段
_DIGEST_EXCLUDED_KEYS = ("content_sha256", "artifact_digest")


def content_sha256(artifact: dict) -> str:
    return _digest({k: v for k, v in artifact.items() if k not in _DIGEST_EXCLUDED_KEYS})


def _inside(path: Path, root: Path) -> bool:
    p = os.path.normcase(os.path.realpath(path))
    r = os.path.normcase(os.path.realpath(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _assert_safe_output_dir(output_dir: Path) -> None:
    """输出目录解析后不得落入 DATA_DIR，也不得触及任何受保护存储/旁车路径。"""
    if _inside(output_dir, Path(config.DATA_DIR)):
        raise ShadowCaptureBlocked("OUTPUT_DIR_INSIDE_DATA_DIR")
    resolved = Path(os.path.realpath(output_dir))
    for name in PROTECTED_STORE_NAMES:
        candidate = resolved / name
        if candidate.exists():
            raise ShadowCaptureBlocked(f"OUTPUT_DIR_TOUCHES_PROTECTED_STORE:{name}")
    if resolved.is_file():
        raise ShadowCaptureBlocked("OUTPUT_DIR_IS_A_FILE")


def _assert_safe_artifact_name(filename: str) -> None:
    if not _ARTIFACT_NAME_RE.match(filename):
        raise ShadowCaptureBlocked("UNSAFE_ARTIFACT_NAME")


def _load_json(path: Path):
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def _enabled(explicit: bool) -> bool:
    if explicit:
        return True
    return str(os.environ.get(ENABLE_ENV_VAR, "")).strip().lower() == "true"


def repository_commit_sha() -> str | None:
    """真实 Git 提交身份（``git rev-parse HEAD``）；不可用时显式 None，绝不以
    模块摘要冒充提交身份。"""
    repo_root = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_root,
                             capture_output=True, text=True, timeout=10)
        sha = (out.stdout or "").strip()
        return sha if out.returncode == 0 and sha else None
    except Exception:
        return None


def candidate_implementation_digest() -> str:
    """候选实现源码摘要（模型模块文件字节 SHA-256）——不是 Git 提交身份。"""
    module_path = Path(__file__).resolve().parent.parent / "models" / "football_model_v2.py"
    return hashlib.sha256(module_path.read_bytes()).hexdigest()


def effective_configuration() -> dict:
    """生效数学配置（文档化常数 + Dixon-Coles 设置 + 运行时版本）。"""
    import config as _config
    return {
        "model_version": MODEL_VERSION,
        "laplace_alpha": LAPLACE_ALPHA,
        "global_prior_total_goals": GLOBAL_TOTAL_GOALS_PRIOR,
        "scale_factor_bounds": [0.5, 2.0],
        "per_side_lambda_bounds": [0.05, 6.0],
        "dixon_coles_rho": _config.MODEL_CONFIG["dixon_coles_rho"],
        "score_matrix_max_goals": 6,
        "score_matrix_dixon_coles_correction": True,
        "python_version": platform.python_version(),
        "frozen": "alpha/global_prior/scale_bounds untuned since integrity corrections",
    }


def candidate_configuration_digest() -> str:
    return _digest(effective_configuration())


def store_digests(data_dir: Path) -> dict:
    """七库 + 旁车文件摘要（缺失记 None；用于捕获前后的逐字节一致性复核）。"""
    digests = {}
    for name in PROTECTED_STORE_NAMES:
        path = Path(data_dir) / name
        if path.exists() and path.is_file():
            h = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            digests[name] = h.hexdigest()
        else:
            digests[name] = None
    return digests


def read_refresh_marker(data_dir: Path) -> dict | None:
    """读取刷新代标记（缺失/畸形 → None：不可判定）。"""
    path = Path(data_dir) / ".refresh_state.json"
    if not path.exists():
        return None
    try:
        marker = _load_json(path)
    except Exception:
        return None
    return marker if isinstance(marker, dict) else None


def check_no_active_writer(data_dir: Path) -> tuple[str | None, str | None]:
    """无活动写者门：返回 (generation, reason)；reason 非 None 即拒绝。"""
    marker = read_refresh_marker(data_dir)
    if marker is None:
        return None, "REFRESH_STATE_UNVERIFIABLE_NO_MARKER"
    status = str(marker.get("status") or "")
    if status == "IN_PROGRESS":
        return None, "REFRESH_IN_PROGRESS"
    if marker.get("error"):
        return None, "REFRESH_MARKER_REPORTS_ERROR"
    generation = marker.get("generation")
    return generation, None


def build_shadow_record(
    match: dict,
    v1_snapshot: dict,
    evaluation_rows: list[dict],
    *,
    now: datetime,
    all_matches: list[dict] | None = None,
    implementation_digest: str | None = None,
    configuration_digest: str | None = None,
    repo_sha: str | None = None,
) -> dict:
    """
    构造单场前瞻影子捕获记录（纯计算，不写盘）；任一前置不满足即
    ``ShadowCaptureBlocked``。
    """
    canonical_id = str(match.get("id") or "")
    if not canonical_id:
        raise ShadowCaptureBlocked("MISSING_CANONICAL_ID")
    snapshot_id = str(v1_snapshot.get("snapshot_id") or "")
    if not snapshot_id:
        raise ShadowCaptureBlocked("V1_SNAPSHOT_ID_MISSING")
    if str(v1_snapshot.get("match_id") or "") != canonical_id:
        raise ShadowCaptureBlocked("V1_SNAPSHOT_IDENTITY_MISMATCH")
    if str(v1_snapshot.get("model_version") or "") != V1_MODEL_VERSION:
        raise ShadowCaptureBlocked("V1_MODEL_VERSION_MISMATCH")
    # sport / 竞赛身份 / 主客方向：Canonical ID 相同不足以证明完整快照身份
    if str(v1_snapshot.get("sport") or "") != str(match.get("sport") or ""):
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_SPORT_MISMATCH")
    if str(v1_snapshot.get("league") or "") != str(match.get("league") or ""):
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_COMPETITION_MISMATCH")
    if str(v1_snapshot.get("home_team") or "") != str(match.get("home") or "") \
            or str(v1_snapshot.get("away_team") or "") != str(match.get("away") or ""):
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_TEAM_DIRECTION_MISMATCH")

    kickoff = get_match_datetime(match)
    if kickoff is None:
        raise ShadowCaptureBlocked("KICKOFF_TIME_UNKNOWN")
    if now.tzinfo is None:
        raise ShadowCaptureBlocked("CAPTURE_CLOCK_NOT_TIMEZONE_AWARE")
    if not now < kickoff:
        raise ShadowCaptureBlocked("KICKOFF_REACHED_BEFORE_CAPTURE")

    # 开赛身份调和：快照自带开赛时刻 vs 当前核验开赛时刻（同一时刻不同偏移等价）
    snapshot_kickoff_raw = v1_snapshot.get("kickoff_at")
    if not snapshot_kickoff_raw:
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_KICKOFF_EVIDENCE_MISSING")
    try:
        snapshot_kickoff = parse_causal_datetime(snapshot_kickoff_raw,
                                                 field="v1_snapshot.kickoff_at")
    except Exception:
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_KICKOFF_MALFORMED")
    if snapshot_kickoff != kickoff.astimezone(timezone.utc):
        raise ShadowCaptureBlocked("ORIGINAL_SNAPSHOT_KICKOFF_MISMATCH")

    v1_generated_raw = v1_snapshot.get("generated_at")
    try:
        v1_generated = parse_causal_datetime(v1_generated_raw, field="v1.generated_at")
    except Exception:
        raise ShadowCaptureBlocked("V1_GENERATED_AT_MALFORMED")
    kickoff_utc = kickoff.astimezone(timezone.utc)
    if not v1_generated < kickoff_utc:
        raise ShadowCaptureBlocked("V1_SNAPSHOT_NOT_STRICTLY_BEFORE_KICKOFF")
    if v1_generated > now.astimezone(timezone.utc):
        raise ShadowCaptureBlocked("V1_GENERATED_AT_IN_THE_FUTURE")

    expected = (v1_snapshot.get("expected_score_data") or {}).get("expected_goals") or {}
    lam_h, lam_a = expected.get("home"), expected.get("away")
    for name, value in (("home", lam_h), ("away", lam_a)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(float(value)) or float(value) <= 0:
            raise ShadowCaptureBlocked("V1_EXPECTED_GOALS_MISSING_OR_INVALID")
    lam_h, lam_a = float(lam_h), float(lam_a)

    v1_probs_raw = v1_snapshot.get("model_probabilities") or {}
    values = []
    for cls in ("home_win", "draw", "away_win"):
        v = v1_probs_raw.get(cls)
        if isinstance(v, bool) or not isinstance(v, (int, float)) \
                or not math.isfinite(float(v)) or float(v) < 0:
            raise ShadowCaptureBlocked("V1_PROBABILITY_CLASSES_INVALID")
        values.append(float(v))
    total_p = sum(values)
    if total_p <= 0:
        raise ShadowCaptureBlocked("V1_PROBABILITY_CLASSES_INVALID")
    v1_fractions = {c: v / total_p for c, v in zip(("home_win", "draw", "away_win"), values)}

    # 身份歧义排除：同一物理事件的第二条 Canonical 记录已存在 → 拒绝。
    # 配对键 = Canonical 北京比赛日（`date` 字段）+ 双方队名（顺序无关）——
    # 与足球赛果工作流的精确匹配约定一致；开赛时间未知的孪生（如 500j 组）
    # 仍参与歧义判定（其 `date` 即北京比赛日）。
    target_pair_key = (str(match.get("date") or ""),
                       tuple(sorted([str(match.get("home") or ""),
                                     str(match.get("away") or "")])))
    if all_matches is not None:
        ambiguous = []
        for other in all_matches:
            if str(other.get("id") or "") == canonical_id:
                continue
            if str(other.get("sport") or "") != "football":
                continue
            other_pair_key = (str(other.get("date") or ""),
                              tuple(sorted([str(other.get("home") or ""),
                                            str(other.get("away") or "")])))
            if other_pair_key == target_pair_key:
                ambiguous.append(str(other.get("id")))
        if ambiguous:
            raise ShadowCaptureBlocked("IDENTITY_AMBIGUOUS_REJECTED")

    # 共享贡献者契约（与走查同一实现）：截点 = V1 快照 generated_at；
    # 目标物理键用于自斥（目标自身事件绝不进入自己的先验）。
    target_key = physical_event_key(kickoff, match.get("home"), match.get("away"))
    cutoff_utc = v1_generated
    contributors, prior_diag = assemble_asof_contributors(
        evaluation_rows, prediction_cutoff_utc=cutoff_utc,
        target_physical_key=target_key, league=str(match.get("league") or ""))
    prior = league_environment_prior(contributors, str(match.get("league") or ""),
                                     as_of=cutoff_utc)
    v2 = predict_v2_probabilities(lam_h, lam_a, prior["smoothed_prior_total_goals"])

    shadow_id = _digest(f"{canonical_id}|{MODEL_VERSION}|{snapshot_id}")
    configuration = effective_configuration()
    record = {
        "artifact_kind": SHADOW_ARTIFACT_KIND,
        "schema_version": SHADOW_SCHEMA_VERSION,
        "shadow_capture_mode": "PROSPECTIVE_PRE_KICKOFF",
        "shadow_prediction_id": shadow_id,
        "canonical_match_id": canonical_id,
        "physical_event_identity_status": "UNIQUE_CANONICAL_RECORD",
        "home_team": match.get("home"),
        "away_team": match.get("away"),
        "league": match.get("league"),
        "kickoff_at": kickoff.isoformat(),
        "prediction_cutoff": v1_snapshot.get("generated_at"),
        "original_prediction_generated_at": v1_snapshot.get("generated_at"),
        "original_snapshot_kickoff_at": snapshot_kickoff_raw,
        "evidence_cutoff_rule": "V1 snapshot generated_at (shared by V1 and V2)",
        "actual_candidate_generated_at": now.astimezone(BEIJING_TZ).isoformat(),
        "capture_timing_classification": "SAME_EVIDENCE_CUTOFF_COMPUTED_LATER",
        "capture_timing_discrepancy": {
            "classification": "SAME_EVIDENCE_CUTOFF_COMPUTED_LATER",
            "seconds_after_cutoff": int((now.astimezone(timezone.utc) - cutoff_utc).total_seconds()),
            "note": "probabilities computed after the shared evidence cutoff; "
                    "never represented as simultaneous prediction",
        },
        "candidate_model_version": MODEL_VERSION,
        "repository_commit_sha": repo_sha if repo_sha is not None else repository_commit_sha(),
        "candidate_implementation_digest": implementation_digest
        if implementation_digest is not None else candidate_implementation_digest(),
        "candidate_configuration_digest": configuration_digest
        if configuration_digest is not None else candidate_configuration_digest(),
        "effective_configuration": configuration,
        "original_v1_snapshot_id": snapshot_id,
        "original_v1_snapshot_digest": _digest(v1_snapshot),
        "original_lambda_home": lam_h,
        "original_lambda_away": lam_a,
        "prior_contributor_ids": prior["contributor_ids"],
        "prior_contributor_evaluation_ids": [c.get("evaluation_id") for c in contributors],
        "prior_contributor_digests": [c["contributor_evidence_digest"] for c in contributors],
        "prior_observation_count": prior["observed_matches"],
        "prior_total_goals": prior["smoothed_prior_total_goals"],
        "prior_diagnostics": prior_diag,
        "scaled_lambda_home": v2["scaled_lambda_home"],
        "scaled_lambda_away": v2["scaled_lambda_away"],
        "scale_factor": v2["scale_factor"],
        "ratio_preserved": v2["ratio_preserved"],
        "v1_probabilities_percent": dict(v1_probs_raw),
        "v1_probabilities": {k: round(v, 9) for k, v in v1_fractions.items()},
        "v2_probabilities": {k: round(v, 9) for k, v in v2.items()
                             if k in ("home_win", "draw", "away_win")},
        "production_model_unchanged": True,
        "writes_protected_stores": False,
        "promotion_authorized": False,
    }
    record["content_sha256"] = content_sha256(record)
    record["artifact_digest"] = record["content_sha256"]
    return record


def write_artifact(artifact: dict, output_dir: str | Path, *, prefix: str) -> tuple[Path, str]:
    """
    崩溃安全的原子独占创建：写临时文件 → fsync → ``os.link`` 独占落定 →
    删临时文件。同一身份内容一致 → ``IDEMPOTENT_EXISTING``；不同 → 拒绝覆盖
    （绝不改写既有不可变记录）。硬链接不可用时退回独占创建写。
    """
    out = Path(output_dir)
    _assert_safe_output_dir(out)
    if artifact.get("content_sha256") != content_sha256(artifact):
        raise ShadowCaptureBlocked("ARTIFACT_CONTENT_DIGEST_MISMATCH")
    identity = artifact.get("shadow_prediction_id") or artifact.get("paired_evaluation_id")
    if not re.fullmatch(r"[0-9a-f]{64}", str(identity or "")):
        raise ShadowCaptureBlocked("UNSAFE_ARTIFACT_IDENTITY")
    filename = f"{prefix}-{identity}.json"
    _assert_safe_artifact_name(filename)
    out.mkdir(parents=True, exist_ok=True)
    path = out / filename
    body = json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    if path.exists():
        return path, _idempotent_existing(path, artifact)

    tmp_name = f".tmp-{prefix}-{os.getpid()}-{identity[:16]}.json"
    tmp_path = out / tmp_name
    try:
        with open(tmp_path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp_path, path)  # 原子独占：目标已存在即失败
        except FileExistsError:
            return path, _idempotent_existing(path, artifact)
        except OSError:
            # 文件系统不支持硬链接：退回独占创建写（open "x"）
            try:
                with open(path, "x", encoding="utf-8", newline="\n") as fh:
                    fh.write(body)
            except FileExistsError:
                return path, _idempotent_existing(path, artifact)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return path, "CREATED"


def _idempotent_existing(path: Path, artifact: dict) -> str:
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raise ShadowCaptureBlocked("EXISTING_ARTIFACT_TAMPERED")
    if existing.get("content_sha256") != content_sha256(existing):
        raise ShadowCaptureBlocked("EXISTING_ARTIFACT_TAMPERED")
    if existing != artifact:
        raise ShadowCaptureBlocked("SHADOW_ARTIFACT_IMMUTABLE")
    return "IDEMPOTENT_EXISTING"


def _select_targets(matches: list[dict], snapshots_by_match: dict, requested_ids: list[str]):
    for match in matches:
        if str(match.get("sport") or "") != "football":
            continue
        if str(match.get("status") or "") != "upcoming":
            continue
        if requested_ids and str(match.get("id")) not in requested_ids:
            continue
        snaps = snapshots_by_match.get(str(match.get("id"))) or []
        v1 = next((s for s in snaps if str(s.get("model_version") or "") == V1_MODEL_VERSION), None)
        if v1 is None:
            continue
        yield match, v1


def _existing_shadow(shadow_dir: Path, shadow_id: str) -> dict | None:
    path = shadow_dir / f"shadow-{shadow_id}.json"
    if not path.exists():
        return None
    try:
        existing = _load_json(path)
    except Exception:
        raise ShadowCaptureBlocked("EXISTING_ARTIFACT_TAMPERED")
    if existing.get("content_sha256") != content_sha256(existing):
        raise ShadowCaptureBlocked("EXISTING_ARTIFACT_TAMPERED")
    return existing


def cmd_capture(args) -> dict:
    if not _enabled(args.enable):
        return {"status": "DISABLED_PENDING_AUTHORIZATION",
                "reason": "SHADOW_CAPTURE_DISABLED_SET_EXPLICIT_ENABLE",
                "writes_performed": 0}
    data_dir = Path(args.data_dir).resolve()
    shadow_dir = Path(args.output_dir)
    try:
        _assert_safe_output_dir(shadow_dir)
    except ShadowCaptureBlocked as exc:
        return {"status": "BLOCKED", "reason": exc.reason, "writes_performed": 0}

    # 无活动写者门 + 读取前一致性基线（逐字节前后复核）
    generation, writer_reason = check_no_active_writer(data_dir)
    if writer_reason is not None:
        return {"status": "BLOCKED", "reason": writer_reason, "writes_performed": 0}
    before = store_digests(data_dir)

    matches_doc = _load_json(data_dir / "daily_matches.json")
    matches = matches_doc.get("matches") or []
    snaps_doc = _load_json(data_dir / "prediction_snapshots.json")
    snaps = list(snaps_doc.get("snapshots", {}).values()) \
        if isinstance(snaps_doc.get("snapshots"), dict) else list(snaps_doc.get("snapshots", []))
    eval_doc = _load_json(data_dir / "evaluation_rows.json")
    eval_rows = list(eval_doc.get("rows", {}).values()) \
        if isinstance(eval_doc.get("rows"), dict) else list(eval_doc.get("rows", []))

    snapshots_by_match: dict[str, list[dict]] = {}
    for s in snaps:
        snapshots_by_match.setdefault(str(s.get("match_id")), []).append(s)

    requested = list(args.match_id) if args.match_id else []
    results = []
    captured = 0
    already = 0
    repo_sha = repository_commit_sha()
    impl_digest = candidate_implementation_digest()
    config_digest = candidate_configuration_digest()

    for match, v1 in _select_targets(matches, snapshots_by_match, requested):
        if args.max_captures and captured >= args.max_captures:
            break
        canonical_id = str(match.get("id"))
        shadow_id = _digest(f"{canonical_id}|{MODEL_VERSION}|{v1.get('snapshot_id')}")
        # 已捕获目标：显式 ALREADY_CAPTURED，保留原预测与原时间戳
        try:
            existing = _existing_shadow(shadow_dir, shadow_id)
        except ShadowCaptureBlocked as exc:
            results.append({"canonical_match_id": canonical_id, "status": "BLOCKED",
                            "reason": exc.reason})
            continue
        if existing is not None:
            already += 1
            results.append({
                "canonical_match_id": canonical_id, "status": "ALREADY_CAPTURED",
                "path": str(shadow_dir / f"shadow-{shadow_id}.json"),
                "shadow_prediction_id": shadow_id,
                "preserved_actual_candidate_generated_at":
                    existing.get("actual_candidate_generated_at"),
            })
            continue
        # 逐目标真实时钟（绝不复用批首时刻）
        target_now = get_beijing_now()
        try:
            record = build_shadow_record(match, v1, eval_rows, now=target_now,
                                         all_matches=matches, implementation_digest=impl_digest,
                                         configuration_digest=config_digest, repo_sha=repo_sha)
            # 提交前最后一刻复核开赛（批处理期间越过开赛 → 拒绝，零写入）
            commit_now = get_beijing_now()
            record_kickoff = parse_causal_datetime(record["kickoff_at"],
                                                   field="record.kickoff_at")
            if not commit_now < record_kickoff:
                results.append({"canonical_match_id": canonical_id, "status": "BLOCKED",
                                "reason": "KICKOFF_CROSSED_BEFORE_ARTIFACT_COMMIT",
                                "decision_at": target_now.astimezone(BEIJING_TZ).isoformat(),
                                "commit_check_at": commit_now.astimezone(BEIJING_TZ).isoformat()})
                continue
            path, outcome = write_artifact(record, shadow_dir, prefix="shadow")
            captured += outcome == "CREATED"
            results.append({"canonical_match_id": canonical_id, "status": outcome,
                            "path": str(path),
                            "shadow_prediction_id": record["shadow_prediction_id"],
                            "actual_candidate_generated_at":
                                record["actual_candidate_generated_at"]})
        except ShadowCaptureBlocked as exc:
            results.append({"canonical_match_id": canonical_id, "status": "BLOCKED",
                            "reason": exc.reason})

    # 读取后一致性复核（逐字节前后比对）
    after = store_digests(data_dir)
    stores_unchanged = after == before
    if stores_unchanged:
        status = "CAPTURE_BATCH_COMPLETE"
    else:
        status = "CAPTURE_BATCH_COMPLETE_PROTECTED_STORES_CHANGED"
    return {"status": status, "captured_new": captured, "already_captured": already,
            "refresh_generation": generation,
            "protected_stores_unchanged": stores_unchanged,
            "store_digests_before": before, "store_digests_after": after,
            "targets": results, "writes_protected_stores": False}


def cmd_evaluate(args) -> dict:
    if not _enabled(args.enable):
        return {"status": "DISABLED_PENDING_AUTHORIZATION",
                "reason": "PAIRED_EVALUATION_DISABLED_SET_EXPLICIT_ENABLE",
                "writes_performed": 0}
    shadow_dir = Path(args.shadow_dir)
    if not shadow_dir.is_dir():
        return {"status": "BLOCKED", "reason": "SHADOW_DIR_NOT_FOUND", "writes_performed": 0}
    data_dir = Path(args.data_dir).resolve()
    _assert_safe_output_dir(Path(args.output_dir))
    snaps_doc = _load_json(data_dir / "prediction_snapshots.json")
    snaps = snaps_doc.get("snapshots", {})
    snap_index = snaps if isinstance(snaps, dict) else {s.get("snapshot_id"): s for s in snaps}
    eval_doc = _load_json(data_dir / "evaluation_rows.json")
    eval_rows = list(eval_doc.get("rows", {}).values()) \
        if isinstance(eval_doc.get("rows"), dict) else list(eval_doc.get("rows", []))
    stl_doc = _load_json(data_dir / "settlements.json")
    stl = list(stl_doc.get("settlements", {}).values()) \
        if isinstance(stl_doc.get("settlements"), dict) else list(stl_doc.get("settlements", []))
    settlement_index = {str(s.get("settlement_id")): s for s in stl
                        if isinstance(s, dict) and s.get("settlement_id")}
    eval_by_match: dict[str, list[dict]] = {}
    for row in eval_rows:
        eval_by_match.setdefault(str(row.get("match_id")), []).append(row)

    # 既有配对评估索引：同一 shadow_prediction_id 只允许一份已接受评估
    paired_dir = Path(args.output_dir)
    accepted_by_shadow: dict[str, dict] = {}
    for path in sorted(paired_dir.glob("paired-*.json")) if paired_dir.is_dir() else []:
        try:
            prior_eval = _load_json(path)
        except Exception:
            continue
        sid = str(prior_eval.get("shadow_prediction_id") or "")
        if sid and prior_eval.get("content_sha256") == content_sha256(prior_eval):
            accepted_by_shadow[sid] = prior_eval

    outcomes = []
    evaluated = 0
    for path in sorted(shadow_dir.glob("shadow-*.json")):
        try:
            record = _load_json(path)
        except Exception:
            outcomes.append({"artifact": path.name, "status": "REJECTED",
                             "reason": "SHADOW_ARTIFACT_UNREADABLE"})
            continue
        if record.get("content_sha256") != content_sha256(record) \
                or record.get("artifact_digest") not in (None, record.get("content_sha256")):
            outcomes.append({"artifact": path.name, "status": "REJECTED",
                             "reason": "SHADOW_ARTIFACT_DIGEST_MISMATCH"})
            continue
        outcome = _evaluate_one(record, snap_index, eval_by_match, settlement_index,
                                accepted_by_shadow, args.output_dir)
        outcomes.append({"artifact": path.name, **outcome})
        evaluated += outcome.get("status") in ("CREATED", "IDEMPOTENT_EXISTING")
        if outcome.get("status") in ("CREATED", "IDEMPOTENT_EXISTING"):
            accepted_by_shadow[str(record.get("shadow_prediction_id"))] = record
    return {"status": "EVALUATION_BATCH_COMPLETE", "evaluated": evaluated,
            "targets": outcomes, "writes_protected_stores": False}


def _evaluate_one(record: dict, snap_index, eval_by_match, settlement_index,
                  accepted_by_shadow, output_dir) -> dict:
    canonical_id = record.get("canonical_match_id")
    rows = eval_by_match.get(str(canonical_id)) or []
    if len(rows) == 0:
        return {"status": "PENDING", "reason": "RESULT_NOT_YET_IN_IMMUTABLE_EVALUATION"}
    if len(rows) > 1:
        return {"status": "REJECTED", "reason": "AMBIGUOUS_RESULT_EVIDENCE"}
    row = rows[0]

    # 快照/结算/评估三向绑定（精确 ID 链）
    snapshot_id = str(record.get("original_v1_snapshot_id") or "")
    if str(row.get("snapshot_id") or "") != snapshot_id:
        return {"status": "REJECTED", "reason": "V1_SNAPSHOT_BINDING_MISMATCH"}
    settlement_id = str(row.get("settlement_id") or "")
    settlement = settlement_index.get(settlement_id)
    if settlement is None:
        return {"status": "REJECTED", "reason": "SETTLEMENT_EVIDENCE_MISSING"}
    if str(settlement.get("match_id") or "") != str(canonical_id) \
            or str(settlement.get("snapshot_id") or "") != snapshot_id:
        return {"status": "REJECTED", "reason": "SETTLEMENT_BINDING_MISMATCH"}

    # 原始 V1 快照未被改写
    current = snap_index.get(record.get("original_v1_snapshot_id")) \
        if isinstance(snap_index, dict) else None
    if current is None:
        return {"status": "REJECTED", "reason": "ORIGINAL_V1_SNAPSHOT_MISSING"}
    if _digest(current) != record.get("original_v1_snapshot_digest"):
        return {"status": "REJECTED", "reason": "ORIGINAL_V1_SNAPSHOT_MUTATED"}

    # 主客方向一致（评估行与结算行都必须与影子记录一致）
    for evidence_name, evidence in (("evaluation", row), ("settlement", settlement)):
        if str(evidence.get("home_team") or "") != str(record.get("home_team") or "") \
                or str(evidence.get("away_team") or "") != str(record.get("away_team") or ""):
            return {"status": "REJECTED",
                    "reason": f"{evidence_name.upper()}_ORIENTATION_MISMATCH"}

    # 终场比分 + 重算指纹（非空指纹不足为凭：必须与重算值一致）
    score = row.get("final_score") or {}

    def _side(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

    hs, as_ = _side(score.get("home")), _side(score.get("away"))
    if hs is None or as_ is None:
        return {"status": "REJECTED", "reason": "MALFORMED_FINAL_SCORE"}
    settlement_score = settlement.get("final_score") or {}
    if settlement_score.get("home") != hs or settlement_score.get("away") != as_:
        return {"status": "REJECTED", "reason": "SETTLEMENT_EVALUATION_MISMATCH"}
    recomputed = result_fingerprint({"home": hs, "away": as_})
    if not row.get("result_fingerprint") or row.get("result_fingerprint") != recomputed:
        return {"status": "REJECTED", "reason": "INCORRECT_RESULT_FINGERPRINT"}
    if settlement.get("result_fingerprint") != recomputed:
        return {"status": "REJECTED", "reason": "SETTLEMENT_FINGERPRINT_MISMATCH"}

    # 结果一致 + 结算时序（结算晚于开赛）
    outcome = outcome_from_score({"home": hs, "away": as_})
    if row.get("actual_outcome") != outcome or settlement.get("actual_outcome") != outcome:
        return {"status": "REJECTED", "reason": "CONFLICTING_RESULT_EVIDENCE"}
    try:
        settled_at = parse_causal_datetime(settlement.get("settled_at"),
                                           field="settlement.settled_at")
        kickoff_at = parse_causal_datetime(record.get("kickoff_at"), field="record.kickoff_at")
    except Exception:
        return {"status": "REJECTED", "reason": "SETTLEMENT_CHRONOLOGY_UNVERIFIABLE"}
    if not kickoff_at < settled_at:
        return {"status": "REJECTED", "reason": "SETTLEMENT_CHRONOLOGY_VIOLATION"}

    # 候选概率合法性
    for key in ("v1_probabilities", "v2_probabilities"):
        probs = record.get(key) or {}
        vals = [probs.get(c) for c in ("home_win", "draw", "away_win")]
        if any(v is None or not isinstance(v, (int, float)) or not 0.0 <= float(v) <= 1.0
               for v in vals):
            return {"status": "REJECTED", "reason": f"INVALID_CANDIDATE_PROBABILITIES:{key}"}
        if not math.isclose(sum(float(v) for v in vals), 1.0, rel_tol=1e-6, abs_tol=1e-6):
            return {"status": "REJECTED", "reason": f"INVALID_CANDIDATE_PROBABILITIES:{key}"}

    # 稳定配对评估身份：同一影子预测只允许一份已接受评估
    shadow_id = str(record.get("shadow_prediction_id"))
    prior_accepted = accepted_by_shadow.get(shadow_id)
    evaluation = {
        "artifact_kind": PAIRED_EVALUATION_KIND,
        "schema_version": SHADOW_SCHEMA_VERSION,
        "evaluation_classification": "PAIRED_EXPERIMENTAL_EVALUATION",
        "paired_evaluation_id": hashlib.sha256(shadow_id.encode("utf-8")).hexdigest(),
        "shadow_prediction_id": shadow_id,
        "canonical_match_id": canonical_id,
        "league": record.get("league"),
        "final_score": {"home": hs, "away": as_},
        "actual_outcome": outcome,
        "result_fingerprint": recomputed,
        "result_provenance": {
            "evaluation_id": row.get("evaluation_id"),
            "settlement_id": settlement_id,
            "result_fingerprint": recomputed,
            "settled_at": settlement.get("settled_at"),
            "source": "immutable production settlement + evaluation row (accepted result provenance)",
        },
        "v1_probabilities": record["v1_probabilities"],
        "v2_probabilities": record["v2_probabilities"],
        "v1_scores": _score_probs(record["v1_probabilities"], outcome),
        "v2_scores": _score_probs(record["v2_probabilities"], outcome),
        "writes_protected_stores": False,
        "production_metrics_boundary": "EXPERIMENTAL_RECORD_ONLY_NOT_IN_PRODUCTION_METRICS",
    }
    evaluation["content_sha256"] = content_sha256(evaluation)
    evaluation["artifact_digest"] = evaluation["content_sha256"]
    if prior_accepted is not None:
        if prior_accepted.get("result_fingerprint") == recomputed:
            return {"status": "IDEMPOTENT_EXISTING",
                    "paired_evaluation_id": evaluation["paired_evaluation_id"]}
        return {"status": "REJECTED", "reason": "CONFLICTING_RESULT_NO_DUPLICATE_PAIR",
                "existing_paired_evaluation_id": prior_accepted.get("paired_evaluation_id")}
    try:
        path, outcome_status = write_artifact(evaluation, output_dir, prefix="paired")
    except ShadowCaptureBlocked as exc:
        return {"status": "REJECTED", "reason": exc.reason}
    return {"status": outcome_status, "path": str(path),
            "paired_evaluation_id": evaluation["paired_evaluation_id"]}


def _score_probs(probs, outcome):
    classes = ("home_win", "draw", "away_win")
    brier = sum((float(probs[c]) - (1.0 if c == outcome else 0.0)) ** 2 for c in classes)
    logl = -math.log(max(float(probs[outcome]), 1e-15))
    argmax = max(classes, key=lambda c: float(probs[c]))
    return {"multiclass_brier": round(brier, 9), "log_loss": round(logl, 9),
            "argmax": argmax, "direction_correct": argmax == outcome}


def verify_artifact(path: str | Path) -> dict:
    artifact = _load_json(Path(path))
    recomputed = content_sha256(artifact)
    return {"path": str(path),
            "shadow_prediction_id": artifact.get("shadow_prediction_id"),
            "paired_evaluation_id": artifact.get("paired_evaluation_id"),
            "content_sha256": artifact.get("content_sha256"),
            "recomputed_sha256": recomputed,
            "valid": recomputed == artifact.get("content_sha256")}


def cmd_status(args) -> dict:
    shadow_dir = Path(args.shadow_dir)
    captures = sorted(shadow_dir.glob("shadow-*.json")) if shadow_dir.is_dir() else []
    paired_dir = Path(args.paired_dir) if args.paired_dir else shadow_dir.parent / "paired"
    paired = sorted(paired_dir.glob("paired-*.json")) if paired_dir.is_dir() else []
    return {"status": "STATUS_READ_ONLY", "capture_count": len(captures),
            "paired_evaluation_count": len(paired),
            "capture_dir": str(shadow_dir), "paired_dir": str(paired_dir),
            "writes_performed": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    cap = sub.add_parser("capture")
    cap.add_argument("--data-dir", default=config.DATA_DIR)
    cap.add_argument("--output-dir", required=True)
    cap.add_argument("--match-id", action="append", default=None)
    cap.add_argument("--max-captures", type=int, default=0)
    cap.add_argument("--enable", action="store_true")
    cap.set_defaults(func=cmd_capture)

    eva = sub.add_parser("evaluate")
    eva.add_argument("--data-dir", default=config.DATA_DIR)
    eva.add_argument("--shadow-dir", required=True)
    eva.add_argument("--output-dir", required=True)
    eva.add_argument("--enable", action="store_true")
    eva.set_defaults(func=cmd_evaluate)

    ver = sub.add_parser("verify")
    ver.add_argument("artifact")
    st = sub.add_parser("status")
    st.add_argument("--shadow-dir", required=True)
    st.add_argument("--paired-dir", default=None)
    st.set_defaults(func=cmd_status)

    args = parser.parse_args()
    if args.command == "verify":
        result = verify_artifact(args.artifact)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["valid"] else 9
    result = args.func(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
