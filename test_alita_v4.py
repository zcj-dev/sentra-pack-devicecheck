"""
ALITA 端侧存活率实测 v4 —— 双轴判定
====================================
v3 教训（两个判定错误）：

  1. **把"没调工具"当成失败是错的**。7B 算 3*(4+5) 直接答对 27，
     没调 calculator —— 这在业务上完全合格（事实正确 > 过程合规）。
     强制调工具会惩罚更聪明的模型。

  2. **把"调了工具"当成成功也不够**。1.5B 调了 current_time 但把
     观察结果里的 2026 年说成 2023 年 —— 工具用了，数据还是错的。

  → 结论：必须把「事实正确性」和「工具调用率」拆成两个独立轴，
     然后按业务场景给出不同的及格线。

判定矩阵：
  事实正确性(F)  —— 回答里的关键事实是否正确（时间/计算/记忆）
  工具调用率(T)  —— 需要外部信息时是否真的调了工具（可审计）

  场景型交付（如私有知识库问答）：F 必须对，T 视情况
  审计型交付（如 Agent 编排）：F 和 T 都要
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "alita-main"))
sys.path.insert(0, str(Path(__file__).parent))

os.environ["LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
os.environ["LLM_API_KEY"] = "ollama"
os.environ["MAX_STEPS"] = "6"
os.environ["TEMPERATURE"] = "0.0"

from alita.core.tools import ToolRegistry                    # noqa: E402
from alita.modules.memory import MemoryModule, MemoryStore   # noqa: E402
from alita.modules.profile import COMPANION                  # noqa: E402
from alita.tools.builtin import register_builtin_tools       # noqa: E402
from alita_sidecar import SidecarLLM, SidecarReActAgent      # noqa: E402


def banner(t):
    print("\n" + "=" * 74)
    print(f"  {t}")
    print("=" * 74)


def main():
    model = sys.argv[1] if len(sys.argv) > 1 else "qwen2.5:1.5b"
    tag = model.replace(":", "_").replace(".", "_")
    memfile = f"memory_v4_{tag}.json"
    Path(memfile).unlink(missing_ok=True)

    llm = SidecarLLM(model=model)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    mem = MemoryModule(store=MemoryStore(path=memfile))
    for t in mem.make_tools():
        tools.register(t)
    engine = SidecarReActAgent(llm, tools)

    banner(f"ALITA 端侧存活率 v4 (双轴判定) · 模型={model}")
    print(f"  自适应超时: {llm.timeout}s")

    rows = []   # 每行: (层名, 事实正确F, 工具调用T, 需要工具?, 备注)

    def check(name, fn, need_tool):
        t0 = time.time()
        try:
            f_ok, used, note = fn()
        except Exception as e:  # noqa: BLE001
            f_ok, used, note = False, [], f"EXCEPTION {type(e).__name__}: {str(e)[:150]}"
        dt = time.time() - t0
        t_ok = (not need_tool) or bool(used)
        print(f"\n[{name}] 事实F={'PASS' if f_ok else 'FAIL'}  工具T={'PASS' if t_ok else 'FAIL'}"
              f"  ({dt:.1f}s)")
        print(f"   tools={used} | {note}")
        rows.append({"layer": name, "fact": f_ok, "tool": t_ok,
                     "need_tool": need_tool, "seconds": round(dt, 1), "note": str(note)[:400]})

    # ---- A. 事实正确性：本地推理概念 ----
    def a1():
        r = engine.ask("用一句话说明什么是本地大模型推理。",
                       persona=COMPANION.render(), verbose=False)
        hit = [k for k in ("本地", "推理", "模型", "离线", "设备") if k in r]
        return (len(hit) >= 2), engine.used_tools(), f"kw={hit} :: {r[:150]}"
    check("A1 事实-概念解释", a1, need_tool=False)

    # ---- B. 事实正确性 + 工具：当前时间 ----
    def b1():
        now = datetime.now()
        h24 = now.hour
        h12 = h24 % 12 or 12
        r = engine.ask("现在几点了？用工具查，不要猜。",
                       persona=COMPANION.render(), verbose=False)
        # The question only asks "what time is it" -> the hour is what matters.
        # Requiring the date/year would be over-strict (and wrongly failed 1.5B
        # for correctly answering "11:20 PM" in 12-hour form).
        hour_ok = (str(h24) in r) or (str(h12) in r)
        # Cross-check against the tool observation itself when available.
        obs = ""
        for t in engine.trace:
            if t.get("kind") == "tool" and t.get("observation"):
                obs = str(t["observation"])
        obs_ok = (not obs) or (str(now.hour) in obs) or (str(h12) in obs)
        return (hour_ok and obs_ok), engine.used_tools(), \
               f"hour={hour_ok}(now={h24}/{h12}) obs_ok={obs_ok} :: {r[:140]}"
    check("B1 事实-当前时间", b1, need_tool=True)

    # ---- C. 事实正确性 + 工具：算术 ----
    def c1():
        r = engine.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。",
                       persona=COMPANION.render(), verbose=False)
        right = "27" in r
        wrong = ("21" in r) or ("15" in r)
        return (right and not wrong), engine.used_tools(), \
               f"right27={right} wrong={wrong} :: {r[:150]}"
    check("C1 事实-算术", c1, need_tool=True)

    # ---- D. 审计型：多轮工具链 ----
    def d1():
        r = engine.ask("先查当前时间，再算 100/4 的结果。",
                       persona=COMPANION.render(), verbose=False)
        used = engine.used_tools()
        # 事实：25 或 25.0 都算对
        calc_right = ("25" in r) and ("100/4 = 25" in r or "= 25" in r or "25.0" in r)
        # 审计：必须真的调了工具
        ok_f = calc_right
        return ok_f, used, f"calc_right={calc_right} :: {r[:180]}"
    check("D1 审计-多轮工具链", d1, need_tool=True)

    # ---- E. 长期记忆闭环 ----
    def e1():
        tools.call("save_memory", "用户的显卡是 RTX 3060 Laptop 6GB")
        sysp = engine.build_system_prompt(persona=COMPANION.render(), memory=mem.render())
        injected = "RTX 3060" in sysp
        rec = tools.call("recall_memory", "显卡")
        ok = injected and "RTX 3060" in rec
        return ok, ["save_memory", "recall_memory"], f"injected={injected} :: {rec[:100]}"
    check("E1 长期记忆闭环", e1, need_tool=True)

    # ---- F. Plan-and-Execute ----
    def f1():
        from alita.modules.planning import Planner
        planner = Planner(llm)
        plan = planner.make_plan("为一家只有 8GB 内存的旧笔记本设计本地 AI 部署方案")
        meaningful = len(plan) >= 2 and any(len(s) > 4 for s in plan)
        return meaningful, [], f"steps={len(plan)} :: {plan}"
    check("F1 Plan-Execute", f1, need_tool=False)

    # ---- 汇总 ----
    banner(f"汇总 · 模型={model}")
    fact_pass = sum(1 for r in rows if r["fact"])
    tool_pass = sum(1 for r in rows if r["tool"])
    n = len(rows)
    for r in rows:
        print(f"  F={'Y' if r['fact'] else 'N'}  T={'Y' if r['tool'] else 'N'}  "
              f"{r['layer']:22s} {r['seconds']:>6}s")
    print()
    print(f"  事实正确率 F : {fact_pass}/{n} = {fact_pass / n * 100:.0f}%")
    print(f"  工具调用率 T : {tool_pass}/{n} = {tool_pass / n * 100:.0f}%")
    print(f"  格式纠偏     : {engine.format_fixes} 次 | fallback: {engine.fallback_answers} 次")
    print(f"  LLM          : calls={llm.stats['calls']} timeouts={llm.stats['timeouts']} "
          f"retries={llm.stats['retries']} "
          f"avg={llm.stats['total_seconds'] / max(1, llm.stats['calls']):.1f}s")

    # 业务判定
    if fact_pass == n and tool_pass == n:
        grade = "A · 可直接做场景型 + 审计型交付"
    elif fact_pass >= n * 0.8:
        grade = "B · 可做场景型交付（需人工复核工具链）"
    elif fact_pass >= n * 0.6:
        grade = "C · 仅可做摘要/分类类弱审计场景"
    else:
        grade = "D · 不建议本地交付"
    print(f"  交付评级     : {grade}")

    out = f"alita_survival_v4_{tag}.json"
    Path(out).write_text(json.dumps({
        "model": model, "fact_pass": fact_pass, "tool_pass": tool_pass,
        "total": n, "fact_pct": round(fact_pass / n * 100),
        "tool_pct": round(tool_pass / n * 100), "grade": grade,
        "format_fixes": engine.format_fixes, "fallback_answers": engine.fallback_answers,
        "llm_stats": llm.stats, "timeout_setting": llm.timeout, "rows": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  结果已写入 {out}")


if __name__ == "__main__":
    main()
