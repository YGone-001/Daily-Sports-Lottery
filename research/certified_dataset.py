"""Certified NBA research dataset adapter.

把「已认证的数据集文件 + 认证文件」变成可核验的研究输入。

为什么需要绑定
--------------
认证文件里嵌入了认证时使用的完整数据集（``certification["dataset"]``），
但**没有**记录数据集文件的 SHA-256。因此「这个 dataset.json 就是被认证的那一份」
不能靠文件名或目录约定假定，必须重算：

    games_digest(dataset.json["games"])  ==  games_digest(certification["dataset"]["games"])

逐场规范化内容摘要比对是内容级绑定，比文件哈希更强（文件可以重新缩进而内容不变，
内容摘要不会）。文件 SHA-256 仍然单独记录，用于证据追溯。

失败即拒绝
----------
任何一项校验不通过都抛 ``ResearchError``，不做静默修补、不做择优删除、
不改写输入文件。认证文件本身永远只读。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from research import canonical_digest, sha256_file
from research.availability import parse_aware
from research.errors import ResearchError
from utils.nba_schedule import NBA_FRANCHISE_MAPPINGS

ALL_NBA_CODES = frozenset(entry.canonical_code for entry in NBA_FRANCHISE_MAPPINGS)

#: The certified dataset field ``nba_home_team_id`` actually carries the BALLDONTLIE team id
#: (``utils.nba_history.parse_historical_games`` writes ``str(raw["home_team"]["id"])``).
#: Validation therefore maps through the balldontlie ids rather than the NBA official ids.
BDL_ID_TO_CODE = {entry.balldontlie_team_id: entry.canonical_code
                  for entry in NBA_FRANCHISE_MAPPINGS if entry.balldontlie_team_id}
PROVIDER_TEAM_ID_NAMESPACE = "balldontlie"

#: 允许进入研究主数据集的竞赛类型（只有真正计入常规赛战绩的两类）。
RESEARCH_REGULAR_COMPETITIONS = frozenset({"NORMAL_REGULAR", "NBA_CUP_REGULAR"})

CERT_VERIFIED = "VERIFIED"

#: 规范化研究记录字段顺序（写入产物时保持稳定，便于人工比对）。
RESEARCH_GAME_FIELDS = (
    "provider",
    "provider_game_id",
    "season",
    "season_label",
    "competition_type",
    "regular_season_eligible",
    "home_team_id",
    "away_team_id",
    "provider_team_id_namespace",
    "home_team_code",
    "away_team_code",
    "home_team_name",
    "away_team_name",
    "scheduled_start_utc",
    "actual_start_utc",
    "actual_end_utc",
    "source_observed_at",
    "status_state",
    "home_final_score",
    "away_final_score",
    "overtime_periods",
    "period",
    "game_date",
    "beijing_date",
    "ist_stage",
    "source_reference",
    "source_content_digest",
    "dataset_digest",
    "certification_digest",
)


@dataclass(frozen=True)
class DatasetBinding:
    """一个已核验的数据集输入。"""

    dataset_path: str
    certification_path: str
    dataset_file_sha256: str
    certification_file_sha256: str
    games_digest: str
    certification_games_digest: str
    season: int
    season_label: str | None
    cutoff_utc: str | None
    regular_season_count: int
    plan_sha256: str | None
    certification_verdict: str
    raw_games: tuple[dict, ...]
    excluded_competitions: tuple[dict, ...]

    def as_dict(self) -> dict:
        return {
            "dataset_path": self.dataset_path,
            "certification_path": self.certification_path,
            "dataset_file_sha256": self.dataset_file_sha256,
            "certification_file_sha256": self.certification_file_sha256,
            "games_digest": self.games_digest,
            "certification_games_digest": self.certification_games_digest,
            "binding_rule": "per-game canonical content digest equality between dataset file and certification payload",
            "binding_verified": self.games_digest == self.certification_games_digest,
            "season": self.season,
            "season_label": self.season_label,
            "cutoff_utc": self.cutoff_utc,
            "regular_season_count": self.regular_season_count,
            "excluded_competition_count": len(self.excluded_competitions),
            "plan_sha256": self.plan_sha256,
            "certification_verdict": self.certification_verdict,
            "dataset_file_hash_embedded_in_certification": False,
            "binding_basis_note": (
                "the certification artifact records no dataset file hash; binding is therefore "
                "recomputed from game content instead of assumed from path conventions"
            ),
        }


def _read_json(path: Path) -> Any:
    if not path.is_file():
        raise ResearchError("dataset_path_not_found", detail=str(path))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # noqa: BLE001
        raise ResearchError("dataset_not_readable", detail=f"{path} ({exc})") from exc


def _games_digest(games: Iterable[dict]) -> str:
    ordered = sorted(games, key=lambda g: str(g.get("provider_game_id") or ""))
    return canonical_digest([canonical_digest(g) for g in ordered])


def _require(condition: bool, reason: str, *, detail: str = "") -> None:
    if not condition:
        raise ResearchError(reason, detail=detail)


def load_certified_dataset(
    dataset_path: str | Path,
    certification_path: str | Path,
    *,
    expected_dataset_sha256: str | None = None,
    expected_season: int | None = None,
) -> DatasetBinding:
    """载入并核验一个「数据集 + 认证」对。任何不符即拒绝。"""
    dataset_file = Path(dataset_path)
    certification_file = Path(certification_path)

    dataset = _read_json(dataset_file)
    certification = _read_json(certification_file)
    _require(isinstance(dataset, dict), "dataset_not_an_object", detail=str(dataset_file))
    _require(isinstance(certification, dict), "certification_not_an_object",
             detail=str(certification_file))

    dataset_sha = sha256_file(dataset_file)
    certification_sha = sha256_file(certification_file)
    if expected_dataset_sha256 is not None:
        _require(dataset_sha == expected_dataset_sha256, "dataset_sha256_mismatch",
                 detail=f"expected {expected_dataset_sha256}, got {dataset_sha}")

    # ---- 认证状态与适用范围 ------------------------------------------------
    verdict = certification.get("CURRENT_SEASON_WINDOW_COMPLETE")
    _require(verdict == CERT_VERIFIED, "certification_not_verified", detail=str(verdict))
    _require(certification.get("window_complete") is True, "certification_window_incomplete")
    _require(list(certification.get("reasons") or []) == [], "certification_has_reasons",
             detail=str(certification.get("reasons")))
    _require(isinstance(certification.get("plan_sha256"), str) and certification["plan_sha256"],
             "certification_plan_digest_missing")
    cert_season = certification.get("season")
    _require(isinstance(cert_season, int), "certification_season_missing")
    if expected_season is not None:
        _require(cert_season == expected_season, "season_mismatch",
                 detail=f"expected {expected_season}, certification says {cert_season}")

    certified_dataset = certification.get("dataset")
    _require(isinstance(certified_dataset, dict), "certification_dataset_payload_missing")

    # ---- 内容绑定 ----------------------------------------------------------
    file_games = dataset.get("games")
    cert_games = certified_dataset.get("games")
    _require(isinstance(file_games, list) and file_games, "dataset_games_missing")
    _require(isinstance(cert_games, list) and cert_games, "certification_games_missing")
    games_digest = _games_digest(file_games)
    cert_games_digest = _games_digest(cert_games)
    _require(games_digest == cert_games_digest, "certification_dataset_binding_failed",
             detail=f"{games_digest} != {cert_games_digest}")

    # ---- 数据集自洽 --------------------------------------------------------
    _require(dataset.get("regular_season_only") is True, "dataset_not_regular_season_only")
    _require(dataset.get("production_store_write") is False, "dataset_claims_production_write")
    declared = dataset.get("regular_season_count")
    _require(declared == len(file_games), "dataset_regular_season_count_mismatch",
             detail=f"declared {declared}, actual {len(file_games)}")
    _require(dataset.get("conflicting_game_ids") in (None, [], ()), "dataset_reports_conflicts",
             detail=str(dataset.get("conflicting_game_ids")))

    cutoff_raw = dataset.get("cutoff_utc") or certification.get("historical_cutoff")
    cutoff = parse_aware(cutoff_raw)
    _require(cutoff is not None, "dataset_cutoff_unparseable", detail=str(cutoff_raw))

    return DatasetBinding(
        dataset_path=str(dataset_file),
        certification_path=str(certification_file),
        dataset_file_sha256=dataset_sha,
        certification_file_sha256=certification_sha,
        games_digest=games_digest,
        certification_games_digest=cert_games_digest,
        season=cert_season,
        season_label=certification.get("season_label") or dataset.get("season_labels", {}).get(str(cert_season)),
        cutoff_utc=cutoff_raw,
        regular_season_count=len(file_games),
        plan_sha256=certification.get("plan_sha256"),
        certification_verdict=verdict,
        raw_games=tuple(file_games),
        excluded_competitions=tuple(dataset.get("excluded_competitions") or ()),
    )


def validate_games(
    games: Iterable[dict],
    *,
    binding: DatasetBinding,
    label: str = "",
) -> list[str]:
    """逐场校验并返回问题清单；清单非空即视为数据集不可用。

    这里返回清单而不是直接抛异常，是为了让调用方能把全部问题一次性写进报告；
    ``normalize_research_games`` 会在清单非空时抛 ``ResearchError``。
    """
    problems: list[str] = []
    seen: dict[str, str] = {}
    cutoff = parse_aware(binding.cutoff_utc)
    for game in games:
        gid = str(game.get("provider_game_id") or "")
        prefix = f"{label}{gid}"
        if not gid:
            problems.append(f"{prefix}:MISSING_GAME_ID")
            continue
        digest = canonical_digest(game)
        if gid in seen:
            problems.append(f"{prefix}:DUPLICATE_GAME_ID")
            continue
        seen[gid] = digest

        if game.get("season") != binding.season:
            problems.append(f"{prefix}:UNEXPECTED_SEASON")
        if game.get("competition_type") not in RESEARCH_REGULAR_COMPETITIONS:
            problems.append(f"{prefix}:NON_REGULAR_COMPETITION")
        if game.get("regular_season_eligible") is not True:
            problems.append(f"{prefix}:NOT_REGULAR_ELIGIBLE")
        if str(game.get("game_status") or "").strip().lower() != "final":
            problems.append(f"{prefix}:NOT_FINAL")

        home, away = game.get("home_code"), game.get("away_code")
        if home not in ALL_NBA_CODES or away not in ALL_NBA_CODES:
            problems.append(f"{prefix}:UNKNOWN_TEAM_CODE")
        if home == away:
            problems.append(f"{prefix}:SAME_TEAM_BOTH_SIDES")

        home_id, away_id = game.get("nba_home_team_id"), game.get("nba_away_team_id")
        if not home_id or not away_id or home_id == away_id:
            problems.append(f"{prefix}:INVALID_TEAM_DIRECTION")
        else:
            # NOTE: the upstream parser stores the BALLDONTLIE team id in a field named
            # ``nba_*_team_id``.  We validate against the balldontlie mapping, which is what the
            # value actually is, instead of silently trusting the misleading field name.
            if BDL_ID_TO_CODE.get(str(home_id)) != home or BDL_ID_TO_CODE.get(str(away_id)) != away:
                problems.append(f"{prefix}:TEAM_CODE_ID_MISMATCH")

        hs, as_ = game.get("home_final_score"), game.get("away_final_score")
        if type(hs) is not int or type(as_) is not int or hs < 0 or as_ < 0:
            problems.append(f"{prefix}:INVALID_SCORE")
        elif hs == as_:
            problems.append(f"{prefix}:TIED_SCORE")

        kickoff = parse_aware(game.get("scheduled_start_utc"))
        if kickoff is None:
            problems.append(f"{prefix}:INVALID_SCHEDULED_START")
        elif cutoff is not None and kickoff >= cutoff:
            problems.append(f"{prefix}:AFTER_CUTOFF")

        if not game.get("source_reference"):
            problems.append(f"{prefix}:MISSING_SOURCE_REFERENCE")
        if not game.get("source_content_digest"):
            problems.append(f"{prefix}:MISSING_SOURCE_CONTENT_DIGEST")
        observed = parse_aware(game.get("source_observed_at"))
        if observed is None:
            problems.append(f"{prefix}:MISSING_SOURCE_OBSERVED_AT")
    return problems


def normalize_research_games(
    games: Iterable[dict],
    *,
    binding: DatasetBinding,
    label: str = "",
) -> list[dict]:
    """把数据集记录转成规范化研究记录（字段顺序固定，缺失时间显式保留 None）。

    ``actual_start_utc`` / ``actual_end_utc`` 在本数据源中**不存在**，恒为 ``None``，
    绝不从计划开赛时刻推算后冒充真实时间。
    """
    games = list(games)
    problems = validate_games(games, binding=binding, label=label)
    if problems:
        raise ResearchError("research_dataset_invalid", detail=";".join(problems[:20]))

    dataset_digest = binding.games_digest
    certification_digest = binding.certification_file_sha256
    records = []
    for game in sorted(games, key=lambda g: (g["scheduled_start_utc"], g["provider_game_id"])):
        record = {
            "provider": game.get("provider"),
            "provider_game_id": str(game["provider_game_id"]),
            "season": game.get("season"),
            "season_label": game.get("season_label"),
            "competition_type": game.get("competition_type"),
            "regular_season_eligible": bool(game.get("regular_season_eligible")),
            "home_team_id": str(game.get("nba_home_team_id")),
            "away_team_id": str(game.get("nba_away_team_id")),
            "provider_team_id_namespace": PROVIDER_TEAM_ID_NAMESPACE,
            "home_team_code": game.get("home_code"),
            "away_team_code": game.get("away_code"),
            "home_team_name": game.get("home_team_name"),
            "away_team_name": game.get("away_team_name"),
            "scheduled_start_utc": game.get("scheduled_start_utc"),
            "actual_start_utc": None,
            "actual_end_utc": None,
            "source_observed_at": game.get("source_observed_at"),
            "status_state": str(game.get("game_status") or "").strip().lower(),
            "home_final_score": game.get("home_final_score"),
            "away_final_score": game.get("away_final_score"),
            "overtime_periods": game.get("overtime_periods"),
            "period": game.get("period"),
            "game_date": game.get("game_date"),
            "beijing_date": game.get("beijing_date"),
            "ist_stage": game.get("ist_stage"),
            "source_reference": game.get("source_reference"),
            "source_content_digest": game.get("source_content_digest"),
            "dataset_digest": dataset_digest,
            "certification_digest": certification_digest,
        }
        records.append({key: record[key] for key in RESEARCH_GAME_FIELDS})
    return records


def build_research_dataset(
    bindings: Iterable[DatasetBinding],
    *,
    expected_total: int | None = None,
    expected_seasons: int | None = None,
    expected_teams: int | None = None,
) -> dict:
    """合并多个已核验数据集，产出研究输入 manifest 与规范化记录。

    跨赛季 ID 重叠、赛季数不符、球队数不符、总量不符一律拒绝。
    """
    bindings = list(bindings)
    if not bindings:
        raise ResearchError("no_dataset_inputs")

    records: list[dict] = []
    per_dataset = []
    for binding in bindings:
        normalized = normalize_research_games(binding.raw_games, binding=binding,
                                              label=f"{binding.season}:")
        per_dataset.append({**binding.as_dict(), "normalized_game_count": len(normalized)})
        records.extend(normalized)

    ids = [record["provider_game_id"] for record in records]
    duplicates = sorted({gid for gid in ids if ids.count(gid) > 1})
    _require(not duplicates, "duplicate_provider_game_id_across_datasets", detail=",".join(duplicates[:20]))

    seasons = sorted({record["season"] for record in records})
    teams = sorted({record["home_team_code"] for record in records}
                   | {record["away_team_code"] for record in records})
    _require(not (set(seasons) - {b.season for b in bindings}), "unexpected_season")

    if expected_total is not None:
        _require(len(records) == expected_total, "research_game_count_mismatch",
                 detail=f"expected {expected_total}, got {len(records)}")
    if expected_seasons is not None:
        _require(len(seasons) == expected_seasons, "research_season_count_mismatch",
                 detail=f"expected {expected_seasons}, got {len(seasons)}")
    if expected_teams is not None:
        _require(len(teams) == expected_teams, "research_team_count_mismatch",
                 detail=f"expected {expected_teams}, got {len(teams)}")

    records.sort(key=lambda r: (r["scheduled_start_utc"], r["provider_game_id"]))
    digest = canonical_digest(records)
    manifest = {
        "dataset_kind": "NBA_CERTIFIED_REGULAR_SEASON_RESEARCH_INPUT",
        "schema_version": "basketball-research-input-1",
        "inputs": per_dataset,
        "game_count": len(records),
        "unique_provider_game_id_count": len(set(ids)),
        "season_count": len(seasons),
        "seasons": seasons,
        "season_labels": sorted({r["season_label"] for r in records}),
        "team_count": len(teams),
        "teams": teams,
        "cross_season_overlap": [],
        "competition_breakdown": _count(records, "competition_type"),
        "games_per_season": _count(records, "season"),
        "date_range_by_season": {
            str(season): {
                "min": min(r["game_date"] for r in records if r["season"] == season),
                "max": max(r["game_date"] for r in records if r["season"] == season),
            }
            for season in seasons
        },
        "non_final_games": 0,
        "non_regular_games": 0,
        "tied_games": 0,
        "conflicting_games": 0,
        "production_store_write": False,
        "research_games_digest": digest,
    }
    return {"manifest": manifest, "games": records}


def _count(records: Iterable[dict], key: str) -> dict:
    counts: dict[str, int] = {}
    for record in records:
        value = str(record.get(key))
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))
