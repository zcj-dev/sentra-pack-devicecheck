"""
AcceptanceRenderer.py —— 把 Sidecar 的 trace 渲染成客户可签字的验收单
==========================================================================
这是《端侧 AI 私有化部署 SOP》第 5 步「产出验收凭证」的自动化实现。

为什么必须有这个文件（v3.0 心跳实测坐实）：

  客户验收问的不是"它说它做了"，而是"**它做了什么的可查记录**"。
  在 Sidecar v2 之前，系统只返回最终答案文本 —— 工具到底调没调不可见。
  更要命的是 v2 实测发现：**降级直答和静默直答的文本，
  与「工具验证过的答案」外观完全一致**。

  → 也就是说，光有答案，客户签不了字。
  → 必须有一份**带信任等级、带工具调用记录、带观察值快照**的凭证。

本渲染器的输出结构：
    1. 验收结论（一眼可判：合格 / 需复核 / 不合格）
    2. 信任等级判定（verified / unverified / fallback / refused）
    3. 工具调用明细（工具名 + 参数 + 观察值快照）—— 可逐条核对
    4. 轨迹全记录（step / kind / trust / reply 摘要）
    5. 异常统计（格式纠偏次数、降级次数、静默直答次数）
    6. 签字栏（客户方 + 服务方）

用法:
    # 从 Sidecar 引擎直接出单
    python AcceptanceRenderer.py --report answer_report.json --out 验收单.md

    # 批量：一次渲染多个场景
    python AcceptanceRenderer.py --batch acceptance_cases.json --out-dir ./验收单
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

# 信任等级 -> (中文标签, 符号, 验收结论)
TRUST_META = {
    "verified":   ("已验证",     "✅", "合格 —— 答案基于工具返回的观察值"),
    "observed":   ("部分观察",   "🟡", "合格但需抽查 —— 答案含超出观察值的推断"),
    "unassessed": ("无需外部校验", "⚪", "合格 —— 该问题不依赖外部数据（概念/写作类）"),
    "unverified": ("未验证",     "⚠️", "需人工复核 —— 该问题需要外部数据但未调用工具"),
    "fallback":   ("降级",       "🔶", "不合格 —— 工具调用失败，已显式标记"),
    "refused":    ("拒绝作答",   "🛑", "不合格 —— 系统拒绝在无校验下作答（符合保守预期）"),
}

# 轨迹 kind -> 中文
KIND_CN = {
    "tool":      "工具调用",
    "final":     "最终作答",
    "plain":     "直接作答(无标记)",
    "nofmt":     "格式不合规",
    "fallback":  "强制降级",
    "maxsteps":  "达到最大步数",
}


def _clip(text, n=300):
    if text is None:
        return "—"
    s = str(text).replace("\r", "").replace("\n", " ⏎ ")
    return s if len(s) <= n else s[:n] + " …"


def render_single(rep: dict, project: str = "", client: str = "") -> str:
    """渲染一份验收单（Markdown）。"""
    trust = rep.get("trust_level", "unverified")
    label, icon, verdict = TRUST_META.get(
        trust, (trust, "❓", "未知状态，需人工判定"))

    L = []
    A = L.append

    A("# 端侧 AI 交付验收单")
    A("")
    A(f"**项目**：{project or '（待填写）'}　|　"
      f"**客户方**：{client or '（待填写）'}　|　"
      f"**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    A("")

    # ── 1. 验收结论 ──
    A("## 一、验收结论")
    A("")
    A(f"### {icon} {verdict}")
    A("")
    A(f"- **信任等级**：`{trust}` — {label}")
    A(f"- **判定说明**：{rep.get('verdict_cn', '—')}")
    A(f"- **工具调用次数**：{rep.get('tool_call_count', 0)} 次")
    A(f"- **调用工具**：{', '.join(rep.get('tools_called') or []) or '（无）'}")
    A(f"- **部署策略**：`{rep.get('policy', '—')}`")
    A("")

    if trust in ("unverified", "fallback"):
        A("> [!WARNING]")
        A("> 本次作答**未经外部工具校验**。该答案不得直接用于对外发布、"
          "财务数据、合同条款或安全决策。系统已在答案正文前加上"
          "不可移除的警告标记。")
        A("")
    elif trust == "unassessed":
        A("> 说明：本次问题属于**不依赖外部数据**的概念/写作类，"
          "因此未调用工具属正常行为，答案由模型知识直接生成。")
        A("")

    # ── 2. 问题与答案 ──
    A("## 二、本次验收问题")
    A("")
    A(f"**原始提问**：{rep.get('question', '—')}")
    A("")
    A("**系统答复**（原文，含系统标记）")
    A("")
    A("```text")
    A(rep.get("final_answer", "—") or "—")
    A("```")
    A("")

    # ── 3. 工具调用明细（可逐条核对）──
    obs = rep.get("observations") or []
    A("## 三、工具调用明细（逐条可核对）")
    A("")
    if obs:
        A("| # | 工具 | 参数 | 工具返回的观察值 |")
        A("| --- | --- | --- | --- |")
        for i, o in enumerate(obs, 1):
            A(f"| {i} | `{o.get('tool','—')}` | `{_clip(o.get('arg'),60)}` | "
              f"{_clip(o.get('observation'),200)} |")
        A("")
        A("> 上表即「它做了什么」的可查记录。客户可对照原始业务系统逐条验证。")
    else:
        if rep.get("requires_tool"):
            A("⚠️ **该问题需要外部数据，但本次未产生任何工具调用记录。**")
            A("")
            A("这意味着系统是**直接作答**而非**查询后作答**。"
              "答案的正确性取决于模型自身能力，无法通过外部数据交叉验证，"
              "已按「未验证」处理。")
        else:
            A("⚪ **本次未产生工具调用记录，且该问题不依赖外部数据。**")
            A("")
            A("系统由模型知识直接生成答案，属正常的「无需外部校验」场景。")
    A("")

    # ── 4. 轨迹全记录 ──
    steps = rep.get("steps_detail") or []
    A("## 四、执行轨迹")
    A("")
    if steps:
        A("| 步 | 类型 | 信任 | 模型输出摘要 |")
        A("| --- | --- | --- | --- |")
        for s in steps:
            A(f"| {s.get('step','—')} | {KIND_CN.get(s.get('kind'), s.get('kind','—'))} "
              f"| {s.get('trust') or '—'} | {_clip(s.get('reply'),160)} |")
        A("")
    else:
        A(f"- 总步骤数：{rep.get('steps', 0)}")
        A("")

    # ── 5. 异常统计 ──
    A("## 五、异常统计")
    A("")
    A("| 项 | 次数 | 含义 |")
    A("| --- | --- | --- |")
    A(f"| 格式纠偏 | {rep.get('format_fixes',0)} | 模型未按 ReAct 格式输出，"
      f"已注入结构纠偏提示后重试 |")
    A(f"| 强制降级 | {rep.get('fallback_count',0)} | 连续无法产生有效工具调用，"
      f"已降级并显式标记 |")
    A(f"| 静默直答 | {rep.get('silent_direct_count',0)} | 模型声称「已计算/已查询」"
      f"但实际未调用工具（**蒙对风险**） |")
    A("")

    # ── 6. 签字栏 ──
    A("## 六、验收确认")
    A("")
    A("> [!IMPORTANT]")
    A("> 签字前请确认：")
    A("> 1. 上表「工具调用明细」中的每一条，您已核对过返回值；")
    A("> 2. 您已知悉本次答复的信任等级，以及「未验证」答案的使用限制；")
    A("> 3. 本机部署方案为「数据不出机」形态，未向任何第三方发送业务数据。")
    A("")
    A("| | 客户方 | 服务方 |")
    A("| --- | --- | --- |")
    A("| 单位名称 |  |  |")
    A("| 签字 |  |  |")
    A("| 日期 |  |  |")
    A("| 盖章 |  |  |")
    A("")
    A("---")
    A("")
    A("*本验收单由端侧 AI 适配层（Sidecar）自动生成，"
      "轨迹数据可回溯至原始 tool call 记录。*")
    return "\n".join(L)


def render_batch(cases: list, project: str = "", client: str = "") -> str:
    """渲染一个项目下多个场景的汇总验收单。"""
    L = []
    A = L.append
    A(f"# 端侧 AI 交付验收单（汇总）· {project or '项目'}")
    A("")
    A(f"**客户方**：{client or '（待填写）'}　|　"
      f"**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    A("")

    A("## 一、总览")
    A("")
    A("| # | 验收问题 | 信任等级 | 工具调用 | 结论 |")
    A("| --- | --- | --- | --- | --- |")
    counts = {}
    for i, rep in enumerate(cases, 1):
        trust = rep.get("trust_level", "unverified")
        label, icon, _ = TRUST_META.get(trust, (trust, "❓", ""))
        counts[trust] = counts.get(trust, 0) + 1
        q = _clip(rep.get("question", ""), 40)
        A(f"| {i} | {q} | {icon} {label} | "
          f"{rep.get('tool_call_count',0)} 次 | "
          f"{'、'.join(rep.get('tools_called') or []) or '无'} |")
    A("")

    A("## 二、等级分布")
    A("")
    A("| 信任等级 | 数量 | 占比 |")
    A("| --- | --- | --- |")
    n = len(cases) or 1
    for trust, cnt in sorted(counts.items(), key=lambda kv: -kv[1]):
        label, icon, _ = TRUST_META.get(trust, (trust, "❓", ""))
        A(f"| {icon} {label} | {cnt} | {cnt/n*100:.0f}% |")
    A("")

    verified = counts.get("verified", 0)
    A("## 三、验收判定")
    A("")
    if verified == len(cases) and cases:
        A("✅ **全部场景已通过工具校验。** 可签署完整验收。")
    elif verified > 0:
        A(f"⚠️ **{len(cases)} 个场景中 {verified} 个已通过工具校验，"
          f"其余需人工复核。** 建议签字时注明未验证场景的使用限制。")
    else:
        A("🔶 **本次全部场景均未通过工具校验。** 建议：调整提问方式或排查工具服务后重测。")
    A("")
    A("## 四、逐场景明细")
    A("")
    for i, rep in enumerate(cases, 1):
        A(f"### 场景 {i}")
        A("")
        trust = rep.get("trust_level", "unverified")
        label, icon, verdict = TRUST_META.get(trust, (trust, "❓", ""))
        A(f"- 结论：{icon} {verdict}")
        A(f"- 提问：{rep.get('question','—')}")
        A(f"- 工具：{', '.join(rep.get('tools_called') or []) or '（无）'}")
        A("- 答复原文：")
        A("")
        A("```text")
        A(rep.get("final_answer", "—") or "—")
        A("```")
        A("")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", help="单个 answer_report JSON")
    ap.add_argument("--batch", help="多个 answer_report 的 JSON 数组")
    ap.add_argument("--out", help="输出 Markdown 路径")
    ap.add_argument("--out-dir", help="批量输出目录")
    ap.add_argument("--project", default="", help="项目名")
    ap.add_argument("--client", default="", help="客户方名称")
    args = ap.parse_args()

    if args.batch:
        cases = json.loads(Path(args.batch).read_text(encoding="utf-8"))
        if isinstance(cases, dict):
            cases = cases.get("cases", [])
        md = render_batch(cases, args.project, args.client)
        out = Path(args.out_dir or ".") / f"验收单_汇总_{args.project or '项目'}.md"
        out.write_text(md, encoding="utf-8")
        print(f"batch acceptance written: {out.resolve()}")
        return 0

    if not args.report:
        ap.print_help()
        return 1

    rep = json.loads(Path(args.report).read_text(encoding="utf-8-sig"))
    md = render_single(rep, args.project, args.client)
    out = Path(args.out) if args.out else Path(args.report).with_suffix(".acceptance.md")
    out.write_text(md, encoding="utf-8")
    print(f"acceptance written: {out.resolve()}")
    print(f"trust={rep.get('trust_level')} tools={rep.get('tools_called')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
