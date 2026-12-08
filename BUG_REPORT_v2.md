# 发票报销核对助手 · v2 独立验收缺陷报告

- 生成时间：2026-12-08
- 被测代码：`E:\fapiaosystem\fapiaocheck`
- 测试代码：`tests/test_v2_acceptance.py`、`tests/test_v2_stress.py`、`tests/test_v2_known_bugs.py`、`tests/v2_support.py`
- 运行环境：Windows / Python 3.10.11 / FastAPI 0.143 / SQLite
- 结论：**核心业务链路稳定，但发现 7 类可复现缺陷**，其中 1 类会造成后台线程死循环。

---

## 一、缺陷总表

| 编号 | 严重度 | 影响面 | 现象 | 状态 |
|---|---|---|---|---|
| BUG-01 | **高** | 附件目录迁移 / 异步任务 | 目标盘符不存在时进入死循环，请求/任务永不返回，CPU 100% | ✅ 已修复 |
| BUG-02 | 中 | 发票分类 | `sync_reimburse=abc` 等非法值 → 500 | ✅ 已修复 |
| BUG-03 | 中 | 全局 ID/分页参数 | 超过 2^63 的整数 ID/页码 → SQLite OverflowError → 500（十余处入口） | ✅ 已修复 |
| BUG-04 | 中 | 发票金额 | 金额为 `NaN` 时 → `decimal.InvalidOperation` → 500 | ✅ 已修复 |
| BUG-05 | 中 | 报销单金额 | 金额 `NaN` 被当作合法值入库（TEXT `'NaN'`），污染金额汇总 | ✅ 已修复 |
| BUG-06 | 中 | 报销模板 | 缺少金额锚点 → `TemplateError` 未捕获 → 500 | ✅ 已修复 |
| BUG-07 | 低 | 公司抬头 | 重复税号 → 唯一索引 `IntegrityError` 未捕获 → 500 | ✅ 已修复 |

> 复现用例全部在 `tests/test_v2_known_bugs.py`，已移除 `xfail` 标记转为普通回归，并补充修复边界用例。

---

## 二、缺陷详情

### BUG-01（高）不存在的盘符让附件迁移死循环

**复现**

```powershell
cd E:\fapiaosystem\fapiaocheck
python -m pytest tests/test_v2_known_bugs.py::test_bug01_nonexistent_drive_migration_returns -q
```

或手工调用：

```python
from app.service import backup_service
backup_service.migrate_upload_dir(r"Z:\no_such_drive\uploads")
```

**现象**

- 函数永不返回；`POST /api/storage/path`、`POST /api/tasks/migrate` 的请求线程/后台任务持续 100% CPU。
- 异步迁移任务状态永远停在 `running`。

**根因**

`app/service/backup_service.py:513-525` 的磁盘空间预检：

```python
probe = target
while not probe.exists():
    probe = probe.parent
```

当 `Z:` 盘不存在时，`Path("Z:\\").parent` 仍是 `Z:\`，循环条件永远为真。

**建议修复**

- 循环中检测到达根后仍不存在则返回“目标盘符/路径不存在”；
- 或先判断 `Path(target).anchor` / `os.path.splitdrive(target)[0]` 是否存在；
- 更稳妥：用 `shutil.disk_usage(target.anchor)` 外层 try/except，失败即返回业务错误；
- 同时给异步任务加整体超时（当前 `task_service` 无超时）。

---

### BUG-02（中）发票分类接口非法 `sync_reimburse` → 500

**复现**

```powershell
python -m pytest "tests/test_v2_known_bugs.py::test_bug02_invalid_sync_flag_not_500" -q
```

```http
POST /api/invoices/1/category
category=差旅费&sync_reimburse=abc
```

**现象**：HTTP 500 `Internal Server Error`。

**根因**

`app/web/api.py:267`：

```python
sync = None if sync_reimburse == "" else bool(int(sync_reimburse or 0))
```

`int("abc")` 抛 `ValueError`，路由未捕获。

**建议修复**

复用同文件已存在的 `_sync_flag()`（`api.py:109-115`），非法值返回 `ok=false` + 中文提示；避免在路由内裸 `int()`。

---

### BUG-03（中）超大整数 ID / 页码 → SQLite OverflowError → 500

**复现**

```powershell
python -m pytest tests/test_v2_known_bugs.py -k "bug03" -q
```

典型请求（ID = 10^30）：

```
GET  /api/invoices/1000000000000000000000000000000
GET  /api/invoices/1000000000000000000000000000000/file
POST /api/invoices/1000000000000000000000000000000/delete
POST /api/match/1000000000000000000000000000000/confirm
DELETE /api/team/users/1000000000000000000000000000000
POST /api/companies/1000000000000000000000000000000/delete
POST /api/rules/1000000000000000000000000000000/toggle
POST /api/invoices/batch-delete  ids=1,1000000000000000000000000000000
GET  /api/audit?page=1000000000000000000000000000000
GET  /api/recycle-bin?page=1000000000000000000000000000000
```

**现象**：以上全部 500；普通越界 ID（如 999999）行为正常。

**根因**

FastAPI 的 `int` 路径/查询参数接受任意精度 Python 整数；传给 sqlite3 时超过 64 位有符号范围，抛
`OverflowError: Python int too large to convert to SQLite INTEGER`，全局异常处理未覆盖。

**建议修复（任选其一，建议 1+2）**

1. 增加全局 `OverflowError` 异常处理器，返回 400/422 的统一 JSON；
2. 对 ID/页码做边界约束：`0 < id <= 2**63-1`，页码 `page <= 10_000_000`（或按 total 收敛）；
3. 对 `ids` CSV 解析函数统一过滤越界值（当前 `isdigit()` 只校验格式，不校验范围）。

---

### BUG-04（中）金额 `NaN` → 500

**复现**

```powershell
python -m pytest tests/test_v2_known_bugs.py -k "bug04" -q
```

```http
POST /api/invoices/manual
invoice_no=BUG04&invoice_date=2026-12-08&total_amount=NaN
```

以及异常票修正：

```http
POST /api/invoices/{id}/fix
payload={"total_amount":"NaN","amount":"NaN","tax_amount":"0"}
```

**现象**：500。

**根因**

- `app/domain/normalize.py:35-38`：`Decimal("NaN")` 能成功构造并通过 `quantize`；
- `app/domain/validator.py:57`：`dto.total_amount < 0` 对 NaN 比较抛 `decimal.InvalidOperation`；
- `fix_abnormal` 复用同一套标准化/校验。

**建议修复**

`to_decimal` 在返回前校验 `value.is_finite()`，非有限值返回 `None`；`validator` 对所有金额比较增加
`is_finite()` 防御。这样人工录入会得到“金额无效/缺失 total_amount”，异常票修正返回业务错误而不是 500。

---

### BUG-05（中）报销单金额 `NaN` 被入库

**复现**

```powershell
python -m pytest tests/test_v2_known_bugs.py::test_bug05_reimburse_nan_rejected -q
```

```http
POST /api/reimburses/manual  amount=NaN
```

**现象**：返回 `ok=true`；数据库 `reimburse.amount` 为 TEXT `'NaN'`。
SQLite `SUM(amount)` 返回 `0.0`，金额排序/汇总/对账被静默污染。

**根因**

`app/service/reimburse_service.py:604-606` 只用 `amount is None` 判断；`Decimal('NaN')` 不是 None。

**建议修复**

与 BUG-04 同一处修复（`to_decimal` 拒绝非有限值）；并在 `manual_create` / Excel 导入落库前再次校验
`amount.is_finite()`，避免历史调用绕过。

---

### BUG-06（中）模板缺少金额锚点 → 500

**复现**

```powershell
python -m pytest tests/test_v2_known_bugs.py::test_bug06_template_missing_anchor_not_500 -q
```

```http
POST /api/reimburses/templates
name=缺少金额&fields_config={"fields":[{"excel_header":"提交人","system_key":"submitter"}]}
```

**现象**：500；前端只看到“服务器错误”，无法得知是缺少金额字段。

**根因**

`app/service/template_service.py:122-129` 抛 `TemplateError`；`app/web/api.py:388-398` 创建/更新/复制
模板的路由均未捕获该异常。

**建议修复**

在 `create_template`、`update_template`、`copy_template` 捕获 `TemplateError`，返回 400 +
`{"ok": false, "message": str(e)}`。

---

### BUG-07（低）重复税号公司抬头 → 500

**复现**

```powershell
python -m pytest tests/test_v2_known_bugs.py::test_bug07_duplicate_company_tax_no_not_500 -q
```

连续两次 `POST /api/companies`，`tax_no` 相同（大小写不同也会命中，因为服务端已转大写）。

**现象**：第二次 500。

**根因**

`company_profile.tax_no` 有唯一索引（`app/repository/db.py:297`）；`app/web/api.py:1006-1014` 的
`add_company` 直接 insert，未捕获 `sqlite3.IntegrityError`。

**建议修复**

捕获 `IntegrityError` 返回 400「该税号已存在」；或先查重再插入（仍需捕获并发冲突）。

---

## 三、验证过程中确认“不是缺陷”的行为

| 现象 | 结论 |
|---|---|
| 手工录入负数金额成功且标记红冲 | 设计允许（红冲发票），不是缺陷 |
| 手工录入相同「代码+号码」被拒绝；导入相同号码不同内容标记 `DUPLICATE` | 两条链路设计不同，行为符合文档 |
| 报销内容明细列被截断到 30 字，原始值存 `raw_json.item_summary_user` | 设计明确，不是缺陷 |
| 财务访问 `/settings/team` 302 → `/settings/rules` | 设计行为 |
| 用户名允许中文（`str.isalnum()` 对中文为真） | 与“字母数字”文案不完全一致，但不影响安全，暂记为产品口径问题 |
| 相同 Excel 文件二次导入先返回 `need_file_confirm` | 文件级 MD5 去重优先于行级查重，符合设计 |

---

## 四、建议修复顺序

1. BUG-01（会导致线程/进程卡死，最高优先）
2. BUG-03（面最广，统一异常处理可一次覆盖十余入口）
3. BUG-04 / BUG-05（同一根因，改 `to_decimal` 即可同时修复）
4. BUG-02 / BUG-06 / BUG-07（路由层补 try/except，改动小）

修复后请：

```powershell
python -m pytest tests/test_v2_known_bugs.py -q
python -m pytest tests/test_v2_acceptance.py tests/test_v2_stress.py -q
```

并将 `test_v2_known_bugs.py` 中对应 `@BUG` 标记移除，转为永久回归。

---

## 五、修复记录（2026-12-08）

| 编号 | 修复位置 | 改动要点 |
|---|---|---|
| BUG-01 | `app/service/backup_service.py:513` | 向上探测祖先目录时，若 `parent == probe`（已到盘符根/UNC 根）立即跳出；仍不存在则返回业务错误「目标磁盘或路径不存在…」。顺带覆盖网络盘未连接、路径无权限、`shutil.disk_usage` 抛错（由原有 `except OSError` 兜底） |
| BUG-02 | `app/web/api.py:267` | 复用同文件 `_sync_flag()`，非法值返回 `{ok:false,message:"sync_reimburse 只能为空、0 或 1"}` |
| BUG-03 | `app/main.py:152` | 新增全局 `OverflowError` 处理器：400 + `code=PARAM_OUT_OF_RANGE`；一次覆盖全部 10+ 个 ID/页码入口（含 `ids` CSV、乐观锁版本号） |
| BUG-04 | `app/domain/normalize.py:27` | `to_decimal` 增加 `is_finite()` 校验，并把 `quantize` 的 `InvalidOperation` 归为非法值；`NaN/Infinity/-Infinity/sNaN/1e309/超长数字` 均返回 `None` |
| BUG-05 | 同上 | 报销单 `manual_create` 走同一 `to_decimal`，`NaN` 直接得到「金额无效」，不再落库为 TEXT `'NaN'` |
| BUG-06 | `app/web/api.py:398/421/429` | `create/update/copy` 模板捕获 `TemplateError` → `{ok:false,message}`，前端可见「必须映射金额字段」 |
| BUG-07 | `app/web/api.py:1018` + `app/main.py:160` | `add_company` 捕获 `IntegrityError` 返回「该税号已存在」；同时新增全局 `IntegrityError` 处理器兜底其他唯一约束 |

复核结论：
- 原有正常行为未改变（`to_decimal` 对合法金额结果一致；`_sync_flag` 对 `""/0/1` 结果一致）；
- 既有断言未删除、未弱化，仅把 16 条 `xfail` 去掉标记转正；
- 新增边界用例见 `tests/test_v2_known_bugs.py::TestFixBoundaries`（12 项参数化 + 7 项场景断言）。
