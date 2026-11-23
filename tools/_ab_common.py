# -*- coding: utf-8 -*-
"""R1079：把 R1063–R1078 十几个 A/B 量具里重复的骨架抽成一份。

之前每轮做一次参数扫描都要重写：真库快照隔离、题面泄漏锁分母、四类计数、
噪声格、耗时、相对基准的翻转清单、判据。R1074/R1077 的脚本几乎逐行相同，
差别只在「切哪个常量」——重复代码本身就是隐患：某一轮忘了快照隔离，注入计数
就会串到下一档，结论全废（R1074 注释里写明的纪律）。

纪律（沿用 R1063/R1074，写在这里而不是靠每轮自觉）：
  · configs[0] 必须是「现状/off」档；
  · 每档一份独立真库快照（_abroot.snapshot_root），否则上一档的 inject_count
    会进下一档的排序分；
  · 分母由基准档的 leak 判定锁定，各档同分母；
  · 判据写死（R1147 口径）：Δrate>0 且 Δ显式判负噪声<=0 且 挤掉合格答案=0
    且 Δp50<=50ms 且 配对 bootstrap 下界>0 才考虑改默认档；
    绝对噪声格只作诊断——它把未标注当不相关，会结构性挡下扩召回（B135）；
  · 历史脚本（R900–R1078 自带骨架那批）的旧判据不追溯改写，复评一律走本模块；
  · 结果同时落 .json（机器可读，供后续轮次复算，不用重跑真库）。

apply(value) 负责切常量，restore() 负责还原；两者都由调用方给，框架不猜
调用方改了什么。任何异常都在 finally 里还原并放下快照。
"""
from __future__ import annotations

import io
import json
import math
import random
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _console  # noqa: E402,F401
import _abroot  # noqa: E402
import brain  # noqa: E402
import recall_eval as ev  # noqa: E402


def default_judge(root, case, res):
    """记忆路口径：Recall@3，噪声 = top3 里非合格答案的格数。"""
    prompt, want, _why = case
    accepts = ev._accepts(want)
    cls, _span, _leak = ev._classify(prompt, accepts, res, root)
    got = [(k, int(v)) for k, ids in
           (("mem", list(res.get("memory_ids") or [])[:3]),
            ("rec", list(res.get("record_ids") or [])[:3]))
           for v in ids]
    return cls, sum(1 for pair in got if pair not in accepts), got


def records_judge(root, case, res):
    """记录路口径（R1084）：只看 record_ids 前 RECALL_RECORD_CAP 条。

    与记忆路分开是硬要求：R1082 实锤 RECALL_RECORD_CAP=2 且两路独立，
    拿记忆路的 top3/合格集口径量记录路等于量了个不存在的东西。
    """
    prompt, target, _why = case
    # R1085：target 允许是合格集（同一任务的待办/结晶两条都算答对）。
    want = ({int(v) for v in target} if isinstance(target, (tuple, list, set))
            else {int(target)})
    cap = max(1, int(brain.RECALL_RECORD_CAP))
    ids = [int(v) for v in (res.get("record_ids") or [])[:cap]]
    got = [("rec", v) for v in ids]
    hit_n = sum(1 for v in ids if v in want)
    if hit_n:
        return "hit", len(ids) - hit_n, got
    cand = [v for v in ids if v not in want]
    worst = 0
    for cid, body in ev._bodies(root, "rec", cand).items():
        worst = max(worst, ev.leak_span(prompt, body))
    if worst >= ev.leak_floor(prompt):
        return "leak", len(ids), got
    return ("gap" if not ids else "miss"), len(ids), got


def mcnemar_exact(gain: int, loss: int) -> float:
    """R1092：二元 hit@k 的配对显著性（不一致对的精确二项双尾检验）。

    外部依据：同一批 query 上两系统相关，「14 比 6 听着能说服人，其实不显著」
    https://iotdigitaltwinplm.com/rag-retrieval-evaluation-recall-at-k-ndcg-mrr-ragas-golden-sets-synthetic-queries-pipeline-2026
    精确二项比卡方近似保守（g=14,l=6 → 精确 0.115 / 卡方≈0.07），小样本更该用精确。
    """
    n = gain + loss
    if n == 0:
        return 1.0
    k = min(gain, loss)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return round(min(1.0, 2 * tail), 6)


def paired_bootstrap(deltas, n_boot: int = 10000, seed: int = 0) -> tuple:
    """逐例差 d_i∈{−1,0,+1} 的有放回 bootstrap，返回 95% 区间 (lo, hi)。

    固定 seed 保证可复跑；纯标准库实现，量具不依赖 numpy。
    """
    if not deltas:
        return (0.0, 0.0)
    rnd = random.Random(seed)
    n = len(deltas)
    means = []
    for _ in range(n_boot):
        means.append(sum(deltas[rnd.randrange(n)] for _ in range(n)) / n)
    means.sort()
    return (round(means[int(n_boot * 0.025)], 4),
            round(means[min(n_boot - 1, int(n_boot * 0.975))], 4))


def paired_verdict(base_per_case, cand_per_case) -> dict:
    """把两档的逐例类别压成配对显著性证据。"""
    b = {i: cls for i, cls, _ in base_per_case}
    deltas, gain, loss = [], 0, 0
    for i, cls, _ in cand_per_case:
        if i not in b:
            continue
        d = (1 if cls == "hit" else 0) - (1 if b[i] == "hit" else 0)
        deltas.append(d)
        gain += int(d > 0)
        loss += int(d < 0)
    lo, hi = paired_bootstrap(deltas)
    return {"gain_n": gain, "loss_n": loss,
            "mcnemar_p": mcnemar_exact(gain, loss),
            "boot_lo": lo, "boot_hi": hi, "n_pairs": len(deltas)}


def judged_noise(prompt, got, bodies) -> int:
    """R1147：只数**显式判负**的格（正文抄题面达下限），未标注不算不相关。

    旧口径把 top3 里所有非合格集成员都记成噪声，等于 IR 的 incomplete-judgment
    偏置：补空位的扩召回一律被判 KEEP-OFF（B135）。bpref 只让已判定文档参与评价，
    prime metric（P'@5/nDCG'）先剔除未判定文档再算——同一原则。
    本仓唯一的显式判负信号就是题面泄漏（recall_eval._classify）。
    """
    floor = ev.leak_floor(prompt)
    return sum(1 for k, cid in got
               if ev.leak_span(prompt, bodies.get((k, cid), "")) >= floor)


def displaced_golden(base_got, cand_got, golden) -> int:
    """R1147：合格答案被挤出评分窗的条数——不靠新标注就能量到的真损害。"""
    cand = set(cand_got)
    return sum(1 for pair in set(base_got) if pair in golden and pair not in cand)


def golden_set(case) -> set:
    """两路的合格集归一：记忆路 ("mem",id)/[(k,id),…]，记录路 id/[id,…]。"""
    want = case[1]
    if isinstance(want, int):
        return {("rec", want)}
    if isinstance(want, (tuple, list, set)) and want and all(
            isinstance(v, int) for v in want):
        return {("rec", int(v)) for v in want}
    return set(ev._accepts(want))


def gate_pass(*, delta_rate, delta_noise_judged, displaced,
              delta_p50_ms, boot_lo) -> bool:
    """R1147 主判据：真提升 + 不抄题面 + 不挤掉合格答案 + 不超时 + 配对下界为正。

    绝对噪声格降为诊断量（仍打印），不再当闸门——它把未标注当不相关。
    """
    return (delta_rate > 0 and delta_noise_judged <= 0 and displaced == 0
            and delta_p50_ms <= 50 and boot_lo > 0)


def _one(root, cases, state, leak_ids, label, judge):
    counts = defaultdict(int)
    noise, elapsed, per_case = 0, [], []
    noise_judged, got_map = 0, {}
    for i, case in enumerate(cases, 1):
        if i in leak_ids:
            continue
        prompt = case[0]
        t0 = time.perf_counter()
        try:
            res = brain.prompt_recall(
                root, prompt, agent="workbuddy", cwd=str(ROOT_DIR),
                session=f"ab-{label}-{i}", state_path=str(state),
                update_state=False, origin="eval")
        except Exception as exc:  # noqa: BLE001 单条异常不中断量具
            per_case.append((i, "ERROR", [str(exc)[:120]]))
            continue
        elapsed.append((i, (time.perf_counter() - t0) * 1000))
        cls, n_noise, got = judge(root, case, res)
        counts[cls] += 1
        noise += n_noise
        bodies = {}
        for k in ("mem", "rec"):
            ids = [cid for kk, cid in got if kk == k]
            if ids:
                bodies.update({(k, cid): txt
                               for cid, txt in ev._bodies(root, k, ids).items()})
        noise_judged += judged_noise(prompt, got, bodies)
        got_map[i] = list(got)
        per_case.append((i, cls, [f"{k}#{v}" for k, v in got]))
    scored = sum(counts.values()) - counts["leak"]
    rate = (counts["hit"] / scored * 100) if scored else 0.0
    ms = [v for _i, v in elapsed]
    srt = sorted(ms)
    p50 = statistics.median(ms) if ms else 0.0
    p90 = srt[min(len(srt) - 1, int(len(srt) * 0.9))] if srt else 0.0
    slowest = [(i, round(v, 1)) for i, v in
               sorted(elapsed, key=lambda t: -t[1])[:3]]
    return {"label": label, "hit": counts["hit"], "scored": scored,
            "rate": round(rate, 1), "counts": dict(counts), "noise": noise,
            "noise_judged": noise_judged, "got_map": got_map,
            "avg_ms": round(sum(ms) / len(ms) if ms else 0.0, 1),
            # R1090：判据改用 p50。均值会被进程预热 / GC / 首次语义编码的
            # 离群点拉偏（R1089 同批十档 Δ均值在 +4.6~+89.1ms 之间乱跳，
            # 而各档命中/噪声完全一致，说明跳的是测量不是代码）。
            "p50_ms": round(p50, 1), "p90_ms": round(p90, 1),
            "slowest": slowest, "per_case": per_case}


def run_ab(*, label: str, configs: list, apply, restore,
           root: str = "", out: str = "", cases=None, judge=None,
           header: str = "", verbose: bool = True, metric: str = "Recall@3"):
    """configs: [(tag, value), ...]，configs[0] 必须是现状档。返回 results 列表。

    R1084：judge 可换成 records_judge 量记录路，cases 传 records_recall_eval.CASES_REC。
    默认仍是记忆路口径，R1079/R1080 的历史结论不受影响。
    """
    root = root or ev._brain_root()
    cases = cases if cases is not None else ev.CASES
    judge = judge or default_judge
    buf = io.StringIO()
    buf.write(f"{label} | 真库 {root} | 样本 {len(cases)} 条 | 档位 {[c[0] for c in configs]}\n")
    buf.write(ev.env_guard_line(root) + "\n")
    if header:
        buf.write(header + "\n")
    buf.write("\n")

    results = []
    try:
        snap0 = _abroot.snapshot_root(root)
        try:
            apply(configs[0][1])
            probe = _one(snap0, cases,
                         Path(tempfile.mkdtemp(prefix="ab_probe_")) / "state.json",
                         frozenset(), str(configs[0][0]), judge)
        finally:
            _abroot.drop_root(snap0)
        leak_ids = frozenset(i for i, cls, _ in probe["per_case"] if cls == "leak")
        state = Path(tempfile.mkdtemp(prefix="ab_state_")) / "state.json"
        for tag, val in configs:
            snap = _abroot.snapshot_root(root)
            try:
                apply(val)
                r = _one(snap, cases, state, leak_ids, str(tag), judge)
            finally:
                _abroot.drop_root(snap)
            results.append(r)
            buf.write(f"{str(tag):<16} {metric}={r['hit']}/{r['scored']}="
                      f"{r['rate']:5.1f}%  噪声格={r['noise']:3d}  "
                      f"p50={r['p50_ms']:6.1f}ms p90={r['p90_ms']:6.1f}ms "
                      f"均值={r['avg_ms']:6.1f}ms  四类={r['counts']}\n"
                      f"{'':<16} 最慢三例={r['slowest']}\n")
        base = results[0]
        buf.write(f"\n分母锁定：剔除题面泄漏样本 {sorted(leak_ids)}，"
                  f"各档分母恒为 {base['scored']}。\n")
        buf.write("相对现状档：\n")
        for r in results[1:]:
            flips = [(i, a, b) for (i, a, _), (j, b, _) in
                     zip(base["per_case"], r["per_case"]) if i == j and a != b]
            gained = [f for f in flips if f[1] != "hit" and f[2] == "hit"]
            lost = [f for f in flips if f[1] == "hit" and f[2] != "hit"]
            dr = round(r["rate"] - base["rate"], 1)
            dn = r["noise"] - base["noise"]
            dt = round(r["p50_ms"] - base["p50_ms"], 1)
            dt_avg = round(r["avg_ms"] - base["avg_ms"], 1)
            pv = paired_verdict(base["per_case"], r["per_case"])
            displaced = 0
            for i, cls, _ in r["per_case"]:
                if cls == "ERROR" or i not in base["got_map"] or i not in r["got_map"]:
                    continue
                displaced += displaced_golden(base["got_map"][i], r["got_map"][i],
                                              golden_set(cases[i - 1]))
            dnj = r["noise_judged"] - base["noise_judged"]
            # R1147 主判据：绝对噪声格把未标注当不相关（B135），改判显式判负 +
            # 合格答案被挤掉双闸；绝对格数仍打印，只作诊断。
            ok = gate_pass(delta_rate=dr, delta_noise_judged=dnj, displaced=displaced,
                           delta_p50_ms=dt, boot_lo=pv["boot_lo"])
            r["verdict"] = {"delta_rate": dr, "delta_noise": dn,
                            "delta_noise_judged": dnj, "displaced": displaced,
                            "delta_ms": dt, "delta_avg_ms": dt_avg,
                            "gained": gained, "lost": lost, "pass": ok, **pv}
            buf.write(f"  {str(r['label']):<16} Δrate={dr:+5.1f}pp  "
                      f"Δ判负噪声={dnj:+3d}  挤掉合格={displaced:2d}  "
                      f"Δ噪声={dn:+3d}(诊断)  Δp50={dt:+6.1f}ms (Δ均值={dt_avg:+6.1f}ms)  "
                      f"{'PASS' if ok else 'KEEP-OFF'}  "
                      f"转命中={gained}  转丢失={lost}\n"
                      f"{'':<18} 配对：g={pv['gain_n']} l={pv['loss_n']} "
                      f"McNemar p={pv['mcnemar_p']:.4f} · "
                      f"bootstrap95%=[{pv['boot_lo']:+.4f},{pv['boot_hi']:+.4f}] "
                      f"(n={pv['n_pairs']}, seed=0)\n")
        buf.write("\n判据（R1147 升级）：Δrate>0 且 **Δ显式判负噪声<=0** 且 "
                  "**挤掉合格答案=0** 且 Δp50<=50ms 且 配对 bootstrap 95% 下界>0 "
                  "才考虑改默认档。\n"
                  "显式判负 = 正文抄题面达下限；未标注项不计噪声（bpref / prime metric "
                  "的不完全标注口径）。绝对噪声格只作诊断，不当闸门。\n"
                  "McNemar p 与均值/p90 只作诊断；不显著 ≠ 无效，只等于「证据不足，不改默认」。\n"
                  "口径沿革：R1074–R1087 用 Δ均值且无配对检验；R1090 起改 Δp50；"
                  "R1092 起加配对检验；R1147 起噪声改不完全标注口径。"
                  "**历史结论不可与新口径直接比，也不追溯改写。**\n")
    finally:
        restore()

    text = buf.getvalue()
    if verbose:
        print(text)
    if out:
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        Path(str(p) + ".json").write_text(
            json.dumps({"label": label, "results": results}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        if verbose:
            print(f"已写：{p} (+ .json)")
    return results
