# 端侧 AI 设备体检包 v1.2

[![GitHub release](https://img.shields.io/github/v/release/zcj-dev/sentra-pack-devicecheck)](https://github.com/zcj-dev/sentra-pack-devicecheck/releases)
[![CI](https://github.com/zcj-dev/sentra-pack-devicecheck/actions/workflows/ci.yml/badge.svg)](https://github.com/zcj-dev/sentra-pack-devicecheck/actions/workflows/ci.yml)
[![Secret Scan](https://github.com/zcj-dev/sentra-pack-devicecheck/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/zcj-dev/sentra-pack-devicecheck/actions/workflows/secret-scan.yml)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![powershell](https://img.shields.io/badge/PowerShell-5.1%2B-5391FE)

> **这个包解决什么问题**：客户说「我想在本地跑 AI」，你问「你的电脑能跑吗」——
> 客户答不上来，你也不知道。
> 这个包让客户**自己在机器上跑一遍，5 分钟拿到一份带真实数字的报告**。
>
> 这份免费报告就是获客钩子：它把「搜寻成本 + 验证成本」这两笔最贵的成本，
> 直接用一个只读脚本解决。

---

## 0. 三十秒上手

```powershell
# 1) 在客户机器上跑体检（只读，不装任何东西，不改系统配置）
powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1

# 2) 渲染成客户可读的报告（Markdown）
python ReportRenderer.py device-check-YYYYMMDD-HHMMSS.json
```

两条命令产出两份东西：**机器可读 JSON** → **可直接发给客户的体检报告**。

### 常用参数

```powershell
# 指定要测的模型（默认测 qwen2.5:1.5b 和 qwen2.5:7b）
powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -Models "qwen2.5:1.5b"

# 指定 Ollama 可执行文件路径（客户机不在 PATH 里时必填）
powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -OllamaExe "D:\path\to\ollama.exe"

# 指定输出目录
powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -OutDir ".\report"

# 只体检不跑基准测试（30 秒出结果）
powershell -ExecutionPolicy Bypass -File .\DeviceCheck.ps1 -SkipBench
```

---

## 0.1 ⚠️ 三条会让体检结论失真的坑

### 坑一：后端探测必须隔离到独立 server

**`ollama serve` 是独立进程，它的 `OLLAMA_LLM_LIBRARY` 在启动时就固定了。**

在脚本里改 `$env:OLLAMA_LLM_LIBRARY` 然后去打**已经在跑的那个 server**，
**不会切换后端** —— 三次探测打的是同一个后端，于是
cuda / vulkan / cpu 全部报「可用」，全是假的。

本包的做法：**每个后端单独停服 → 带正确环境变量起新服 → 探测 → 记录**。

### 坑二：GPU 后端「请求成功」不等于「GPU 真的在用」

Ollama 在 GPU 后端初始化失败时，会**静默回退到 CPU**，请求照样成功返回。
只看「有没有报错」会得出「CUDA 可用」的错误结论 ——
客户以为自己买了 GPU 加速，实际跑的是 CPU。

本包的做法：**探测前后对比 `nvidia-smi` 的显存占用**。
GPU 显存没有增长 → 该后端判定为**不可用**，并写明「静默回退 CPU」。

> 实测反例（2026-10-29，本机 RTX 3060 Laptop 6GB）：
> 旧版报 `cuda ✅ 可用`；修复后正确报 `cuda ❌ 不可用（静默回退 CPU）`、
> `vulkan ✅ 可用（GPU 实测占用 +1122 MiB）`。
> **同一个机器，两种结论。差别就是客户会不会买错硬件。**

### 坑三：脚本必须纯 ASCII

Windows PowerShell 5.1 对无 BOM 的 UTF-8 脚本会按 ANSI 解码，
中文会变成乱码；带 BOM 又在某些 shell 下炸掉。

本包 `DeviceCheck.ps1` **严格纯 ASCII**，中文一律由 Python 渲染器输出。

这条也解释了为什么「操作系统」这一行不能直接用 `Win32_OperatingSystem.Caption` ——
中文版 Windows 上它是 `Microsoft Windows 11 专业版`，
在纯 ASCII 脚本里会输出成 `Microsoft Windows 11 ???`。
本包改用 **build number 重建版本标签**（`Microsoft Windows 11 (build 26200)`），
既纯 ASCII，又信息完整。

---

## 1. 体检项（5 步）

| 步骤 | 采集内容 | 输出字段 |
| --- | --- | --- |
| 1/5 硬件 | CPU 型号/核数、内存总量与可用量、显卡型号与显存、OS 与 build | `cpu` `cores` `threads` `totalRAM_GB` `freeRAM_gb` `gpus[]` `os` `osBuild` |
| 2/5 GPU | 显卡清单、CUDA Toolkit/Runtime、Vulkan DLL | `gpus[]` `cuda` `vulkan` |
| 3/5 Ollama | 是否运行、已装模型与体积、模型目录 | `ollama` |
| 4/5 后端探测 | **隔离探测** cuda / vulkan / cpu，含 **GPU 显存增量实证** | `backends[]` |
| 5/5 性能基准 | 生成速度 tok/s、prompt 速度、总耗时 | `benchmark[]` |

最终给出：`RAM 档位` / `可承载模型上限` / `推荐主力模型` / `可落地场景清单` / `AI-ready 判定`。

---

## 2. 报告结论怎么读

| 报告结论 | 你该做什么 |
| --- | --- |
| `AI-ready: True` + 已有 GPU 后端可用 | 直接谈部署，优先用 GPU 路径 |
| `AI-ready: True` 但只有 CPU 可用 | 谈部署，但按 CPU 档位定价（1.5B 为主力） |
| `AI-ready: False` | 诚实告诉客户：这台机器的现状跑不动，先谈硬件或改用云端 |
| `cuda ❌ 但 vulkan ✅` | **正常且常见** —— Vulkan 在 Windows + NVIDIA 上常常才是可用路径，别误判成「显卡坏了」 |

> **这一包的价值不在于说「可以」，而在于用数字说清楚「可以到什么程度」。**
> 一份诚实的体检报告，比一句「能跑」更能建立信任，也更能筛掉付不起钱的客户。

---

## 3. 目录结构

```plain
交付包_端侧AI体检_v1.0/
├── README.md               本文件
├── DeviceCheck.ps1         体检脚本（纯 ASCII · 只读 · 跨机通用）
├── ReportRenderer.py       JSON → 客户可读 Markdown 报告
├── .gitignore              密钥与运行产物不入库
├── sample-report.json      样例输入（渲染器测试用）
├── sample-report.md        样例输出
├── ab-1.5b.json            1.5B 消融对照数据
├── survival-1.5b.json      1.5B 存活率实测
├── survival-7b.json        7B 存活率实测
├── fallback_boundary.json  分级降级边界实测
└── _archive_v2_era/        历史归档（ALITA v2 时代脚本，不参与交付）
    └── _README_归档说明.md
```

> **`_archive_v2_era/` 不参与交付。**
> 里面是 ALITA v2 时代的验收采集器与 Sidecar，依赖已不存在的旧运行时目录。
> 其中 `alita_sidecar_v3_backup.py` **文件名带 v3 但内容其实是 v2** ——
> 这正是「验收对象 ≠ 交付对象」病灶的实体形态。
> 详见归档目录内的说明文件。

---

## 4. 安全性

| 项 | 说明 |
| --- | --- |
| 只读探测 | 不安装任何软件，不修改系统配置 |
| 进程处理 | 只在探测阶段重启 `ollama` / `llama-server`，**不会 kill `ollama serve` 之外的用户进程** |
| 结束时状态 | 探测结束后以 `cpu` 后端恢复一个常驻 server，便于后续基准测试 |
| 输出位置 | 全部落在 `-OutDir` 指定的目录内 |

> ⚠️ 脚本会**重启本机的 Ollama**。在客户机上执行前请告知对方，
> 正在运行的推理任务会被中断（脚本已先 kill 掉残留的 `llama-server`）。

---

## 5. 前置依赖

| 项 | 要求 |
| --- | --- |
| PowerShell | Windows 内置 5.1 即可，无需管理员权限 |
| Python | 3.11+（仅渲染报告时需要，体检本身不需要） |
| Ollama | 建议已安装并已装好至少一个模型；未运行脚本会尝试自动启动 |
| NVIDIA 驱动 | 如需探测 GPU 后端，需已安装；脚本用 `nvidia-smi` 取显存占用 |

---

## 6. 版本说明

- **v1.2（2026-10-29）**：
  - 后端探测改为**独立 server 隔离** + **GPU 显存增量实证**，修正「静默回退 CPU 被误判为可用」
  - OS 标签改为按 build number 重建，修复中文版 Windows 下输出 `???`
  - locale 标签改为纯 ASCII，修复空值
  - 报告中的后端结论改为**由本机实测数据驱动**，不再硬编码「CPU 比 GPU 快」
  - 新增 `.gitignore`，密钥与运行产物不入库
- **v1.0**：初版（硬件采集 + 后端探测 + 基准测试 + 报告渲染）

---

## 7. 相关文档

- 体检结果如何变成合同： 《端侧 AI 私有化部署 SOP（可复用交付流程 · 含全部踩坑清单）》
- 验收单怎么生成： 《端侧 AI 交付实测 · v5.0（验收对象对齐 + 四轴判定 + 验伪闭环）》
- 体检之后接什么： 《端侧 AI 本地推理 · 可复现运行档案（2026-10-28）》

---

## Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Offline, stdlib only. Covers `ReportRenderer.render`: title/hostname output, verdict summary,
empty input, unknown RAM tier fallback.
