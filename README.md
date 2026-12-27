# HealthBase 个人健康档案

本目录保存个人档案和化验查询工具。日常归档、跨报告分析和复诊准备由健康助手完成。可直接说“查上次血沉”“比较最近两次化验和症状”或“帮我准备风湿免疫科复诊”。分析仅供参考，请以医生意见为准。

## 从哪里开始

- 助手位于 `/home/xdd/assistants/health`。入口是该工作区的 `.dsh/skills/healthbase/SKILL.md`，字段和转录规则见同目录的 `references/`。涉及安排和跨技能事项时按 `.dsh/skills/health-workflow.md` 交接。
- 以助手根 `config.json` 的 `healthbase.project_path` 定位档案，当前为 `/home/xdd/HealthBase`。下文命令在档案根执行。化验目录、数据库、离线解释器和单位规则读 [lab_config.json](lab_config.json)。
- `data/` 保存原始记录、原图、用药日志及可重建的化验查询库。全局索引的 `records`、`symptom_records`、`medication_logs` 分别定位检查、症状和剂次。索引路径相对数据目录，图片路径相对记录 JSON。保留历史字段和多图引用。
- `报告单/` 保留原始材料，`output/` 保留历史输出。请勿上传个人档案。Git 不跟踪 `data/`，不能靠还原代码恢复医疗数据。
- 药品和实际用药以主数据及日志为准。口服和注射计划由助手配置指定的两份提醒文件维护。预计日期、实际注射和暂缓依据分别核对。

## 只读查化验

在档案根一次读取所需指标，退出只读事务后再分析。以下示例使用当前配置的规则文件。

```bash
python3 -B - <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, 'scripts')
from lab_query import open_labs
with open_labs(Path('lab_config.json').resolve()) as labs:
    result = labs.query(['血沉', 'C-反应蛋白'])
print(json.dumps(result, ensure_ascii=False, indent=2))
PY
```

`details` 每条带原始 `item`，按 `source_path` 取同次返回的 `reports` 核对采样和检查依据。`item_index` 从零开始，只对本次核对的版本有效，不能跨命令沿用。返回前从磁盘复读所引报告。若报告变化、明细缺失或错位，说明路径和受影响范围，停止比较。`history` 仅在相同指标键和标准单位组内按日取首条可比值，不能替代最近一次原值。

独立使用时，前两条分别查全部明细、每日可比趋势。第三条只核对指定报告，路径相对化验目录。

```bash
python3 scripts/lab_query.py --config lab_config.json --details 血沉
python3 scripts/lab_query.py --config lab_config.json --history 血沉
python3 scripts/lab_query.py --config lab_config.json --report '<source_path>'
```

问“上次”时按检查时间选明细，核对同版原项，保留比较符、定性结果和原单位。同日多值先核对采样时间，先后不清就分别列出。同次采样的多份报告只算一次检查。趋势只在同一指标和标准单位内比较，可能缺少最近一次原值。

## 化验变动后同步

1. 先回读记录、图片引用和索引，核对受影响的安排与完成依据。移动报告时先核对复查指定报告和完成来源。普通查询不触发同步。
2. 新增、更正、移动化验或更新规则后，使用配置指定的离线解释器执行 [lab_sync.py](scripts/lab_sync.py)。以下命令按当前安装路径写出。

```bash
data/.lab-venv/bin/python scripts/lab_sync.py --workspace-config /home/xdd/assistants/health/config.json
```

3. 核对差异、引擎版本、报告数和项目数，用 `--report` 回读本次项目，再刷新相关日报与提醒取材。若报告意外缺失，先查明原因。只对确认移除的每份报告追加一次 `--confirm-remove <报告ID>`。
4. 同步失败时保留已确认的档案与安排，修复问题后从同步继续。未同步或来源已变更时，不使用过期趋势。请勿手改 SQLite。

## 来源

本地档案源自 Claude-Ally-Health，原作者 WellAlly Tech，保留 [MIT 许可](LICENSE)。
