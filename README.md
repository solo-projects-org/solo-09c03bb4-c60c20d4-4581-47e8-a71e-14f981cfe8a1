# 停运单复电核算台账

配电数据员复盘检修用：导入单电源馈线树与停运单，选一张单，核算“去掉它、保留其他单”后能恢复供电的户·分钟，并列出仍失电的末端、时段与阻断复电的全部单号。

## 启动（Docker Compose）

```bash
docker compose up --build
```

打开 <http://localhost:8080>。数据保存在命名卷 `ledger-data`（`/app/data/ledger.db`），`samples/` 以只读方式挂载到 `/app/samples`。

可选：把样例预置进台账（台账为空时才导入）：

```bash
docker compose exec web python -m app.seed
```

不使用 Docker 时：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
DATABASE_PATH=data/ledger.db .venv/bin/python -m app.web        # 开发服务器
# 或
DATABASE_PATH=data/ledger.db .venv/bin/gunicorn "app.web:create_app()" --bind 0.0.0.0:8080
```

## 导入格式

CSV，UTF-8，逗号分隔，表头支持中文或英文。时间段为 **UTC 整数分钟**（例如 `29145600` = 2025-06-01 00:00 UTC），区间**含起不含止** `[start, end)`。

**馈线树**（`node,parent,households` / `节点,父节点,末端户数`）

```csv
node,parent,households
S,,0
A,S,0
L1,A,120
```

- 必须恰有一个根（电源）节点，其 `parent` 留空；其余节点父节点必须存在、无环。
- `households` 只对末端（叶子）节点有意义，非末端填 0；非负整数。

**停运单**（`outage_id,node,start_min,end_min` / `单号,节点,起分钟,止分钟`）

```csv
outage_id,node,start_min,end_min
O-2601,B2,29146080,29176320
```

- 单号唯一；`end_min > start_min`；节点必须在当前树中。
- 再次导入同一单号视为更正并重新生效；文件中未出现的单保持原状。

**合并文件**（首列 `kind`/`类型`，值为 `tree` 或 `outage`）：`tree` 行为 `kind,node,parent,households`，`outage` 行为 `kind,outage_id,node,start_min,end_min`；一次事务同时替换树并合并停运单。`samples/` 提供三种样例。

## 核算口径

- 末端到电源的路径（leaf → … → root）上任一停运单与关注时段有交集，即该末端在此期间失电。
- 选中单 S 后，**保留其他所有生效停运单**，去掉 S：
  - **可恢复供电户·分钟** = Σ（S 所辖末端户数 × S 原时段内、去掉 S 后能恢复供电的分钟）。
  - **仍失电** = 去掉 S 后仍被路径上其他单覆盖的分钟段；页面逐末端列出这些时段，以及在这些时段阻断复电的全部单号及其阻断时段。
  - 两者之和 = S 单独造成的户·分钟（部分恢复按分钟精确分段）。
- 仅核对 S 的原时段与其所辖末端（路径经过 S 节点的末端），不把其他单的时段纳入核算窗口。
- 全部用整数分钟区间运算（合并/求交/求差），数周跨度无浮点误差。
- **分组核算**：S 所辖末端按“末端→电源路径上除 S 外的生效停运单集合”分组；同组末端的阻断情形完全相同，区间核算（求交/并/差/阻断单）每组只做一次，成片增加同组末端只增加路径归并、不增加区间核算次数。零户末端照常入组、照常计数；重叠阻断时段取并集只计一次，阻断单号全部保留。
- **两级缓存**：各支路末端数/总户数由树结构自底向上一次算出（`TreeIndex`），按树结构哈希持久化在同一 SQLite 数据卷的 `tree_index_cache` 表中，两个 Web 进程共享；更正/撤回停运单不改树，直接复用，换树则按新哈希重建并回填。整批复电核算结果按已提交台账版本在进程内缓存，三个批量下载共用同一份结果。
- 更正、撤回、导入均为单事务，失败即回滚，台账版本不变；页面和下载都带同一台账版本号。每次请求/下载开始时载入并固定同一份已提交台账快照：导出期间提交的更正/换树不影响在途导出，提交后的新下载按新版本出数，改动被退回则版本不变、照旧出数。

## 页面与下载

- `/` 台账首页：导入（树/停运单/合并）、当前树、版本号、最近变更、整批下载。
- `/outages` 按单号/节点/状态查询。
- `/outage/<单号>`：选单核算结果、逐末端明细、仍失电时段与阻断单号、更正/撤回表单、本单变更历史。更正失败时该页仍显示失败前已提交台账的原结果（HTTP 400 + 错误提示）。
- `/history` 全量变更记录。
- 下载：`/download/ledger.csv|json`（已提交台账）、`/download/analysis.csv`（每单汇总）、`/download/analysis_by_leaf.csv`（每单逐末端明细）、`/download/analysis.json`（结构化全量核算）。

## 测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

覆盖区间运算、核算口径（嵌套单/部分恢复/A 分支不影响 B 分支）、分组核算与零户末端、树索引两级缓存与跨进程复用、按版本缓存与导出快照隔离、导入校验、台账版本与回滚、Web 全流程、下载一致性与样例回归。

实现说明与交付核对记录见 `docs/DELIVERY.md`。
