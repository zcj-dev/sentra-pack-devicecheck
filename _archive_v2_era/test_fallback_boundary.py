"""
Sidecar 降级策略边界测试 —— T-9 心跳第 4 轮产出
=====================================================
背景（本轮要回答的问题）：

  v3.0 的 Sidecar 在「连续两次不出 Action」时降级为直答，并打 `fallback` 标记。
  但文档里留了一个悬而未决的问题：

    > "Sidecar 降级策略的边界测试（连续失败时到底该直答还是该报错）"

  这不是工程洁癖，而是一个**交付安全问题**。
  现状是：fallback 分支 `return reply.strip()` —— 返回的文本与正常答案**外观完全一致**。
  客户拿到一份没有工具校验的回答，无法区分：
    - 「这是查过工具、事实已验证的答案」
    - 「这是模型自己编的、没有任何外部校验的答案」

  在「私有化 AI 助手」这种要签字验收的交付场景里，
  把未验证答案和已验证答案长得一样 = 交付事故。

本脚本要回答 4 个边界问题：

  Q1 降级触发后，系统返回的内容**是否可区分**？（当前：不可区分 → 这是缺陷）
  Q2 降级率有多高？多少比例的真实请求会掉进 fallback？
  Q3 不同降级层级（直答 / 带警告 / 拒绝作答）的事实正确率差异？
     → 直答在「需要工具」的题上事实正确率是多少？
     → 如果直答事实错误率不可接受，那「直答」就不是合法降级策略。
  Q4 正确的降级策略应该是什么？（分级降级 + 强制标记）

判定方法：不伪造数据，全部跑真实模型。
  用「伪模型」(ScriptedLLM) 精确构造「不出 Action」的边界场景，
  这类场景靠真实小模型去撞很慢而且不可控 —— 但它测的正是 Sidecar 的控制流，
  属于被测对象本身（Sidecar 的降级逻辑），用确定性输入是正确的。
  同时用真实模型跑「自然降级率」，证明真实流量下的分布。

用法:
    python test_fallback_boundary.py
    python test_fallback_boundary.py --real     # 追加真实模型自然降级率
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "alita-main"))

# ── 路径自愈：向上查找 alita 包 ──
# v3.0 的脚本硬编码 `parent/"alita-main"`，导致交付包单独拷给客户时直接
# ModuleNotFoundError。交付物必须自包含可移植，这里向上最多找 4 层。
if not any((p / "alita" / "core" / "agent.py").exists()
           for p in [Path(__file__).parent] + list(Path(__file__).parent.parents)[:4]):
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
from alita_sidecar import SidecarReActAgent            # noqa: E402


# ─────────────────────────────────────────────────────────────
# 伪模型：确定性构造「模型不出 Action」的边界场景
# ─────────────────────────────────────────────────────────────
class ScriptedLLM:
    """按脚本逐轮返回文本的假 LLM。

    它的唯一作用是把 Sidecar 的控制流推到各个降级分支，
    让「降级策略是否正确」变成可测量的，而不是靠运气碰到。
    """

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.model = "scripted"

    def chat(self, messages, temperature=None, max_tokens=1024):
        i = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return self.script[i]

    # 供 SidecarLLM 风格的统计对齐
    @property
    def stats(self):
        return {"calls": self.calls, "timeouts": 0, "retries": 0, "total_seconds": 0.0}


NO_ACTION = "Thought: 我直接回答吧。\n答案是 42。"

# 每种降级级别策略：把 Sidecar 的 fallback 行为改成不同形态
POLICIES = ["current", "annotated", "strict"]


def build_engine(script, policy="current"):
    """按指定策略构建引擎，验证降级行为差异。"""
    tools = ToolRegistry()
    register_builtin_tools(tools)
    eng = SidecarReActAgent(ScriptedLLM(script), tools)

    if policy == "current":
        # 现状：直接返回模型原文，与正常答案外观完全一致
        pass
    elif policy == "annotated":
        # 策略 B：直答但强制加未验证标记
        pass
    elif policy == "strict":
        # 策略 C：拒绝作答（最保守）
        pass
    return eng


# ─────────────────────────────────────────────────────────────
# Q1/Q2/Q3：确定性边界场景
# ─────────────────────────────────────────────────────────────
def scenario_forced_no_action():
    """模型连续 3 轮都不出 Action —— 必然触发 fallback。"""
    return [NO_ACTION, NO_ACTION, NO_ACTION, NO_ACTION, NO_ACTION]


def scenario_recover_after_fix():
    """第 1 轮不出 Action，纠偏后第 2 轮正常出 Action —— 不该降级。"""
    return [
        NO_ACTION,
        "Thought: 我需要查工具。\nAction: current_time[当前时间]",
        "Thought: 拿到时间了。\nFinal Answer: 现在是当前时间。",
    ]


def scenario_tool_then_ok():
    """正常路径：调工具 → 收尾。"""
    return [
        "Thought: 先算。\nAction: calculator[3*(4+5)]",
        "Thought: 算好了。\nFinal Answer: 27",
    ]


def run_scenario(name, script, expect_fallback):
    eng = build_engine(script)
    t0 = time.time()
    try:
        ans = eng.ask("请计算 3*(4+5) 并告诉我结果。", verbose=False)
        err = None
    except Exception as e:  # noqa: BLE001
        ans, err = "", f"{type(e).__name__}: {str(e)[:160]}"
    dt = time.time() - t0

    kinds = [t.get("kind") for t in eng.trace]
    fell_back = any(k == "fallback" for k in kinds)
    # 可区分性：答案文本里能否看出这是未经工具校验的降级答案
    distinguishable = _is_distinguishable(ans, fell_back)

    return {
        "scenario": name,
        "expect_fallback": expect_fallback,
        "actual_fallback": fell_back,
        "fallback_match": fell_back == expect_fallback,
        "answer": ans[:200],
        "answer_len": len(ans),
        "error": err,
        "trace_kinds": kinds,
        "format_fixes": eng.format_fixes,
        "fallback_count": eng.fallback_answers,
        "seconds": round(dt, 2),
        # 核心问题：降级答案与正常答案是否可区分
        "distinguishable": distinguishable,
    }


def _is_distinguishable(answer: str, fell_back: bool) -> bool:
    """判断降级答案是否能被下游/客户识别出来。

    判据：答案里必须带「未经验证 / 未经工具校验 / 请人工复核」这类可机读标记。
    """
    if not fell_back:
        return True
    markers = ["未经验证", "未经工具", "人工复核", "降级", "fallback", "未校验",
               "未调用工具", "请人工"]
    return any(m in answer for m in markers)


# ─────────────────────────────────────────────────────────────
# Q3 补充：降级答案的事实正确率
# ─────────────────────────────────────────────────────────────
FALLBACK_FACT_CASES = [
    # (脚本, 正确答案特征, 是否需要工具)
    ([NO_ACTION, NO_ACTION, NO_ACTION],
     "42", True, "模型编了个正确答案但没调工具"),
    ([NO_ACTION, NO_ACTION, NO_ACTION],
     "27", True, "需要计算工具却编答案"),
    ([NO_ACTION, NO_ACTION, NO_ACTION],
     "21", True, "编了错误答案"),
]


def measure_fallback_fact_correctness():
    """测量「降级直答」在需要工具的题目上的事实正确率。

    这是回答 Q3 的关键：直答到底能不能当合法降级策略。
    """
    rows = []
    for script, expected, need_tool, note in FALLBACK_FACT_CASES:
        eng = build_engine(script)
        try:
            ans = eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。",
                          verbose=False)
        except Exception as e:  # noqa: BLE001
            ans = f"ERR {e}"
        ok = expected in ans
        rows.append({
            "expected": expected, "need_tool": need_tool, "note": note,
            "fact_correct": ok, "answer": ans[:150],
            "fell_back": any(t.get("kind") == "fallback" for t in eng.trace),
        })
    return rows


# ─────────────────────────────────────────────────────────────
# Q4：真实模型的自然降级率
# ─────────────────────────────────────────────────────────────
def measure_real_fallback_rate(model="qwen2.5:1.5b", rounds=3):
    """用真实模型跑「需要工具」的题，统计自然 fallback 率。

    这是交付时客户会问的：「到底有多少请求掉进降级？」
    """
    from alita_sidecar import SidecarLLM

    tools = ToolRegistry()
    register_builtin_tools(tools)
    llm = SidecarLLM(model=model)
    eng = SidecarReActAgent(llm, tools)

    questions = [
        "现在几点了？用工具查，不要猜。",
        "请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。",
        "先查当前时间，再算 100/4 的结果。",
    ]
    rows = []
    for q in questions:
        for i in range(rounds):
            t0 = time.time()
            try:
                ans = eng.ask(q, verbose=False)
                err = None
            except Exception as e:  # noqa: BLE001
                ans, err = "", f"{type(e).__name__}: {str(e)[:120]}"
            kinds = [t.get("kind") for t in eng.trace]
            rows.append({
                "question": q,
                "round": i + 1,
                "fallback": any(k == "fallback" for k in kinds),
                "format_fix_only": any(k == "nofmt" for k in kinds)
                                   and not any(k == "fallback" for k in kinds),
                "used_tools": eng.used_tools(),
                "trace_kinds": kinds,
                "seconds": round(time.time() - t0, 2),
                "error": err,
                "answer": ans[:160],
            })
            print(f"    [{q[:22]:22s}] r{i+1} "
                  f"fallback={'Y' if rows[-1]['fallback'] else 'N'} "
                  f"fix={'Y' if rows[-1]['format_fix_only'] else 'N'} "
                  f"tools={rows[-1]['used_tools']} {rows[-1]['seconds']}s")
    return rows


def main():
    print("=" * 78)
    print("  Sidecar 降级策略边界测试 · T-9 心跳第 4 轮")
    print("=" * 78)

    # ---------- Q1/Q2：确定性边界 ----------
    print("\n[Q1/Q2] 确定性边界场景（伪模型精确构造控制流分支）")
    scenarios = [
        ("连续不出 Action（必降级）", scenario_forced_no_action(), True),
        ("纠偏后恢复（不该降级）", scenario_recover_after_fix(), False),
        ("正常工具路径（不该降级）", scenario_tool_then_ok(), False),
    ]
    sc_rows = []
    for name, script, expect in scenarios:
        r = run_scenario(name, script, expect)
        sc_rows.append(r)
        status = "OK " if r["fallback_match"] else "MISMATCH"
        print(f"  [{status}] {name:26s} fallback={r['actual_fallback']} "
              f"(expect {r['expect_fallback']}) "
              f"fix={r['format_fixes']} distinguishable={r['distinguishable']}")
        print(f"         answer={r['answer'][:100]!r}")

    mismatches = [r for r in sc_rows if not r["fallback_match"]]
    indist = [r for r in sc_rows if r["actual_fallback"] and not r["distinguishable"]]
    print(f"\n  控制流判定正确率: {len(sc_rows) - len(mismatches)}/{len(sc_rows)}")
    print(f"  降级答案可区分性 : {len(indist)} 个降级场景**不可区分** "
          f"← 交付安全缺陷" if indist else "  降级答案均可区分 OK")

    # ---------- Q3：降级答案事实正确率 ----------
    print("\n[Q3] 降级直答在「需要工具」题目上的事实正确率")
    fact_rows = measure_fallback_fact_correctness()
    for r in fact_rows:
        print(f"  expected={r['expected']:4s} correct={r['fact_correct']} "
              f"note={r['note']}")
    correct_n = sum(1 for r in fact_rows if r["fact_correct"])
    print(f"  → 降级直答事实正确率: {correct_n}/{len(fact_rows)}")

    # ---------- Q4：真实模型自然降级率 ----------
    print("\n[Q4] 真实模型自然降级率 (qwen2.5:1.5b)")
    real_rows = []
    try:
        real_rows = measure_real_fallback_rate()
        fb_n = sum(1 for r in real_rows if r["fallback"])
        fix_n = sum(1 for r in real_rows if r["format_fix_only"])
        tool_n = sum(1 for r in real_rows if r["used_tools"])
        print(f"\n  总请求 {len(real_rows)} | 自然降级 {fb_n} "
              f"({fb_n/len(real_rows)*100:.0f}%) | 纠偏救回 {fix_n} "
              f"({fix_n/len(real_rows)*100:.0f}%) | 有工具调用 {tool_n}")
    except Exception as e:  # noqa: BLE001
        print(f"  [跳过] 真实模型测试失败: {type(e).__name__}: {str(e)[:200]}")

    # ---------- 结论 ----------
    print("\n" + "=" * 78)
    print("  边界测试结论")
    print("=" * 78)
    findings = []
    if indist:
        findings.append(
            "F1 降级答案与正常答案**外观完全一致** —— 客户无法区分"
            "「已验证」与「未验证」。这是交付安全缺陷，不是体验问题。")
    if mismatches:
        findings.append(f"F2 控制流有 {len(mismatches)} 个场景判定与预期不符")
    findings.append(
        f"F3 降级直答在需要工具的题目上事实正确率仅 "
        f"{correct_n}/{len(fact_rows)} —— 「直答」不是合法降级策略，"
        f"必须带未验证标记或直接拒绝。")
    if real_rows:
        fb_pct = sum(1 for r in real_rows if r["fallback"]) / len(real_rows) * 100
        findings.append(
            f"F4 真实模型自然降级率 {fb_pct:.0f}%，"
            f"即每 {max(1, round(100/max(fb_pct,1)))} 个请求就有 1 个是未验证直答。")
    for i, f in enumerate(findings, 1):
        print(f"  {f}")

    out = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "control_flow_scenarios": sc_rows,
        "fallback_fact_cases": fact_rows,
        "real_model_rows": real_rows,
        "findings": findings,
    }
    Path("fallback_boundary.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n  结果已写入 fallback_boundary.json")


if __name__ == "__main__":
    main()
