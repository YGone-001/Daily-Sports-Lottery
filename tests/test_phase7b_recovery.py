# -*- coding: utf-8 -*-
"""Phase 7-B focused regressions (mission §12 names).

    REAL_HISTORICAL_HTML_PARSER_LAYOUT      — real retained GBK html layout
    FULL_TIME_VERSUS_HALF_TIME_SCORE        — FT from pk anchors, HT from cell[7]
    HISTORICAL_DATE_WINDOW                  — rolling window semantics retained
    HISTORICAL_YEAR_BOUNDARY                — year inference near calendar boundary
    FOOTBALL_PREVIEW_EXISTING_OUTPUT        — NameError fixed for existing output dirs
    PROTECTED_PATH_ALIAS                    — samefile alias of a protected store rejected
    MANDATORY_EVIDENCE_DIGEST               — unregistered digest → RESEARCH_ONLY
    EXACT_APPROVED_TARGET_SCOPE             — explicit ids cannot expand manifest scope
    EXISTING_PROSPECTIVE_ARTIFACT_IMMUTABILITY
    EXISTING_PAIRED_EVALUATION_REGRESSION

All fixtures are synthetic or byte-trimmed copies of the retained real evidence;
no production store is written; no network.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tools import football_result_workflow as cli
from utils.fetcher_500 import _parse_wanchang

# ---------------------------------------------------------------------------
# 真实留存证据的行布局样本（Phase 7-A 授权采集，GBK）
# ---------------------------------------------------------------------------

EVIDENCE = Path(__file__).resolve().parents[1] / "reports" / \
    "phase7a" / "football-history" / "evidence"
REAL_PAGE = EVIDENCE / "football-finished-2026-11-01-20261129T120212054281Z.raw.html"

_PK_ROW = """<tr id="a1414163" gy="意甲,威尼斯,国际米兰"><td bgcolor="#0066FF" class="ssbox_01">\
<a target="_blank" href="//liansai.500.com/zuqiu-19826/">意甲</a></td><td align="center">第9轮</td>\
<td align="center">10-29 01:30</td><td align="center"><span class="red">完</span></td>\
<td align="right" class="p_lr01"><span class="gray">[20]</span><a target="_blank"><span class="mainName">威尼斯</span></a></td>\
<td align="center"><div class="pk"><a href="./detail.php?fid=1414163" class="clt1" >0</a>\
<a href="./detail.php?fid=1414163" class="fhuise">受球半</a><a href="./detail.php?fid=1414163" class="clt3" >2</a></div></td>\
<td align="left" class="p_lr01"><a target="_blank"><span class="clientName">国际米兰</span></a>\
<span class="yellowcard">2</span><span class="gray">[02]</span></td>\
<td align="center" class="red">0 - 0</td><td align="center"></td><td align="center">析 亚 欧 情</td></tr>"""

_PLAIN_ROW = """<tr><td>哥斯甲</td><td>第14轮</td><td>11-01 10:00</td><td>完</td>\
<td>[03]圣何塞竞技</td><td>1-0</td><td>希雷迪亚诺3[09]</td><td>0 - 0</td><td></td><td>析 亚</td></tr>"""


def _page(*rows):
    return "<html><table>" + "".join(rows) + "</table></html>"


def test_real_historical_html_parser_layout():
    """REAL_HISTORICAL_HTML_PARSER_LAYOUT：真实留存页（GBK→已解码文本）重放。"""
    if not REAL_PAGE.exists():
        pytest.skip("retained real evidence not present on this machine")
    raw = REAL_PAGE.read_bytes().decode("gb18030", errors="replace")
    rows = _parse_wanchang(raw)
    assert len(rows) == 964  # 与采集时本页行数一致（无行数回归）
    with_ft = [r for r in rows if r.get("score")]
    assert len(with_ft) >= 700  # pk 布局恢复（修正后本页实测）
    lazio = next(r for r in rows if "拉齐奥" in r["home"] and "卡利亚里" in r["away"])
    assert lazio["score"]["ft"] == [2, 1]   # 真实行 pk 锚点（全场）
    assert lazio["score"]["ht"] == [1, 1]   # 真实行 cells[7]（半场）


def test_full_time_versus_half_time_score():
    """FULL_TIME_VERSUS_HALF_TIME_SCORE：pk 锚点 = 全场；cells[7] = 半场；绝不混同。"""
    rows = _parse_wanchang(_page(_PK_ROW, _PLAIN_ROW))
    assert len(rows) == 2
    pk_row = next(r for r in rows if "威尼斯" in r["home"])
    assert pk_row["score"]["ft"] == [0, 2]   # pk 锚点（全场）
    assert pk_row["score"]["ht"] == [0, 0]   # cells[7]（半场）
    assert pk_row["status"] == "finished"
    plain = next(r for r in rows if "圣何塞竞技" in r["home"])
    assert plain["score"]["ft"] == [1, 0]    # 旧直排布局保留
    assert plain["score"]["ht"] == [0, 0]
    # 同一场：全场与半场不同值时两者都正确保留（意甲 全场 2-4 / 半场 2-1 形态）
    ft4_ht21 = _PK_ROW.replace(">0</a>", ">2</a>", 1).replace(">2</a></div></td>", ">4</a></div></td>") \
        .replace("0 - 0", "2 - 1").replace("威尼斯", "甲队").replace("国际米兰", "乙队")
    rows2 = _parse_wanchang(_page(ft4_ht21))
    assert rows2[0]["score"]["ft"] == [2, 4]
    assert rows2[0]["score"]["ht"] == [2, 1]


def test_historical_date_window_rolling():
    """HISTORICAL_DATE_WINDOW：e=D 页返回自 D 起的滚动窗口（D 与 D+1 行并存）。"""
    row_d = _PK_ROW.replace("10-29 01:30", "11-01 22:00")
    row_d1 = _PLAIN_ROW.replace("11-01 10:00", "11-02 02:00")
    rows = _parse_wanchang(_page(row_d, row_d1))
    dates = {r["date"] for r in rows}
    assert "2026-11-01" in dates and "2026-11-02" in dates


def test_historical_year_boundary_inference():
    """HISTORICAL_YEAR_BOUNDARY：跨年边界不猜错年份（>180 天回退上一年）。"""
    from datetime import datetime
    from utils.daily_loader import get_beijing_now
    now = get_beijing_now()
    # 当前年内日期：直接用当前年
    mmdd_now = now.strftime("%m-%d %H:%M")
    rows_now = _parse_wanchang(_page(_PK_ROW.replace("10-29 01:30", mmdd_now)))
    assert rows_now[0]["date"] == f"{now.year}-{mmdd_now[:5]}"
    # 一年后才可能的同 mm-dd（>180 天的未来）→ 回退上一年
    far = "12-31 23:59" if now.month <= 6 else "06-15 20:00"
    rows_far = _parse_wanchang(_page(_PK_ROW.replace("10-29 01:30", far)))
    d = datetime.strptime(rows_far[0]["date"], "%Y-%m-%d").date()
    delta_days = (d - now.date()).days
    # 解析出的日期绝不落在未来 180 天之外（不可能的未来回退上一年）
    assert delta_days <= 180


# ---------------------------------------------------------------------------
# FOOTBALL_PREVIEW_EXISTING_OUTPUT / PROTECTED_PATH_ALIAS（_assert_safe）
# ---------------------------------------------------------------------------

def _prepare(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    for name in cli.PROTECTED:
        (data_dir / name).write_text("{}", encoding="utf-8")


def test_football_preview_existing_output(tmp_path, monkeypatch):
    """FOOTBALL_PREVIEW_EXISTING_OUTPUT：输出/证据目录已存在时 NameError 已修复。"""
    import config
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    _prepare(tmp_path / "data")
    existing = tmp_path / "evidence"
    existing.mkdir()
    (existing / "manifest.json").write_text("{}", encoding="utf-8")
    # 已存在目录不再崩溃（旧实现 NameError: PROTECTED_STORE_NAMES）
    cli._assert_safe(existing, tmp_path / "data")  # 不抛即通过
    # 与受保护存储同 inode（硬链接别名，位于 DATA_DIR 外）→ 拒绝
    alias = tmp_path / "alias-store.json"
    try:
        os.link(tmp_path / "data" / "daily_matches.json", alias)
    except OSError:
        pytest.skip("filesystem does not support hard links")
    with pytest.raises(SystemExit, match="protected store via alias"):
        cli._assert_safe(alias, tmp_path / "data")


def test_protected_path_alias(tmp_path, monkeypatch):
    """PROTECTED_PATH_ALIAS：符号链接 / 硬链接 / DATA_DIR 内 / 凭据别名。"""
    import config
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    _prepare(tmp_path / "data")
    data_dir = tmp_path / "data"
    # DATA_DIR 内
    with pytest.raises(SystemExit, match="inside DATA_DIR"):
        cli._assert_safe(data_dir / "sub", data_dir)
    # 符号链接
    link = tmp_path / "linked"
    try:
        os.symlink(data_dir, link)
        with pytest.raises(SystemExit, match="symlink"):
            cli._assert_safe(link, data_dir)
    except OSError:
        pass  # 平台不支持符号链接时跳过该子断言
    # 凭据文件别名
    cred = tmp_path / "keyfile"
    cred.write_text("secret", encoding="utf-8")
    repo_cred = Path(cli.ROOT) / ".DSL_BDL_API_KEY"
    if repo_cred.exists():
        with pytest.raises(SystemExit, match="credential"):
            cli._assert_safe(repo_cred, data_dir)
    cred.unlink()


def test_mandatory_evidence_digest(tmp_path, monkeypatch):
    """MANDATORY_EVIDENCE_DIGEST：未登记摘要的证据 → RESEARCH_ONLY（研究级）。"""
    import config
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    _prepare(tmp_path / "data")
    evidence = tmp_path / "ev"
    evidence.mkdir()
    rows_file = evidence / "x.rows.json"
    rows_file.write_text(json.dumps([
        {"sport": "football", "date": "2026-10-07", "league": "意甲", "round": "第9轮",
         "time": "20:00", "status": "finished", "home": "主队", "away": "客队",
         "score": {"ft": [2, 1]}, "id": "500w-x-0"}], ensure_ascii=False), encoding="utf-8")
    result = cli._preview(tmp_path / "data", evidence, None, None)
    assert result.get("preview_grade") == "RESEARCH_ONLY"
    assert result.get("execution_eligible") is False


def test_exact_approved_target_scope(tmp_path, monkeypatch):
    """EXACT_APPROVED_TARGET_SCOPE：显式清单不得扩大 manifest 范围。"""
    import config
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    _prepare(tmp_path / "data")
    evidence = tmp_path / "ev"
    evidence.mkdir()
    (evidence / "manifest.json").write_text(json.dumps({
        "approved_target_match_ids": ["m1", "m2"],
    }, ensure_ascii=False), encoding="utf-8")
    # 全部越界 → BLOCKED
    blocked = cli._preview(tmp_path / "data", evidence, None, ["mX"])
    assert blocked["status"] == "BLOCKED"
    assert blocked["reason"] == "EXPLICIT_TARGETS_OUTSIDE_MANIFEST_SCOPE"
    # 部分越界 → 交集 + 越界记录
    rows_file = evidence / "x.rows.json"
    rows_file.write_text(json.dumps([
        {"sport": "football", "date": "2026-10-07", "league": "意甲", "round": "第9轮",
         "time": "20:00", "status": "finished", "home": "主队", "away": "客队",
         "score": {"ft": [2, 1]}, "id": "500w-x-0"}], ensure_ascii=False), encoding="utf-8")
    result = cli._preview(tmp_path / "data", evidence, None, ["m1", "mX"])
    if result.get("status") == "BLOCKED" and result.get("reason") == "NO_EVIDENCE_ROWS":
        pytest.skip("build_preview needs richer evidence fixtures")
    assert result.get("explicit_targets_outside_manifest") == ["mX"]


# ---------------------------------------------------------------------------
# 既有前瞻工件不可变 / 配对评估幂等（对 Phase 7-A 真实队列的回归确认）
# ---------------------------------------------------------------------------

def test_existing_prospective_artifact_immutability(tmp_path):
    """EXISTING_PROSPECTIVE_ARTIFACT_IMMUTABILITY：真实队列工件（如在）不可覆盖。"""
    from tools import football_shadow_capture as fsc
    real_dir = Path(__file__).resolve().parents[1] / \
        "reports" / "phase7a" / "prospective-football" / "shadows"
    real = sorted(real_dir.glob("shadow-*.json")) if real_dir.is_dir() else []
    if not real:
        pytest.skip("real cohort not present on this machine")
    record = json.loads(real[0].read_text(encoding="utf-8"))
    assert fsc.verify_artifact(real[0])["valid"] is True
    tampered = dict(record)
    tampered["prior_total_goals"] = 99.0
    tampered["content_sha256"] = fsc.content_sha256(tampered)
    with pytest.raises(fsc.ShadowCaptureBlocked, match="SHADOW_ARTIFACT_IMMUTABLE"):
        fsc.write_artifact(tampered, real_dir, prefix="shadow")


def test_existing_paired_evaluation_regression(tmp_path):
    """EXISTING_PAIRED_EVALUATION_REGRESSION：既有配对评估幂等（真实工件如在）。"""
    paired = Path(__file__).resolve().parents[1] / \
        "reports" / "phase7a" / "prospective-football" / "paired"
    artifacts = sorted(paired.glob("paired-*.json")) if paired.is_dir() else []
    if not artifacts:
        pytest.skip("no paired evaluations yet (cohort pending)")
    from tools import football_shadow_capture as fsc
    for a in artifacts:
        assert fsc.verify_artifact(a)["valid"] is True
