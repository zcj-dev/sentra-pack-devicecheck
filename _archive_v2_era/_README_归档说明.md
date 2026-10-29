# ⚠️ 历史归档：v2 时代的验收采集器（已失效，不要用于交付）

**归档时间**：2026-10-29
**归档原因**：本目录内的脚本属于 ALITA v2 架构，与当前 SENTRA v3 运行时**不兼容**。

---

## 为什么归档而不是直接删

这批脚本记录了「信任判定 + 分级降级」这套机制的**第一版实现**，
其中 `test_trust_logic.py` 的确定性用例仍有参考价值。
所以保留文件，但**从交付面移除**。

---

## 具体失效点

| 文件 | 失效原因 |
| --- | --- |
| `alita_sidecar.py` | ALITA v2 的 Sidecar（25,706 B）。**文件名带 `v3` 但内容是 v2**，是最容易误用的一个 |
| `alita_sidecar_v3_backup.py` | 与上面文件**哈希完全相同**，纯文件名混淆物 |
| `make_acceptance.py` | 硬编码 `alita-main/` + 根目录 `alita_sidecar.py`；依赖已不存在的旧运行时目录 |
| `make_acceptance_v3_backup.py` | 与 `make_acceptance.py` 哈希完全相同 |
| `AcceptanceRenderer.py` | 渲染的是 trust_level / 静默直答 / fallback 这一套 **v2 口径**，与现行四轴（F/T1/T2/T3）不是同一套标准 |
| `AcceptanceRenderer_v3_backup.py` | 与 `AcceptanceRenderer.py` 哈希完全相同 |
| `test_alita_v4.py` | 依赖 ALITA v2 运行时 |
| `test_sidecar_ab.py` | A/B 对照依赖 v2 运行时 |

---

## 现行替代物

| 你要做的事 | 用这个 |
| --- | --- |
| 给客户做**验收单**（带签字、含 SHA-256 指纹） | 《交付包_端侧AI验收_v1.0》 |
| 给客户做**设备体检报告**（获客钩子） | 本包根目录 `DeviceCheck.ps1` + `ReportRenderer.py` |
| 四轴判定（F/T1/T2/T3）实现 | 《交付包_端侧AI验收_v1.0》`acceptance_evidence.py` v1.2 |

---

## 一条必须记住的教训

> **「文件名写着 v3，内容其实是 v2」——这正是 v5.0 记录的
> 「验收对象 ≠ 交付对象」病灶的实体形态。**
>
> 当时它以 `alita_sidecar_v3_backup.py` 的名字躺在交付包里，
> 任何人（包括交付方自己）都可能误以为「v3 的 sidecar 就是这个」。
>
> **归档区不参与交付。** 真正要发给客户的东西，只放在包根目录。

---

*归档于 T-9 心跳第 6 轮 · 2026-10-29 · 全部结论为本机实测*
