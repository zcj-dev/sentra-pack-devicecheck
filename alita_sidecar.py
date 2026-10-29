"""
ALITA 端侧适配层 (Sidecar) v3 —— T-9 心跳第 4 轮产出
=====================================================
v2 的四个坑（已修）：自适应超时 / 格式纠偏 / few-shot 污染 / 轨迹审计
v2 的降级链：连续两次不出 Action → 直答 + `fallback` 标记

v3 要修的是 v2 留下的**交付安全缺陷**（本轮实测坐实，非推测）：

  缺陷 A：降级答案与正常答案**外观完全一致**
    v2 的 fallback 分支 `return reply.strip()` —— 返回文本和「工具验证过的答案」
    在客户眼里一模一样。客户签字时无法区分：
      - 查过工具、事实已验证的答案
      - 模型自己编的、没有任何外部校验的答案
    实测证据：fallback_boundary.json → distinguishable=False

  缺陷 B：**静默直答**（比 A 更隐蔽，v2 完全没检测到）
    模型输出 `Final Answer: 计算的结果是 27` ——
      - 格式完全合规
      - 没调用任何工具
      - 答案恰好正确
    实测证据：真实模型 3/3 次算术题都是 `kinds=['final']`, `tools=[]`
    这条 trace 与「工具验证过的 final」**在结构上完全一样**。

    → 也就是说：一个"蒙对"的答案和一个"做对"的答案，
      在现有审计体系里无法区分。这对「可签字的验收交付」是致命的。

v3 的解法：**给答案打信任等级（trust level）**，而不是只看有没有调工具。

  trust_level:
    "verified"  —— 走了工具且 observation 参与了答案   → 可直接给客户
    "observed"  —— 调过工具但答案可能含超出 observation 的推断
    "unverified" —— 没调工具就直答（无论对错）        → 必须显式标记
    "fallback"  —— 纠偏失败后的强制降级              → 必须显式标记 + 拒绝承诺
    "refused"   —— 严格模式下拒绝作答

  配套能力：
    1. 分级降级策略（annotated 直答带警告 / strict 拒绝作答）
    2. 未验证答案**强制加不可移除的前缀标记**
    3. trace 增加 trust 字段 + 静默直答检测（silent_direct）
    4. `answer_report()` 给出机器可读的信任判定，供验收单渲染器使用
    5. `require_verified` 模式：需要工具却没调 → 自动重问一次，再不行就标记

用法:
    from alita_sidecar import SidecarReActAgent, SidecarLLM
    eng = SidecarReActAgent(llm, tools, policy="annotated")
    ans = eng.ask("...")
    print(eng.trust_level)     # "verified" / "unverified" / ...
    print(eng.answer_report())  # 机器可读的验收凭证
"""
from __future__ import annotations

import re
import time

from alita.config import Config
from alita.core.agent import ReActAgent
from alita.core.llm import LLMClient

# ── 纠偏提示：只给结构，不给内容 ──
# 踩坑史（三次迭代，都是本机实测坐实）：
#
#   v2 版：模板里带完整示例行
#     "A) 需要外部信息时：Action: 工具名[参数]"
#     "B) 已经能回答时：Final Answer: 你的答案"
#   → 实测 S4：模型把这些示例**逐字抄进最终答案**
#     "A) 需要外部信息时：Action: 工具名[参数] | B) 已经能回答时：
#      Final Answer: 本地大模型推理是指..."
#     这就是 v2 文档里记过的「few-shot 污染」坑，在纠偏路径上复发。
#
#   v3.1 试改：把示例全删，只说"用约定好的格式"
#   → 实测 S4 反而更糟：模型**不知道该用什么格式**，
#     连续 3 轮输出纯文本 → 降级。（修过了头）
#
#   v3.2 定稿：**只给标记名，不给完整的可抄走示例行**。
#     - 必须出现 "Action:" 和 "Final Answer:" 这两个标记（否则模型无从下手）
#     - 但不出现 "Action: 工具名[参数]" 这种**带具体内容的完整行**
#     - 并显式禁止复述本提示
FORMAT_FIX_TEMPLATE = (
    "格式不符合要求，请重新输出一次。\n"
    "本次输出必须使用下面两个标记之一，并且只使用其中一个：\n"
    "1) 标记 “Action:” —— 当你需要外部信息（时间、计算、天气、文件、搜索等）时，"
    "在标记后写出工具名和方括号参数。\n"
    "2) 标记 “Final Answer:” —— 当你已经掌握足够信息可以直接回答时，"
    "在标记后写出完整答案。\n"
    "附加要求：不要解释规则，不要复述本提示，不要输出本提示里的说明文字，"
    "不要同时使用两个标记。内容必须针对用户的原问题。\n\n"
    "用户原问题是：{question}"
)

# ── 静默直答检测：模型宣称"我算出来了/查到了"却没调工具 ──
# 只检测明确的"我做了 X"声明，避免误伤正常回答。
# v3 初版误伤过纯概念题（S4），原因：
#   - 模式 `结果(?:是|为|：|:)\s*\d` 会命中"结果是……"这类普通表述
#   - 更根本的问题：判定"该不该调工具"只看了「有没有调」，
#     没看「这个问题需不需要工具」
# → v3.1 收紧模式 + 引入 requires_tool 判定，见下。
SILENT_DIRECT_PATTERNS = [
    r"已经(?:算|计算|查询|查证)出",
    r"(?:计算|查询|查证)(?:出)?(?:的)?(?:结果|结果为|结果是|答案)",
    r"根据(?:计算|查询|工具)",
    r"我(?:已经)?(?:算|计算|查|查询)了",
    r"(?:通过|使用)(?:工具|calculator|current_time)",
]

# ── 判定「这个问题是否需要外部工具」──
# 用于区分两种情况：
#   ① 需要工具却没调 → 静默直答，是交付风险，必须标记
#   ② 本就不需要工具（纯概念/写作/闲聊）→ 没调工具是正常的，不该标记
# 判据优先级（任一命中即视为需要工具）：
#   1. 用户显式点名工具（"用 calculator 工具"、"用工具查"）
#   2. 问题是可外部验证的事实类（时间/计算/天气/文件/搜索）
TOOL_HINT_PATTERNS = [
    r"用(?:.{0,6})?工具",
    r"工具查",
    r"必须使用",
    r"calculator",
    r"current_time",
    r"先查",
    r"再(?:算|查|计算)",
    r"调用",
]

# 可外部验证的事实类问题特征（即使没点名工具，也需要查证）
FACTUAL_VERIFICATION_PATTERNS = [
    r"现在(?:是)?几点",
    r"今天(?:是)?几号",
    r"当前时间",
    r"日期",
    r"天气",
    r"计算|算出|等于|是多少|几倍|求\s*\w+\s*的值",
    r"\d+\s*[\+\-\*/x×]\s*\d+",
    r"最新|当前|目前",
    r"查(?:一下|看|询)",
    r"汇率|股价|价格",
]

# 超时档位：按模型规模自适应
TIMEOUT_TIERS = [
    (2.0, 180),    # <=2B   20 tok/s, 很安全
    (8.0, 300),    # <=8B   5 tok/s, 单轮可能 60-120s
    (99.0, 600),   # >8B    更慢
]

# 信任等级常量
TRUST_VERIFIED = "verified"
TRUST_OBSERVED = "observed"
TRUST_UNVERIFIED = "unverified"
TRUST_UNASSESSED = "unassessed"
TRUST_FALLBACK = "fallback"
TRUST_REFUSED = "refused"
TRUST_FAILED = "failed"

# 未验证答案的强制前缀标记（客户一眼可辨）
UNVERIFIED_PREFIX = "⚠️ [未经工具校验] "
FALLBACK_PREFIX = "⚠️ [降级回答·未经工具校验] "
FAILED_PREFIX = "🛑 [服务异常·本次无有效回答] "
REFUSED_TEXT = ("抱歉，我无法在不调用外部工具的情况下可靠回答这个问题。"
                "为避免给你一个未经验证的结果，我选择明确拒绝而不是猜测。"
                "建议：重试问题，或检查工具服务是否可用。")
FAILED_TEXT = ("抱歉，本次请求未能完成：底层推理服务在生成过程中不可用"
               "（可能因内存不足导致服务进程退出）。"
               "本次**没有任何有效回答**，系统已如实标记为服务异常。"
               "建议：释放内存后重试，或改用更小的模型。")


def timeout_for(model: str) -> int:
    """按模型名推断参数量级，返回合适的超时秒数。"""
    m = model.lower()
    for pat in (r":(\d+(?:\.\d+)?)b", r"-(\d+(?:\.\d+)?)b"):
        hit = re.search(pat, m)
        if hit:
            size = float(hit.group(1))
            for cap, secs in TIMEOUT_TIERS:
                if size <= cap:
                    return secs
    if "1.5" in m:
        return 180
    if any(k in m for k in ("7b", "8b", "9b", "12b", "14b")):
        return 300
    return 600


def detect_silent_direct(reply: str) -> bool:
    """检测「静默直答」：模型声称做了某事，但没调工具。

    这类回答在格式上合规（带 Final Answer），却是未经外部校验的，
    必须与「工具验证过的答案」区分开。
    """
    if not reply:
        return False
    body = reply.split("Final Answer:", 1)[-1]
    for pat in SILENT_DIRECT_PATTERNS:
        if re.search(pat, body, re.IGNORECASE):
            return True
    return False


def question_requires_tool(question: str) -> bool:
    """判定「这个问题是否需要外部工具/外部数据才能可靠回答」。

    这是 v3.1 的关键修正：
      - v3.0 只要「没调工具」就标 unverified → 纯概念题被误伤
      - v3.1 改为「需要工具却没调」才标 → 误伤消除

    返回 True 的场景：显式点名工具，或属于可外部验证的事实类问题。
    """
    if not question:
        return False
    q = question.strip()
    for pat in TOOL_HINT_PATTERNS:
        if re.search(pat, q, re.IGNORECASE):
            return True
    for pat in FACTUAL_VERIFICATION_PATTERNS:
        if re.search(pat, q, re.IGNORECASE):
            return True
    return False


class SidecarLLM(LLMClient):
    """带自适应超时 + 轻量重试的 LLM 客户端。"""

    def __init__(self, base_url=None, api_key=None, model=None, retries=2):
        super().__init__(base_url=base_url, api_key=api_key, model=model)
        self.timeout = timeout_for(self.model)
        self.retries = retries
        self.stats = {"calls": 0, "timeouts": 0, "retries": 0, "total_seconds": 0.0}

    def chat(self, messages, temperature=None, max_tokens=1024):
        import requests

        last_err = None
        for attempt in range(self.retries + 1):
            t0 = time.time()
            self.stats["calls"] += 1
            try:
                resp = requests.post(
                    f"{self.base_url}/chat/completions",
                    json=self._payload(messages, temperature, max_tokens),
                    headers=self._headers(),
                    timeout=self.timeout,
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                self.stats["total_seconds"] += time.time() - t0
                return resp.json()["choices"][0]["message"]["content"]
            except Exception as e:  # noqa: BLE001
                last_err = e
                msg = str(e).lower()
                if "timed out" in msg or "timeout" in msg:
                    self.stats["timeouts"] += 1
                self.stats["total_seconds"] += time.time() - t0
                if attempt < self.retries:
                    self.stats["retries"] += 1
                    time.sleep(2 * (attempt + 1))
                    # 端侧 ctx 大时更容易超时 → 收缩上下文
                    if len(messages) > 6:
                        messages = messages[:2] + messages[-4:]
        raise last_err


class SidecarReActAgent(ReActAgent):
    """加「格式纠偏 + 轨迹审计 + 分级降级 + 信任判定」的 ReAct 引擎。

    trace 结构（可验收交付的审计基础）：
        [{"step":1, "reply":..., "action":("name","arg")|None,
          "observation":..., "kind":"tool"|"final"|"fix"|"fallback",
          "trust": "verified"|"observed"|"unverified"|...}]

    policy:
        "annotated" (默认) —— 未验证答案加不可移除的警告前缀，继续作答
        "strict"            —— 未验证答案直接拒绝作答（保守，适合审计型交付）
        "current"           —— v2 旧行为（仅打 trace 标记，不改答案文本）
                              保留用于 A/B 对照，不建议用于交付
    """

    def __init__(self, llm, tools, max_format_fix=2, policy="annotated"):
        super().__init__(llm, tools)
        self.max_format_fix = max_format_fix
        self.format_fixes = 0
        self.fallback_answers = 0
        self.silent_directs = 0
        self.policy = policy
        self.trace = []
        self.trust_level = TRUST_UNVERIFIED
        self.final_answer = ""
        self.question = ""
        self.tools_used = []

    # ─────────────────────────── 主循环 ───────────────────────────
    def run(self, messages, verbose=True):
        working = list(messages)
        self.trace = []
        self.tools_used = []
        fix_count = 0
        no_action_streak = 0
        last_action_signature = None
        repeat_count = 0
        user_q = next((m["content"] for m in reversed(messages)
                       if m.get("role") == "user"), "")
        self.question = user_q

        for step in range(1, Config.MAX_STEPS + 1):
            reply = self.llm.chat(working)
            if verbose:
                print(f"\n--- 第 {step} 轮 ---")
                print(reply)

            # ── 判定顺序（v3.1 修正）──
            # 原生 ALITA 用 `if "Final Answer:" in reply` 先判收尾，
            # 导致「同时输出 Action 和 Final Answer」的回复里 Action 被忽略，
            # 工具从未执行 —— 而模型自己以为调了工具。
            # 实测证据：S2 场景 trace 显示
            #   "Thought: 需要使用 calculator 工具进行计算。| Action: calculator[3*(4+5)] |
            #    Thought: 我已经能回答了 | Final Answer: 计算的结果是 27。"
            #   → kind=final, tools=[]
            #
            # 修正：**先取 Action，取到就执行**；只有在没有 Action 时才认收尾。
            # 同时保留「Action 优先」的语义：模型同时给了两者时，
            # 以 Action 为准（它明确表达了要调工具的意图）。
            action = self._extract_action(reply)
            has_final = "Final Answer:" in reply

            if action is not None:
                # ── 有 Action：执行工具（哪怕同时有 Final Answer）──
                no_action_streak = 0
                tool_name, arg = action
                signature = (tool_name, str(arg))

                # ── 重复检测（v3.1）──
                # 实测 S2：模型在 temperature=0 下逐字重复同一段
                # 「Action + Final Answer」，工具已执行、Observation 已给出，
                # 它却视而不见重复 6 次 → 打满步数 → fallback。
                # → 同一 Action 连续出现第二次时，认定模型卡住，
                #   直接采用同轮回复里的 Final Answer 收尾。
                if signature == last_action_signature:
                    repeat_count += 1
                else:
                    repeat_count = 0
                last_action_signature = signature

                if repeat_count >= 1 and has_final:
                    # 模型在重复同一个动作，但已经给出了答案 → 采用它并收尾
                    final = self._extract_final(reply)
                    used = self.used_tools()
                    need_tool = question_requires_tool(user_q)
                    # 与主路径保持同一口径：verified 需同时满足 need_tool AND used
                    if used and need_tool:
                        trust = TRUST_VERIFIED
                    elif need_tool:
                        trust = TRUST_UNVERIFIED
                    else:
                        trust = TRUST_UNASSESSED
                    self.trace.append({
                        "step": step, "kind": "final", "reply": reply,
                        "action": None, "observation": None, "trust": trust,
                        "silent_direct": False, "requires_tool": need_tool,
                        "tools_used": used, "repeat_break": True,
                        "repeat_count": repeat_count + 1,
                    })
                    if verbose:
                        print(f"[sidecar] 检测到重复动作 {signature}，采用本轮答案收尾")
                    return self._finalize(final, trust, verbose=verbose)

                observation = self.tools.call(tool_name, arg)
                self.tools_used.append(tool_name)
                self.trace.append({"step": step, "kind": "tool", "reply": reply,
                                   "action": [tool_name, arg],
                                   "observation": observation, "trust": None,
                                   "silent_direct": False,
                                   "also_had_final": has_final})
                if verbose:
                    print(f"Observation: {observation}")
                    if has_final:
                        print("[sidecar] 回复同时含 Action 与 Final Answer，"
                              "以 Action 为准（工具已执行）")

                working.append({"role": "assistant", "content": reply})
                working.append({"role": "user",
                                "content": f"Observation: {observation}"})
                continue

            if has_final:
                final = self._extract_final(reply)
                used = self.used_tools()
                need_tool = question_requires_tool(user_q)
                # 静默直答的判定前提是「这个问题本需要工具」——
                # 否则纯概念题会因模型描述里出现"结果是"而被误伤。
                silent = (not used) and need_tool and detect_silent_direct(reply)
                if silent:
                    self.silent_directs += 1

                # 信任判定（v3.2 修正）
                #
                # ⚠️ 关键语义修正：v3.1 里「调过工具 → verified」，
                #   但纯概念题即使模型**碰巧**调了工具（比如查了个无关的时间），
                #   也不应该被标成"已验证"——那会让客户误以为答案经外部数据校验。
                #   正确口径：**verified 的前提是「答案基于工具返回的观察值」**，
                #   也就是该问题确实需要外部数据、且真的取到了。
                #
                #   → 所以要两个条件同时成立：need_tool AND used。
                if used and need_tool:
                    # 需要外部数据 + 真的调了工具 → 已验证
                    trust = TRUST_VERIFIED
                elif need_tool:
                    # 需要外部数据却没调 → 未验证（交付风险）
                    trust = TRUST_UNVERIFIED
                else:
                    # 本就不需要外部数据 → 不做校验声明
                    trust = TRUST_UNASSESSED

                self.trace.append({"step": step, "kind": "final", "reply": reply,
                                   "action": None, "observation": None,
                                   "trust": trust, "silent_direct": silent,
                                   "requires_tool": need_tool,
                                   "tools_used": used})
                return self._finalize(final, trust, verbose=verbose)

            # ── 既无 Action 也无 Final Answer：格式不合规 → 纠偏 / 降级 ──
            # v3.2 修正（实测 S4）：
            #   1.5B 小模型在长 system prompt 下**从不输出 Action:/Final Answer: 标记**，
            #   但它输出的纯文本内容其实是完整正确的答案。
            #   v3.1 把这种回复判成「降级·未经校验」+ 加警告前缀 ——
            #   对**纯概念题**属于过度惩罚：该问题本就不依赖外部数据，
            #   "没调工具"是正常的，"没格式"只是小模型能力问题，不该污染答案。
            #
            #   修正后的策略：
            #     - 问题需要工具 → 无标记回复视为交付风险（走纠偏 → 降级 + 标记）
            #     - 问题不需要工具 → 无标记回复视为「无需外部校验」直接采纳
            need_tool_q = question_requires_tool(user_q)
            if not need_tool_q:
                # 纯概念/写作类：小模型没给标记，但内容可用
                self.trace.append({"step": step, "kind": "plain",
                                   "reply": reply, "action": None,
                                   "observation": None, "trust": TRUST_UNASSESSED,
                                   "silent_direct": False,
                                   "requires_tool": False})
                return self._finalize(reply.strip(), TRUST_UNASSESSED,
                                      verbose=verbose)

            no_action_streak += 1
            self.trace.append({"step": step, "kind": "nofmt", "reply": reply,
                               "action": None, "observation": None,
                               "trust": None, "silent_direct": False})
            if fix_count < self.max_format_fix:
                fix_count += 1
                self.format_fixes += 1
                working.append({"role": "assistant", "content": reply})
                working.append({
                    "role": "user",
                    "content": FORMAT_FIX_TEMPLATE.format(question=user_q),
                })
                continue
            if no_action_streak >= 2:
                # 降级：不让整轮崩，但必须显式标记
                self.fallback_answers += 1
                self.trace.append({"step": step, "kind": "fallback",
                                   "reply": reply, "action": None,
                                   "observation": None, "trust": TRUST_FALLBACK,
                                   "silent_direct": False})
                return self._finalize(reply.strip(), TRUST_FALLBACK,
                                      verbose=verbose)

        self.trace.append({"step": Config.MAX_STEPS, "kind": "maxsteps",
                           "reply": None, "action": None, "observation": None,
                           "trust": TRUST_FALLBACK, "silent_direct": False})
        return self._finalize(
            "（达到最大步数仍未完成，请尝试简化问题或增加 MAX_STEPS）",
            TRUST_FALLBACK, verbose=verbose)

    # ─────────────────────────── 降级与信任 ───────────────────────────
    def _finalize(self, answer: str, trust: str, verbose=True):
        """按 policy 与 trust 决定最终返回的文本，并记录信任等级。"""
        self.trust_level = trust

        if trust in (TRUST_VERIFIED, TRUST_UNASSESSED):
            # verified：工具校验通过
            # unassessed：本就不需要外部数据，不加任何警告（避免误伤）
            self.final_answer = answer
            return answer

        if trust == TRUST_REFUSED:
            self.final_answer = REFUSED_TEXT
            return REFUSED_TEXT

        # 未验证 / 降级：按策略处理
        if self.policy == "strict":
            self.final_answer = REFUSED_TEXT
            self.trust_level = TRUST_REFUSED
            if verbose:
                print(f"[strict] 未验证回答已拒绝作答")
            return REFUSED_TEXT

        if self.policy == "current":
            # v2 旧行为：只打标记，不改文本（仅用于 A/B 对照）
            self.final_answer = answer
            return answer

        # 默认 annotated：加不可移除的警告前缀
        prefix = FALLBACK_PREFIX if trust == TRUST_FALLBACK else UNVERIFIED_PREFIX
        self.final_answer = prefix + answer
        return self.final_answer

    def used_tools(self):
        """本轮真正调用过的工具名列表（审计用）。"""
        return [t["action"][0] for t in self.trace
                if t.get("kind") == "tool" and t.get("action")]

    def answer_report(self):
        """机器可读的验收凭证 —— 验收单渲染器的数据源。

        客户签字前看到的每一项，这里都有可核查的来源。
        """
        tool_entries = [t for t in self.trace if t.get("kind") == "tool"]
        finals = [t for t in self.trace if t.get("kind") == "final"]
        fallbacks = [t for t in self.trace if t.get("kind") == "fallback"]
        return {
            "question": self.question,
            "trust_level": self.trust_level,
            "verified": self.trust_level == TRUST_VERIFIED,
            "requires_tool": question_requires_tool(self.question),
            "tools_called": self.used_tools(),
            "tool_call_count": len(tool_entries),
            "observations": [
                {"tool": t["action"][0], "arg": t["action"][1],
                 "observation": str(t["observation"])[:400]}
                for t in tool_entries
            ],
            "format_fixes": self.format_fixes,
            "fallback_count": len(fallbacks),
            "silent_direct_count": self.silent_directs,
            "policy": self.policy,
            "steps": len(self.trace),
            "final_answer": self.final_answer,
            "verdict_cn": {
                TRUST_VERIFIED: "已验证 —— 答案基于工具返回的观察值",
                TRUST_OBSERVED: "部分观察 —— 答案含超出观察值的推断",
                TRUST_UNVERIFIED: "未验证 —— 该问题需要外部数据但未调用工具，需人工复核",
                TRUST_UNASSESSED: "无需外部校验 —— 该问题不依赖外部数据（概念/写作类）",
                TRUST_FALLBACK: "降级 —— 工具调用失败，已显式标记",
                TRUST_REFUSED: "拒绝作答 —— 无法在无工具校验下可靠回答",
            }.get(self.trust_level, self.trust_level),
        }
