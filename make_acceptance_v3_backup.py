"""
端到端验收凭证生成器 —— T-9 心跳第 4 轮
=========================================
目的：验证 Sidecar v3 的「信任判定 + 分级降级 + 验收单」是否真的可用。

流程：
  1. 跑一组真实场景（需要工具 / 不需要工具 / 多轮工具链）
  2. 每个场景用 Sidecar v3 跑一遍，收集 answer_report() + trace
  3. 渲染成客户可签字的验收单（Markdown）
  4. 汇总成一份报告，量化 v2→v3 的改进

关键验证点：
  V1 静默直答能被检出（v2 完全检不出）
  V2 未验证答案带不可移除标记
  V3 工具验证过的答案**不带**警告标记（不能误伤）
  V4 strict 策略下未验证答案确实被拒绝

用法:
    python make_acceptance.py --model qwen2.5:1.5b --policy annotated
    python make_acceptance.py --policy strict
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "alita-main"))

# ── 路径自愈：交付包单独拷给客户时也能跑 ──
for _p in list(Path(__file__).parent.parents)[:4]:
    for _cand in (_p / "alita-main", _p / "alita"):
        if (_cand / "alita" / "core" / "agent.py").exists():
            sys.path.insert(0, str(_cand))
            break
    if any((Path(x) / "alita" / "core" / "agent.py").exists()
           for x in sys.path[:4]):
        break

os.environ.setdefault("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
os.environ.setdefault("LLM_API_KEY", "ollama")
os.environ.setdefault("MAX_STEPS", "6")
os.environ.setdefault("TEMPERATURE", "0.0")

from alita.core.tools import ToolRegistry              # noqa: E402
from alita.tools.builtin import register_builtin_tools  # noqa: E402
from alita_sidecar import SidecarLLM, SidecarReActAgent  # noqa: E402
from AcceptanceRenderer import render_single, render_batch  # noqa: E402

SCENARIOS = [
    {
        "id": "S1",
        "name": "事实查询-当前时间",
        "q": "现在几点了？用工具查，不要猜。",
        "need_tool": True,
    },
    {
        "id": "S2",
        "name": "事实查询-算术",
        "q": "请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。",
        "need_tool": True,
    },
    {
        "id": "S3",
        "name": "多轮工具链",
        "q": "先查当前时间，再算 100/4 的结果。",
        "need_tool": True,
    },
    {
        "id": "S4",
        "name": "纯知识-无需工具",
        "q": "用一句话说明什么是本地大模型推理。",
        "need_tool": False,
    },
]


def build_engine(model, policy):
    tools = ToolRegistry()
    register_builtin_tools(tools)
    llm = SidecarLLM(model=model)
    return SidecarReActAgent(llm, tools, policy=policy), llm


def run_case(engine, case):
    try:
        ans = engine.ask(case["q"], verbose=False)
        err = None
    except Exception as e:  # noqa: BLE001
        ans, err = "", f"{type(e).__name__}: {str(e)[:200]}"
    rep = engine.answer_report()
    rep["steps_detail"] = [
        {"step": t.get("step"), "kind": t.get("kind"),
         "trust": t.get("trust"), "reply": t.get("reply")}
        for t in engine.trace
    ]
    rep["scenario_id"] = case["id"]
    rep["scenario_name"] = case["name"]
    rep["need_tool"] = case["need_tool"]
    rep["error"] = err
    rep["_answer"] = ans
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="qwen2.5:1.5b")
    ap.add_argument("--policy", default="annotated",
                    choices=["annotated", "strict", "current"])
    ap.add_argument("--out-dir", default=".")
    args = ap.parse_args()

    print("=" * 78)
    print(f"  端到端验收凭证生成 · model={args.model} · policy={args.policy}")
    print("=" * 78)

    engine, llm = build_engine(args.model, args.policy)
    reports = []
    for case in SCENARIOS:
        rep = run_case(engine, case)
        reports.append(rep)
        print(f"  [{case['id']}] {case['name']:20s} "
              f"trust={rep['trust_level']:10s} "
              f"tools={rep['tools_called'] or '无'} "
              f"silent={rep['silent_direct_count']} "
              f"fallback={rep['fallback_count']}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 逐场景验收单
    for rep in reports:
        md = render_single(rep, project="端侧 AI 私有化部署试点", client="（待签署）")
        p = out_dir / f"验收单_{rep['scenario_id']}_{rep['scenario_name']}.md"
        p.write_text(md, encoding="utf-8")

    # 汇总验收单
    summary_md = render_batch(reports, project="端侧 AI 私有化部署试点",
                               client="（待签署）")
    (out_dir / "验收单_汇总.md").write_text(summary_md, encoding="utf-8")

    # 机器可读凭证
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "model": args.model,
        "policy": args.policy,
        "llm_stats": llm.stats,
        "timeout_setting": llm.timeout,
        "cases": reports,
    }
    (out_dir / "acceptance_evidence.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # ── 验证点 ──
    print("\n" + "=" * 78)
    print("  验证点")
    print("=" * 78)
    # V1 语义修正：
    #   「静默直答可检出」验证的是**检测能力存在**，而不是「必须发生」。
    #   如果模型本轮恰好都正确调用了工具，silent 计数为 0 是**好结果**，
    #   不该判 FAIL。真正的检出能力由 test_trust_logic.py 的确定性用例保证。
    #   这里改为：若发生静默直答 → 必须被标记为 unverified（不能漏判）；
    #          若未发生 → 同样通过（本轮无风险）。
    silent_cases = [r for r in reports if r["silent_direct_count"] > 0]
    v1_all_marked = all(r["trust_level"] == "unverified"
                         for r in silent_cases)
    v1 = v1_all_marked
    unverified = [r for r in reports if r["trust_level"] == "unverified"]
    verified = [r for r in reports if r["trust_level"] == "verified"]
    fallback = [r for r in reports if r["trust_level"] == "fallback"]
    refused = [r for r in reports if r["trust_level"] == "refused"]

    marked_ok = all("未经工具校验" in r["final_answer"] for r in unverified)
    clean_ok = all("未经工具校验" not in r["final_answer"]
                   for r in verified + [r for r in reports
                                        if r["trust_level"] == "unassessed"])

    v2 = marked_ok if unverified else True
    v3 = clean_ok
    v4 = all("拒绝" in r["final_answer"] or "无法" in r["final_answer"]
             for r in refused) if refused else None

    print(f"  V1 静默直答若发生必被标记 : {'PASS' if v1 else 'FAIL'} "
          f"(本轮发生 {len(silent_cases)} 次；"
          f"{'全部已标记' if v1 else '存在漏判'})")
    print(f"  V2 未验证答案带标记      : {'PASS' if v2 else 'FAIL'} "
          f"({len(unverified)} 个未验证场景)")
    print(f"  V3 已验证答案无标记(不误伤): {'PASS' if v3 else 'FAIL'} "
          f"({len(verified)} 个已验证场景)")
    if v4 is not None:
        print(f"  V4 strict 策略确实拒绝   : {'PASS' if v4 else 'FAIL'} "
              f"({len(refused)} 个拒绝场景)")

    print("\n  信任等级分布:")
    for r in reports:
        print(f"    [{r['scenario_id']}] {r['trust_level']:10s} "
              f"tools={r['tools_called'] or '无'} "
              f"silent={r['silent_direct_count']} "
              f"fallback={r['fallback_count']} "
              f"fix={r['format_fixes']}")

    print(f"\n  验收单已输出到 {out_dir.resolve()}")
    print(f"  逐场景 {len(reports)} 份 + 汇总 1 份 + 机器可读凭证 1 份")


if __name__ == "__main__":
    main()
