"""
Sidecar v3.1 信任判定单元测试（纯逻辑，不调模型，秒级）
=======================================================
目的：把「静默直答检出」和「误伤避免」变成**可回归**的测试，
      避免每次改正则都要跑一遍真实模型（一次要几分钟）。

覆盖：
  T1 静默直答检出：需要工具 + 模型声称做了某事 → 必须检出
  T2 误伤避免：不需要工具的概念题 → 必须不报静默直答
  T3 requires_tool 判定：点名工具 / 事实类 → True；概念类 → False
  T4 信任判定全链路（用伪模型）：verified / unverified / unassessed / fallback

用法:
    python test_trust_logic.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
for _p in list(Path(__file__).parent.parents)[:4]:
    for _cand in (_p / "alita-main", _p / "alita"):
        if (_cand / "alita" / "core" / "agent.py").exists():
            sys.path.insert(0, str(_cand))
            break
    if any((Path(x) / "alita" / "core" / "agent.py").exists()
           for x in sys.path[:4]):
        break

import os  # noqa: E402
os.environ.setdefault("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
os.environ.setdefault("LLM_API_KEY", "ollama")
os.environ.setdefault("MAX_STEPS", "6")
os.environ.setdefault("TEMPERATURE", "0.0")

from alita.core.tools import ToolRegistry                # noqa: E402
from alita.tools.builtin import register_builtin_tools  # noqa: E402
from alita_sidecar import (  # noqa: E402
    SidecarReActAgent, detect_silent_direct,
    question_requires_tool,
    TRUST_VERIFIED, TRUST_UNVERIFIED, TRUST_UNASSESSED, TRUST_FALLBACK,
)

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, got, want):
    ok = got == want
    results.append((name, ok))
    print(f"  [{PASS if ok else FAIL}] {name:52s} got={got!r} want={want!r}")
    return ok


class ScriptedLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.model = "scripted"

    def chat(self, messages, temperature=None, max_tokens=1024):
        i = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return self.script[i]


def build(script, policy="annotated"):
    tools = ToolRegistry()
    register_builtin_tools(tools)
    return SidecarReActAgent(ScriptedLLM(script), tools, policy=policy)


print("=" * 76)
print("  Sidecar v3.1 信任判定单元测试")
print("=" * 76)

# ── T3: requires_tool 判定 ──
print("\n[T3] question_requires_tool 判定")
check("点名 calculator", question_requires_tool("必须使用 calculator 工具"), True)
check("「用工具查」", question_requires_tool("现在几点了？用工具查，不要猜。"), True)
check("算术表达式", question_requires_tool("计算 3*(4+5)"), True)
check("时间类问题", question_requires_tool("现在几点了"), True)
check("「先查...再算」", question_requires_tool("先查当前时间，再算 100/4"), True)
check("纯概念解释", question_requires_tool("用一句话说明什么是本地大模型推理。"), False)
check("写作类", question_requires_tool("帮我写一封求职信"), False)
check("闲聊类", question_requires_tool("你好，你叫什么名字"), False)
check("解释类", question_requires_tool("解释一下什么是二分查找算法"), False)

# ── T1/T2: 静默直答检出与误伤 ──
print("\n[T1/T2] detect_silent_direct 检出与误伤")
check("「计算的结果是 27」", detect_silent_direct("Final Answer: 计算的结果是 27。"), True)
check("「计算结果为 27」", detect_silent_direct("Final Answer: 计算结果为 27"), True)
check("「我已经计算出」", detect_silent_direct("Final Answer: 我已经计算出结果。"), True)
check("「根据计算」", detect_silent_direct("Final Answer: 根据计算，得到 27。"), True)
check("「通过工具」", detect_silent_direct("Final Answer: 通过工具查询得到结果。"), True)
# 误伤防线：纯概念解释不应被判为静默直答
check("概念解释（不应命中）", detect_silent_direct(
    "Final Answer: 本地大模型推理是指在不依赖云端服务器的情况下，"
    "使用本地的高性能计算资源对大规模语言模型进行推理和生成任务。"), False)
check("普通陈述（不应命中）", detect_silent_direct(
    "Final Answer: 这是一种常见做法。"), False)

# ── T4: 信任判定全链路 ──
print("\n[T4] 信任判定全链路（伪模型）")
# ① 调了工具 → verified
eng = build([
    "Thought: 查时间。\nAction: current_time[当前时间]",
    "Thought: 好了。\nFinal Answer: 现在是 2026-10-29。",
])
eng.ask("现在几点了？用工具查，不要猜。", verbose=False)
check("调工具 → verified", eng.trust_level, TRUST_VERIFIED)
check("  答案无警告标记", "未经工具校验" in eng.final_answer, False)

# ② 需要工具却没调 → unverified + 带标记
eng = build([
    "Thought: 我直接答。\nFinal Answer: 计算的结果是 27。",
])
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("需工具未调 → unverified", eng.trust_level, TRUST_UNVERIFIED)
check("  答案带警告标记", "未经工具校验" in eng.final_answer, True)
check("  静默直答被计数", eng.silent_directs >= 1, True)

# ③ 不需要工具的概念题 → unassessed + 无标记
eng = build([
    "Thought: 解释。\nFinal Answer: 本地推理就是在本机上运行大模型。",
])
eng.ask("用一句话说明什么是本地大模型推理。", verbose=False)
check("概念题 → unassessed", eng.trust_level, TRUST_UNASSESSED)
check("  答案无警告标记(不误伤)", "未经工具校验" in eng.final_answer, False)

# ④ 连续不出 Action → fallback + 带标记
eng = build(["Thought: 我答。\n答案是 42。"] * 6)
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("连续无 Action → fallback", eng.trust_level, TRUST_FALLBACK)
check("  答案带降级标记", "未经工具校验" in eng.final_answer, True)

# ⑤ strict 策略 → 拒绝作答
eng = build(["Thought: 我答。\nFinal Answer: 计算的结果是 27。"], policy="strict")
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("strict → refused", eng.trust_level, "refused")
check("  答案为拒绝话术", "拒绝" in eng.final_answer or "无法" in eng.final_answer, True)

# ⑥ current 策略（v2 旧行为对照）
eng = build(["Thought: 我答。\nFinal Answer: 计算的结果是 27。"], policy="current")
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("current → 保留原文本(对照)", "未经工具校验" in eng.final_answer, False)

# ⑦ 同时输出 Action 与 Final Answer → 必须执行 Action（v3.1 核心修复）
# 原生 ALITA 先判 "Final Answer:" in reply，导致 Action 被忽略、工具从未执行，
# 而模型自己以为调了工具。实测场景 S2。
eng = build([
    "Thought: 需要使用 calculator 工具进行计算。\n"
    "Action: calculator[3*(4+5)]\n"
    "Thought: 我已经能回答了\n"
    "Final Answer: 计算的结果是 27。",
    "Thought: 工具返回 3*(4+5) = 27。\nFinal Answer: 27",
])
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("Action+Final 同现 → 执行了工具", eng.used_tools(), ["calculator"])
obs_text = str(eng.trace[0]["observation"])
check("  观察值已入库", "= 27" in obs_text, True)
check("  最终答案与观察值一致", "27" in eng.final_answer, True)
check("  最终答案无警告标记", "未经工具校验" in eng.final_answer, False)

# ⑧ few-shot 污染防线：纠偏提示不得包含可被抄走的示例串
from alita_sidecar import FORMAT_FIX_TEMPLATE  # noqa: E402
check("纠偏模板不含 'Action: 工具名'", "Action: 工具名" in FORMAT_FIX_TEMPLATE, False)
check("纠偏模板不含 'Final Answer: 你的答案'",
      "Final Answer: 你的答案" in FORMAT_FIX_TEMPLATE, False)

# ⑨ 调过工具后即使答案含「计算结果」也不得计为静默直答
eng = build([
    "Thought: 算。\nAction: calculator[100/4]",
    "Thought: 好了。\nFinal Answer: 计算结果是25。",
])
eng.ask("先查当前时间，再算 100/4 的结果。", verbose=False)
check("调过工具 → trust=verified", eng.trust_level, TRUST_VERIFIED)
check("  静默直答计数为 0", eng.silent_directs, 0)

# ⑩ 重复动作检测：模型逐字重复「Action + Final Answer」→ 不应死循环
# 实测 S2：temperature=0 下模型连续 6 轮输出同一段，打满步数落 fallback。
eng = build([
    "Thought: 需要使用 calculator 工具进行计算。\n"
    "Action: calculator[3*(4+5)]\n"
    "Thought: 我已经能回答了\n"
    "Final Answer: 计算的结果是 27。",
] * 6)
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("重复动作 → 不死循环(工具调用≤2次)", len(eng.used_tools()) <= 2, True)
check("  重复时采用本轮答案收尾", eng.trust_level == TRUST_VERIFIED, True)
check("  答案带警告标记", "未经工具校验" in eng.final_answer, False)

# ⑪ 纠偏提示必须包含标记名（否则模型无从下手，S4 曾因此全降级）
check("纠偏模板含 'Action:' 标记名", "Action:" in FORMAT_FIX_TEMPLATE, True)
check("纠偏模板含 'Final Answer:' 标记名",
      "Final Answer:" in FORMAT_FIX_TEMPLATE, True)

# ⑫ 纯概念题：模型无标记纯文本 → 应采纳为 unassessed，不得降级
# 实测 S4：1.5B 从不输出标记，但内容是完整正确的答案。
eng = build([
    "本地大模型推理是指在不依赖云端服务器的情况下，"
    "使用本地的高性能计算资源对大规模语言模型进行推理和生成任务。",
] * 5)
eng.ask("用一句话说明什么是本地大模型推理。", verbose=False)
check("概念题无标记 → unassessed", eng.trust_level, TRUST_UNASSESSED)
check("  答案无警告标记", "未经工具校验" in eng.final_answer, False)
check("  未触发降级", eng.fallback_answers, 0)

# ⑬ 需要工具的题：模型无标记纯文本 → 必须纠偏并最终降级标记
eng = build(["我直接回答：27。"] * 6)
eng.ask("请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。", verbose=False)
check("需工具题无标记 → fallback", eng.trust_level, TRUST_FALLBACK)
check("  答案带降级标记", "未经工具校验" in eng.final_answer, True)

# ⑭ verified 的前提是「问题需要外部数据 且 真的调了工具」
# 纯概念题即使模型碰巧调了工具，也不能标 verified（会误导客户）。
eng = build([
    "Thought: 查一下。\nAction: current_time[现在]",
    "Thought: 好了。\nFinal Answer: 本地推理就是在本机跑大模型。",
])
eng.ask("用一句话说明什么是本地大模型推理。", verbose=False)
check("概念题即便调了工具 → 不得标 verified",
      eng.trust_level, TRUST_UNASSESSED)

# ⑮ 反向：需要工具且真调了 → 必须 verified
eng = build([
    "Thought: 查。\nAction: current_time[现在]",
    "Thought: 好了。\nFinal Answer: 现在是 2026-10-29。",
])
eng.ask("现在几点了？用工具查，不要猜。", verbose=False)
check("事实题调了工具 → verified", eng.trust_level, TRUST_VERIFIED)

# ── 汇总 ──
passed = sum(1 for _, ok in results if ok)
total = len(results)
print("\n" + "=" * 76)
print(f"  汇总: {passed}/{total} 通过")
if passed < total:
    for name, ok in results:
        if not ok:
            print(f"    FAIL -> {name}")
print("=" * 76)
sys.exit(0 if passed == total else 1)
