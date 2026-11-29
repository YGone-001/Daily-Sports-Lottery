"""Football V2 前瞻影子捕获与配对评估（只写本机输出目录的不可变工件）。

用法
----
    # 捕获（默认拒绝：未显式启用即 DISABLED_PENDING_AUTHORIZATION，零写入）
    python -m tools.football_shadow_capture capture --data-dir data \
        --output-dir reports/football-shadow-v2 [--match-id <canonical_id> ...] [--enable]

    # 配对评估（赛果落定后；同样默认拒绝）
    python -m tools.football_shadow_capture evaluate --data-dir data \
        --shadow-dir reports/football-shadow-v2/captures \
        --output-dir reports/football-shadow-v2/paired-evaluations [--enable]

    # 校验既有工件内容摘要
    python -m tools.football_shadow_capture verify <artifact.json>

契约（Phase 6-C Workstream C）
------------------------------
- **证据截点一致**：V2 只使用既有不可变 V1 生产快照（`football-coldstart-1`）在
  其 `generated_at`（= `prediction_cutoff`）时刻已持久化的 λ 与联赛先验证据；
  联赛先验贡献者只来自 `evaluation_rows.json` 中 `settled_at < prediction_cutoff`
  的**真实全场比分**（行位置 ID 绝不进入 Canonical 身份；物理事件去重、
  比分冲突 fail-closed 复用 `models.football_model_v2` 契约）。
- **绝不倒填**：`actual_candidate_generated_at` 取自捕获时的真实时钟
  （`get_beijing_now()`），绝不回填为 V1 时间戳；任一时钟（决策时 / 锁后）
  到达开赛时刻即拒绝；开赛时间未知的赛事一律不得捕获。
- **身份歧义排除**：同一物理事件已存在第二条 Canonical 记录（同北京日 + 同两队）
  时拒绝捕获（`IDENTITY_AMBIGUOUS_REJECTED`）——主配对队列不含身份未决赛事。
- **不可变隔离存储**：影子记录按 `shadow_prediction_id` 独占创建、内容摘要锁定；
  同 ID 不同内容即拒绝；输出目录在 `data/` 内一律拒绝；绝不写七个受保护存储。
- **配对评估复用既有赛果证据**：只消费既有结算/评估行（同一
  `final_score` / `result_fingerprint` 绑定 V1 与 V2），不新建第二套赛果引擎；
  V1 快照摘要必须与捕获时一致（被改写即拒绝）；重复评估幂等；赛果冲突拒绝。
- **实验记录与生产指标分离**：配对评估只写 `--output-dir`，分类恒为
  `PAIRED_EXPERIMENTAL_EVALUATION`，绝不进入生产评估行或校准库。
- **默认拒绝**：捕获与评估都要求显式 `--enable`（或环境变量
  `DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED=true`）；软件开关是必要条件而非操作者
  批准——真实前瞻捕获仍需单独授权。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BEIJING_TZ = timezone(timedelta(hours=8))

import config
from models.football_model_v2 import (
    GLOBAL_TOTAL_GOALS_PRIOR,
    LAPLACE_ALPHA,
    MODEL_VERSION,
    league_environment_prior,
    parse_causal_datetime,
    physical_event_key,
    predict_v2_probabilities,
)
from utils.daily_loader import get_beijing_now, get_match_datetime

V1_MODEL_VERSION = "football-coldstart-1"
SHADOW_ARTIFACT_KIND = "FOOTBALL_PROSPECTIVE_SHADOW_PREDICTION"
PAIRED_EVALUATION_KIND = "FOOTBALL_V2_PAIRED_EXPERIMENTAL_EVALUATION"
SHADOW_SCHEMA_VERSION = "1.0.0"
ENABLE_ENV_VAR = "DSL_FOOTBALL_SHADOW_CAPTURE_ENABLED"


class ShadowCaptureBlocked(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _digest(value) -> str:
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def content_sha256(artifact: dict) -> str:
    return _digest({k: v for k, v in artifact.items() if k != "content_sha256"})


def _inside(path: Path, root: Path) -> bool:
    p = os.path.normcase(os.path.realpath(path))
    r = os.path.normcase(os.path.realpath(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _load_json(path: Path):
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def _enabled(explicit: bool) -> bool:
    if explicit:
        return True
    return str(os.environ.get(ENABLE_ENV_VAR, "")).strip().lower() == "true"


def candidate_configuration_digest() -> str:
    """文档化常数摘要（α、全局先验、缩放边界；rho 来自生产 config）。"""
    import config as _config
    configuration = {
        "model_version": MODEL_VERSION,
        "laplace_alpha": LAPLACE_ALPHA,
        "global_prior_total_goals": GLOBAL_TOTAL_GOALS_PRIOR,
        "scale_factor_bounds": [0.5, 2.0],
        "per_side_lambda_bounds": [0.05, 6.0],
        "dixon_coles_rho": _config.MODEL_CONFIG["dixon_coles_rho"],
    }
    return _digest(configuration)


def candidate_code_sha() -> str:
    """候选实现源码摘要（模型模块文件字节 SHA-256）。"""
    module_path = Path(__file__).resolve().parent.parent / "models" / "football_model_v2.py"
    return hashlib.sha256(module_path.read_bytes()).hexdigest()


def _integer_total_goals_from_eval(row: dict) -> float | None:
    score = row.get("final_score") or {}
    h, a = score.get("home"), score.get("away")

    def _side(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        f = float(v)
        if not math.isfinite(f) or f < 0 or f != int(f):
            return None
        return f

    hs, as_ = _side(h), _side(a)
    if hs is None or as_ is None:
        return None
    return hs + as_


def build_league_prior_contributors(
    evaluation_rows: list[dict],
    *,
    league: str,
    prediction_cutoff_utc: datetime,
    target_physical_key: tuple,
) -> tuple[list[dict], dict]:
    """
    从不可变评估行构建联赛先验贡献者（因果边界 = V1 快照 generated_at）。

    - 只收 ``settled_at < prediction_cutoff``（严格，UTC 归一）的同联赛行；
    - 比分只取行自身 ``final_score``（非法 → 不入池并计数）；
    - 时间缺失/畸形/naive → 不入池并计数（无法建立因果位置）；
    - 同物理事件（北京开赛日 + 两队，顺序无关）：比分一致只计一次；
      比分冲突 → 该事件全部成员拒绝（计数，不任选）；
    - 目标自身物理事件绝不入池（纵深防御；合法输入下时序已不可达）。

    返回 ``(贡献者行列表, 诊断)``；贡献者行携带
    ``total_goals`` / ``settled_at`` / ``match_id`` / ``physical_event_key``。
    """
    by_key: dict[tuple, float] = {}
    conflict_keys: set[tuple] = set()
    candidates: list[dict] = []
    diag = {
        "evaluation_rows_scanned": len(evaluation_rows),
        "malformed_or_missing_time": 0,
        "invalid_final_score": 0,
        "settled_after_cutoff": 0,
        "target_event_excluded": 0,
        "contributor_score_conflicts": 0,
        "duplicate_contributions_suppressed": 0,
    }
    for row in evaluation_rows:
        if str(row.get("sport") or "") != "football":
            continue
        if str(row.get("league") or "") != str(league):
            continue
        try:
            settled = parse_causal_datetime(row.get("settled_at"), field="contributor.settled_at")
        except Exception:
            diag["malformed_or_missing_time"] += 1
            continue
        total = _integer_total_goals_from_eval(row)
        if total is None:
            diag["invalid_final_score"] += 1
            continue
        if not settled < prediction_cutoff_utc:
            diag["settled_after_cutoff"] += 1
            continue
        mid = str(row.get("match_id") or "")
        key = physical_event_key({"kickoff_at": row.get("kickoff_at"),
                                  "home_team": row.get("home_team"),
                                  "away_team": row.get("away_team")})
        if key == target_physical_key:
            diag["target_event_excluded"] += 1
            continue
        previous = by_key.get(key)
        if previous is not None:
            if previous != total:
                conflict_keys.add(key)
            else:
                diag["duplicate_contributions_suppressed"] += 1
            continue
        by_key[key] = total
        candidates.append({
            "match_id": mid,
            "league": str(league),
            "settled_at": row.get("settled_at"),
            "total_goals": total,
            "physical_event_key": key,
        })
    survivors = [c for c in candidates if c["physical_event_key"] not in conflict_keys]
    diag["contributor_score_conflicts"] = len(conflict_keys)
    diag["contributor_rows_suppressed_by_conflict"] = sum(
        1 for c in candidates if c["physical_event_key"] in conflict_keys)
    return survivors, diag


def build_shadow_record(
    match: dict,
    v1_snapshot: dict,
    evaluation_rows: list[dict],
    *,
    now: datetime,
    all_matches: list[dict] | None = None,
    code_sha: str | None = None,
    configuration_digest: str | None = None,
) -> dict:
    """
    构造单场前瞻影子捕获记录（纯计算，不写盘）；任一前置不满足即
    ``ShadowCaptureBlocked``。开赛时间未知 → 拒绝；任一时钟已过开赛 → 拒绝；
    V1 快照不严格早于开赛 → 拒绝（绝不倒填候选时间戳为 V1 时间）；
    ``all_matches`` 给定时，同一物理事件的第二条 Canonical 记录 →
    ``IDENTITY_AMBIGUOUS_REJECTED``。
    """
    canonical_id = str(match.get("id") or "")
    if not canonical_id:
        raise ShadowCaptureBlocked("MISSING_CANONICAL_ID")
    kickoff = get_match_datetime(match)
    if kickoff is None:
        raise ShadowCaptureBlocked("KICKOFF_TIME_UNKNOWN")
    now_bj = now
    if now_bj.tzinfo is None:
        raise ShadowCaptureBlocked("CAPTURE_CLOCK_NOT_TIMEZONE_AWARE")
    if not now_bj < kickoff:
        raise ShadowCaptureBlocked("KICKOFF_REACHED_BEFORE_CAPTURE")

    if str(v1_snapshot.get("match_id") or "") != canonical_id:
        raise ShadowCaptureBlocked("V1_SNAPSHOT_IDENTITY_MISMATCH")
    if str(v1_snapshot.get("model_version") or "") != V1_MODEL_VERSION:
        raise ShadowCaptureBlocked("V1_MODEL_VERSION_MISMATCH")
    v1_generated_raw = v1_snapshot.get("generated_at")
    try:
        v1_generated = parse_causal_datetime(v1_generated_raw, field="v1.generated_at")
    except Exception:
        raise ShadowCaptureBlocked("V1_GENERATED_AT_MALFORMED")
    kickoff_utc = kickoff.astimezone(timezone.utc)
    if not v1_generated < kickoff_utc:
        raise ShadowCaptureBlocked("V1_SNAPSHOT_NOT_STRICTLY_BEFORE_KICKOFF")
    if v1_generated > now_bj.astimezone(timezone.utc):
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

    # 身份歧义排除：同一物理事件的第二条 Canonical 记录已存在 → 拒绝
    target_key = physical_event_key({"kickoff_at": str(match.get("date") or ""),
                                     "home_team": match.get("home"),
                                     "away_team": match.get("away")})
    if all_matches is not None:
        ambiguous = [
            str(other.get("id")) for other in all_matches
            if str(other.get("id") or "") != canonical_id
            and str(other.get("sport") or "") == "football"
            and physical_event_key({"kickoff_at": str(other.get("date") or ""),
                                    "home_team": other.get("home"),
                                    "away_team": other.get("away")}) == target_key
        ]
        if ambiguous:
            raise ShadowCaptureBlocked("IDENTITY_AMBIGUOUS_REJECTED")

    cutoff_utc = v1_generated
    contributors, prior_diag = build_league_prior_contributors(
        evaluation_rows, league=str(match.get("league") or ""),
        prediction_cutoff_utc=cutoff_utc, target_physical_key=target_key)
    prior = league_environment_prior(contributors, str(match.get("league") or ""),
                                     as_of=cutoff_utc)
    v2 = predict_v2_probabilities(lam_h, lam_a, prior["smoothed_prior_total_goals"])

    shadow_id = _digest(f"{canonical_id}|{MODEL_VERSION}|{v1_snapshot.get('snapshot_id')}")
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
        "evidence_cutoff_rule": "V1 snapshot generated_at (shared by V1 and V2)",
        "actual_candidate_generated_at": now_bj.astimezone(BEIJING_TZ).isoformat(),
        "capture_timing_classification": "SAME_EVIDENCE_CUTOFF_COMPUTED_LATER",
        "timing_discrepancy_seconds": int(
            (now_bj.astimezone(timezone.utc) - cutoff_utc).total_seconds()),
        "candidate_model_version": MODEL_VERSION,
        "candidate_code_sha": code_sha if code_sha is not None else candidate_code_sha(),
        "candidate_configuration_digest": configuration_digest if configuration_digest is not None
        else candidate_configuration_digest(),
        "original_v1_snapshot_id": v1_snapshot.get("snapshot_id"),
        "original_v1_snapshot_digest": _digest(v1_snapshot),
        "original_lambda_home": lam_h,
        "original_lambda_away": lam_a,
        "prior_contributor_ids": prior["contributor_ids"],
        "prior_contributor_digests": [_digest(c) for c in contributors],
        "prior_observation_count": prior["observed_matches"],
        "prior_total_goals": prior["smoothed_prior_total_goals"],
        "prior_diagnostics": prior_diag,
        "scaled_lambda_home": v2["scaled_lambda_home"],
        "scaled_lambda_away": v2["scaled_lambda_away"],
        "scale_factor": v2["scale_factor"],
        "ratio_preserved": v2["ratio_preserved"],
        "v1_model_probabilities_percent": dict(v1_probs_raw),
        "v1_model_probabilities": {k: round(v, 9) for k, v in v1_fractions.items()},
        "v2_model_probabilities": {k: round(v, 9) for k, v in v2.items()
                                   if k in ("home_win", "draw", "away_win")},
        "production_model_unchanged": True,
        "writes_protected_stores": False,
        "promotion_authorized": False,
    }
    record["content_sha256"] = content_sha256(record)
    return record


def write_artifact(artifact: dict, output_dir: str | Path, *, prefix: str) -> tuple[Path, str]:
    """独占创建工件文件；同一身份内容一致 → IDEMPOTENT_EXISTING，不同 → 拒绝覆盖。"""
    out = Path(output_dir)
    if _inside(out, Path(config.DATA_DIR)):
        raise ShadowCaptureBlocked("OUTPUT_DIR_INSIDE_DATA_DIR")
    if artifact.get("content_sha256") != content_sha256(artifact):
        raise ShadowCaptureBlocked("ARTIFACT_CONTENT_DIGEST_MISMATCH")
    out.mkdir(parents=True, exist_ok=True)
    identity = artifact.get("shadow_prediction_id") or artifact.get("paired_evaluation_id")
    path = out / f"{prefix}-{identity}.json"
    body = json.dumps(artifact, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
    except FileExistsError:
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            raise ShadowCaptureBlocked("EXISTING_ARTIFACT_TAMPERED")
        if existing != artifact:
            raise ShadowCaptureBlocked("SHADOW_ARTIFACT_IMMUTABLE")
        return path, "IDEMPOTENT_EXISTING"
    return path, "CREATED"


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


def cmd_capture(args) -> dict:
    if not _enabled(args.enable):
        return {"status": "DISABLED_PENDING_AUTHORIZATION",
                "reason": "SHADOW_CAPTURE_DISABLED_SET_EXPLICIT_ENABLE",
                "writes_performed": 0}
    data_dir = Path(args.data_dir).resolve()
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

    now = get_beijing_now()
    requested = list(args.match_id) if args.match_id else []
    results = []
    captured = 0
    for match, v1 in _select_targets(matches, snapshots_by_match, requested):
        if args.max_captures and captured >= args.max_captures:
            break
        canonical_id = str(match.get("id"))
        # 身份歧义检查的对照集合：全部 Canonical 记录
        target_key = physical_event_key({"kickoff_at": str(match.get("date") or ""),
                                         "home_team": match.get("home"),
                                         "away_team": match.get("away")})
        ambiguous = [
            str(other.get("id")) for other in matches
            if str(other.get("id")) != canonical_id
            and str(other.get("sport") or "") == "football"
            and physical_event_key({"kickoff_at": str(other.get("date") or ""),
                                    "home_team": other.get("home"),
                                    "away_team": other.get("away")}) == target_key
        ]
        if ambiguous:
            results.append({"canonical_match_id": canonical_id, "status": "BLOCKED",
                            "reason": "IDENTITY_AMBIGUOUS_REJECTED", "ambiguous_with": ambiguous})
            continue
        try:
            record = build_shadow_record(match, v1, eval_rows, now=now, all_matches=matches)
            path, outcome = write_artifact(record, args.output_dir, prefix="shadow")
            captured += outcome == "CREATED"
            results.append({"canonical_match_id": canonical_id, "status": outcome,
                            "path": str(path),
                            "shadow_prediction_id": record["shadow_prediction_id"]})
        except ShadowCaptureBlocked as exc:
            results.append({"canonical_match_id": canonical_id, "status": "BLOCKED",
                            "reason": exc.reason})
    return {"status": "CAPTURE_BATCH_COMPLETE", "captured_new": captured,
            "candidate_generated_at": now.isoformat(), "targets": results,
            "writes_protected_stores": False}


def cmd_evaluate(args) -> dict:
    if not _enabled(args.enable):
        return {"status": "DISABLED_PENDING_AUTHORIZATION",
                "reason": "PAIRED_EVALUATION_DISABLED_SET_EXPLICIT_ENABLE",
                "writes_performed": 0}
    shadow_dir = Path(args.shadow_dir)
    if not shadow_dir.is_dir():
        return {"status": "BLOCKED", "reason": "SHADOW_DIR_NOT_FOUND", "writes_performed": 0}
    data_dir = Path(args.data_dir).resolve()
    snaps_doc = _load_json(data_dir / "prediction_snapshots.json")
    snaps = snaps_doc.get("snapshots", {})
    snap_index = snaps if isinstance(snaps, dict) else {s.get("snapshot_id"): s for s in snaps}
    eval_doc = _load_json(data_dir / "evaluation_rows.json")
    eval_rows = list(eval_doc.get("rows", {}).values()) \
        if isinstance(eval_doc.get("rows"), dict) else list(eval_doc.get("rows", []))
    eval_by_match: dict[str, list[dict]] = {}
    for row in eval_rows:
        eval_by_match.setdefault(str(row.get("match_id")), []).append(row)

    outcomes = []
    evaluated = 0
    for path in sorted(shadow_dir.glob("shadow-*.json")):
        try:
            record = _load_json(path)
        except Exception:
            outcomes.append({"artifact": path.name, "status": "REJECTED",
                             "reason": "SHADOW_ARTIFACT_UNREADABLE"})
            continue
        if record.get("content_sha256") != content_sha256(record):
            outcomes.append({"artifact": path.name, "status": "REJECTED",
                             "reason": "SHADOW_ARTIFACT_DIGEST_MISMATCH"})
            continue
        outcome = _evaluate_one(record, snap_index, eval_by_match, args.output_dir)
        outcomes.append({"artifact": path.name, **outcome})
        evaluated += outcome.get("status") in ("CREATED", "IDEMPOTENT_EXISTING")
    return {"status": "EVALUATION_BATCH_COMPLETE", "evaluated": evaluated,
            "targets": outcomes, "writes_protected_stores": False}


def _evaluate_one(record: dict, snap_index, eval_by_match, output_dir) -> dict:
    canonical_id = record.get("canonical_match_id")
    rows = eval_by_match.get(str(canonical_id)) or []
    if len(rows) == 0:
        return {"status": "PENDING", "reason": "RESULT_NOT_YET_IN_IMMUTABLE_EVALUATION"}
    if len(rows) > 1:
        return {"status": "REJECTED", "reason": "AMBIGUOUS_RESULT_EVIDENCE"}
    row = rows[0]
    # 绑定校验：V1 快照身份一致 + 摘要未被改写
    if str(row.get("snapshot_id") or "") != str(record.get("original_v1_snapshot_id")):
        return {"status": "REJECTED", "reason": "V1_SNAPSHOT_BINDING_MISMATCH"}
    current = snap_index.get(record.get("original_v1_snapshot_id")) \
        if isinstance(snap_index, dict) else None
    if current is None:
        return {"status": "REJECTED", "reason": "ORIGINAL_V1_SNAPSHOT_MISSING"}
    if _digest(current) != record.get("original_v1_snapshot_digest"):
        return {"status": "REJECTED", "reason": "ORIGINAL_V1_SNAPSHOT_MUTATED"}
    # 同一 final_score 绑定 V1 与 V2；与既有 result_fingerprint 一致
    score = row.get("final_score") or {}
    h, a = score.get("home"), score.get("away")

    def _side(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None

    hs, as_ = _side(h), _side(a)
    if hs is None or as_ is None:
        return {"status": "REJECTED", "reason": "MALFORMED_FINAL_SCORE"}
    outcome = "home_win" if hs > as_ else ("away_win" if as_ > hs else "draw")
    if row.get("actual_outcome") != outcome:
        return {"status": "REJECTED", "reason": "CONFLICTING_RESULT_EVIDENCE"}
    fingerprint = row.get("result_fingerprint")
    if not fingerprint:
        return {"status": "REJECTED", "reason": "RESULT_FINGERPRINT_MISSING"}

    def score_probs(probs):
        brier = sum((float(probs[c]) - (1.0 if c == outcome else 0.0)) ** 2 for c in
                    ("home_win", "draw", "away_win"))
        logl = -math.log(max(float(probs[outcome]), 1e-15))
        return {"multiclass_brier": round(brier, 9), "log_loss": round(logl, 9),
                "argmax": max(probs, key=lambda c: float(probs[c])),
                "direction_correct": max(probs, key=lambda c: float(probs[c])) == outcome}

    evaluation = {
        "artifact_kind": PAIRED_EVALUATION_KIND,
        "schema_version": SHADOW_SCHEMA_VERSION,
        "evaluation_classification": "PAIRED_EXPERIMENTAL_EVALUATION",
        "paired_evaluation_id": _digest(f"{record['shadow_prediction_id']}|{fingerprint}"),
        "shadow_prediction_id": record["shadow_prediction_id"],
        "canonical_match_id": canonical_id,
        "league": record.get("league"),
        "final_score": {"home": hs, "away": as_},
        "actual_outcome": outcome,
        "result_provenance": {
            "evaluation_id": row.get("evaluation_id"),
            "settlement_id": row.get("settlement_id"),
            "result_fingerprint": fingerprint,
            "settled_at": row.get("settled_at"),
            "source": "immutable production evaluation row (accepted result provenance)",
        },
        "v1_model_probabilities": record["v1_model_probabilities"],
        "v2_model_probabilities": record["v2_model_probabilities"],
        "v1_scores": score_probs(record["v1_model_probabilities"]),
        "v2_scores": score_probs(record["v2_model_probabilities"]),
        "writes_protected_stores": False,
        "production_metrics_boundary": "EXPERIMENTAL_RECORD_ONLY_NOT_IN_PRODUCTION_METRICS",
    }
    evaluation["content_sha256"] = content_sha256(evaluation)
    try:
        path, outcome_status = write_artifact(evaluation, output_dir, prefix="paired")
    except ShadowCaptureBlocked as exc:
        return {"status": "REJECTED", "reason": exc.reason}
    return {"status": outcome_status, "path": str(path),
            "paired_evaluation_id": evaluation["paired_evaluation_id"]}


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
    paired_dir = Path(args.paired_dir) if args.paired_dir else shadow_dir.parent / "paired-evaluations"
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
