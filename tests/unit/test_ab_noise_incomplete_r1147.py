# -*- coding: utf-8 -*-
"""R1147（B135）：A/B 噪声判据的不完全标注口径。

病根：旧主判据 dn<=0 用的是「top3 里所有非合格集成员」的绝对格数，而本仓唯一
显式判负的信号只有题面泄漏（recall_eval._classify）。把未标注当不相关，等于
IR 里的 incomplete-judgment 偏置：任何把空位补上一条未标注但可能有用的改动都会
被判 KEEP-OFF，结构性禁止扩召回。

外部依据：bpref 只让已判定文档参与评价；prime metric（P'@5 / nDCG'）先剔除未判定
文档再算（condensed list）；arXiv 2509.07759 指出 MAP 对不完全标注高度敏感。
修法：噪声拆成「显式判负噪声」+「合格答案被挤掉数」双闸，绝对格数降为诊断量。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import _ab_common as ab  # noqa: E402

PROMPT = "钩子部署副本 md5 不一致怎么排查"


def test_unjudged_slot_is_not_noise():
    """未标注的一条补进空位：显式判负噪声必须是 0（旧口径会记 1）。"""
    got = [("mem", 11), ("mem", 22)]
    bodies = {("mem", 11): "完全无关的另一段经验正文", ("mem", 22): "另一条未标注正文"}
    assert ab.judged_noise(PROMPT, got, bodies) == 0


def test_leaking_slot_is_judged_noise():
    """抄题面才是显式判负：正文里连续抄够下限字数才计入。"""
    got = [("mem", 11), ("mem", 22)]
    bodies = {("mem", 11): "无关正文", ("mem", 22): PROMPT + "，这是抄来的题面"}
    assert ab.judged_noise(PROMPT, got, bodies) == 1


def test_missing_body_is_not_noise():
    """读不到正文不能当成判负证据（量具不因读库失败改判）。"""
    assert ab.judged_noise(PROMPT, [("mem", 99)], {}) == 0


def test_displaced_golden_counts_only_lost_answers():
    base = [("mem", 11), ("mem", 22), ("rec", 5)]
    cand = [("mem", 11), ("mem", 33), ("rec", 5)]
    golden = {("mem", 11), ("mem", 22)}
    # 22 被 33 挤掉 = 1；33 未标注不算噪声，11/5 还在不算损失
    assert ab.displaced_golden(base, cand, golden) == 1
    assert ab.displaced_golden(base, base, golden) == 0


def test_displacement_ignores_unlabeled_churn():
    """未标注项之间互相换位置不是损害，不能挡住扩召回。"""
    base = [("mem", 11), ("mem", 77)]
    cand = [("mem", 11), ("mem", 88), ("mem", 99)]
    assert ab.displaced_golden(base, cand, {("mem", 11)}) == 0


def test_golden_set_memory_and_records_shapes():
    assert ab.golden_set(("q", ("mem", 12), "why")) == {("mem", 12)}
    assert ab.golden_set(("q", [("mem", 12), ("rec", 3)], "w")) == {("mem", 12), ("rec", 3)}
    assert ab.golden_set(("q", 45, "w")) == {("rec", 45)}
    assert ab.golden_set(("q", [45, 46], "w")) == {("rec", 45), ("rec", 46)}


def _gate(**kw):
    base = dict(delta_rate=6.2, delta_noise_judged=0, displaced=0,
                delta_p50_ms=3.0, boot_lo=0.02)
    base.update(kw)
    return ab.gate_pass(**base)


def test_fill_only_recall_gain_passes():
    """核心反证：rate 提升、只补空位、无合格答案被挤掉 → 必须 PASS。

    同一组数在旧口径下（绝对噪声格 +2）会被判 KEEP-OFF，这就是 B135。
    """
    assert _gate() is True
    old = (6.2 > 0 and 2 <= 0 and 3.0 <= 50 and 0.02 > 0)
    assert old is False          # 旧口径确实挡下了这次真提升


def test_displacement_still_blocks():
    """闸门不能拆松：挤掉合格答案一律 KEEP-OFF，即使 rate 提升。"""
    assert _gate(displaced=1) is False


def test_judged_noise_increase_blocks():
    assert _gate(delta_noise_judged=1) is False


def test_other_criteria_unchanged():
    assert _gate(delta_rate=0.0) is False
    assert _gate(delta_p50_ms=51.0) is False
    assert _gate(boot_lo=0.0) is False
    assert _gate(boot_lo=-0.01) is False


def test_run_ab_wires_new_gate():
    src = (ROOT / "tools" / "_ab_common.py").read_text(encoding="utf-8")
    assert "gate_pass(" in src
    assert "noise_judged" in src
    assert "displaced" in src
    # 绝对格数必须仍在报表里（降为诊断量，不是删掉）
    assert "Δ噪声=" in src