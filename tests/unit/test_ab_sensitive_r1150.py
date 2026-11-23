# -*- coding: utf-8 -*-
"""R1150：敏感题筛选（杠杆 B）的纯函数单测——不碰真库也能验证分类与富集算术。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import ab_power as pw  # noqa: E402
import ab_sensitive as sn  # noqa: E402


def test_passed_gates_not_injected_is_liftable():
    # 过了全部闸门却没进注入 = 被 margin/cap 切 → 排序改动有机会抬回窗内
    assert sn.bucket_of("passed_gates") == "liftable"


def test_injected_and_bridge_are_already_hit():
    assert sn.bucket_of("injected") == "already_hit"
    assert sn.bucket_of("semantic_bridge") == "already_hit"


def test_gate_blocked_is_not_liftable_by_ranking():
    for s in ("hit_gate", "rare_gate", "exposure_immune"):
        assert sn.bucket_of(s) == "gate_blocked"


def test_pool_miss_and_invalid_separated():
    assert sn.bucket_of("not_in_pool") == "pool_miss"
    assert sn.bucket_of("missing_in_db") == "invalid"


def test_inconsistent_needs_review_not_silent_hit():
    # 诊断与生产不一致必须显式待复核，不许当成可用样本（R906 纪律）
    assert sn.bucket_of("inconsistent") == "needs_review"


def test_record_path_marked_unsupported():
    assert sn.bucket_of("unsupported_record_path") == "unsupported"


def test_unknown_stage_is_not_silently_liftable():
    assert sn.bucket_of("something_new") == "needs_review"


def test_required_rate_matches_r1149_measured_values():
    # R1149 实算：n=95 要 80% 把握攒够 g>=4 需 5.73%、g>=6 需 8.19%
    assert abs(sn.required_rate(95, 4) - 0.0573) < 0.0005
    assert abs(sn.required_rate(95, 6) - 0.0819) < 0.0005


def test_required_rate_boundary_is_tight():
    r = sn.required_rate(95, 6)
    assert pw.binom_tail(95, r, 6) >= 0.8
    assert pw.binom_tail(95, r * 0.99, 6) < 0.8


def test_required_rate_decreases_with_n():
    assert sn.required_rate(400, 6) < sn.required_rate(95, 6)


def test_enrichment_plan_uses_real_thresholds():
    plan = sn.enrichment_plan(20)
    assert plan["n"] == 20
    assert plan["need_gain_boot"] == pw.min_gain_bootstrap(20)
    assert plan["need_gain_mcnemar"] == pw.min_gain_mcnemar()
    # 富集后所需抬回比例必须随样本量下降而上升（小样本要更高命中率）
    assert plan["lift_rate_boot"] > sn.required_rate(95, 4)


def test_enrichment_plan_zero_liftable_is_infeasible():
    plan = sn.enrichment_plan(0)
    assert plan["feasible"] is False
    assert plan["n"] == 0


def test_enrichment_plan_marks_infeasible_when_gain_exceeds_n():
    # 只有 2 条可抬回题：boot 需 g>=2（两条全中即可，勉强可行），
    # 但 McNemar 需 g>=6 > 2 → 严格口径下不可能，必须判不可行而不是硬凑
    plan = sn.enrichment_plan(2)
    assert plan["need_gain_boot"] == 2
    assert plan["need_gain_mcnemar"] > 2
    assert plan["feasible_boot"] is True
    assert plan["feasible"] is False


def test_enrichment_plan_large_pool_is_feasible():
    plan = sn.enrichment_plan(95)
    assert plan["feasible"] is True
    assert plan["lift_rate_mcnemar"] <= 1.0


def test_leak_excluded_case_never_enters_liftable(monkeypatch, tmp_path):
    """R1150 实跑抓到的第二个缺陷：例8 是基准档按 leak 排除的题，却被算进 liftable。

    分母由基准档 leak 判定锁定（R1074 纪律）。把污染样本塞回富集集就是分母游戏
    （记忆 #568：会把真 miss 洗成「污染」），必须硬排除，且优先级高于一切桶。
    """
    import gap_diagnose_r906 as gd

    art = tmp_path / "a.json"
    # per_case 只有题2 → 题1 被基准档排除（leak），即使探针说它 passed_gates
    art.write_text(json.dumps({"results": [
        {"label": "off", "got_map": {"1": [], "2": []},
         "per_case": [[2, "miss", []]]}]}), encoding="utf-8")

    def fake_diag(root, prompt, wants, **kw):
        return {"pool_size": 40, "final_ids": [],
                "answers": [{"kind": "mem", "id": w[1], "stage": "passed_gates",
                             "in_final": False, "consistent": True,
                             "exists": True, "status": "active"} for w in wants]}

    monkeypatch.setattr(gd, "diagnose_one", fake_diag)
    monkeypatch.setattr(sn, "_pool_rank", lambda *a, **k: 5)
    rows = sn.screen("root", str(art),
                     cases=[("q1", ("mem", 501), "w"), ("q2", ("mem", 502), "w")])
    assert rows[0]["bucket"] == "excluded_leak"
    assert rows[1]["bucket"] == "liftable"
    s = sn.summarize(rows)
    assert s["liftable_cases"] == [2]
    assert s["plan"]["n"] == 1
    assert s["counts"]["excluded_leak"] == 1


def test_excluded_leak_outranks_every_other_bucket():
    rows = [{"case": 8, "bucket": "excluded_leak", "id": 1},
            {"case": 8, "bucket": "liftable", "id": 2},
            {"case": 8, "bucket": "already_hit", "id": 3}]
    s = sn.summarize(rows)
    assert s["counts"] == {"excluded_leak": 1}
    assert s["liftable_cases"] == []


def test_summarize_counts_buckets_and_liftable_ids():
    rows = [{"case": 1, "bucket": "liftable", "id": 501},
            {"case": 2, "bucket": "already_hit", "id": 502},
            {"case": 3, "bucket": "liftable", "id": 503},
            {"case": 4, "bucket": "pool_miss", "id": 504}]
    s = sn.summarize(rows)
    assert s["counts"]["liftable"] == 2
    assert s["liftable_cases"] == [1, 3]
    assert s["total"] == 4
    assert s["plan"]["n"] == 2


def test_multi_answer_case_counts_once():
    """R1150 实跑抓到的缺陷：例23 有两个合格答案，答案级计数把 17 道题算成 18 条。

    评测单位是 query（_classify 只要任一合格答案进窗就判 hit），
    富集算术的 n 必须按题去重，否则分母虚高、所需抬回比例被低估。
    """
    rows = [{"case": 23, "bucket": "liftable", "id": 554},
            {"case": 23, "bucket": "liftable", "id": 447},
            {"case": 10, "bucket": "liftable", "id": 521}]
    s = sn.summarize(rows)
    assert s["liftable_cases"] == [10, 23]
    assert s["plan"]["n"] == 2
    assert s["total"] == 2                      # total 也是题数，不是答案行数
    assert s["answer_rows"] == 3


def test_case_with_one_injected_answer_is_hit_not_liftable():
    # 任一合格答案已进窗 → 整题就是 hit，剩下的答案没进窗也不算敏感题
    rows = [{"case": 5, "bucket": "already_hit", "id": 1},
            {"case": 5, "bucket": "liftable", "id": 2}]
    s = sn.summarize(rows)
    assert s["counts"].get("already_hit") == 1
    assert s["counts"].get("liftable", 0) == 0
    assert s["liftable_cases"] == []


def test_case_bucket_priority_hit_then_liftable_then_blocked():
    rows = [{"case": 1, "bucket": "gate_blocked", "id": 1},
            {"case": 1, "bucket": "liftable", "id": 2},
            {"case": 2, "bucket": "pool_miss", "id": 3},
            {"case": 2, "bucket": "gate_blocked", "id": 4},
            {"case": 3, "bucket": "pool_miss", "id": 5}]
    s = sn.summarize(rows)
    assert s["liftable_cases"] == [1]
    assert s["counts"]["gate_blocked"] == 1     # 例2 被闸门挡，不算可抬回
    assert s["counts"]["pool_miss"] == 1        # 例3 池里根本没有
    assert s["total"] == 3


def test_pool_rank_never_counts_hits(monkeypatch):
    """只读纪律的行为级守卫：count_hits=True 会给真库 use_count+1，污染衰减/有用率输入。"""
    import brain
    seen = {}

    def fake_search(root, query, **kw):
        seen.update(kw)
        return [{"id": 7}, {"id": 501}, {"id": 9}]

    monkeypatch.setattr(brain, "search_memories", fake_search)
    monkeypatch.setattr(brain, "extract_prompt_terms", lambda p: [("x", 1)])
    assert sn._pool_rank("root", "prompt", 501) == 2
    assert seen["count_hits"] is False
    assert seen["gate"] is False
    assert seen["limit"] == brain.RECALL_POOL_LIMIT


def test_pool_rank_absent_answer_returns_none(monkeypatch):
    import brain
    monkeypatch.setattr(brain, "search_memories", lambda *a, **k: [{"id": 7}])
    monkeypatch.setattr(brain, "extract_prompt_terms", lambda p: [("x", 1)])
    assert sn._pool_rank("root", "prompt", 501) is None


def test_pool_rank_read_failure_does_not_fabricate_rank(monkeypatch):
    import brain

    def boom(*a, **k):
        raise OSError("db locked")

    monkeypatch.setattr(brain, "search_memories", boom)
    monkeypatch.setattr(brain, "extract_prompt_terms", lambda p: [("x", 1)])
    assert sn._pool_rank("root", "prompt", 501) is None


def test_screen_feeds_artifact_final_list_so_probe_never_reruns_recall(monkeypatch, tmp_path):
    """生产名单取自工件 → 探针不得再调 prompt_recall（那会写 state/计数）。"""
    import brain
    import gap_diagnose_r906 as gd
    import recall_eval as ev

    art = tmp_path / "a.json"
    art.write_text(json.dumps({"results": [
        {"label": "off", "got_map": {"1": [["mem", 501]]}}]}), encoding="utf-8")
    called = {"recall": 0, "diag": 0}

    def fake_recall(*a, **k):
        called["recall"] += 1
        return {}

    def fake_diag(root, prompt, wants, **kw):
        called["diag"] += 1
        assert kw.get("recall_out") == {"memory_ids": [501], "semantic_bridge": 0}
        return {"pool_size": 40, "final_ids": [501],
                "answers": [{"kind": "mem", "id": 501, "stage": "injected",
                             "in_final": True, "consistent": True,
                             "exists": True, "status": "active"}]}

    monkeypatch.setattr(brain, "prompt_recall", fake_recall)
    monkeypatch.setattr(gd, "diagnose_one", fake_diag)
    monkeypatch.setattr(sn, "_pool_rank", lambda *a, **k: 1)
    rows = sn.screen("root", str(art), cases=[("q", ("mem", 501), "why")])
    assert called == {"recall": 0, "diag": 1}
    assert rows[0]["bucket"] == "already_hit"


def _art(tmp_path, off_cases, cand_cases, verdict=None, label="cand"):
    """构造 harness 真实形状的工件：results[0]=off，per_case 是 [题号, 类别, 证据]。"""
    res = [{"label": "off", "per_case": [[i, c, []] for i, c in off_cases],
            "got_map": {}}]
    c = {"label": label, "per_case": [[i, cl, []] for i, cl in cand_cases],
         "got_map": {}}
    if verdict is not None:
        c["verdict"] = verdict
    res.append(c)
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"results": res}), encoding="utf-8")
    return str(p)


def test_enrich_report_counts_only_liftable_subset(tmp_path):
    # 题1/2 可抬回，题3/4 不可；增益 1 与 3 → 只有 1 进子集，富集分母是 2 不是 4
    art = _art(tmp_path, [(1, "miss"), (2, "miss"), (3, "miss"), (4, "hit")],
               [(1, "hit"), (2, "miss"), (3, "hit"), (4, "hit")])
    rep = sn.enrich_report(art, {"liftable_cases": [1, 2],
                                 "plan": sn.enrichment_plan(2)})
    c = rep["configs"][0]
    assert c["gains"] == [1, 3]
    assert c["in_liftable"] == [1]
    assert c["precision"] == 0.5                 # 命中率如实报 0.5，不许四舍五入成 1
    assert c["subset_n"] == 2
    assert c["subset_flip_rate"] == 0.5          # (1 增益 + 0 负例) / 2
    assert c["full_flip_rate"] == round(2 / 4, 4)


def test_enrich_report_loss_inside_subset_counts_as_flip(tmp_path):
    # 子集内的负例也是 discordant，必须计入翻转率，否则富集后的功效被高估
    art = _art(tmp_path, [(1, "miss"), (2, "hit")], [(1, "hit"), (2, "miss")])
    rep = sn.enrich_report(art, {"liftable_cases": [1, 2],
                                 "plan": sn.enrichment_plan(2)})
    c = rep["configs"][0]
    assert c["loss_in_liftable"] == [2]
    assert c["subset_flip_rate"] == 1.0
    assert c["net_gain"] == 0                    # 一增一减 → 净胜 0，不显著


def test_enrich_report_multiple_uses_same_config_reference(tmp_path):
    """R1150 第三个口径缺陷：旧输出拿 gate0 的子集比例除以**生产档**全集 2.11% 报「8.9 倍」。

    分子分母必须同档，否则倍数是凑出来的。这里全集 4 题 2 翻转=0.5，
    子集 2 题 1 翻转=0.5 → 倍数只能是 1.0，不是别的档位的参考值。
    """
    art = _art(tmp_path, [(1, "miss"), (2, "miss"), (3, "miss"), (4, "hit")],
               [(1, "hit"), (2, "miss"), (3, "hit"), (4, "hit")])
    rep = sn.enrich_report(art, {"liftable_cases": [1, 2],
                                 "plan": sn.enrichment_plan(2)})
    c = rep["configs"][0]
    assert c["flip_multiple"] == 1.0
    assert c["full_flip_rate"] == 0.5


def test_enrich_report_crosschecks_harness_verdict(tmp_path):
    # 独立从 per_case 复算，再与 harness 自己的 verdict 对账；不一致必须显式标出
    good = _art(tmp_path, [(1, "miss"), (2, "hit")], [(1, "hit"), (2, "miss")],
                verdict={"gained": [[1, "miss", "hit"]], "lost": [[2, "hit", "miss"]]})
    rep = sn.enrich_report(good, {"liftable_cases": [1], "plan": sn.enrichment_plan(1)})
    assert rep["configs"][0]["agree_with_verdict"] is True

    bad = _art(tmp_path, [(1, "miss"), (2, "hit")], [(1, "hit"), (2, "miss")],
               verdict={"gained": [], "lost": []})
    rep2 = sn.enrich_report(bad, {"liftable_cases": [1], "plan": sn.enrichment_plan(1)})
    assert rep2["configs"][0]["agree_with_verdict"] is False


def test_enrich_report_skips_error_cases(tmp_path):
    art = _art(tmp_path, [(1, "miss"), (2, "ERROR")], [(1, "hit"), (2, "ERROR")])
    rep = sn.enrich_report(art, {"liftable_cases": [1, 2],
                                 "plan": sn.enrichment_plan(2)})
    c = rep["configs"][0]
    assert c["gains"] == [1]
    assert c["scored_n"] == 1                    # ERROR 两侧都剔除，不污染分母


def test_enrich_report_real_artifact_post_fix_numbers():
    """真工件 + 分母锁定后的真分桶：四档增益 100% 落桶，负例不在桶内。"""
    art = ROOT / "output" / "R1148-rrf-gate-recheck-2026-11-13.txt.json"
    if not art.exists():
        import pytest
        pytest.skip("R1148 真库工件不在本机")
    det = json.loads(art.with_suffix(".sensitive.json").read_text(encoding="utf-8"))
    rep = sn.enrich_report(str(art), det["summary"])
    assert rep["liftable_cases"] == [10, 22, 23, 42, 74, 75, 76, 77, 78, 79,
                                     81, 82, 83, 86, 89]
    assert len(rep["liftable_cases"]) == 15
    assert 8 not in rep["liftable_cases"]        # 污染题绝不回富集集
    by = {c["label"]: c for c in rep["configs"]}
    for label, gains in (("gate0", [10, 22, 23]), ("gate0.65", [10, 23]),
                         ("gate0.70(生产)", [10, 23]), ("gate0.80", [10, 22, 23])):
        c = by[label]
        assert c["gains"] == gains
        assert c["in_liftable"] == gains
        assert c["precision"] == 1.0
        assert c["agree_with_verdict"] is True
        assert c["loss_in_liftable"] == []       # 例13 挤位不在桶内
    assert by["gate0"]["subset_flip_rate"] == 3 / 15
    assert by["gate0.70(生产)"]["subset_flip_rate"] == 2 / 15
    assert by["gate0"]["need_gain_boot"] == 4
    assert by["gate0"]["enough_boot"] is False   # 抬回 3 < 需 4 → 富集后仍不显著
    # 同档参考：gate0 全集 4/95，生产档全集 2/95（= R1149 的 2.11%）
    assert by["gate0"]["full_flip_rate"] == 4 / 95
    assert by["gate0.70(生产)"]["full_flip_rate"] == 2 / 95
    assert by["gate0.70(生产)"]["flip_multiple"] == round((2 / 15) / (2 / 95), 1)


def test_expansion_goal_uses_measured_lift_fraction():
    """定向扩量目标：按实测抬回比例反推所需 liftable 题数，必须显著小于随机扩。"""
    rate = 3 / 15                                # gate0 实测 20%
    nb = pw.required_n(rate, 4)
    nm = pw.required_n(rate, 6)
    assert nb is not None and nm is not None
    assert pw.binom_tail(nb, rate, 4) >= 0.8
    assert pw.binom_tail(nb - 1, rate, 4) < 0.8
    assert nm > nb
    assert nb < 261 and nm < 375                 # R1149 随机扩目标


def test_expansion_random_reference_is_same_config():
    """随机扩对照必须同档：gate0 全集 4/95 与生产档 2/95 算出的随机 n 不同，不许混用。

    R1149 的 261/375 是基于生产档 2.11%；拿 gate0 的 4.21% 算出 130 再标成
    「R1149 目标」会把省力倍数吹大。每档各算各的。
    """
    art = ROOT / "output" / "R1148-rrf-gate-recheck-2026-11-13.txt.json"
    if not art.exists():
        import pytest
        pytest.skip("R1148 真库工件不在本机")
    det = json.loads(art.with_suffix(".sensitive.json").read_text(encoding="utf-8"))
    rep = sn.enrich_report(str(art), det["summary"])
    ex = {e["label"]: e for e in rep["expansion"]}
    g0, prod = ex["gate0"], ex["gate0.70(生产)"]
    assert g0["full_rate"] == 4 / 95
    assert prod["full_rate"] == 2 / 95
    assert prod["random_n_boot"] == 261          # R1149 实测值，必须对得上
    assert prod["random_n_mcnemar"] == 375
    assert g0["random_n_boot"] < prod["random_n_boot"]   # 同档不同率 → 不同 n
    assert g0["n_boot"] == 27 and g0["n_mcnemar"] == 39
    assert g0["saving_boot"] == round(g0["random_n_boot"] / 27, 1)


def test_flip_rate_keeps_full_precision_for_power_boundary():
    """R1150 第四个缺陷：先把翻转率舍入到 4 位再算 required_n，会在功效边界差 1 条。

    精确 2/95 → McNemar 需 n=375（R1149 实测）；舍入成 0.0211 → 374。
    计算层必须全精度，舍入只许发生在显示层。
    """
    assert pw.required_n(2 / 95, 6) == 375
    assert pw.required_n(round(2 / 95, 4), 6) == 374      # 反证：舍入确实会改答案
    art = ROOT / "output" / "R1148-rrf-gate-recheck-2026-11-13.txt.json"
    if not art.exists():
        import pytest
        pytest.skip("R1148 真库工件不在本机")
    det = json.loads(art.with_suffix(".sensitive.json").read_text(encoding="utf-8"))
    rep = sn.enrich_report(str(art), det["summary"])
    prod = next(c for c in rep["configs"] if c["label"] == "gate0.70(生产)")
    assert prod["full_flip_rate"] == 2 / 95               # 未被舍入
    assert prod["full_flip_rate"] != round(2 / 95, 4)


def test_screen_probe_error_is_needs_review_not_liftable(monkeypatch, tmp_path):
    import gap_diagnose_r906 as gd

    art = tmp_path / "a.json"
    art.write_text(json.dumps({"results": [
        {"label": "off", "got_map": {"1": []}}]}), encoding="utf-8")

    def boom(*a, **k):
        raise RuntimeError("probe down")

    monkeypatch.setattr(gd, "diagnose_one", boom)
    rows = sn.screen("root", str(art), cases=[("q", ("mem", 501), "why")])
    assert rows[0]["bucket"] == "needs_review"
    assert "probe_error" in rows[0]["stage"]