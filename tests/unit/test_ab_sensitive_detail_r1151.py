# -*- coding: utf-8 -*-
"""R1151：明细工件必须能自证「与当前评测工件同批」，否则富集报告拒绝使用。

修之前会怎样失败：
1. `--enrich` 只按路径读 `.sensitive.json`，不核对它是不是**这一份**工件跑出来的。
   2026-11-13 现场就有两份同名明细：项目 output 下那份是 13:26 的旧跑（liftable=16，
   含被 leak 排除的例8），AgentHub/output 下那份才是 13:38 修好后的 15 条。
   读到旧那份时 `subset_n=16` 把污染题塞回分母，正是记忆 #568 禁止的分母游戏，
   而工具一声不响照算。
2. 旧的明细格式没有指纹字段，`load_detail` 不存在，调用方无从判断新旧。
3. `enrich_report` 收到不在基准档 `per_case` 里的 liftable 题号时静默计入分母，
   于是 `required_rate` 用放大后的 n 算出偏低的门槛。
"""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import ab_sensitive as sn  # noqa: E402


def _artifact(tmp_path, base, cand, label="gate0"):
    """最小真实形状工件：results[0]=off，per_case 三元组与线上一致。"""
    res = [{"label": "off", "per_case": [[i, s, ""] for i, s in base]},
           {"label": label, "per_case": [[i, s, ""] for i, s in cand],
            "verdict": {"gained": [], "lost": []}}]
    p = tmp_path / "run.txt.json"
    p.write_text(json.dumps({"results": res}, ensure_ascii=False), encoding="utf-8")
    return p


def _rows(*cases, bucket="liftable"):
    return [{"case": c, "prompt": f"p{c}", "id": c, "bucket": bucket,
             "stage": "passed_gates", "pool_rank": 1, "pool_size": 40,
             "in_final": False, "consistent": True} for c in cases]


def test_artifact_sha256_tracks_content(tmp_path):
    p = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    a = sn.artifact_sha256(p)
    assert len(a) == 64
    p.write_text(p.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert sn.artifact_sha256(p) != a


def test_load_detail_rejects_old_format_without_fingerprint(tmp_path):
    """R1151 之前的明细（无 artifact.sha256）无从证明同批，必须拒绝而不是照算。"""
    art = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    art.with_suffix(".sensitive.json").write_text(json.dumps(
        {"root": "R", "summary": {"total": 0, "counts": {}, "liftable_cases": [],
                                  "plan": {}}, "rows": []}), encoding="utf-8")
    with pytest.raises(sn.StaleDetailError):
        sn.load_detail(art)


def test_load_detail_rejects_missing_detail(tmp_path):
    art = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    with pytest.raises(sn.StaleDetailError):
        sn.load_detail(art)


def test_load_detail_rejects_artifact_changed_after_detail(tmp_path, monkeypatch):
    art = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    monkeypatch.setattr(sn, "screen", lambda root, a, cases=None: _rows(1))
    assert sn.main([str(art), "R"]) == 0
    art.write_text(art.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(sn.StaleDetailError):
        sn.load_detail(art)


def test_main_writes_fingerprint_and_selfcheck_clean_detail(tmp_path, monkeypatch):
    art = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    monkeypatch.setattr(sn, "screen", lambda root, a, cases=None: _rows(1))
    assert sn.main([str(art), "R"]) == 0
    det = json.loads(art.with_suffix(".sensitive.json").read_text(encoding="utf-8"))
    assert det["artifact"]["sha256"] == sn.artifact_sha256(art)
    assert Path(det["artifact"]["path"]) == art.resolve()
    assert sn.load_detail(art)["summary"]["liftable_cases"] == [1]


def test_check_summary_catches_counts_not_summing_to_total():
    s = {"total": 3, "counts": {"liftable": 2}, "liftable_cases": [1, 2]}
    assert sn.check_summary(s)


def test_check_summary_catches_liftable_leak_case():
    """被 leak 判定排除的污染题混进 liftable = 分母游戏，必须在写盘前拦住。"""
    rows = [{"case": 8, "bucket": "excluded_leak"},
            {"case": 1, "bucket": "liftable"}]
    s = {"total": 2, "counts": {"excluded_leak": 1, "liftable": 1},
         "liftable_cases": [1, 8]}
    probs = sn.check_summary(s, rows)
    assert any("leak" in p for p in probs)


def test_check_summary_catches_liftable_count_mismatch():
    s = {"total": 2, "counts": {"liftable": 1}, "liftable_cases": [1, 2]}
    assert sn.check_summary(s)


def test_enrich_report_rejects_liftable_case_outside_baseline(tmp_path):
    """例8 这种不在基准档 per_case 的题号不许进分母（旧明细的 16 条就是这样来的）。"""
    art = _artifact(tmp_path, [(1, "miss"), (2, "miss")], [(1, "hit"), (2, "miss")])
    with pytest.raises(ValueError):
        sn.enrich_report(art, {"liftable_cases": [1, 8],
                               "plan": sn.enrichment_plan(2)})


def test_main_enrich_returns_2_on_stale_detail(tmp_path, capsys):
    art = _artifact(tmp_path, [(1, "miss")], [(1, "hit")])
    art.with_suffix(".sensitive.json").write_text(json.dumps(
        {"summary": {"total": 0, "counts": {}, "liftable_cases": [], "plan": {}},
         "rows": []}), encoding="utf-8")
    assert sn.main([str(art), "--enrich"]) == 2
    out = capsys.readouterr().out
    assert "重算" in out            # 拒绝时必须给出可执行的下一步，不是只报错号
