# -*- coding: utf-8 -*-
"""R1149：A/B 统计功效量具——把「证据不足」翻译成「还差多少样本」。

R1148 用新口径（R1147）复评 RRF 门槛，五档全部 KEEP-OFF。逐例看下来发现拦路的
不再是噪声偏置，而是**功效**：95 条计分样本里只有 2 条发生类别翻转（g=2,l=0），
McNemar p=0.5、paired bootstrap 下界恰好 0.0000。也就是说——哪怕候选档真的更好，
现有样本量也**不可能**让 gate_pass 的 boot_lo>0 成立。这不是「候选不行」的证据，
是「量具看不见」的证据，两者必须分开报，否则会把好改动一路否掉。

本模块只做离线推算，不重跑真库、不改分母、不放宽闸门：
  · sensitive_queue：从已有 run_ab 工件里数「排序真的变了 / 集合变了 / 类别翻转」；
  · min_gain_mcnemar / min_gain_bootstrap：当前 n 下要让两个检验各自认账，最少需要几条净胜；
  · required_n：按实测翻转率，要达到指定功效（默认 80%）需要多少条样本。

外部依据（R1147 已引，同一原则的样本量侧）：IR 不完全标注下 prime metric 先剔除
未判定文档再算，配对检验用精确二项而非卡方近似——小样本时近似会给出偏乐观的 p。
本仓的实现口径以 _ab_common.mcnemar_exact / paired_bootstrap 为准，这里不另立公式。
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import _console  # noqa: E402,F401  控制台 UTF-8 守卫（R222 全仓纪律）
import _ab_common as ab  # noqa: E402


def binom_tail(n: int, p: float, k: int) -> float:
    """P(X >= k)，X~Binom(n, p)。精确二项，不用正态近似（小样本会偏乐观）。"""
    if k <= 0:
        return 1.0
    if n < k or p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    q = 1.0 - p
    return sum(math.comb(n, i) * p ** i * q ** (n - i) for i in range(k, n + 1))


def min_gain_mcnemar(alpha: float = 0.05, loss: int = 0) -> int:
    """让 McNemar 精确双尾 p < alpha 所需的最少净胜条数（给定负例数）。"""
    g = loss + 1
    while g < 10000:
        if ab.mcnemar_exact(g, loss) < alpha:
            return g
        g += 1
    raise RuntimeError("未找到阈值")


def min_gain_bootstrap(n: int, loss: int = 0) -> int | None:
    """让 paired_bootstrap 95% 下界 > 0 所需的最少净胜条数（样本量 n 固定）。

    全为非负差时，重采样均值为 0 ⟺ 一次净胜都没抽到，概率 ((n-g)/n)^n；
    先用它定位起点，再拿**真实现**核验（量具不能自己另算一套判据）。
    """
    if n <= 0:
        return None
    start = 1
    if loss == 0:
        while start < n and ((n - start) / n) ** n >= 0.025:
            start += 1
    for g in range(max(1, start - 1), n + 1):
        if n - g - loss < 0:
            break
        d = [1] * g + [-1] * loss + [0] * (n - g - loss)
        if ab.paired_bootstrap(d)[0] > 0:
            return g
    return None


def required_n(flip_rate: float, target_gain: int, power: float = 0.8,
               cap: int = 200000) -> int | None:
    """按每条样本的翻转率，要有 power 的把握攒够 target_gain 条净胜，需要多少样本。

    翻转率来自实测（gain+loss)/n，不是假设值；返回 None 表示该率下不可能达到。
    """
    if target_gain <= 0:
        return 0
    if flip_rate <= 0.0:
        return None
    if flip_rate >= 1.0:
        return target_gain
    hi = target_gain
    while binom_tail(hi, flip_rate, target_gain) < power:
        hi *= 2
        if hi > cap:
            return None
    lo = target_gain
    while lo < hi:
        mid = (lo + hi) // 2
        if binom_tail(mid, flip_rate, target_gain) >= power:
            hi = mid
        else:
            lo = mid + 1
    return lo


def sensitive_queue(base: dict, cand: dict) -> dict:
    """两档工件之间的「敏感队列」：排序变了多少、集合变了多少、类别翻转多少。

    只有类别翻转才进配对检验——排序变了但 top3 里合格答案没动，对 Recall@3 是零信息。
    这正是功效瓶颈的来源：敏感 ≠ 可检出。ERROR 例两侧都剔除，不污染分母。
    """
    bcls = {i: c for i, c, _ in base["per_case"]}
    ccls = {i: c for i, c, _ in cand["per_case"]}
    # run_ab 内存里 got_map 是 int 键，落盘成 .json 后变字符串键——两种都要吃
    bg = {str(k): v for k, v in (base.get("got_map") or {}).items()}
    cg = {str(k): v for k, v in (cand.get("got_map") or {}).items()}
    rank_changed, set_changed, flips = [], [], []
    n = 0
    for i in sorted(bcls):
        if i not in ccls or bcls[i] == "ERROR" or ccls[i] == "ERROR":
            continue
        if str(i) not in bg or str(i) not in cg:
            continue
        n += 1
        b = [tuple(x) for x in bg[str(i)]]
        c = [tuple(x) for x in cg[str(i)]]
        if b != c:
            rank_changed.append(i)
        if set(b) != set(c):
            set_changed.append(i)
        bh, ch = bcls[i] == "hit", ccls[i] == "hit"
        if bh != ch:
            flips.append((i, bcls[i], ccls[i]))
    gain = sum(1 for _, b, c in flips if c == "hit")
    loss = len(flips) - gain
    return {"n": n, "rank_changed": rank_changed, "set_changed": set_changed,
            "flips": flips, "gain_n": gain, "loss_n": loss,
            "sensitive_rate": round(len(rank_changed) / n * 100, 1) if n else 0.0,
            "flip_rate": round(len(flips) / n * 100, 2) if n else 0.0}


def analyze_artifact(path) -> list:
    """读 run_ab 落盘的 .json，基准档固定取 results[0]（harness 纪律：configs[0]=off）。"""
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    results = d["results"]
    base = results[0]
    rows = []
    for r in results[1:]:
        q = sensitive_queue(base, r)
        nb = min_gain_bootstrap(q["n"], loss=q["loss_n"])
        nm = min_gain_mcnemar(loss=q["loss_n"])
        rate = (q["gain_n"] + q["loss_n"]) / q["n"] if q["n"] else 0.0
        need = max(nb or 0, nm)
        rows.append({"label": r.get("label", ""), **q,
                     "need_gain_boot": nb, "need_gain_mcnemar": nm,
                     "verdict_power": "功效足够" if q["gain_n"] >= need else "功效不足",
                     "n_for_boot": required_n(rate, nb) if nb else None,
                     "n_for_mcnemar": required_n(rate, nm)})
    return rows


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("用法: ab_power.py <run_ab 工件.json> [更多工件…]")
        return 2
    for p in argv:
        rows = analyze_artifact(p)
        print(f"== {Path(p).name} ==")
        for r in rows:
            print(f"[{r['label']}] n={r['n']} 敏感={len(r['rank_changed'])}"
                  f"({r['sensitive_rate']}%) 集合变={len(r['set_changed'])}"
                  f" 翻转={len(r['flips'])}(g{r['gain_n']}/l{r['loss_n']})")
            print(f"    门槛: boot_lo>0 需 g>={r['need_gain_boot']}，"
                  f"McNemar p<0.05 需 g>={r['need_gain_mcnemar']} → {r['verdict_power']}")
            print(f"    按实测翻转率 {r['flip_rate']}% 推算样本量: "
                  f"boot 需 n≈{r['n_for_boot']}，McNemar 需 n≈{r['n_for_mcnemar']}")
            for i, b, c in r["flips"]:
                print(f"      例{i}: {b} → {c}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())