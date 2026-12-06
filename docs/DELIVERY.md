# 交付核对记录

## 本轮改动清单（在既有平台上增量修改，无删除）

| 路径 | 改动 |
| --- | --- |
| `app/outage_logic.py` | 新增 `TreeIndex`（树结构哈希 + 自底向上 DP 的各节点子树末端数/总户数/有序末端）；新增分组批量核算引擎 `analyze_all` 与 `SummaryRow`/`BatchAnalysis`；`analyze_outage` 改为分组引擎的单单包装（显式窗口仍走逐末端参考实现），输出结构与顺序不变 |
| `app/cache.py`（新增） | `TreeIndexCache`：进程内 LRU + SQLite `tree_index_cache` 两级缓存，跨 gunicorn 进程共享；`BatchResultCache`：按台账版本的整批核算结果进程内 LRU 缓存 |
| `app/db.py` | schema 增加 `tree_index_cache` 表（`CREATE TABLE IF NOT EXISTS`，旧数据卷启动自动补建，沿用原 SQLite 卷与全部既有表） |
| `app/web.py` | 应用工厂挂载两级缓存；`analysis.csv`、`analysis_by_leaf.csv`、`analysis.json` 三个批量下载改为共用同一份按版本缓存的 `BatchAnalysis`，列名、列序、行序、文件名规则全部不变；快照在请求开始时载入并固定 |
| `tests/test_batch.py`（新增） | 14 个测试：分组恒定性、组数随路径单集合而非末端数增长、分组/逐末端等价、零户末端、重叠阻断去重且保留全部单号、TreeIndex DP、哈希稳定性、跨连接持久化复用、换树新条目、版本缓存、Web 三下载对账、更正/撤回/换树缓存行为、在途导出隔离、失败更正不变版 |
| `README.md` | 补充分组核算口径、两级缓存与快照隔离说明 |

## 关键设计核对

- **分组口径**：对目标单 T，所辖末端按“leaf→root 路径上除 T 外的生效停运单 ID 集合”分组（自根向下一次性 DP 求路径集合）。同组末端面对的窗口与阻断单完全相同，每分组只做一次 `intersect/union/subtract`；`group_count` 是实际区间核算分组数，成片增加同组末端时保持不变（实测 10/100/1000/5000 末端均为 1 组）。
- **零户末端照计**：分组与 `affected_leaves` 统计不跳过 0 户末端，仅户·分钟贡献为 0。
- **重叠阻断只计一次、单号全保留**：阻断时段先按单求交再取并集，仍失电分钟按并集计；`blockers` 对每张阻断单附各自阻断时段，重叠也全部列出。
- **同版对账**：三个批量下载共用同一 `BatchAnalysis` 对象构建，汇总行的 `affected_leaves`、恢复/仍失电户·分钟、仍失电末端数、阻断单号均由同一次分组计算聚合；测试与脚本均验证汇总 CSV ↔ 逐末端 CSV ↔ JSON 三者同版一致。
- **支路末端数/总户数复用**：`TreeIndex` 由树结构规范化行的 SHA-256 哈希键控。更正/撤回只改 `outages` 表，树哈希不变 → 内存层或 SQLite 持久层命中；换树 → 新哈希新条目，旧条目保留。持久表与台账同卷，gunicorn 两个 worker（独立进程）均可命中。
- **按版本缓存与快照隔离**：整批结果以“开算时已提交台账”的 `ledger_state.version` 为键。导出开始即 `load_snapshot()` 固定树与停运单，导出期间的提交不改变在途结果与文件版号；提交后新下载读新版本、未命中则重算并单独缓存；更正被拒绝（事务回滚）时版本不变，继续命中旧缓存。
- **输出兼容**：与 git HEAD 基线在同一样例上逐字节比对，`analysis.csv`、`analysis_by_leaf.csv`、`ledger.csv` 完全相同，两个 JSON 仅 `updated_at/created_at` 时间戳不同。

## 自测结果（本机实测）

环境：Python 3.11.2，Flask 3.1.3，gunicorn 27.0.1（Docker CLI 在本沙箱不可用，见“未完成项”）。

1. `python -m unittest discover -s tests` → **50 个测试全部通过**（原 36 个无修改通过 + 新增 14 个）。
2. 随机等价性：300 组随机树/随机停运单，分组引擎与逐末端参考实现的每个末端的 restored/still_blocked/blockers/户·分钟逐项相等；`TreeIndex` DP 与 `Tree.subtree_leaves` 遍历结果逐节点相等。
3. 分组性能特性：单组场景末端 10→5000，`group_count` 恒为 1；双分支 600 末端仅 2 组。大规模基准（1364 节点/795 末端/200 单）：分组全量 330 ms，旧逐末端口径外推约 1600 ms，约 **5× 加速**，20 张抽样单数值完全一致。
4. 缓存实测：
   - 进程 1 冷启动回填 `tree_index_cache`（1 行）；进程 2 新内存层经 SQLite 命中同一哈希；删除持久行后内存层仍命中、再由新实例重建回填；换树后新旧两个哈希条目并存。
   - HTTP 双 worker（gunicorn `--workers 2 --threads 4`，与 Dockerfile 同命令）：预热后更正 + 撤回（v1→v3）缓存表仍 1 行；换树（v4）后变 2 行；失败更正返回 400 且版本停在 v5。
5. 真实 HTTP 回归：`/healthz`、`/`、`/outage/O-2601`、`/history`、`/outages` 与 5 个下载端点全部 200/302；详情页样例数值 4,334,400 / 1,411,200 户·分钟不变。
6. 导出隔离：在途 v4 整批结果构建后另一线程提交更正至 v5，在途结果保持 v4 数值；新下载文件名为 `analysis_v5.csv` 且内容为 v5；两个版本缓存并存。
7. 旧卷兼容：手工删除 `tree_index_cache` 模拟旧版本卷，新代码连接自动补建并正常导入样例（版本从 1 连续）。
8. 与基线字节比对：样例同版 `analysis.csv`、`analysis_by_leaf.csv`、`ledger.csv` 逐字节相同；JSON 结构/数值相同，仅时间戳不同。
9. `pyflakes` 对新增/修改文件无告警；全部文件 `py_compile` 通过。

## 未完成项 / 已知限制

- 本沙箱无 Docker daemon，**未能实际执行 `docker compose up --build`**；已用与 Dockerfile 完全相同的 gunicorn 工厂命令（2 worker × 4 线程、同一 SQLite 文件路径模型）实测通过。compose 文件与 Dockerfile 本轮未改动，首次真实构建请在有 Docker 的机器复验。
- `tree_index_cache` 不做主动清理（条目按不同树结构累积，单条仅为节点级整数映射，体量小）；如需可加定期清理。
- 按版本的整批核算缓存为进程内 LRU（各保留最近 8/16 条），不跨进程持久化；跨进程共享的只有纯树推导的 `TreeIndex`，符合“更正/撤回复用支路末端数与总户数”的要求。
- 未做用户鉴权/权限控制（内部复盘工具，需求未提出）；时区仍仅支持 UTC 整数分钟。
