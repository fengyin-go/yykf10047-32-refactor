# 实验记录协作台

实验室人员协同管理实验方案、试剂配制批次和观测记录，按项目归属核对实验结论。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 实验项目 | `project` | 实验项目 | 项目名称、立项日期、研究目标 |
| 实验方案 | `protocol` | 实验方案 | 方案编号、方案版本、适用范围 |
| 试剂配制 | `reagent` | 试剂配制 | 试剂名称、配制日期、批次编号 |
| 样本登记 | `sample` | 样本 | 样本编号、样本类型、采集日期 |
| 观测记录 | `observation` | 观测记录 | 观测时间、观测指标、测量数值 |
| 仪器校准 | `instrument` | 仪器校准 | 仪器名称、校准日期、校准结果 |
| 实验结论 | `conclusion` | 实验结论 | 结论编号、关联方案、结论摘要 |
| 偏差记录 | `deviation` | 偏差记录 | 偏差描述、发现时间、影响评估 |
| 温控日志 | `temperature` | 温控日志 | 记录时间、设定温度、实际温度 |
| 耗材领用 | `consumable` | 耗材领用 | 耗材名称、领用数量、领用日期 |
| 标本制作 | `specimen` | 标本制作 | 标本编号、来源样本、制作方法 |
| 培养监测 | `culture` | 培养监测 | 培养基批号、接种日期、生长状态 |
| 灭菌记录 | `sterilization` | 灭菌记录 | 灭菌方法、灭菌温度、持续时间 |
| 溶液标定 | `solution` | 溶液标定 | 溶液名称、标定日期、标定浓度 |
| 检测方法 | `method` | 检测方法 | 方法编号、方法来源、适用范围 |
| 方法验证 | `validation` | 方法验证 | 验证方法、验证参数、回收率值 |
| 废液处理 | `waste` | 废液处理 | 废液类型、产生日期、处理方式 |
| 安全巡检 | `safety` | 安全巡检 | 巡检日期、巡检区域、隐患描述 |
| 标准物质 | `reference` | 标准物质 | 物质名称、证书编号、定值日期 |
| 同行评审 | `review` | 同行评审 | 评审编号、评审意见、评审日期 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 清单导出与受理续传

同行评审（`review`）与实验结论（`conclusion`）的清单导出筛选已收拢到
`backend/app/exporting.py`：

- `collect_filters(fields, params)` 是列表与导出共用的唯一条件转换：
  只保留业务服务 `LIST_FIELDS` 内的字段（未知业务字段忽略）、值统一
  `strip` 首尾空白、空白条件丢弃——与旧路由规则完全一致。
- `prepare_material(...)` 是共用取数准备：按工作台同款分页
  （`BaseModuleService.list_entries`）分批翻页收齐全部满足条件的记录，
  并把行深拷贝冻结成 `ExportMaterial`（列序固定为 `id` + `LIST_FIELDS`
  + `status`）。CSV 的 BOM、`\n` 行终止符以及 `= + - @` 开头单元格的
  前导单引号转义保持原实现不变。
- 每次导出请求登记一张受理票（`app/export_registry.py`），文件交付只
  消费该票冻结的同份材料（行、办理结果状态、列），传输期间之后完成的
  确认不会更新旧文件；交付生成器由实际请求驱动，客户端中断时在清理
  路径回写 `interrupted` 与 `cursor`，重试凭票续传。流式交付期间不持有
  仓库事务或全局锁，一个工作台的未完下载不会卡住其他业务的办理。

接口（原 `GET /api/{module}/export` 的参数与 CSV 输出不变，响应额外带
`X-Export-Ticket` 等票头）：

| 用途 | 接口 |
| --- | --- |
| 原导出（同步全量 CSV，兼容旧工作台） | `GET /api/{module}/export?<字段条件>&keyword=&status=` |
| 受理取数准备 | `GET/POST /api/{module}/export/prepare`、`POST /api/{module}/export/accept` |
| 按票回查历史清单（含受理时冻结行） | `GET /api/exports/{ticket_id}`（别名 `/api/export/{ticket_id}`、`/api/export/jobs/{ticket_id}` 等） |
| 凭票交付 / 断点续传 | `GET /api/exports/{ticket_id}/download?offset=<行偏移>&limit=<行数>&header=0|1` |
| 暂缓 / 中断旧下载 | `POST /api/exports/{ticket_id}/interrupt`（或 `/pause`） |
| 各业务受理台账（交付结果回写） | `GET /api/{module}/exports` |

受理台账同时持久化在 SQLite 的 `export_acceptances` 表中。经办人从导出
CSV 中读到实际评审号 / 结论编号后，仍通过原工作台的
`POST /api/{module}/{id}/actions`（`撤回记录`）撤回不再适用的原记录；
撤回后历史清单仍可凭受理票回查到受理当时的待确认状态。
