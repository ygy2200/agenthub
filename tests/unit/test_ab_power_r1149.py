# -*- coding: utf-8 -*-
"""R1149：A/B 统计功效量具的单测——「还差多少样本」必须算得出，不能靠感觉。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import _ab_common as ab  # noqa: E402
import ab_power as pw  # noqa: E402


def _res(got_map, per_case):
    return {"got_map": got_map, "per_case": per_case}


def test_mcnemar_needs_six_clean_gains():
    # 2/2^5 = 0.0625 不显著；2/2^6 = 0.03125 才过 0.05
    assert pw.min_gain_mcnemar() == 6
    assert ab.mcnemar_exact(5, 0) > 0.05
    assert ab.mcnemar_exact(6, 0) < 0.05


def test_mcnemar_threshold_rises_with_losses():
    assert pw.min_gain_mcnemar(loss=1) > pw.min_gain_mcnemar(loss=0)
    assert pw.min_gain_mcnemar(loss=2) > pw.min_gain_mcnemar(loss=1)


def test_bootstrap_needs_four_gains_at_n95():
    # 实测：g=3 → boot_lo 0.0；g=4 → 0.0105（真库 95 条口径）
    assert pw.min_gain_bootstrap(95) == 4
    assert ab.paired_bootstrap([1] * 3 + [0] * 92)[0] == 0.0
    assert ab.paired_bootstrap([1] * 4 + [0] * 91)[0] > 0


def test_bootstrap_threshold_is_monotone_in_n():
    # 样本越多，同样的净胜越容易被区间承认（零质量 ((n-g)/n)^n 随 n 下降）
    assert pw.min_gain_bootstrap(400) <= pw.min_gain_bootstrap(95)


def test_required_n_meets_power_exactly_at_boundary():
    n = pw.required_n(2 / 95, target_gain=6, power=0.8)
    assert n is not None and n > 95
    assert pw.binom_tail(n, 2 / 95, 6) >= 0.8
    assert pw.binom_tail(n - 1, 2 / 95, 6) < 0.8


def test_required_n_unreachable_rate_returns_none():
    assert pw.required_n(0.0, target_gain=6) is None


def test_required_n_shrinks_when_flip_rate_rises():
    lo = pw.required_n(0.02, target_gain=6)
    hi = pw.required_n(0.20, target_gain=6)
    assert hi < lo


def test_sensitive_queue_separates_rank_set_and_class():
    base = _res({1: [["mem", 1], ["mem", 2]], 2: [["mem", 3]], 3: [["mem", 4]]},
                [(1, "hit", []), (2, "miss", []), (3, "hit", [])])
    cand = _res({1: [["mem", 2], ["mem", 1]],    # 只换顺序
                 2: [["mem", 9]],                # 换集合 + miss→hit
                 3: [["mem", 4]]},               # 完全不变
                [(1, "hit", []), (2, "hit", []), (3, "hit", [])])
    q = pw.sensitive_queue(base, cand)
    assert q["n"] == 3
    assert q["rank_changed"] == [1, 2]
    assert q["set_changed"] == [2]
    assert q["flips"] == [(2, "miss", "hit")]
    assert q["gain_n"] == 1 and q["loss_n"] == 0
    assert q["sensitive_rate"] == round(2 / 3 * 100, 1)


def test_sensitive_queue_counts_losses_and_skips_errors():
    base = _res({1: [["mem", 1]], 2: [["mem", 2]]},
                [(1, "hit", []), (2, "ERROR", [])])
    cand = _res({1: [["mem", 9]], 2: [["mem", 2]]},
                [(1, "miss", []), (2, "hit", [])])
    q = pw.sensitive_queue(base, cand)
    assert q["loss_n"] == 1 and q["gain_n"] == 0
    assert q["n"] == 1                      # ERROR 例不进配对分母
    assert q["flips"] == [(1, "hit", "miss")]


def test_sensitive_queue_accepts_json_string_keys():
    # 线上形状：run_ab 落盘后 got_map 的键是字符串，不是内存里的 int
    base = _res({"1": [["mem", 1]], "2": [["mem", 2]]},
                [(1, "miss", []), (2, "hit", [])])
    cand = _res({"1": [["mem", 9]], "2": [["mem", 2]]},
                [(1, "hit", []), (2, "hit", [])])
    q = pw.sensitive_queue(base, cand)
    assert q["n"] == 2 and q["gain_n"] == 1
    assert q["rank_changed"] == [1]


def test_report_on_real_r1148_artifact():
    art = ROOT / "output" / "R1148-rrf-gate-recheck-2026-11-13.txt.json"
    if not art.is_file():
        return                              # 工件不在本机时跳过，不伪造数字
    rows = pw.analyze_artifact(art)
    prod = [r for r in rows if r["label"] == "gate0.70(生产)"][0]
    assert prod["n"] == 95
    assert prod["gain_n"] == 2 and prod["loss_n"] == 0
    assert len(prod["rank_changed"]) == 22
    assert len(prod["set_changed"]) == 17
    assert prod["need_gain_boot"] == 4 and prod["need_gain_mcnemar"] == 6
    assert prod["verdict_power"] == "功效不足"