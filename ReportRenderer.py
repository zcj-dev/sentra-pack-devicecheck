"""
ReportRenderer.py - 把 DeviceCheck.ps1 产出的 JSON 渲染成客户可读报告
=======================================================================
设计:
  - DeviceCheck.ps1 纯 ASCII (客户环境不可控) -> JSON
  - ReportRenderer.py 处理中文与排版 -> Markdown (+ 可选 HTML)

用法:
    python ReportRenderer.py check_out/device-check-20261028-230357.json
    python ReportRenderer.py <json> --out client-report.md
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

# 场景 -> 中文名 + 交付价值说明
USE_CASE_CN = {
    "document-summary": ("文档摘要 / 会议纪要", "把几十页 Word/PDF 压成一页纸要点"),
    "classification":   ("文本分类 / 打标", "工单分派、简历初筛、舆情分级"),
    "private-kb-assistant": ("私有知识库问答", "数据不出机，答句带原文引用"),
    "rag-qa":           ("检索增强问答", "内部制度、产品手册、FAQ 问答"),
    "code-assist":      ("代码辅助", "本地补全、解释、评审，不外传源码"),
    "agent-orchestration": ("智能体编排", "ReAct 循环 + 工具调用，任务自动跑"),
}

RAM_TIER_CN = {
    "high":    ("高配", "32GB+ 内存，可跑 30B 级 MoE 量化模型"),
    "mid":     ("主流", "16GB 内存，7B-8B 是甜点，12B 勉强"),
    "low":     ("入门", "8GB 内存，1.5B 是甜点，7B 勉强"),
    "minimal": ("极简", "低于 8GB，只建议 1.5B 或纯云端方案"),
}


def render(d: dict) -> str:
    v = d.get("verdict") or {}
    ollama = d.get("ollama") or {}
    L = []
    A = L.append

    def g(key, default="—"):
        """OrderedDictionary keys are case-sensitive in JSON round-trip."""
        val = d.get(key, d.get(key.lower(), default))
        return default if val is None else val

    A("# AI 端侧部署体检报告")
    A("")
    A(f"**设备**：{d.get('hostname','—')}　|　**检测时间**：{d.get('timestamp','—')}")
    A("")

    # ---- 一句话结论（放最前面，客户只看这一段也能决策）----
    tier = v.get("ramTier", "minimal")
    tier_cn, tier_desc = RAM_TIER_CN.get(tier, (tier, ""))
    best = v.get("bestModel")
    tps = v.get("bestGenTokPerSec") or 0
    cases = v.get("viableUseCases") or []

    A("## 结论")
    A("")
    if v.get("aiReady"):
        A(f"✅ **这台设备可以跑本地 AI。** 最佳模型 `{best}`，实测生成速度 **{tps} tok/s**"
          f"（人阅读速度约 5 tok/s，即约 {round(tps / 5, 1)} 倍于真人阅读）。")
        A("")
        A(f"- 内存档位：**{tier_cn}** — {tier_desc}")
        A(f"- 可落地场景：{len(cases)} 项")
        for c in cases:
            name, desc = USE_CASE_CN.get(c, (c, ""))
            A(f"  - {name} — {desc}")
    else:
        A("⚠️ **当前状态下本地 AI 不可用或未测出可用速度。** 请查看下方失败原因，"
          "或考虑「端云协同」方案（敏感数据本地预处理，复杂推理走云端）。")
    A("")

    # ---- 硬件基线 ----
    A("## 一、硬件基线")
    A("")
    A("| 项 | 值 |")
    A("| --- | --- |")
    A(f"| CPU | {d.get('cpu','—')} |")
    A(f"| 核心 | {d.get('cores','—')} 物理 / {d.get('threads','—')} 逻辑 |")
    A(f"| 内存 | {g('totalRAM_GB')} GB（检测时可用 {g('freeRAM_gb')} GB） |")
    A(f"| 操作系统 | {g('os')}（{g('osLocale')}） |")
    for g in (d.get("gpus") or []):
        note = f"（{g['vramNote']}）" if g.get("vramNote") else ""
        A(f"| 显卡 | {g.get('name','—')}，{g.get('vramGB','—')} GB 显存{note} |")
    A("")

    # ---- 后端能力 ----
    A("## 二、推理后端能力")
    A("")
    A("| 后端 | 状态 | 说明 |")
    A("| --- | --- | --- |")
    for b in (d.get("backends") or []):
        if b.get("usable"):
            extra = ""
            if b.get("gpuConfirmed"):
                extra = f"，GPU 实测占用 +{b.get('gpuMemDeltaMiB')} MiB"
            A(f"| {b.get('name')} | ✅ 可用 | 探测耗时 {b.get('probeSeconds')}s{extra} |")
        else:
            err = (b.get("error") or "")
            if b.get("gpuConfirmed") is False and "silent" in err:
                err = "未取得 GPU 显存占用（Ollama 静默回退 CPU）"
            A(f"| {b.get('name')} | ❌ 不可用 | {err[:100]} |")
    A("")
    cuda = d.get("cuda") or {}
    A(f"- CUDA Toolkit：{'已安装' if cuda.get('toolkit') else '未安装'}　|　"
      f"CUDA Runtime：{cuda.get('runtime','—')}")
    vk = d.get("vulkan") or {}
    A(f"- Vulkan：{vk.get('info','—')}")
    A("")
    # Build the backend note from THIS machine's measured data.
    # A hardcoded claim ("CPU is faster than GPU") would contradict the
    # probe results on a different machine. The report must only assert
    # what was actually measured here.
    _bk = {b.get("name"): b for b in (d.get("backends") or [])}
    _gpu_ok = [n for n in ("cuda", "vulkan") if (_bk.get(n) or {}).get("usable")]
    _gpu_no = [n for n in ("cuda", "vulkan") if (_bk.get(n)) and not (_bk.get(n) or {}).get("usable")]
    _parts = ["> 说明：Windows 环境下 NVIDIA 显卡优先走 CUDA，其次 Vulkan，最后 CPU。"]
    if _gpu_ok:
        _parts.append(f"本机实测可用 GPU 后端：{'、'.join(_gpu_ok)}"
                      + (f"（{'、'.join(_gpu_no)} 未能启用）" if _gpu_no else "") + "。")
    if _gpu_no:
        _parts.append("被标记为不可用的后端，是**实测**未取得 GPU 显存占用"
                      "（Ollama 在后端失败时会静默回退 CPU，仅看请求是否成功会误判）。")
    _parts.append("**这正是本报告的价值——用数字代替猜测。**")
    A("".join(_parts))
    A("")

    # ---- 性能实测 ----
    A("## 三、性能实测")
    A("")
    A("| 模型 | 生成速度 | Prompt 处理 | 总耗时 | 结论 |")
    A("| --- | --- | --- | --- | --- |")
    for b in (d.get("benchmark") or []):
        if b.get("ok"):
            s = b.get("genTokPerSec") or 0
            if s >= 15:
                verdict = "✅ 流畅，可做交付"
            elif s >= 4:
                verdict = "⚠️ 勉强，可用"
            else:
                verdict = "❌ 太慢，不建议"
            A(f"| {b.get('model')} | **{s} tok/s** | {b.get('promptTokPerSec')} tok/s | "
              f"{b.get('totalSeconds')}s | {verdict} |")
        elif b.get("skipped"):
            A(f"| {b.get('model')} | — | — | — | ⏭️ 跳过（{b.get('reason','—')}） |")
        else:
            A(f"| {b.get('model')} | — | — | — | ❌ 失败：{(b.get('error') or '')[:60]} |")
    A("")

    # ---- 模型清单 ----
    if ollama.get("models"):
        A("## 四、本机已装模型")
        A("")
        A("| 模型 | 体积 |")
        A("| --- | --- |")
        for m in ollama["models"]:
            A(f"| {m.get('name')} | {m.get('sizeGB')} GB |")
        A("")

    # ---- 选型建议 ----
    A("## 五、选型建议")
    A("")
    A(f"- **内存档位**：{tier_cn} — {tier_desc}")
    A(f"- **本机可承载上限**：{v.get('maxModelTier','—')}")
    if best:
        A(f"- **推荐主力模型**：`{best}`")
    A("- **选型口诀**：先看内存，再看显存，最后看模型。内存不够模型加载就失败；"
      "显存不够会退化成 CPU；只有前两个都够，GPU 才有意义。")
    A("")

    # ---- 下一步 ----
    A("## 六、下一步建议")
    A("")
    if v.get("aiReady"):
        A("1. **数据不出机部署**：本地 Ollama + 量化模型，知识库与对话全部离线，"
          "敏感数据不经过任何第三方服务器。")
        A("2. **先做一个真实场景试点**：建议从「文档摘要」或「私有知识库问答」切入——"
          "这两个场景对速度要求最低，验收标准最清晰。")
        A("3. **交付验收单**：试点完成后出具带签字的验收单（含本报告的性能数据作为技术附件）。")
    else:
        A("1. 检查上表失败原因（多数是内存不足或后端配置问题）。")
        A("2. 清理内存占用后重跑体检；或考虑升级内存。")
        A("3. 若硬件短期无法变更，建议采用「端云协同」混合方案。")
    A("")
    A("---")
    A("")
    A(f"*本报告由设备体检脚本自动生成 · schema {d.get('schema','—')} · "
      f"生成于 {datetime.now().strftime('%Y-%m-%d %H:%M')}*")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("json_path")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    src = Path(args.json_path)
    d = json.loads(src.read_text(encoding="utf-8-sig"))
    md = render(d)
    out = Path(args.out) if args.out else src.with_suffix(".md")
    out.write_text(md, encoding="utf-8")
    print(f"report written: {out.resolve()}")
    print(f"ai_ready={d.get('verdict',{}).get('aiReady')} "
          f"best={(d.get('verdict',{}).get('bestModel'))} "
          f"tps={(d.get('verdict',{}).get('bestGenTokPerSec'))}")


if __name__ == "__main__":
    sys.exit(main())
