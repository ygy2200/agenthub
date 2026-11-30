# -*- coding: utf-8 -*-
"""R1150：敏感题筛选（杠杆 B）——找出「排序改动真能抬回合格答案」的题。

R1149 量化出功效瓶颈：95 条计分样本只有 2 条类别翻转，真提升也有 85.8% 概率被否；
补法之一是定向富集，把翻转率从 2.11% 提到 5.73%（2.7 倍）。但**不是所有题都值得富集**：
敏感 ≠ 可检出（R1149 实测转化率仅 9.1%），随机扩语料几乎不涨功效。

本模块按 R906 探针的阶段归因把题分桶，只有**过了全部闸门却被 margin/cap 切掉**
（`passed_gates` 且未进注入）那一类，才是排序改动有机会抬回窗内的题：
  · hit_gate / rare_gate / exposure_immune → 被闸门挡住，改排序救不回来；
  · not_in_pool → 召回上限问题，候选池里根本没有；
  · missing_in_db → 期望答案已失效，是坏样本不是敏感题。

只读纪律：候选池走 search_memories(limit=40, count_hits=False, gate=False)，
生产最终名单直接取 R1148 已落盘工件的 got_map，**不重跑 prompt_recall**，
因此不写 inject_count/use_count、不动真库、不改分母。

口径前提（R1149 勘察实锤）：RECALL_PICK_CAP=3 / RECORD_CAP=2，而 recall_eval._classify
的计分窗是每路各自 top3，故返回列表 ≤5 条整个落在窗内——工件里没有第 4 位以后的名次，
「合格答案排第几」只能到截断前候选池里算，这也是本模块必须读库的原因。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import _console  # noqa: E402,F401  控制台 UTF-8 守卫（R222 全仓纪律）
import ab_power as pw  # noqa: E402

# 阶段 → 桶。未知阶段一律 needs_review，绝不静默当成可抬回（宁可少报不可假报）。
_BUCKETS = {
    "injected": "already_hit",
    "semantic_bridge": "already_hit",
    "passed_gates": "liftable",
    "hit_gate": "gate_blocked",
    "rare_gate": "gate_blocked",
    "exposure_immune": "gate_blocked",
    "not_in_pool": "pool_miss",
    "missing_in_db": "invalid",
    "inconsistent": "needs_review",
    "unsupported_record_path": "unsupported",
}


def bucket_of(stage: str) -> str:
    return _BUCKETS.get(str(stage), "needs_review")


def required_rate(n: int, target_gain: int, power: float = 0.8) -> float:
    """固定样本量 n，要有 power 的把握攒够 target_gain 条净胜，所需的最小翻转率。

    required_n 的反问题：R1149 用它算出 n=95 需 5.73%/8.19%。二分在 [0,1] 上，
    概率一律走 ab_power.binom_tail（精确二项），不另立公式。
    """
    if n <= 0 or target_gain <= 0:
        return 1.0
    if target_gain > n:
        return float("inf")
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if pw.binom_tail(n, mid, target_gain) >= power:
            hi = mid
        else:
            lo = mid
    return hi


def enrichment_plan(n_liftable: int, power: float = 0.8) -> dict:
    """把「可抬回题有多少条」翻译成「富集后需要多高的抬回比例才够功效」。

    feasible 以 McNemar 为准（更严的那条）：需要的净胜条数超过可用题数就是不可能，
    必须显式判不可行，而不是靠放宽闸门或缩分母凑显著。
    """
    n = max(0, int(n_liftable))
    if n == 0:
        return {"n": 0, "need_gain_boot": None, "need_gain_mcnemar": None,
                "lift_rate_boot": None, "lift_rate_mcnemar": None,
                "feasible_boot": False, "feasible": False}
    nb = pw.min_gain_bootstrap(n)
    nm = pw.min_gain_mcnemar()
    rb = required_rate(n, nb) if nb else float("inf")
    rm = required_rate(n, nm)
    return {"n": n, "need_gain_boot": nb, "need_gain_mcnemar": nm,
            "lift_rate_boot": round(rb, 4), "lift_rate_mcnemar": round(rm, 4),
            "feasible_boot": bool(nb and nb <= n), "feasible": nm <= n}


# 一题多个合格答案时按此优先级归一个桶。excluded_leak 最高：分母由基准档 leak 判定
# 锁定（R1074 纪律），被排除的污染题绝不允许回到富集集（记忆 #568 的分母游戏）。
# needs_review 次之：诊断与生产不一致的题整条都不可信（R906「不许当结论用」）。
_CASE_PRIORITY = ("excluded_leak", "needs_review", "already_hit", "liftable",
                  "gate_blocked", "pool_miss", "invalid", "unsupported")


def summarize(rows: list) -> dict:
    """按**题**聚合，不按答案行。

    评测单位是 query：_classify 只要任一合格答案进窗就判 hit，所以一题多个答案
    必须归一个桶。R1150 首跑按答案行计数，把例23（两个合格答案）算成两条，
    17 道题虚报成 18 条 → 富集算术的分母偏大、所需抬回比例被低估。
    """
    by_case = {}
    for r in rows:
        by_case.setdefault(r["case"], set()).add(r["bucket"])
    counts, liftable = {}, []
    for case in sorted(by_case):
        buckets = by_case[case]
        win = next((b for b in _CASE_PRIORITY if b in buckets), "needs_review")
        counts[win] = counts.get(win, 0) + 1
        if win == "liftable":
            liftable.append(case)
    return {"total": len(by_case), "answer_rows": len(rows), "counts": counts,
            "liftable_cases": liftable, "plan": enrichment_plan(len(liftable))}


def enrich_report(artifact: str, summary: dict) -> dict:
    """按档核对「增益是否落在 liftable 桶内」，并算富集后的翻转率与定向扩量目标。

    翻转率一律**同档对比**：子集 discordant / 子集题数，对比全集 discordant / 全集计分数。
    R1150 首版拿 gate0 的子集比例除以生产档的全集 2.11% 报「8.9 倍」——分子分母不同档，
    倍数是凑出来的，已改。增益从 per_case 独立复算，再与 harness 自己的 verdict 对账，
    不一致显式标 agree_with_verdict=False，不静默采信任一方。

    R1151：liftable 里出现**基准档 per_case 之外**的题号时直接抛错。旧明细（16 条、
    含被 leak 排除的例8）就是这样把污染题算进分母、把所需抬回比例算低的；分母由
    基准档锁定（R1074），越界的题号只能是明细过期或口径错，不许静默计入。
    """
    d = json.loads(Path(artifact).read_text(encoding="utf-8"))
    off = d["results"][0]                      # harness 纪律：results[0] = off
    lift = set(summary["liftable_cases"])
    n_sub = len(lift)
    base = {int(i): c for i, c, _ in (off.get("per_case") or [])}
    outside = sorted(i for i in lift if i not in base)
    if outside:
        raise ValueError(
            f"liftable 题 {outside} 不在基准档 per_case 里：明细与工件不同批，"
            f"或污染题混进了富集集（分母由基准档锁定）")
    plan = summary.get("plan") or enrichment_plan(n_sub)
    configs = []
    for res in d["results"][1:]:
        cand = {int(i): c for i, c, _ in (res.get("per_case") or [])}
        gains, losses, scored = [], [], 0
        for i in sorted(base):
            if i not in cand:
                continue
            b, c = base[i], cand[i]
            if b == "ERROR" or c == "ERROR":   # ERROR 两侧都剔除，不污染分母
                continue
            scored += 1
            if b != "hit" and c == "hit":
                gains.append(i)
            elif b == "hit" and c != "hit":
                losses.append(i)
        v = res.get("verdict") or {}
        vg = sorted(int(x[0]) for x in (v.get("gained") or []))
        vl = sorted(int(x[0]) for x in (v.get("lost") or []))
        sub_g = [i for i in gains if i in lift]
        sub_l = [i for i in losses if i in lift]
        full_rate = (len(gains) + len(losses)) / scored if scored else 0.0
        sub_rate = (len(sub_g) + len(sub_l)) / n_sub if n_sub else 0.0
        nb = plan.get("need_gain_boot")
        net = len(sub_g) - len(sub_l)
        configs.append({
            "label": res.get("label"), "scored_n": scored,
            "gains": gains, "losses": losses,
            "in_liftable": sub_g, "loss_in_liftable": sub_l,
            "precision": (len(sub_g) / len(gains)) if gains else None,
            "agree_with_verdict": gains == vg and losses == vl,
            "subset_n": n_sub,
            # 翻转率保留全精度：required_n 在功效边界上对 1e-5 的舍入敏感
            # （0.0211 → 374，精确 2/95 → 375），舍入只许发生在显示层。
            "subset_flip_rate": sub_rate,
            "full_flip_rate": full_rate,
            "flip_multiple": round(sub_rate / full_rate, 1) if full_rate else None,
            "net_gain": net, "need_gain_boot": nb,
            "enough_boot": bool(nb and net >= nb),
        })
    best = max((c["subset_flip_rate"] for c in configs), default=0.0)
    nb, nm = plan.get("need_gain_boot"), plan.get("need_gain_mcnemar")
    # 随机扩对照必须**同档**：拿 gate0 的全集翻转率去冒充 R1149 基于生产档 2.11%
    # 算出的 261，会把省力倍数吹大。每档各算各的。
    expansion = []
    for c in configs:
        rb = pw.required_n(c["subset_flip_rate"], nb) if nb else None
        rm = pw.required_n(c["subset_flip_rate"], nm) if nm else None
        fb = pw.required_n(c["full_flip_rate"], nb) if nb else None
        fm = pw.required_n(c["full_flip_rate"], nm) if nm else None
        expansion.append({
            "label": c["label"], "lift_rate": c["subset_flip_rate"],
            "full_rate": c["full_flip_rate"],
            "n_boot": rb, "n_mcnemar": rm,
            "random_n_boot": fb, "random_n_mcnemar": fm,
            "saving_boot": round(fb / rb, 1) if (rb and fb) else None,
            "saving_mcnemar": round(fm / rm, 1) if (rm and fm) else None,
        })
    return {"liftable_cases": sorted(lift), "subset_n": n_sub, "plan": plan,
            "configs": configs, "best_subset_flip_rate": best,
            "expansion": expansion}


def artifact_sha256(artifact) -> str:
    """评测工件的 sha256，用来把明细钉死在「同一批」上。"""
    return hashlib.sha256(Path(artifact).read_bytes()).hexdigest()


def detail_path(artifact):
    """明细路径恒在工件旁边（与 R1150 一致），不随 cwd 漂移。"""
    return Path(artifact).resolve().with_suffix(".sensitive.json")


def check_summary(summary: dict, rows=None) -> list:
    """明细自检：返回问题列表，空列表=可落盘/可用。

    R1151 现场教训：13:26 那份旧明细写的是 `liftable=16`（含被 leak 排除的例8），
    而 13:38 修好后的跑写到了另一个目录，两份同名文件共存；`--enrich` 按路径取到
    哪份就用哪份，没有任何一份能证明自己是**当前工件**跑出来的。
    """
    problems = []
    counts = summary.get("counts") or {}
    total = int(summary.get("total") or 0)
    try:
        summed = sum(int(v) for v in counts.values())
    except (TypeError, ValueError):
        return ["counts 里有非整数"]
    if summed != total:
        problems.append(f"各桶之和 {summed} ≠ 题数 {total}")
    lift = [int(x) for x in (summary.get("liftable_cases") or [])]
    if len(set(lift)) != len(lift):
        problems.append(f"liftable 题号有重复：{lift}")
    if int(counts.get("liftable", 0)) != len(lift):
        problems.append(f"counts.liftable={counts.get('liftable')} 与清单长度 {len(lift)} 不符")
    known = {r["case"] for r in rows} if rows is not None else set(lift)
    unknown = sorted(set(lift) - known)
    if unknown:
        problems.append(f"liftable 含明细里没有的题号 {unknown}")
    if rows is not None:
        leak = {r["case"] for r in rows if r.get("bucket") == "excluded_leak"}
        bad = sorted(set(lift) & leak)
        if bad:
            problems.append(f"liftable 含被 leak 排除的污染题 {bad}（分母游戏，禁止）")
    return problems


def write_detail(artifact, root: str, summary: dict, rows: list):
    """落明细：先自检，再带工件指纹写盘。自检不过就抛错，不写坏件。"""
    problems = check_summary(summary, rows)
    if problems:
        raise ValueError("明细自检失败：" + "；".join(problems))
    p = detail_path(artifact)
    payload = {"schema": 2, "root": root,
               "artifact": {"path": str(Path(artifact).resolve()),
                            "sha256": artifact_sha256(artifact)},
               "summary": summary, "rows": rows}
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


class StaleDetailError(RuntimeError):
    """明细与当前工件不是同一批（或缺指纹/自检不过）——拒绝使用，绝不静默照算。"""


def load_detail(artifact) -> dict:
    """读明细并核验「同一批」：指纹不符/缺指纹/自检不过一律抛 StaleDetailError。"""
    p = detail_path(artifact)
    if not p.is_file():
        raise StaleDetailError(f"明细不存在：{p}")
    d = json.loads(p.read_text(encoding="utf-8"))
    meta = d.get("artifact") or {}
    if not meta.get("sha256"):
        raise StaleDetailError(f"明细 {p.name} 没有工件指纹（R1151 之前的旧格式）")
    if meta["sha256"] != artifact_sha256(artifact):
        raise StaleDetailError(f"明细 {p.name} 与工件不同批（指纹不符）")
    problems = check_summary(d.get("summary") or {}, d.get("rows"))
    if problems:
        raise StaleDetailError("明细自检不过：" + "；".join(problems))
    return d


def screen(root: str, artifact: str, cases=None) -> list:
    """只读遍历：对每条题取截断前候选池做阶段归因，生产名单取自工件 off 档。"""
    import brain
    import recall_eval as ev
    import gap_diagnose_r906 as gd
    import _ab_common as ab

    cases = ev.CASES if cases is None else cases
    d = json.loads(Path(artifact).read_text(encoding="utf-8"))
    off = d["results"][0]                      # harness 纪律：configs[0] = off
    got = {str(k): v for k, v in (off.get("got_map") or {}).items()}
    # 分母由基准档锁定：per_case 里没有的题就是被 leak 判定排除的污染题，
    # 不许因为探针说它 passed_gates 就放回富集集（R1150 实跑：例8 正是这样混进来的）。
    scored = {int(i) for i, _, _ in (off.get("per_case") or [])}
    rows = []
    for no, case in enumerate(cases, 1):
        prompt = case[0]
        golden = ab.golden_set(case)
        mem_ids = [cid for k, cid in golden if k == "mem"]
        final_mem = [cid for k, cid in got.get(str(no), []) if k == "mem"]
        # 把工件里的最终名单喂给探针 → 探针不再调 prompt_recall，全程只读
        recall_out = {"memory_ids": final_mem, "semantic_bridge": 0}
        if scored and no not in scored:
            rows.append({"case": no, "prompt": prompt, "id": mem_ids[0] if mem_ids else None,
                         "bucket": "excluded_leak", "stage": "baseline_leak_excluded",
                         "pool_rank": None, "pool_size": None})
            continue
        if not mem_ids:
            rows.append({"case": no, "prompt": prompt, "id": None,
                         "bucket": "unsupported", "stage": "unsupported_record_path",
                         "pool_rank": None, "pool_size": None})
            continue
        try:
            rep = gd.diagnose_one(root, prompt, [("mem", i) for i in mem_ids],
                                  recall_out=recall_out)
        except Exception as exc:                # noqa: BLE001 探针失败不许伪造分类
            rows.append({"case": no, "prompt": prompt, "id": mem_ids[0],
                         "bucket": "needs_review", "stage": f"probe_error:{exc}",
                         "pool_rank": None, "pool_size": None})
            continue
        pool = rep.get("final_ids") or []
        for a in rep["answers"]:
            mid = int(a["id"])
            rank = None
            if a.get("exists") and a.get("status") == "active":
                # 池内名次按探针取到的候选顺序算；不在池里就没有名次
                rank = _pool_rank(root, prompt, mid)
            rows.append({"case": no, "prompt": prompt, "id": mid,
                         "bucket": bucket_of(a["stage"]), "stage": a["stage"],
                         "pool_rank": rank, "pool_size": rep.get("pool_size"),
                         "in_final": bool(a.get("in_final")),
                         "consistent": bool(a.get("consistent", True))})
    return rows


def _pool_rank(root: str, prompt: str, mid: int):
    """合格答案在 40 条截断前候选池里的 1 基名次；不在池返回 None。只读。"""
    import brain
    terms = brain.extract_prompt_terms(prompt)
    query = " ".join(t for t, _ in terms)
    try:
        mems = brain.search_memories(root, query, limit=brain.RECALL_POOL_LIMIT,
                                     count_hits=False, semantic=False, gate=False)
    except Exception:                           # noqa: BLE001 读库失败不改名次
        return None
    for i, r in enumerate(mems, 1):
        if int(r.get("id") or 0) == int(mid):
            return i
    return None


def print_enrich(rep: dict) -> None:
    lift = rep["liftable_cases"]
    print(f"liftable 题集 {lift} 共 {rep['subset_n']}")
    print()
    for c in rep["configs"]:
        prec = "n/a" if c["precision"] is None else f"{c['precision']:.0%}"
        print(f"[{c['label']}] 增益{c['gains']} 其中落在 liftable 桶内 {c['in_liftable']}"
              f" → 命中率 {len(c['in_liftable'])}/{len(c['gains'])}（{prec}）")
        print(f"    负例{c['losses']} 其中落在桶内 {c['loss_in_liftable']}")
        print(f"    与 harness verdict 对账：{'一致' if c['agree_with_verdict'] else '不一致 ✗'}")
        print(f"    只用这 {c['subset_n']} 道题做评测集：翻转率={c['subset_flip_rate']:.2%}"
              f"（同档全集 {c['full_flip_rate']:.2%} 的 {c['flip_multiple']} 倍）")
        print(f"    n={c['subset_n']} boot 需 g>={c['need_gain_boot']}，"
              f"实际净胜 g={c['net_gain']} → {'够' if c['enough_boot'] else '仍不够'}")
    print()
    print("=== 定向扩语料的量化目标（B101 新口径，逐档同档对照）===")
    nb, nm = rep["plan"]["need_gain_boot"], rep["plan"]["need_gain_mcnemar"]
    for e in rep["expansion"]:
        print(f"[{e['label']}] 实测抬回比例 {e['lift_rate']:.2%}"
              f"（同档全集 {e['full_rate']:.2%}）")
        for key, rkey, skey, g in (("n_boot", "random_n_boot", "saving_boot", nb),
                                   ("n_mcnemar", "random_n_mcnemar", "saving_mcnemar", nm)):
            n, rnd = e[key], e[rkey]
            if n is None:
                print(f"  要 80% 把握攒够 g>={g} → 该比例下不可能")
                continue
            print(f"  要 80% 把握攒够 g>={g} → 需 liftable 题 n≈{n}"
                  f"（现有 {rep['subset_n']}，还差 {max(0, n - rep['subset_n'])}）"
                  f"；同档随机扩需 n≈{rnd} → 省力 {e[skey]} 倍")
    print("注：倍数与随机扩对照一律同档，不跨档借参考值（R1149 的 261/375 基于生产档 2.11%）。")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    enrich_only = "--enrich" in argv
    argv = [a for a in argv if a != "--enrich"]
    art = argv[0] if argv else str(
        Path(__file__).resolve().parent.parent / "output"
        / "R1148-rrf-gate-recheck-2026-11-13.txt.json")
    root = argv[1] if len(argv) > 1 else ""
    import recall_eval as ev
    root = root or str(ev._brain_root())
    det_path = detail_path(art)
    if enrich_only:
        # 富集报告只吃已落盘的分桶明细，不重跑探针（也就不会再读库）。
        # 但必须核验明细是不是**这一份工件**跑出来的：旧明细会把 liftable 报成 16 条
        # （含被 leak 排除的例8），照算就是分母游戏（R1151 现场实锤）。
        try:
            det = load_detail(art)
        except (StaleDetailError, OSError, ValueError) as exc:
            print(f"✗ 明细不可用：{exc}")
            print(f"  先重算：python tools/ab_sensitive.py {art}")
            return 2
        print_enrich(enrich_report(art, det["summary"]))
        return 0
    rows = screen(root, art)
    s = summarize(rows)
    print(f"== R1150 敏感题筛选（只读）==  真库 {root}")
    print(f"题数 {s['total']}  分桶 {json.dumps(s['counts'], ensure_ascii=False)}")
    print(f"可抬回题（passed_gates 未进注入）{len(s['liftable_cases'])} 条：{s['liftable_cases']}")
    p = s["plan"]
    print(f"富集算术：n={p['n']} boot 需 g>={p['need_gain_boot']} / McNemar 需 g>={p['need_gain_mcnemar']}")
    print(f"  所需抬回比例 boot={p['lift_rate_boot']} McNemar={p['lift_rate_mcnemar']}"
          f"  可行(严口径)={p['feasible']}")
    for r in rows:
        if r["bucket"] in ("liftable", "needs_review"):
            print(f"  例{r['case']:>3} mem#{r['id']} stage={r['stage']} "
                  f"池内名次={r['pool_rank']}/{r['pool_size']} | {r['prompt'][:44]}")
    det_path = write_detail(art, root, s, rows)
    print(f"明细已落 {det_path}（含工件指纹）")
    rep = enrich_report(art, s)
    Path(art).with_suffix(".enrich.json").write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print()
    print_enrich(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())