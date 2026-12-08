# 交给 Trae 的独立验证与修复任务（v2 验收）

> 本文件是交接单。请 Trae 按顺序执行，**先验证、后修复、再回归**，不要直接相信本文结论。

## 0. 任务背景

对 `E:\fapiaosystem\fapiaocheck`（发票报销核对助手，FastAPI + SQLite + Jinja2）做一次
**独立于既有测试体系**的全功能验收。新增测试已放在：

| 文件 | 作用 | 预期结果 |
|---|---|---|
| `tests/test_v2_acceptance.py` | 路由契约 + 权限/安全 + 业务细粒度，268 条 | 全绿 |
| `tests/test_v2_stress.py` | 并发正确性 / 真实 uvicorn 负载 / 大数据量 / 长稳，19 条 | 全绿 |
| `tests/test_v2_known_bugs.py` | 7 类缺陷复现（16 条 `xfail`）+ 1 条输入基线，共 17 条 | 16 xfailed / 1 passed |
| `tests/v2_support.py` | 造数、XML/Excel/ZIP、任务轮询 | 支撑文件 |
| `BUG_REPORT_v2.md` | 缺陷详情、根因、修复建议 | 待你复核 |

## 1. 环境准备

```powershell
cd E:\fapiaosystem\fapiaocheck
python -V                     # 需要 3.10.x
$env:FAPIAO_DATA_DIR = "$env:TEMP\fapiao_test_data"   # 避免测试日志写进仓库 data/
# 可选：pytest 缓存不落盘
```

依赖已就绪（fastapi 0.143、pytest 9.1.1、openpyxl、httpx、uvicorn）。

## 2. 基线复跑（先确认测试本身可信）

```powershell
python -m pytest tests/test_v2_acceptance.py -q
python -m pytest tests/test_v2_stress.py -q
python -m pytest tests/test_v2_known_bugs.py -q
```

验收基线（2026-12-08，本机）：

- acceptance：**268 passed**
- stress：**19 passed**
- known_bugs：**16 xfailed / 1 passed**（`xfail` 即缺陷仍存在）

如果数字不一致，先查测试环境（Python 版本、数据目录、端口占用），不要直接改断言。

## 3. 逐条独立验证缺陷（必须自己复现，不要只看报告）

对 `BUG_REPORT_v2.md` 的 BUG-01 ~ BUG-07：

1. 点开对应 `test_v2_known_bugs.py::test_bugXX_*`，阅读断言与注释；
2. 单独运行该用例，确认失败原因与报告一致；
3. 用 `TestClient` 或 curl 手工再打一次接口，记录**实际状态码/响应体**；
4. 对照源码行号确认根因（报告里给了文件与行号）；
5. 判断修复方案是否会影响其他调用方（尤其 `to_decimal` 被解析链、报表、导出共用）。

重点复核：

- **BUG-01** 是否只在“盘符不存在”时死循环；网络盘断开、权限不足是否也会触发同类循环；
- **BUG-03** 除了报告列出的入口，是否还有别的路径参数/分页参数未做 64 位约束
  （用 `grep "int(" app/web/api.py` 全量排查）；
- **BUG-04/05** 修复 `to_decimal` 后，`Infinity`、`sNaN`、超长数字、`1e309` 是否都安全；
- **BUG-02** 是否还有其它路由把表单字符串直接 `int()`（如 `version`、`days`、`force`）。

## 4. 修复要求

- 最小改动，保持现有返回信封 `{ok, data/message}` 与中文提示风格；
- 不改变正常业务行为与既有 642 条测试的通过状态；
- 每个修复必须补一条“修复前失败、修复后通过”的回归断言（可直接把 `xfail` 转为普通用例）；
- 统一异常兜底优先于逐个路由打补丁：
  - 建议在 `app/main.py` 增加 `OverflowError` / `sqlite3.IntegrityError` 的全局处理器；
  - `sync_reimburse` 复用已有 `_sync_flag()`；
  - `to_decimal` 增加 `is_finite()` 校验。
- **不要**为了让测试通过而放宽断言或删除用例。

## 5. 修复后回归

```powershell
# 1) 缺陷用例全部转正
python -m pytest tests/test_v2_known_bugs.py -q

# 2) v2 全量
python -m pytest tests/test_v2_acceptance.py tests/test_v2_stress.py -q

# 3) 既有全仓库回归（排除需要浏览器/外网的用例）
python -m pytest tests -q --ignore=tests/test_e2e_ultimate.py
```

通过标准：

- `known_bugs` 0 xfailed（`@BUG` 标记全部移除）；
- acceptance 268 passed、stress 19 passed；
- 既有测试除 `test_e2e_ultimate.py`（Playwright 浏览器未安装）与 `tests/test_license.py` 的
  `cloud` 云端用例（需本地 `cloud/` 包与 mock 服务）外，全部通过；
- `pytest` 退出码 0。

## 6. 继续扩大遍历（“所有细小功能都要遍历到”）

新增的 `TestRouteContract` 会从 `app.openapi()` 动态枚举全部路由：

- 新增任何路由后，如果没加入 smoke 或 `SMOKE_SKIP` + `SEMANTIC_COVERED`，该用例会失败；
- 当前 146 个 method+path 的逐条清单见 `ROUTE_COVERAGE_v2.md`；
- 请为本次修复涉及的新分支补参数化用例（空值/超长/非法类型/边界值/并发）；
- 建议再补三类当前未覆盖的场景：
  1. OCR 图片发票真实样本（`RapidOCR` 可用时）；
  2. 真实云端支付下单/查单（用本地 mock 云，禁止打生产）；
  3. Playwright 浏览器交互（拖拽、双击编辑、进度条）。

## 7. 交付物

1. 代码修复 diff（按 BUG 编号分 commit 更佳）；
2. 更新后的 `BUG_REPORT_v2.md`（状态改为“已修复”、补修复说明）；
3. 新增/转正的回归用例清单；
4. 最终一次全量测试的控制台输出（含耗时与通过数）。

## 8. 可直接粘给 Trae 的执行指令

```text
请阅读仓库根目录 TRAE_验证任务.md 和 BUG_REPORT_v2.md，按以下顺序执行：
1) 运行 tests/test_v2_acceptance.py、test_v2_stress.py、test_v2_known_bugs.py，核对基线；
2) 逐条复现 BUG-01~07，确认根因（不要只信报告）；
3) 以最小改动修复，优先全局异常兜底与共用函数（to_decimal/_sync_flag）；
4) 将已修复的 xfail 转为普通回归用例，补充边界测试；
5) 运行 v2 全量 + 既有全仓库回归，输出最终结果与 diff。
约束：不要修改正式数据库 data/fapiao.db；测试数据目录用 FAPIAO_DATA_DIR 隔离；
不要删除或弱化任何既有断言。
```
