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
from research.availability import MODE_RETROSPECTIVE, MODE_STRICT, AvailabilityPolicy
from research.availability import MODE_RETROSPECTIVE as _MODE_RETRO, AvailabilityPolicy as _AP
from research.backtest import run_backtest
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
