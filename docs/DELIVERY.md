# 交付核对记录

## 实际改动清单

新增文件（无删除，仓库初始为空）：

| 路径 | 作用 |
| --- | --- |
| `app/intervals.py` | 半开整数分钟区间的归一/求交/求差/求并/长度 |
| `app/outage_logic.py` | 树校验、停运单校验、选单复电核算（纯函数） |
| `app/importer.py` | 树/停运单/合并 CSV 解析与中文表头别名 |
| `app/db.py` | SQLite schema、只读快照、写入事务、版本号、导入/变更历史 |
| `app/web.py` | Flask 工厂：导入、按单查询/核算、更正、撤回、历史、5 个下载端点 |
| `app/seed.py` | 可选样例预置脚本 |
| `app/templates/*.html` | 首页、查询、单详情、历史、错误页 |
| `samples/tree.csv`、`samples/outages.csv`、`samples/combined.csv` | 样例（含 21 天停运、嵌套重叠单） |
| `tests/test_logic.py`、`tests/test_web.py`、`tests/test_samples.py` | 36 个测试 |
| `Dockerfile`、`docker-compose.yml`、`requirements.txt` | 容器化启动 |
| `README.md` | 使用说明与口径 |

## 关键设计核对

- **同一份已提交台账**：`ledger_state.version` 在每次成功写入事务内递增；页面、单查询页、所有下载均先 `load_snapshot()`（只读事务）再计算/渲染，文件内也写 `ledger_version`。
- **更正/撤回失败仍可查原结果**：所有变更在 `BEGIN IMMEDIATE … COMMIT` 内完成；前缀校验（JSON/表头/树结构/节点存在/止>起/单号重复）在事务前进行，失败抛 `DataError`，事务回滚、版本不变，`/outage/<id>` 以 400 渲染失败前快照并提示“操作未生效”。
- **按区间核算**：无浮点，`(end-start)` 分钟整数；嵌套/交叉单按分钟分段求差，恢复与仍失电互补。
- **仅核对原单时段与所辖末端**：窗口固定为 `[start,end)`（可传入窗口但会被裁剪），末端集合为 `subtree_leaves(node)`（路径必经过该节点）。
- **阻断单号**：对每个仍失电的区段，列出在该段与该末端路径相交的全部其他生效单，并附各自的阻断区段。

## 自测结果（本机实测）

环境：Python 3.11，Flask 3.1.3，gunicorn 27.0.1（Docker CLI 在本沙箱不可用，见“未完成项”）。

1. `python -m unittest discover -s tests -v` → **36 个测试全部通过**（逻辑、导入、台账事务、Web 全流程、样例回归）。
2. 真实 HTTP（`python -m app.web` + curl）：
   - `GET /healthz` → 200；`GET /` → 200
   - `POST /import/combined`（样例）→ 302；`GET /outage/O-2601` → 200
   - 样例 O-2601（21 天）页面：可恢复 **4,334,400 户·分钟**，仍失电 **1,411,200 户·分钟**，仍失电末端 B2a/B2b1/B2b2，阻断单 O-2602/O-2606/O-2608
   - `GET /download/analysis_by_leaf.csv` → 200，UTF-8 BOM，区间 `[start,end)` 与页面一致
3. gunicorn 工厂模式 `app.web:create_app()` 启动 → `/healthz`、`/` 均 200。
4. 异常路径：双根树、未知父节点、浮点分钟、重复单号、未知节点、重复撤回均 400 并保留原台账；413 上传超限返回“文件过大”页。
5. 撤回后按单查询与历史仍可见；撤回单不再作为阻断单参与核算。
6. 下载一致性：`analysis.csv` 与 `analysis.json` 数值逐单一致；更正后下载版本 = 页面版本 = v2。

## 未完成项 / 已知限制

- 本沙箱无 Docker daemon，**未能实际执行 `docker compose up`**；已用 `pyyaml` 校验 compose 语法，并在本机以相同命令（gunicorn 工厂 + `DATABASE_PATH`）启动通过。首次真实构建请在有 Docker 的机器验证。
- 未做用户鉴权/权限控制（按需求为内部复盘工具，未提出）。
- 停运单导入为“按单号合并”：不会删除文件中缺失的单；如需整批替换台账，目前需用新库或直接重建（样例脚本 `--force` 会清空）。
- 树节点数/停运单数极大时算法为对每单遍历其子树末端，未做索引优化；当前面向单条馈线规模。
- 时区仅支持 UTC 整数分钟输入，页面显示 UTC；未提供本地时区换算输入。
