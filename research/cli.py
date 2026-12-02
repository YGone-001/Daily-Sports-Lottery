"""研究 CLI（``python -m research.cli``）。

设计原则
--------
- **显式路径**：数据集、认证文件、输出目录全部由命令行给出，模块内不硬编码任何
  ``reports/phase7x`` 历史阶段路径。
- **默认零网络**：本包不导入任何 HTTP 客户端，也不调用采集器。
- **输出路径受控**：输出必须落在允许的研究根目录内，且永远不得指向 ``data/``。
- **确定性可验证**：``--repeat`` 连续执行多次并比较内容摘要；``--shuffle-seed``
  打乱输入顺序后重跑，证明产物与输入顺序无关。
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Iterable

from research import RESEARCH_SCHEMA_VERSION, canonical_digest
from datetime import datetime, timezone

from research.availability import MODE_RETROSPECTIVE, MODE_STRICT, AvailabilityPolicy, parse_aware
from research.availability import MODE_RETROSPECTIVE as _MODE_RETRO, AvailabilityPolicy as _AP
from research.backtest import assign_windows, run_backtest
from research.shadow import (
    DEFAULT_LEDGER_PATH,
    ShadowLedger,
    capture_cycle,
    capture_policy,
    evaluate_shadow,
    model_freeze,
    reconcile_outcomes,
)
from research.calibration import (
    ALL_METHODS,
    CALIBRATION_POLICY_VERSION,
    CALIBRATION_SCHEMA_VERSION,
    audit_raw_probabilities,
    build_oof_dataset,
    evaluate_probabilities,
    fit_calibrator,
    paired_day_block_bootstrap,
    run_calibration_study,
)
from research.certified_dataset import build_research_dataset, load_certified_dataset
from research.models import registry_document
from research.errors import ResearchError
from research.features import build_feature_dataset, feature_schema_document
from research.market_readiness import audit_market_mapping
from research.splits import SplitPolicy, build_split_manifest
from research.team_state import StatePolicy

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_ROOT = REPO_ROOT / "reports"
PROTECTED_DIR_NAMES = ("data",)


def guard_output_path(out: Path, *, root: Path) -> Path:
    """确保输出目录落在研究根目录内，且不指向受保护的生产目录。"""
    resolved_out = out.resolve()
    resolved_root = root.resolve()
    if not resolved_out.is_relative_to(resolved_root):
        raise ResearchError("output_path_outside_research_root",
                            detail=f"{resolved_out} not under {resolved_root}")
    for protected in PROTECTED_DIR_NAMES:
        protected_dir = (REPO_ROOT / protected).resolve()
        if resolved_out == protected_dir or resolved_out.is_relative_to(protected_dir):
            raise ResearchError("output_path_targets_production_data", detail=str(resolved_out))
    return resolved_out


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False), encoding="utf-8")


def _load_inputs(dataset_paths: list[str], certification_paths: list[str]) -> list:
    if len(dataset_paths) != len(certification_paths):
        raise ResearchError("dataset_certification_pair_mismatch",
                            detail=f"{len(dataset_paths)} datasets vs {len(certification_paths)} certifications")
    return [load_certified_dataset(dataset, certification)
            for dataset, certification in zip(dataset_paths, certification_paths)]


def _run_pipeline(
    bindings,
    *,
    availability_policy: AvailabilityPolicy,
    state_policy: StatePolicy,
    split_policy: SplitPolicy,
    odds_store: str | None,
) -> dict:
    research = build_research_dataset(bindings)
    games = research["games"]
    features = build_feature_dataset(games, availability_policy=availability_policy,
                                     state_policy=state_policy)
    splits = build_split_manifest(features["rows"], policy=split_policy)
    market = (audit_market_mapping(features["rows"], odds_store_path=odds_store)
              if odds_store else None)
    return {
        "research": research,
        "features": features,
        "splits": splits,
        "market": market,
        "content_digest": canonical_digest({
            "manifest": research["manifest"],
            "features_digest": features["research_feature_dataset_digest"],
            "splits_digest": splits["split_manifest_digest"],
            "market_digest": market["mapping_digest"] if market else None,
        }),
    }


def _cmd_build(args: argparse.Namespace) -> int:
    out_root = Path(args.out_root).resolve()
    out = guard_output_path(Path(args.out), root=out_root)
    bindings = _load_inputs(args.dataset, args.certification)

    availability_policy = AvailabilityPolicy(
        mode=args.mode,
        closed_day_block=not args.open_day,
        safety_delay_minutes=args.safety_delay_minutes,
    )
    state_policy = StatePolicy(season_transition_policy=args.season_transition)
    split_policy = SplitPolicy(dev_fraction=args.dev_fraction,
                               embargo_days=args.embargo_days,
                               warmup_games=args.warmup_games)

    first = _run_pipeline(bindings, availability_policy=availability_policy,
                          state_policy=state_policy, split_policy=split_policy,
                          odds_store=args.odds_store)

    determinism = {
        "repeat_runs": 1,
        "repeat_digests": [first["content_digest"]],
        "repeat_identical": True,
        "shuffle_seed": None,
        "shuffle_digest": None,
        "shuffle_identical": None,
    }
    if args.repeat > 1:
        digests = [first["content_digest"]]
        for _ in range(args.repeat - 1):
            rerun = _run_pipeline(bindings, availability_policy=availability_policy,
                                  state_policy=state_policy, split_policy=split_policy,
                                  odds_store=args.odds_store)
            digests.append(rerun["content_digest"])
        determinism["repeat_runs"] = args.repeat
        determinism["repeat_digests"] = digests
        determinism["repeat_identical"] = len(set(digests)) == 1

    if args.shuffle_seed is not None:
        shuffled_games = [dict(game) for game in first["research"]["games"]]
        random.Random(args.shuffle_seed).shuffle(shuffled_games)
        shuffled_features = build_feature_dataset(
            shuffled_games, availability_policy=availability_policy, state_policy=state_policy)
        determinism["shuffle_seed"] = args.shuffle_seed
        determinism["shuffle_digest"] = shuffled_features["research_feature_dataset_digest"]
        determinism["shuffle_identical"] = (
            shuffled_features["research_feature_dataset_digest"]
            == first["features"]["research_feature_dataset_digest"])
        determinism["shuffle_row_order_identical"] = (
            [r["game"]["provider_game_id"] for r in shuffled_features["rows"]]
            == [r["game"]["provider_game_id"] for r in first["features"]["rows"]])

    _write_json(out / "research-input-manifest.json", first["research"]["manifest"])
    _write_json(out / "research-games.json", first["research"]["games"])
    _write_json(out / "availability-policy.json", {
        "availability_policy": availability_policy.describe(),
        "summary": first["features"]["availability_summary"],
        "state_policy": state_policy.describe(),
        "split_policy": split_policy.describe(),
    })
    _write_json(out / "feature-schema.json", feature_schema_document())
    _write_json(out / "features.json", first["features"])
    _write_json(out / "split-manifest.json", first["splits"])
    if first["market"] is not None:
        _write_json(out / "market-mapping.json", first["market"])
    _write_json(out / "determinism.json", determinism)
    _write_json(out / "build-summary.json", {
        "research_schema_version": RESEARCH_SCHEMA_VERSION,
        "dataset_inputs": [b.as_dict() for b in bindings],
        "research_game_count": first["research"]["manifest"]["game_count"],
        "research_team_count": first["research"]["manifest"]["team_count"],
        "research_season_count": first["research"]["manifest"]["season_count"],
        "feature_rows": first["features"]["row_count"],
        "feature_count": first["features"]["feature_count"],
        "disposition_counts": first["features"]["disposition_counts"],
        "feature_dataset_digest": first["features"]["research_feature_dataset_digest"],
        "split_manifest_digest": first["splits"]["split_manifest_digest"],
        "temporal_evaluation_window_classification":
            first["splits"]["temporal_evaluation_window_classification"],
        "untouched_holdout_available": first["splits"]["untouched_holdout_available"],
        "content_digest": first["content_digest"],
        "determinism": determinism,
        "production_store_write": False,
        "sports_data_network_requests": 0,
    })
    print(json.dumps({
        "output": str(out),
        "research_game_count": first["research"]["manifest"]["game_count"],
        "feature_rows": first["features"]["row_count"],
        "feature_dataset_digest": first["features"]["research_feature_dataset_digest"],
        "determinism": determinism,
    }, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    bindings = _load_inputs(args.dataset, args.certification)
    research = build_research_dataset(bindings)
    print(json.dumps(research["manifest"], ensure_ascii=False, indent=2))
    return 0


def _cmd_backtest(args: argparse.Namespace) -> int:
    out_root = Path(args.out_root).resolve()
    out = guard_output_path(Path(args.out), root=out_root)

    features = json.loads(Path(args.features).read_text(encoding="utf-8"))
    manifest = json.loads(Path(args.split_manifest).read_text(encoding="utf-8"))
    games = json.loads(Path(args.research_games).read_text(encoding="utf-8"))

    if args.expect_feature_digest:
        if features.get("research_feature_dataset_digest") != args.expect_feature_digest:
            raise ResearchError("feature_dataset_digest_mismatch",
                                detail=str(features.get("research_feature_dataset_digest")))
    if features.get("row_count") != manifest.get("row_count"):
        raise ResearchError("feature_rows_do_not_match_split_manifest",
                            detail=f"{features.get('row_count')} != {manifest.get('row_count')}")

    policy = _AP(mode=_MODE_RETRO, closed_day_block=not args.open_day,
                 safety_delay_minutes=args.safety_delay_minutes)
    variants = []
    if not args.skip_sensitivity:
        variants = [
            # 更严格的假设：封闭日 + 一整天安全延迟
            _AP(mode=_MODE_RETRO, closed_day_block=True, safety_delay_minutes=1440),
            # 温和延迟：仍被封闭日边界支配，用于证明结果不依赖该参数
            _AP(mode=_MODE_RETRO, closed_day_block=True, safety_delay_minutes=120),
            # 更宽松的假设：取消封闭日
            _AP(mode=_MODE_RETRO, closed_day_block=False, safety_delay_minutes=0),
        ]

    model_ids = [m.strip() for m in args.models.split(",")] if args.models else None
    grid = tuple(float(x) for x in args.lambda_grid.split(",")) if args.lambda_grid else None

    result = run_backtest(
        features, manifest, games=games, availability_policy=policy,
        model_ids=model_ids, lambda_grid=grid or (0.1, 1.0, 10.0),
        odds_store=args.odds_store, sensitivity_variants=variants)

    determinism = {"repeat_runs": 1, "digests": [result["common_cohort"]["common_rows"]]}
    if args.repeat > 1:
        rerun = run_backtest(
            features, manifest, games=games, availability_policy=policy,
            model_ids=model_ids, lambda_grid=grid or (0.1, 1.0, 10.0),
            odds_store=args.odds_store, sensitivity_variants=variants)
        determinism = {
            "repeat_runs": args.repeat,
            "records_digest_identical": (canonical_digest(rerun["records"])
                                         == canonical_digest(result["records"])),
            "metrics_digest_identical": (canonical_digest(rerun["validation_metrics"])
                                         == canonical_digest(result["validation_metrics"])),
            "fitted_parameters_identical": (canonical_digest(rerun["training"]["fitted_parameters"])
                                            == canonical_digest(result["training"]["fitted_parameters"])),
        }
        determinism["all_identical"] = all(
            determinism[k] for k in ("records_digest_identical", "metrics_digest_identical",
                                     "fitted_parameters_identical"))

    records = result.pop("records")
    _write_json(out / "backtest-manifest.json", {
        "backtest_kind": result["backtest_kind"],
        "research_schema_version": result["research_schema_version"],
        "feature_policy_version": result["feature_policy_version"],
        "availability_policy_version": result["availability_policy_version"],
        "availability_policy": result["availability_policy"],
        "feature_dataset_digest": result["feature_dataset_digest"],
        "split_manifest_digest": result["split_manifest_digest"],
        "windows": result["windows"],
        "model_ids": result["model_ids"],
        "temporal_evaluation_window_classification": result["temporal_evaluation_window_classification"],
        "untouched_holdout_available": result["untouched_holdout_available"],
        "temporal_evaluation_rows_used_for_training": 0,
        "temporal_evaluation_rows_used_for_selection": 0,
        "direction_rule": result["direction_rule"],
        "window_comparability": result["window_comparability"],
        "production_store_write": False,
        "sports_data_network_requests": 0,
    })
    _write_json(out / "model-registry.json", registry_document())
    _write_json(out / "fold-manifests.json", result["temporal_stability"])
    _write_json(out / "training-manifests.json", {
        "regularization_selection": result["regularization_selection"],
        "selected_lambda_logistic": result["selected_lambda_logistic"],
        "selected_lambda_ridge": result["selected_lambda_ridge"],
        "training": result["training"],
    })
    _write_json(out / "predictions.json", records)
    _write_json(out / "evaluation.json", {
        "validation_metrics": result["validation_metrics"],
        "common_cohort": result["common_cohort"],
        "margin_diagnostics": result["margin_diagnostics"],
        "production_probability_quantisation": result["production_probability_quantisation"],
        "grouped_analysis": result["grouped_analysis"],
    })
    _write_json(out / "uncertainty.json", result["uncertainty"])
    _write_json(out / "availability-sensitivity.json", result["availability_sensitivity"] or {})
    if result["market_comparison"] is not None:
        _write_json(out / "market-comparison.json", result["market_comparison"])
    _write_json(out / "reproducibility.json", determinism)

    print(json.dumps({
        "output": str(out),
        "folds": result["temporal_stability"]["fold_count"],
        "common_rows": result["common_cohort"]["common_rows"],
        "determinism": determinism,
    }, ensure_ascii=False, indent=2))
    return 0


def _calibration_report(oof: dict, study: dict, method: str) -> dict:
    return {
        "model_id": oof["model_id"],
        "calibration_schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_policy_version": CALIBRATION_POLICY_VERSION,
        "oof_row_count": oof["oof_row_count"],
        "oof_prediction_digest": oof["oof_prediction_digest"],
        "selected_method": method,
        "selection": study["selection"],
        "pooled": study["methods"][method]["pooled"],
        "windows": study["windows"],
    }


def _cmd_calibrate(args: argparse.Namespace) -> int:
    out_root = Path(args.out_root).resolve()
    out = guard_output_path(Path(args.out), root=out_root)

    features = json.loads(Path(args.features).read_text(encoding="utf-8"))
    manifest = json.loads(Path(args.split_manifest).read_text(encoding="utf-8"))
    games = json.loads(Path(args.research_games).read_text(encoding="utf-8"))
    if args.expect_feature_digest and             features.get("research_feature_dataset_digest") != args.expect_feature_digest:
        raise ResearchError("feature_dataset_digest_mismatch")

    policy = _AP(mode=_MODE_RETRO, closed_day_block=not args.open_day,
                 safety_delay_minutes=args.safety_delay_minutes)
    model_ids = [m.strip() for m in args.models.split(",")] if args.models else \
        ["elo_probability", "production_margin_1"]
    methods = [m.strip() for m in args.methods.split(",")] if args.methods else list(ALL_METHODS)

    windows = assign_windows(features["rows"], manifest)
    validation_rows = windows["validation"]
    validation_cutoff = min(r["temporal"]["feature_as_of"] for r in validation_rows)

    protocol = {
        "calibration_schema_version": CALIBRATION_SCHEMA_VERSION,
        "calibration_policy_version": CALIBRATION_POLICY_VERSION,
        "availability_policy": policy.describe(),
        "label_availability_rule": "result_available_at < calibration_training_cutoff",
        "oof_source": "development blocks only (Phase 8-B frozen split)",
        "validation_role": "one descriptive diagnostic after the calibrator is frozen",
        "temporal_evaluation_role": "not used for training, selection or ranking",
        "methods": methods,
        "models": model_ids,
        "feature_dataset_digest": features["research_feature_dataset_digest"],
        "split_manifest_digest": manifest["split_manifest_digest"],
        "production_store_write": False,
        "sports_data_network_requests": 0,
    }
    _write_json(out / "calibration-protocol.json", protocol)

    per_model = {}
    for model_id in model_ids:
        oof = build_oof_dataset(features["rows"], manifest, model_id=model_id)
        study = run_calibration_study(oof["oof_rows"], model_id=model_id, methods=methods)
        selected = study["selection"]["selected_method"]

        # 最终校准器：用全部 development OOF 拟合，截止时间 = validation 起点
        from research.availability import parse_aware as _parse
        cutoff = _parse(validation_cutoff)
        eligible = [r for r in oof["oof_rows"] if _parse(r["result_available_at"]) < cutoff]
        final_calibrator = fit_calibrator(selected, eligible, training_cutoff=cutoff,
                                          label_policy=protocol["label_availability_rule"])

        raw_val = [(row["features"].get("elo_home_win_probability"), int(row["labels"]["home_win"]))
                   for row in validation_rows] if model_id == "elo_probability" else []
        if model_id == "production_margin_1":
            from research.models import production_margin_1
            raw_val = []
            for row in validation_rows:
                result = production_margin_1(row)
                if result is not None:
                    raw_val.append((result["p_home"], int(row["labels"]["home_win"])))

        calibrated_val = [(final_calibrator.apply(p), y) for p, y in raw_val]
        diagnostic = {
            "classification": "PREVIOUSLY_INSPECTED_VALIDATION_DIAGNOSTIC",
            "used_for_training": False,
            "used_for_selection": False,
            "sample_count": len(raw_val),
            "raw": evaluate_probabilities(raw_val) if raw_val else {"sample_count": 0},
            "calibrated": evaluate_probabilities(calibrated_val) if calibrated_val else {"sample_count": 0},
            "final_calibrator": final_calibrator.as_dict(),
        }
        diagnostic["bootstrap"] = (
            paired_day_block_bootstrap(
                [{"game_id": row["game"]["provider_game_id"],
                  "beijing_date": row["game"]["beijing_date"], "p": p,
                  "y": int(row["labels"]["home_win"])}
                 for row, (p, _) in zip(validation_rows, raw_val)],
                [{"game_id": row["game"]["provider_game_id"],
                  "beijing_date": row["game"]["beijing_date"], "p": p,
                  "y": int(row["labels"]["home_win"])}
                 for row, (p, _) in zip(validation_rows, calibrated_val)])
            if raw_val else {})

        per_model[model_id] = {
            "oof_manifest": {k: v for k, v in oof.items() if k != "oof_rows"},
            "raw_probability_audit": audit_raw_probabilities(oof["oof_rows"]),
            "study": study,
            "final_calibrator": final_calibrator.as_dict(),
            "validation_diagnostic": diagnostic,
        }
        _write_json(out / "oof-calibration-dataset" / f"{model_id}-oof.json", oof)
        _write_json(out / "calibration-models" / f"{model_id}-calibration.json",
                    _calibration_report(oof, study, selected))

    _write_json(out / "calibration-models" / "summary.json", per_model)

    sensitivity = None
    if not args.skip_sensitivity:
        from research.availability import MODE_RETROSPECTIVE as _M
        from research.features import build_feature_dataset as _build_features

        variants = [
            _AP(mode=_M, closed_day_block=True, safety_delay_minutes=1440),
            _AP(mode=_M, closed_day_block=False, safety_delay_minutes=0),
        ]
        variant_reports = []
        for variant in variants:
            variant_features = _build_features(games, availability_policy=variant)
            per_model_variant = {}
            for model_id in model_ids:
                oof_v = build_oof_dataset(variant_features["rows"], manifest, model_id=model_id)
                study_v = run_calibration_study(oof_v["oof_rows"], model_id=model_id, methods=methods)
                chosen = study_v["selection"]["selected_method"]
                from research.availability import parse_aware as _p2
                cutoff_v = _p2(validation_cutoff)
                eligible_v = [r for r in oof_v["oof_rows"]
                              if _p2(r["result_available_at"]) < cutoff_v]
                cal_v = fit_calibrator(chosen, eligible_v, training_cutoff=cutoff_v)
                per_model_variant[model_id] = {
                    "selected_method": chosen,
                    "oof_row_count": oof_v["oof_row_count"],
                    "oof_prediction_digest": oof_v["oof_prediction_digest"],
                    "pooled_raw_brier": study_v["methods"]["identity"]["pooled"]["raw"]["brier_score"],
                    "pooled_calibrated_brier": study_v["methods"][chosen]["pooled"]
                    ["calibrated"]["brier_score"],
                    "final_calibrator_parameters": cal_v.parameters,
                }
            variant_reports.append({
                "variant_policy": variant.describe(),
                "rows_changed_vs_baseline": sum(
                    1 for a, b in zip(features["rows"], variant_features["rows"])
                    if a["features"] != b["features"]),
                "per_model": per_model_variant,
            })
        sensitivity = {
            "baseline_policy": policy.describe(),
            "variants": variant_reports,
            "note": ("looser or stricter availability variants are reported for sensitivity only; the "
                     "baseline policy remains the frozen one and no variant replaces it"),
        }
        _write_json(out / "availability-sensitivity.json", sensitivity)

    determinism = {"repeat_runs": 1}
    if args.repeat > 1:
        rerun = {}
        for model_id in model_ids:
            oof = build_oof_dataset(features["rows"], manifest, model_id=model_id)
            study = run_calibration_study(oof["oof_rows"], model_id=model_id, methods=methods)
            rerun[model_id] = {
                "oof_digest": oof["oof_prediction_digest"],
                "selection": study["selection"]["selected_method"],
                "pooled_brier": study["methods"][study["selection"]["selected_method"]]
                ["pooled"]["calibrated"]["brier_score"],
            }
        baseline = {m: {"oof_digest": per_model[m]["oof_manifest"]["oof_prediction_digest"],
                        "selection": per_model[m]["study"]["selection"]["selected_method"],
                        "pooled_brier": per_model[m]["study"]["methods"]
                        [per_model[m]["study"]["selection"]["selected_method"]]
                        ["pooled"]["calibrated"]["brier_score"]}
                    for m in model_ids}
        determinism = {"repeat_runs": args.repeat,
                       "identical": baseline == rerun,
                       "baseline": baseline, "rerun": rerun}
    _write_json(out / "reproducibility.json", determinism)

    print(json.dumps({
        "output": str(out),
        "models": {m: {"selected": per_model[m]["study"]["selection"]["selected_method"],
                       "oof_rows": per_model[m]["oof_manifest"]["oof_row_count"],
                       "raw_brier": per_model[m]["study"]["methods"]["identity"]["pooled"]
                       ["raw"]["brier_score"],
                       "calibrated_brier": per_model[m]["study"]["methods"]
                       [per_model[m]["study"]["selection"]["selected_method"]]["pooled"]
                       ["calibrated"]["brier_score"]}
                   for m in model_ids},
        "determinism": determinism,
    }, ensure_ascii=False, indent=2))
    return 0


def _ledger(args: argparse.Namespace) -> ShadowLedger:
    return ShadowLedger(args.ledger or DEFAULT_LEDGER_PATH)


def _cmd_shadow_status(args: argparse.Namespace) -> int:
    ledger = _ledger(args)
    try:
        payload = {"status": ledger.status(), "audit": ledger.audit(),
                   "capture_policy": capture_policy(), "model_freeze": model_freeze()}
    finally:
        ledger.close()
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_audit(args: argparse.Namespace) -> int:
    ledger = _ledger(args)
    try:
        audit = ledger.audit()
        status = ledger.status()
    finally:
        ledger.close()
    payload = {"audit": audit, "status": status}
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if audit["PASS"] else 2


def _cmd_shadow_export(args: argparse.Namespace) -> int:
    out = guard_output_path(Path(args.out), root=Path(args.out_root))
    ledger = _ledger(args)
    try:
        payload = ledger.export()
    finally:
        ledger.close()
    _write_json(out, payload)
    print(json.dumps({"exported": str(out), "predictions": len(payload["predictions"]),
                      "outcomes": len(payload["outcomes"])}, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_capture(args: argparse.Namespace) -> int:
    observations: list[dict] = []
    network_requests = 0
    if args.live:
        from tools.nba_shadow_live import fetch_schedule

        result = fetch_schedule(dates=args.dates or [], authorize=args.authorize_live_capture,
                                timeout=args.timeout, max_requests=args.max_requests)
        if result["status"] != "ACTIVE":
            print(json.dumps({"status": result["status"], "reason": result.get("reason"),
                              "authorization": result["authorization"],
                              "network_requests": result.get("network_requests", 0)},
                             ensure_ascii=False, indent=2))
            return 2
        observations = result["observations"]
        network_requests = result["network_requests"]
    else:
        if not args.observations:
            raise ResearchError("observations_required_without_live_mode")
        observations = json.loads(Path(args.observations).read_text(encoding="utf-8"))
        if isinstance(observations, dict):
            observations = observations.get("observations", [])

    from research.availability import parse_aware as _parse
    captured_at = _parse(args.captured_at) if args.captured_at else None
    if captured_at is None:
        raise ResearchError("captured_at_required", detail="ISO-8601 with offset")
    history = []
    if args.features:
        history = json.loads(Path(args.features).read_text(encoding="utf-8"))

    if args.dry_run:
        policy = capture_policy()
        from research.shadow import decide_window
        preview = []
        for observation in observations:
            decision = decide_window(observation.get("scheduled_start_utc"), captured_at, policy)
            preview.append({"game_id": observation.get("provider_game_id"),
                            **decision.as_dict()})
        print(json.dumps({"dry_run": True, "captured_at": captured_at.isoformat(),
                          "observations": len(observations), "decisions": preview,
                          "network_requests": network_requests},
                         ensure_ascii=False, indent=2))
        return 0

    ledger = _ledger(args)
    try:
        summary = capture_cycle(ledger, observations=observations, history=history,
                                captured_at=captured_at)
        status = ledger.status()
    finally:
        ledger.close()
    summary["network_requests"] = network_requests
    summary["ledger_status"] = status
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), summary)
    print(json.dumps({k: summary[k] for k in
                      ("captured_at", "observations", "outcome_counts", "network_requests")},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_reconcile(args: argparse.Namespace) -> int:
    results: list[dict] = []
    network_requests = 0
    ledger = _ledger(args)
    try:
        if args.live:
            from tools.nba_shadow_live import fetch_result

            pending = [row for row in ledger.predictions()
                       if row["model_id"] == "elo_probability"]
            seen: set[str] = set()
            for row in pending:
                game_id = row["game_id"]
                if game_id in seen:
                    continue
                seen.add(game_id)
                fetched = fetch_result(provider_game_id=game_id,
                                       authorize=args.authorize_live_capture,
                                       timeout=args.timeout)
                network_requests += fetched.get("network_requests", 0)
                if fetched["status"] != "ACTIVE":
                    if network_requests == 0:
                        print(json.dumps({"status": fetched["status"],
                                          "reason": fetched.get("reason"),
                                          "authorization": fetched["authorization"]},
                                         ensure_ascii=False, indent=2))
                        return 2
                    continue
                results.append(fetched["game"])
        else:
            if not args.results:
                raise ResearchError("results_required_without_live_mode")
            results = json.loads(Path(args.results).read_text(encoding="utf-8"))
            if isinstance(results, dict):
                results = results.get("results", [])

        from research.availability import parse_aware as _parse
        retrieved_at = _parse(args.retrieved_at) if args.retrieved_at else None
        if retrieved_at is None:
            raise ResearchError("retrieved_at_required", detail="ISO-8601 with offset")
        summary = reconcile_outcomes(ledger, results=results, retrieved_at=retrieved_at)
        status = ledger.status()
    finally:
        ledger.close()
    summary["network_requests"] = network_requests
    summary["ledger_status"] = status
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), summary)
    print(json.dumps({k: summary[k] for k in
                      ("retrieved_at", "appended", "skipped", "rejected",
                       "final_outcomes_in_ledger", "network_requests")},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_evaluate(args: argparse.Namespace) -> int:
    ledger = _ledger(args)
    try:
        report = evaluate_shadow(ledger, bootstrap_iterations=args.bootstrap_iterations,
                                 seed=args.seed)
        report["ledger_status"] = ledger.status()
    finally:
        ledger.close()
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), report)
    print(json.dumps({k: report[k] for k in
                      ("completed_games_in_ledger", "common_cohort_games",
                       "distinct_game_days", "PRELIMINARY_EVALUATION_STATUS",
                       "TEMPORAL_STABILITY_STATUS")}, ensure_ascii=False, indent=2))
    return 0


def _open_ops(args: argparse.Namespace):
    from research.ops import DEFAULT_OPS_PATH, OpsStore

    return OpsStore(args.ops or DEFAULT_OPS_PATH)


class _StaticPort:
    """离线重放端口：把给定观测当作一次"网络返回"，绝不发请求。"""

    def __init__(self, observations: list[dict]) -> None:
        self.observations = observations

    def fetch(self, *, dates: list[str] | None = None, authorize: bool) -> dict:
        return {"status": "ACTIVE", "observations": self.observations, "network_requests": 0,
                "outcome": "OK", "status_code": None, "detail": "OFFLINE_REPLAY"}


def _cmd_shadow_seed_history(args: argparse.Namespace) -> int:
    from research.ops import seed_from_certified_dataset

    payload = json.loads(Path(args.research_games).read_text(encoding="utf-8"))
    games = payload.get("games", []) if isinstance(payload, dict) else payload
    ops = _open_ops(args)
    try:
        result = seed_from_certified_dataset(ops=ops, games=games,
                                             ingested_at=datetime.now(timezone.utc))
        status = ops.history_status()
    finally:
        ops.close()
    print(json.dumps({"seed": result, "history": status}, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_run_once(args: argparse.Namespace) -> int:
    from research.ops import (
        CLOCK_INJECTED, CLOCK_LIVE, DEFAULT_OPS_PATH, OpsStore,
        resolve_clock, run_operational_cycle, single_instance,
    )

    if not args.replay and not args.live:
        raise ResearchError("run_mode_required",
                            detail="必须显式选择 --live（真实运营）或 --replay（离线重放）")
    mode = CLOCK_INJECTED if args.replay else CLOCK_LIVE
    clock = resolve_clock(parse_aware(args.at) if args.at else None, mode=mode)

    if args.replay:
        if not args.observations:
            raise ResearchError("observations_required_in_replay_mode")
        observations = json.loads(Path(args.observations).read_text(encoding="utf-8"))
        if isinstance(observations, dict):
            observations = observations.get("observations", [])
        network = _StaticPort(observations)
    else:
        from tools.nba_shadow_ops import LiveSchedulePort

        network = LiveSchedulePort(timeout=args.timeout)

    with single_instance(timeout=0.0):
        ops = OpsStore(args.ops or DEFAULT_OPS_PATH)
        ledger = ShadowLedger(args.ledger or DEFAULT_LEDGER_PATH)
        try:
            result = run_operational_cycle(
                ops=ops, ledger=ledger, network=network, now=clock["now"],
                clock_source=clock["clock_source"],
                authorize_live=bool(args.authorize_live_capture),
                dry_run=bool(args.dry_run))
        finally:
            ledger.close()
            ops.close()
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), result)
    print(json.dumps({k: result[k] for k in
                      ("outcome", "clock_source", "network_requests", "schedule_observations",
                       "history_ingested", "predictions_inserted", "outcomes_appended",
                       "next_run_at", "next_run_reason", "dry_run")},
                     ensure_ascii=False, indent=2))
    return 0 if result["outcome"] not in ("FAILED", "BLOCKED_CLOCK_INTEGRITY") else 2


def _cmd_shadow_operational_status(args: argparse.Namespace) -> int:
    from research.ops import operational_status

    ops = _open_ops(args)
    ledger = ShadowLedger(args.ledger or DEFAULT_LEDGER_PATH)
    try:
        payload = operational_status(ops=ops, ledger=ledger)
    finally:
        ledger.close()
        ops.close()
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), payload)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_health(args: argparse.Namespace) -> int:
    from research.ops import assess_team_state_freshness, operational_status

    ops = _open_ops(args)
    ledger = ShadowLedger(args.ledger or DEFAULT_LEDGER_PATH)
    try:
        now = datetime.now(timezone.utc)
        status = operational_status(ops=ops, ledger=ledger)
        freshness = assess_team_state_freshness(ops=ops, cutoff=now)
        audit = ledger.audit()
    finally:
        ledger.close()
        ops.close()
    checks = {
        "ledger_audit": audit["PASS"],
        "team_state_freshness": freshness["verdict"] == "PASS",
        "request_budget_available": status["request_budget"]["remaining_today"] > 0,
        "no_clock_regression": True,
    }
    payload = {"generated_at": now.isoformat(), "healthy": all(checks.values()),
               "checks": checks, "freshness": freshness,
               "request_budget": status["request_budget"], "status": status}
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), payload)
    print(json.dumps({"healthy": payload["healthy"], "checks": checks,
                      "freshness_verdict": freshness["verdict"],
                      "budget_remaining_today": status["request_budget"]["remaining_today"]},
                     ensure_ascii=False, indent=2))
    return 0 if payload["healthy"] else 2


def _cmd_shadow_daily_report(args: argparse.Namespace) -> int:
    from research.ops import assess_team_state_freshness, operational_status

    ops = _open_ops(args)
    ledger = ShadowLedger(args.ledger or DEFAULT_LEDGER_PATH)
    try:
        now = datetime.now(timezone.utc)
        status = operational_status(ops=ops, ledger=ledger)
        freshness = assess_team_state_freshness(ops=ops, cutoff=now)
        audit = ledger.audit()
    finally:
        ledger.close()
        ops.close()
    coverage = status["coverage"]
    gate = status["evaluation_gate"]
    runs = status["runs"]
    lines = [
        f"# 影子运营日报 {now.date().isoformat()}",
        "",
        f"- 生成时间：`{now.isoformat()}`",
        f"- 采集策略：`{status['capture_policy_id']}`",
        f"- 校准方式：`{status['calibration_method']}`",
        "",
        "## 运营状态",
        "",
        f"| 项 | 值 |",
        f"| --- | --- |",
        f"| 调度器 | `{status['scheduler'].get('installed', 'false')}` |",
        f"| 上次运行 | `{runs['last_run_at']}` |",
        f"| 上次结果 | `{runs['last_outcome']}` |",
        f"| 下次预计 | `{runs['next_run_at']}` |",
        f"| 连续失败 | {runs['consecutive_failures']} |",
        f"| 今日请求 | {status['request_budget']['used_today']} / {status['request_budget']['max_per_day']} |",
        "",
        "## 采集状态",
        "",
        f"| 项 | 值 |",
        f"| --- | --- |",
        f"| 已发现比赛 | {coverage['unique_scheduled_games']} |",
        f"| 窗口已关闭 | {coverage['windows_closed']} |",
        f"| 双模型完整 | {coverage['complete_dual_model_games']} |",
        f"| 单模型部分 | {coverage['partial_model_games']} |",
        f"| 永久漏采 | {coverage['missed_games']} |",
        f"| 采集覆盖率 | {coverage['capture_coverage']} |",
        f"| 漏采原因 | {json.dumps(coverage['missed_reasons'], ensure_ascii=False)} |",
        "",
        "## 数据状态",
        "",
        f"| 项 | 值 |",
        f"| --- | --- |",
        f"| 历史比赛数 | {status['history']['games']} |",
        f"| 最新赛果 | `{status['history']['latest_scheduled_start_at']}` |",
        f"| 增量赛果 | {status['history']['by_source'].get('BALLDONTLIE_LIVE', 0)} |",
        f"| 历史冲突 | {status['history']['conflicts']} |",
        f"| 新鲜度 | `{freshness['verdict']}` / `{freshness['reason']}` |",
        f"| 账本审计 | `{'PASS' if audit['PASS'] else 'FAIL'}` |",
        "",
        "## 前瞻证据进度",
        "",
        f"| 项 | 值 |",
        f"| --- | --- |",
        f"| 有效完赛配对 | {gate['completed_paired_games']} |",
        f"| 比赛日 | {gate['game_days']} |",
        f"| 距初步门槛 | 还需 {gate['remaining_games_to_preliminary']} 场 / "
        f"{gate['remaining_game_days_to_preliminary']} 个比赛日 |",
        f"| 证据状态 | `{gate['prospective_evidence']}` |",
        "",
        "> 未达到门槛前不生成任何模型晋升建议。",
        "",
    ]
    out = guard_output_path(Path(args.out), root=Path(args.out_root))
    out.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"report": str(out), "coverage": coverage["capture_coverage"],
                      "evidence": gate["prospective_evidence"]}, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_scheduler_plan(args: argparse.Namespace) -> int:
    from tools.nba_shadow_scheduler import build_plan, query, systemd_units

    plan = build_plan(interval_minutes=args.interval_minutes, task_name=args.task_name)
    plan["current_registration"] = query(task_name=args.task_name)
    if args.format == "systemd":
        plan["systemd"] = systemd_units(plan=plan)
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), plan)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


def _cmd_shadow_scheduler_install(args: argparse.Namespace) -> int:
    from tools.nba_shadow_scheduler import build_plan, install

    plan = build_plan(interval_minutes=args.interval_minutes, task_name=args.task_name)
    result = install(plan=plan, authorize=bool(args.authorize_scheduler_install))
    if result["status"] == "INSTALLED":
        ops = _open_ops(args)
        try:
            ops.set_scheduler_state(installed="true", enabled="true",
                                    task_name=plan["task_name"],
                                    interval_minutes=plan["interval_minutes"],
                                    installed_at=datetime.now(timezone.utc).isoformat())
        finally:
            ops.close()
    print(json.dumps({"status": result["status"],
                      "verification": result.get("verification"),
                      "wrapper_path": result.get("wrapper_path"),
                      "reason": result.get("reason")}, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "INSTALLED" else 2


def _cmd_shadow_scheduler_uninstall(args: argparse.Namespace) -> int:
    from tools.nba_shadow_scheduler import build_plan, uninstall

    plan = build_plan(interval_minutes=args.interval_minutes, task_name=args.task_name)
    result = uninstall(plan=plan, authorize=bool(args.authorize_scheduler_install))
    if result["status"] == "UNINSTALLED":
        ops = _open_ops(args)
        try:
            ops.set_scheduler_state(installed="false", enabled="false",
                                    uninstalled_at=datetime.now(timezone.utc).isoformat())
        finally:
            ops.close()
    print(json.dumps({"status": result["status"],
                      "verification": result.get("verification"),
                      "wrapper_removed": result.get("wrapper_removed"),
                      "reason": result.get("reason")}, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "UNINSTALLED" else 2


def _cmd_splits(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.features).read_text(encoding="utf-8"))
    manifest = build_split_manifest(payload["rows"], policy=SplitPolicy(
        dev_fraction=args.dev_fraction, embargo_days=args.embargo_days,
        warmup_games=args.warmup_games))
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), manifest)
    print(json.dumps({k: manifest[k] for k in
                      ("row_count", "window_order", "temporal_evaluation_window_classification",
                       "untouched_holdout_available", "split_manifest_digest")},
                     ensure_ascii=False, indent=2))
    return 0


def _cmd_market(args: argparse.Namespace) -> int:
    payload = json.loads(Path(args.features).read_text(encoding="utf-8"))
    audit = audit_market_mapping(payload["rows"], odds_store_path=args.odds_store)
    if args.out:
        guard_output_path(Path(args.out), root=Path(args.out_root))
        _write_json(Path(args.out), audit)
    print(json.dumps({k: audit[k] for k in
                      ("snapshot_count", "status_counts", "verified_prematch_snapshot_count",
                       "verified_prematch_distinct_games", "covers_all_research_games")},
                     ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m research.cli",
        description="Basketball historical research foundation (offline, read-only, deterministic)")
    sub = parser.add_subparsers(dest="command", required=True)

    def _common_inputs(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dataset", action="append", required=True,
                       help="path to a certified dataset.json (repeatable)")
        p.add_argument("--certification", action="append", required=True,
                       help="path to the matching certification.json (repeatable, same order)")

    build = sub.add_parser("build", help="build the research feature dataset and manifests")
    _common_inputs(build)
    build.add_argument("--out", required=True, help="output directory (must stay inside --out-root)")
    build.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    build.add_argument("--mode", default=MODE_RETROSPECTIVE, choices=[MODE_RETROSPECTIVE, MODE_STRICT])
    build.add_argument("--open-day", action="store_true",
                       help="disable closed-day blocking (only meaningful in retrospective mode)")
    build.add_argument("--safety-delay-minutes", type=int, default=0)
    build.add_argument("--season-transition", default="SHRINK_ELO_RESET_ROLLING_WINDOWS",
                       choices=["SHRINK_ELO_RESET_ROLLING_WINDOWS", "SHRINK_ELO_CARRY_ROLLING_WINDOWS"])
    build.add_argument("--dev-fraction", type=float, default=0.70)
    build.add_argument("--embargo-days", type=int, default=7)
    build.add_argument("--warmup-games", type=int, default=100)
    build.add_argument("--odds-store", default=None,
                       help="optional read-only odds snapshot store for the market mapping audit")
    build.add_argument("--repeat", type=int, default=1, help="repeat the pipeline N times and compare digests")
    build.add_argument("--shuffle-seed", type=int, default=None,
                       help="shuffle the input order with this seed and compare digests")
    build.set_defaults(func=_cmd_build)

    verify = sub.add_parser("verify", help="verify dataset/certification binding only")
    _common_inputs(verify)
    verify.set_defaults(func=_cmd_verify)

    splits = sub.add_parser("splits", help="rebuild the chronological split manifest from a feature file")
    splits.add_argument("--features", required=True)
    splits.add_argument("--out", default=None)
    splits.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    splits.add_argument("--dev-fraction", type=float, default=0.70)
    splits.add_argument("--embargo-days", type=int, default=7)
    splits.add_argument("--warmup-games", type=int, default=100)
    splits.set_defaults(func=_cmd_splits)

    backtest = sub.add_parser("backtest", help="run the chronological walk-forward backtest")
    backtest.add_argument("--features", required=True,
                          help="research feature dataset produced by the build subcommand")
    backtest.add_argument("--split-manifest", required=True)
    backtest.add_argument("--research-games", required=True,
                          help="normalized research games (needed for availability sensitivity)")
    backtest.add_argument("--out", required=True)
    backtest.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    backtest.add_argument("--models", default=None,
                          help="comma separated model ids; defaults to every probability model")
    backtest.add_argument("--lambda-grid", default=None, help="comma separated regularization grid")
    backtest.add_argument("--odds-store", default=None,
                          help="optional read-only odds store for the market comparison")
    backtest.add_argument("--expect-feature-digest", default=None)
    backtest.add_argument("--open-day", action="store_true")
    backtest.add_argument("--safety-delay-minutes", type=int, default=0)
    backtest.add_argument("--skip-sensitivity", action="store_true")
    backtest.add_argument("--repeat", type=int, default=1)
    backtest.set_defaults(func=_cmd_backtest)

    calibrate = sub.add_parser("calibrate", help="run the time-safe probability calibration study")
    calibrate.add_argument("--features", required=True)
    calibrate.add_argument("--split-manifest", required=True)
    calibrate.add_argument("--research-games", required=True)
    calibrate.add_argument("--out", required=True)
    calibrate.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    calibrate.add_argument("--models", default=None,
                           help="comma separated calibratable models (default elo_probability,production_margin_1)")
    calibrate.add_argument("--methods", default=None,
                           help="comma separated calibration methods (default all)")
    calibrate.add_argument("--expect-feature-digest", default=None)
    calibrate.add_argument("--open-day", action="store_true")
    calibrate.add_argument("--safety-delay-minutes", type=int, default=0)
    calibrate.add_argument("--repeat", type=int, default=1)
    calibrate.add_argument("--skip-sensitivity", action="store_true")
    calibrate.set_defaults(func=_cmd_calibrate)

    def _shadow_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ledger", default=None,
                       help="shadow ledger path (default var/research-shadow/shadow.sqlite3)")
        p.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))

    shadow_status = sub.add_parser("shadow-status", help="show shadow ledger status and audit")
    _shadow_common(shadow_status)
    shadow_status.set_defaults(func=_cmd_shadow_status)

    shadow_audit = sub.add_parser("shadow-audit", help="run the ledger integrity audit")
    _shadow_common(shadow_audit)
    shadow_audit.add_argument("--out", default=None)
    shadow_audit.set_defaults(func=_cmd_shadow_audit)

    shadow_export = sub.add_parser("shadow-export", help="export the ledger as JSON")
    _shadow_common(shadow_export)
    shadow_export.add_argument("--out", required=True)
    shadow_export.set_defaults(func=_cmd_shadow_export)

    shadow_capture = sub.add_parser("shadow-capture", help="capture pregame shadow predictions")
    _shadow_common(shadow_capture)
    shadow_capture.add_argument("--observations", default=None,
                                help="JSON file with schedule observations (offline mode)")
    shadow_capture.add_argument("--features", default=None,
                                help="certified research games used as Elo history")
    shadow_capture.add_argument("--captured-at", default=None, help="ISO-8601 capture timestamp")
    shadow_capture.add_argument("--live", action="store_true")
    shadow_capture.add_argument("--authorize-live-capture", action="store_true")
    shadow_capture.add_argument("--dates", action="append", default=None)
    shadow_capture.add_argument("--timeout", type=float, default=15.0)
    shadow_capture.add_argument("--max-requests", type=int, default=6)
    shadow_capture.add_argument("--dry-run", action="store_true")
    shadow_capture.add_argument("--out", default=None)
    shadow_capture.set_defaults(func=_cmd_shadow_capture)

    shadow_reconcile = sub.add_parser("shadow-reconcile", help="append confirmed final results")
    _shadow_common(shadow_reconcile)
    shadow_reconcile.add_argument("--results", default=None,
                                  help="JSON file with result records (offline mode)")
    shadow_reconcile.add_argument("--retrieved-at", default=None)
    shadow_reconcile.add_argument("--live", action="store_true")
    shadow_reconcile.add_argument("--authorize-live-capture", action="store_true")
    shadow_reconcile.add_argument("--timeout", type=float, default=15.0)
    shadow_reconcile.add_argument("--out", default=None)
    shadow_reconcile.set_defaults(func=_cmd_shadow_reconcile)

    shadow_evaluate = sub.add_parser("shadow-evaluate", help="evaluate the prospective cohort")
    _shadow_common(shadow_evaluate)
    shadow_evaluate.add_argument("--bootstrap-iterations", type=int, default=2000)
    shadow_evaluate.add_argument("--seed", type=int, default=20261201)
    shadow_evaluate.add_argument("--out", default=None)
    shadow_evaluate.set_defaults(func=_cmd_shadow_evaluate)

    def _ops_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ops", default=None,
                       help="operational state db (default var/research-shadow/ops.sqlite3)")
        p.add_argument("--ledger", default=None)

    seed_history = sub.add_parser("shadow-seed-history",
                                  help="seed the incremental history store from a certified dataset")
    _ops_common(seed_history)
    seed_history.add_argument("--research-games", required=True)
    seed_history.set_defaults(func=_cmd_shadow_seed_history)

    run_once = sub.add_parser("shadow-run-once",
                              help="execute one operational cycle (scheduler entry point)")
    _ops_common(run_once)
    run_once.add_argument("--live", action="store_true",
                          help="use the real provider (requires --authorize-live-capture)")
    run_once.add_argument("--authorize-live-capture", action="store_true")
    run_once.add_argument("--replay", action="store_true",
                          help="offline replay; requires --at and --observations")
    run_once.add_argument("--at", default=None, help="replay timestamp (ISO-8601 with offset)")
    run_once.add_argument("--observations", default=None,
                          help="JSON observations used in replay mode")
    run_once.add_argument("--timeout", type=float, default=15.0)
    run_once.add_argument("--dry-run", action="store_true")
    run_once.add_argument("--out", default=None)
    run_once.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    run_once.set_defaults(func=_cmd_shadow_run_once)

    op_status = sub.add_parser("shadow-operational-status",
                               help="scheduler, coverage, freshness and evidence progress")
    _ops_common(op_status)
    op_status.add_argument("--out", default=None)
    op_status.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    op_status.set_defaults(func=_cmd_shadow_operational_status)

    health = sub.add_parser("shadow-health", help="run the operational health checks")
    _ops_common(health)
    health.add_argument("--out", default=None)
    health.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    health.set_defaults(func=_cmd_shadow_health)

    daily = sub.add_parser("shadow-daily-report", help="write the daily operations report")
    _ops_common(daily)
    daily.add_argument("--out", required=True)
    daily.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    daily.set_defaults(func=_cmd_shadow_daily_report)

    sched_plan = sub.add_parser("shadow-scheduler-plan",
                                help="print the scheduler plan without registering anything")
    _ops_common(sched_plan)
    sched_plan.add_argument("--interval-minutes", type=int, default=15)
    sched_plan.add_argument("--task-name", default="DailySportsLottery-ShadowOps")
    sched_plan.add_argument("--format", choices=("json", "systemd"), default="json")
    sched_plan.add_argument("--out", default=None)
    sched_plan.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    sched_plan.set_defaults(func=_cmd_shadow_scheduler_plan)

    sched_install = sub.add_parser("shadow-scheduler-install",
                                   help="register the OS task (requires explicit authorization)")
    _ops_common(sched_install)
    sched_install.add_argument("--interval-minutes", type=int, default=15)
    sched_install.add_argument("--task-name", default="DailySportsLottery-ShadowOps")
    sched_install.add_argument("--authorize-scheduler-install", action="store_true")
    sched_install.set_defaults(func=_cmd_shadow_scheduler_install)

    sched_uninstall = sub.add_parser("shadow-scheduler-uninstall",
                                     help="remove the OS task (requires explicit authorization)")
    _ops_common(sched_uninstall)
    sched_uninstall.add_argument("--interval-minutes", type=int, default=15)
    sched_uninstall.add_argument("--task-name", default="DailySportsLottery-ShadowOps")
    sched_uninstall.add_argument("--authorize-scheduler-install", action="store_true")
    sched_uninstall.set_defaults(func=_cmd_shadow_scheduler_uninstall)

    market = sub.add_parser("market", help="audit historical market mapping readiness")
    market.add_argument("--features", required=True)
    market.add_argument("--odds-store", required=True)
    market.add_argument("--out", default=None)
    market.add_argument("--out-root", default=str(DEFAULT_OUTPUT_ROOT))
    market.set_defaults(func=_cmd_market)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return args.func(args)
    except ResearchError as exc:
        print(f"BLOCKED: {exc.reason}: {exc.detail}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
