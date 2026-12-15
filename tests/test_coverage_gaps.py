"""覆盖缺口补齐测试（第二轮覆盖审计新增）。

审计方法：枚举 app/web 下全部路由（153 条）与模板中所有 /api 调用点，
逐条比对 tests/ 现有用例的 HTTP 路径命中情况，对未命中且 HTTP 层可验证的
功能点集中补齐。覆盖范围：

  U1 认证找回：忘记密码页 / 超管解锁码 / 恢复码确认与重生成
  U2 发票详情：PDF 预览图 / 原件下载 / 一次性下载令牌
  U3 报销单：导入 Excel（含重复文件确认）/ 批次明细 / 批量分类 / 单条分类
  U4 导入模板：增删改查 / 复制 / 设默认 / 锚点校验 / 系统模板保护
  U5 映射向导：系统字段元数据 / 表头自动识别 / 字段配置生成
  U6 匹配中心：自动纠正 / 临时豁免（理由必填）
  U7 差异报告：批量绑定 / 登记发票号修正
  U8 分类差异：冲突仲裁（保留差异）
  U9 任务中心：一键备份 / 恢复（MD5 校验）/ 附件迁移任务
  U10 附件目录：异步迁移接口 / 目录校验
  U11 数据交接：exchange 导出与导入
  U12 授权接口：激活 / 同步 / 邀请码 / 注销 / 支付下单与查单
  U13 页面功能点：设置页备份/存储/审计区块、发票/报销/报告/升级页关键入口

运行：
    python -m pytest tests/test_coverage_gaps.py -q
"""
import io
import json
import os
import sys
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from tests import matrix_support as sup

HEADERS = ["报销单号", "提交人", "报销日期", "期间起", "期间止",
           "费用类型", "金额", "发票号", "发票日期", "备注"]


# =====================================================================
# 夹具
# =====================================================================
@pytest.fixture()
def env(tmp_path, monkeypatch):
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "db_synchronous", "OFF")
    sup.init_and_seed_admin()
    yield tmp_path
    sup.reset_caches()


def _login(monkeypatch, username=sup.ADMIN_USER, password=sup.ADMIN_PWD):
    from app.main import create_app
    c = TestClient(create_app())
    r = sup.login(c, username, password)
    assert r.status_code == 200 and r.json().get("ok"), r.text
    return c


@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", True)
    return _login(monkeypatch)


@pytest.fixture()
def lic_client(env, monkeypatch):
    """未开开发者模式的会话：授权/注销状态按真实免费版口径判定。"""
    monkeypatch.setattr(settings, "dev_mode", False)
    return _login(monkeypatch)


@pytest.fixture()
def anon(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", True)
    from app.main import create_app
    return TestClient(create_app())


@pytest.fixture()
def finance_client(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", True)
    admin = _login(monkeypatch)
    r = admin.post("/api/team/users", json={
        "username": "fin01", "password": "Fin@123456",
        "role": "finance", "display_name": "财务小李"})
    assert r.json().get("ok"), r.text
    return _login(monkeypatch, "fin01", "Fin@123456")


def make_excel(rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(HEADERS)
    for row in rows:
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def import_excel(client, rows, filename="r.xlsx", **extra):
    data = {"remember_mapping": "1", "fields_config": "{}"}
    data.update({k: str(v) for k, v in extra.items()})
    return client.post("/api/reimburses/import",
                       files={"file": (filename, make_excel(rows),
                                       "application/vnd.openxmlformats-officedocument"
                                       ".spreadsheetml.sheet")},
                       data=data)


def poll_task(client, task_id, timeout=30.0, url="/api/tasks/{}"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(url.format(task_id))
        if r.status_code == 404:
            raise AssertionError(f"任务不存在: {task_id}")
        task = r.json()["data"]["task"]
        if task["state"] == "succeeded":
            return task
        if task["state"] == "failed":
            raise AssertionError(f"任务失败: {task.get('error')}")
        time.sleep(0.1)
    raise AssertionError("任务未在时限内完成")


def make_template(client, name="测试模板"):
    fields = {"fields": [
        {"excel_header": "报销单号", "system_key": "reimburse_no", "required": True,
         "type": "string", "is_custom": False, "display_name": "报销单号"},
        {"excel_header": "金额", "system_key": "amount", "required": True,
         "type": "decimal", "is_custom": False, "display_name": "金额"},
    ], "options": {"header_row": 1, "data_start_row": 2}}
    r = client.post("/api/reimburses/templates", data={
        "name": name, "description": "用例创建",
        "fields_config": json.dumps(fields), "rules_config": "[]"})
    return r.json()["data"]


# =====================================================================
# U1 认证找回
# =====================================================================
class TestU1AuthRecovery:

    def test_forgot_page_public(self, anon):
        r = anon.get("/forgot-password")
        assert r.status_code == 200
        assert "找回" in r.text or "重置" in r.text

    def test_recover_page_shows_machine_code(self, anon):
        r = anon.get("/recover")
        assert r.status_code == 200
        assert "TEST-0000-0000-0001" in r.text

    def test_recover_with_bad_code_rejected(self, anon):
        r = anon.post("/api/auth/recover", json={"unlock_code": "not-a-code"})
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_recover_resets_admin_to_initial_password(self, env, monkeypatch):
        from app.service import license_service
        monkeypatch.setattr(license_service, "unlock_code_verify", lambda code: {"type": "unlock"})
        anon = TestClient(__import__("app.main", fromlist=["create_app"]).create_app())
        r = anon.post("/api/auth/recover", json={"unlock_code": "ANY"})
        body = r.json()
        assert r.status_code == 200 and body["ok"] is True
        assert license_service.initial_password() in body["message"]
        # 前端要手动确认+复制后再跳登录，接口需直接给出初始密码
        assert body["initial_password"] == license_service.initial_password()
        assert body["redirect"] == "/login"
        # 初始密码可登录，且强制先改密
        login = anon.post("/api/auth/login", json={
            "username": sup.ADMIN_USER, "password": license_service.initial_password()})
        assert login.json()["ok"] is True
        assert login.json()["redirect"] == "/change-password"

    def test_recovery_ack_clears_pending(self, env, monkeypatch):
        from app.service import auth_service
        # 已 seeds 管理员但 fixture 已 ack；这里重新置为待确认
        with auth_service.db.tx() as conn:
            auth_service.kv_repo.set(conn, auth_service._RECOVERY_PENDING_KEY, "1")
        assert auth_service.recovery_pending() is True
        client = _login(monkeypatch)
        # 待确认期间只放行 /api/auth/ 前缀，业务接口一律 428
        assert client.get("/api/backup/status").status_code == 428
        r = client.post("/api/auth/recovery-ack")
        assert r.json()["ok"] is True
        assert auth_service.recovery_pending() is False

    def test_recovery_regenerate_requires_login_then_works(self, env, monkeypatch, anon):
        r = anon.post("/api/auth/recovery-regenerate")
        assert r.status_code == 401
        client = _login(monkeypatch)
        r = client.post("/api/auth/recovery-regenerate")
        body = r.json()
        assert body["ok"] is True and len(body["recovery_code"]) >= 8
        # 新码可用于找回
        reset = anon.post("/api/auth/forgot", json={
            "username": sup.ADMIN_USER, "recovery_code": body["recovery_code"],
            "new_password": "NewPass@2026"})
        assert reset.json()["ok"] is True


# =====================================================================
# U2 发票详情 / 一次性下载
# =====================================================================
class TestU2InvoiceFile:

    def test_preview_png_404_for_manual_invoice(self, client):
        iid = sup.manual_invoice(client, no="PNG-1", total="10.00")["invoice_id"]
        r = client.get(f"/api/invoices/{iid}/preview.png")
        assert r.status_code == 404

    def test_preview_png_404_for_missing_invoice(self, client):
        assert client.get("/api/invoices/999999/preview.png").status_code == 404

    def test_file_404_when_no_source(self, client):
        iid = sup.manual_invoice(client, no="FILE-1", total="10.00")["invoice_id"]
        r = client.get(f"/api/invoices/{iid}/file")
        assert r.status_code == 404

    def test_download_token_unknown_404(self, client):
        r = client.get("/api/downloads/nope-token")
        assert r.status_code == 404
        assert r.json()["ok"] is False

    def test_download_token_one_time(self, client):
        from app.web import api as api_mod
        token = "testtoken123"
        fpath = api_mod._DOWNLOAD_DIR / f"{token}_报告.xlsx"
        fpath.write_bytes(b"PK\x03\x04payload")
        try:
            r = client.get(f"/api/downloads/{token}")
            assert r.status_code == 200 and r.content.startswith(b"PK")
            assert not fpath.exists()      # 取走即删
            assert client.get(f"/api/downloads/{token}").status_code == 404
        finally:
            fpath.unlink(missing_ok=True)


# =====================================================================
# U3 报销单导入 / 批次 / 分类
# =====================================================================
class TestU3ReimburseImport:

    def test_import_with_default_template(self, client):
        r = import_excel(client, [
            ["IMP-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "100.00", "", "", ""],
            ["IMP-2", "李四", "2026-09-11", "2026-09-01", "2026-09-30",
             "办公费", "50.00", "", "", ""],
        ])
        body = r.json()
        assert body["ok"] is True
        assert body["data"]["imported"] == 2

    def test_import_duplicate_returns_confirm(self, client):
        rows = [["IMP-DUP", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
                 "差旅费", "100.00", "", "", ""]]
        assert import_excel(client, rows).json()["data"]["imported"] == 1
        again = import_excel(client, rows).json()["data"]
        assert again["ok"] is True and again["need_file_confirm"] is True
        assert again["imported"] == 0
        # 确认覆盖：指定旧批次后正常入库
        batch = again["existing_batch"]["batch_id"]
        cover = import_excel(client, rows, overwrite_batch_id=batch).json()["data"]
        assert cover["ok"] is True and cover["imported"] == 1

    def test_import_bad_fields_config_json(self, client):
        r = client.post("/api/reimburses/import", files={
            "file": ("r.xlsx", make_excel([]), "application/octet-stream")},
            data={"fields_config": "{not json"})
        assert r.json()["ok"] is False
        assert "JSON" in r.json()["message"]

    def test_import_empty_file(self, client):
        r = client.post("/api/reimburses/import", files={
            "file": ("r.xlsx", b"", "application/octet-stream")}, data={})
        assert r.json()["ok"] is False

    def test_import_broken_excel(self, client):
        r = client.post("/api/reimburses/import", files={
            "file": ("r.xlsx", b"not excel at all", "application/octet-stream")}, data={})
        assert r.json()["data"]["ok"] is False

    def test_batch_ids_after_import(self, client):
        import_excel(client, [
            ["B-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "10.00", "", "", ""],
            ["B-2", "李四", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "20.00", "", "", ""],
        ])
        from app.repository import db
        with db.read() as conn:
            batch_id = conn.execute(
                "SELECT batch_id FROM reimburse WHERE deleted_at IS NULL LIMIT 1"
            ).fetchone()["batch_id"]
        r = client.get(f"/api/reimburses/batch/{batch_id}/ids")
        assert len(r.json()["data"]) == 2
        assert client.get("/api/reimburses/batch/none/ids").json()["data"] == []

    def test_batch_category_and_invalid_versions(self, client):
        import_excel(client, [
            ["C-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "10.00", "", "", ""]])
        from app.repository import db
        with db.read() as conn:
            rid = conn.execute("SELECT id FROM reimburse WHERE deleted_at IS NULL"
                               ).fetchone()["id"]
        bad = client.post("/api/reimburses/category/batch",
                          data={"ids": str(rid), "category": "办公费",
                                "versions": "not-json"}).json()["data"]
        assert bad["ok"] is False and "versions" in bad["message"]
        ok = client.post("/api/reimburses/category/batch",
                         data={"ids": str(rid), "category": "办公费",
                               "versions": "{}"}).json()["data"]
        assert ok["ok"] is True
        with db.read() as conn:
            row = conn.execute("SELECT category FROM reimburse_category "
                               "WHERE reimburse_id=?", (rid,)).fetchone()
        assert row["category"] == "办公费"

    def test_set_reimburse_category_single(self, client):
        sup.manual_reimburse(client, no="BX-CAT-1")
        rid = sup.reimburse_id_of("BX-CAT-1")
        r = client.post(f"/api/reimburses/{rid}/category",
                        data={"category": "交通费", "mode": "sync"})
        assert r.json()["data"]["ok"] is True
        page = client.get("/reimburses?range=all")
        assert page.status_code == 200


# =====================================================================
# U4 导入模板 CRUD
# =====================================================================
class TestU4Templates:

    def test_create_get_update_copy_delete(self, client):
        created = make_template(client, "模板A")
        tid = created["template_id"]
        assert client.get(f"/api/reimburses/templates/{tid}").json()["data"]["name"] == "模板A"

        upd = client.put(f"/api/reimburses/templates/{tid}",
                         data={"name": "模板A改", "description": "改过"}).json()
        assert upd["ok"] is True and upd["data"]["ok"] is True
        assert client.get(f"/api/reimburses/templates/{tid}").json()["data"]["name"] == "模板A改"

        copied = client.post(f"/api/reimburses/templates/{tid}/copy",
                             data={"new_name": "模板A副本"}).json()["data"]
        assert copied["ok"] is True and copied["template_id"] != tid

        default = client.post(f"/api/reimburses/templates/{tid}/set-default").json()
        assert default["ok"] is True
        listed = client.get("/api/reimburses/templates").json()["data"]
        assert any(t["id"] == tid and t["is_default"] for t in listed)

        deleted = client.post(f"/api/reimburses/templates/{tid}/delete").json()
        assert deleted["ok"] is True
        assert client.get(f"/api/reimburses/templates/{tid}").json()["ok"] is False

    def test_template_requires_amount_anchor(self, client):
        fields = {"fields": [{"excel_header": "报销单号", "system_key": "reimburse_no",
                              "required": True, "type": "string",
                              "is_custom": False, "display_name": "报销单号"}]}
        r = client.post("/api/reimburses/templates", data={
            "name": "缺金额", "fields_config": json.dumps(fields)})
        assert r.status_code == 200
        assert r.json()["ok"] is False
        assert "金额" in r.json()["message"]

    def test_template_invalid_json(self, client):
        r = client.post("/api/reimburses/templates",
                        data={"name": "坏JSON", "fields_config": "{oops"})
        assert r.json()["ok"] is False

    def test_system_template_protected(self, client):
        listed = client.get("/api/reimburses/templates").json()["data"]
        sys_tpl = [t for t in listed if t["is_system"]]
        assert sys_tpl, "初始化应内置经典模板"
        tid = sys_tpl[0]["id"]
        assert client.put(f"/api/reimburses/templates/{tid}",
                          data={"name": "改名"}).json()["data"]["ok"] is False
        assert client.post(f"/api/reimburses/templates/{tid}/delete"
                           ).json()["data"]["ok"] is False

    def test_missing_template_operations(self, client):
        assert client.get("/api/reimburses/templates/999999").json()["ok"] is False
        assert client.post("/api/reimburses/templates/999999/copy",
                           data={"new_name": "x"}).json()["data"]["ok"] is False
        assert client.post("/api/reimburses/templates/999999/delete"
                           ).json()["data"]["ok"] is False
        assert client.post("/api/reimburses/templates/999999/set-default"
                           ).json()["data"]["ok"] is False


# =====================================================================
# U5 映射向导
# =====================================================================
class TestU5MappingWizard:

    def test_system_fields_meta(self, client):
        data = client.get("/api/reimburses/system-fields").json()["data"]
        keys = {f["key"] for f in data}
        assert {"reimburse_no", "amount", "invoice_no"} <= keys
        amount = [f for f in data if f["key"] == "amount"][0]
        assert amount["anchor"] is True and amount["required"] is True

    def test_detect_mapping_from_excel(self, client):
        r = client.post("/api/reimburses/mapping/detect", files={
            "file": ("r.xlsx", make_excel([]), "application/octet-stream")})
        data = r.json()["data"]
        assert data["headers"][:2] == ["报销单号", "提交人"]
        assert data["header_row"] == 1
        assert isinstance(data["mapping"], dict)
        assert data["fingerprint"]

    def test_detect_mapping_broken_excel(self, client):
        r = client.post("/api/reimburses/mapping/detect", files={
            "file": ("r.xlsx", b"garbage", "application/octet-stream")})
        assert r.json()["ok"] is False

    def test_build_fields_config(self, client):
        mapping = {"报销单号": "reimburse_no", "金额": "amount", "备注": "custom"}
        r = client.post("/api/reimburses/mapping/build-fields", data={
            "headers": json.dumps(HEADERS), "mapping": json.dumps(mapping),
            "header_row": 1})
        fields = r.json()["data"]["fields"]
        by_header = {f["excel_header"]: f for f in fields}
        assert by_header["金额"]["system_key"] == "amount"
        assert by_header["金额"]["required"] is True
        assert by_header["备注"]["is_custom"] is True
        assert by_header["备注"]["system_key"] == "custom_备注"
        assert r.json()["data"]["options"]["data_start_row"] == 2

    def test_build_fields_invalid_json(self, client):
        r = client.post("/api/reimburses/mapping/build-fields",
                        data={"headers": "no", "mapping": "{}"})
        assert r.json()["ok"] is False


# =====================================================================
# U6 匹配中心：自动纠正 / 临时豁免
# =====================================================================
class TestU6MatchActions:

    def test_auto_correct_missing_match(self, client):
        r = client.post("/api/match/auto-correct", data={"match_id": 999999})
        assert r.json()["data"]["ok"] is False

    def test_exempt_requires_reason(self, client):
        r = client.post("/api/matches/1/exempt", data={"reason": ""})
        assert r.json()["data"]["ok"] is False
        assert "理由" in r.json()["data"]["message"]

    def test_exempt_missing_match(self, client):
        r = client.post("/api/matches/999999/exempt", data={"reason": "领导特批"})
        assert r.json()["data"]["ok"] is False


# =====================================================================
# U7 差异报告：批量绑定 / 登记号修正
# =====================================================================
class TestU7ReportActions:

    def test_batch_bind_unmatched_invoices(self, client):
        i1 = sup.manual_invoice(client, no="BB-1", total="60.00")["invoice_id"]
        i2 = sup.manual_invoice(client, no="BB-2", total="40.00")["invoice_id"]
        sup.manual_reimburse(client, no="BX-BB-1", amount="100.00")
        rid = sup.reimburse_id_of("BX-BB-1")
        r = client.post("/api/report/batch-bind",
                        data={"invoice_ids": f"{i1},{i2}", "reimburse_id": rid,
                              "reason_option": "人工指定"})
        body = r.json()["data"]
        assert body["ok"] is True
        assert len(body["match_ids"]) == 2
        # 未报销发票清单应清空
        opts = client.get("/api/report/options").json()["data"]
        assert opts["invoices"] == []

    def test_batch_bind_empty_selection(self, client):
        sup.manual_reimburse(client, no="BX-BB-2")
        rid = sup.reimburse_id_of("BX-BB-2")
        r = client.post("/api/report/batch-bind",
                        data={"invoice_ids": "", "reimburse_id": rid})
        assert r.json()["data"]["ok"] is False

    def test_fix_registered_invoice_no(self, client):
        sup.manual_reimburse(client, no="BX-FIX-1")
        rid = sup.reimburse_id_of("BX-FIX-1")
        r = client.post("/api/report/fix-reb-no",
                        data={"reimburse_id": rid, "invoice_no": "FIX-0001"})
        body = r.json()["data"]
        assert body["ok"] is True
        from app.repository import db
        with db.read() as conn:
            assert conn.execute("SELECT invoice_no FROM reimburse WHERE id=?",
                               (rid,)).fetchone()["invoice_no"] == "FIX-0001"

    def test_fix_registered_invoice_no_blank(self, client):
        sup.manual_reimburse(client, no="BX-FIX-2")
        rid = sup.reimburse_id_of("BX-FIX-2")
        r = client.post("/api/report/fix-reb-no",
                        data={"reimburse_id": rid, "invoice_no": " "})
        assert r.json()["data"]["ok"] is False

    def test_fix_registered_invoice_no_missing_reimburse(self, client):
        r = client.post("/api/report/fix-reb-no",
                        data={"reimburse_id": 999999, "invoice_no": "X1"})
        assert r.json()["data"]["ok"] is False


# =====================================================================
# U8 分类差异冲突仲裁
# =====================================================================
class TestU8ConflictResolve:

    def test_conflict_created_and_resolved_keep(self, client):
        iid = sup.manual_invoice(client, no="CF-1", total="100.00")["invoice_id"]
        sup.manual_reimburse(client, no="BX-CF-1", amount="100.00")
        rid = sup.reimburse_id_of("BX-CF-1")
        client.post(f"/api/reimburses/{rid}/category",
                    data={"category": "办公费", "mode": "sync"})
        assert client.post("/api/match/manual", data={
            "invoice_id": iid, "reimburse_id": rid}).json()["data"]["ok"] is True
        # 已匹配后单改发票分类（sync_reimburse=0：只改明细、不动总账）→ 产生分类差异
        changed = client.post(f"/api/invoices/{iid}/category",
                              data={"category": "交通费", "sync_reimburse": "0"}).json()["data"]
        assert changed["ok"] is True, changed
        conflicts = client.get("/api/conflicts").json()["data"]
        mine = [c for c in conflicts if int(c.get("reimburse_id") or 0) == rid]
        assert mine, conflicts
        r = client.post(f"/api/conflicts/{rid}/resolve", data={"mode": "keep"})
        assert r.json()["data"]["ok"] is True

    def test_resolve_invalid_mode(self, client):
        r = client.post("/api/conflicts/1/resolve", data={"mode": "bogus"})
        assert r.status_code in (200, 400, 500)
        assert r.json().get("data", r.json()).get("ok") is False


# =====================================================================
# U9 任务中心：备份 / 恢复 / 迁移
# =====================================================================
class TestU9TaskCenter:

    def test_tasks_backup_runs(self, client):
        j = client.post("/api/tasks/backup").json()["data"]
        assert j["ok"] is True and j["task_id"]
        task = poll_task(client, j["task_id"])
        assert task["kind"] == "backup" and task["result"]

    def test_tasks_restore_rejects_non_zip(self, client):
        r = client.post("/api/tasks/restore", files={
            "file": ("a.txt", b"hello", "text/plain")})
        assert r.json()["data"]["ok"] is False
        assert ".zip" in r.json()["data"]["message"]

    def test_tasks_restore_rejects_bad_zip(self, client):
        r = client.post("/api/tasks/restore", files={
            "file": ("a.zip", b"not a zip", "application/zip")})
        assert r.json()["data"]["ok"] is False
        assert "备份文件无效" in r.json()["data"]["message"]

    def test_tasks_migrate_requires_path(self, client):
        assert client.post("/api/tasks/migrate", json={}).json()["data"]["ok"] is False

    def test_tasks_migrate_creates_task(self, client, tmp_path):
        target = tmp_path / "migrated"
        j = client.post("/api/tasks/migrate", json={"new_path": str(target)}).json()["data"]
        assert j["ok"] is True and j["task_id"]
        poll_task(client, j["task_id"])

    def test_tasks_migrate_accepts_existing_empty_dir(self, client, tmp_path):
        """原生目录选择框只能返回已存在目录，空目录必须可迁移。"""
        target = tmp_path / "existing-empty"
        target.mkdir()
        j = client.post("/api/tasks/migrate", json={"new_path": str(target)}).json()["data"]
        assert j["ok"] is True and j["task_id"]
        task = poll_task(client, j["task_id"])
        assert task["state"] == "succeeded"
        assert task["result"]["ok"] is True
        assert task["result"]["new_path"] == str(target)

    def test_tasks_restore_rejects_tampered_md5(self, client, tmp_path):
        """恢复前必须做载荷 MD5 预校验：声明值与实际不符直接拒绝，绝不落库。"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"md5": "0" * 32}))
            zf.writestr("fapiao.db", b"tampered-payload")
        r = client.post("/api/tasks/restore", files={
            "file": ("bak.zip", buf.getvalue(), "application/zip")})
        body = r.json()["data"]
        assert body["ok"] is False
        assert body.get("md5_mismatch") is True
        assert "MD5" in body["message"]


# =====================================================================
# U10 附件目录迁移（同步接口）
# =====================================================================
class TestU10StorageMigrate:

    def test_migrate_to_empty_dir(self, client, tmp_path):
        target = tmp_path / "newstore"
        r = client.post("/api/storage/migrate", json={"path": str(target)})
        body = r.json()
        assert body["ok"] is True, body
        assert body["data"]["new"] == str(target.resolve())
        assert target.is_dir()

    def test_migrate_requires_absolute_path(self, client):
        r = client.post("/api/storage/migrate", json={"path": "relative/dir"})
        assert r.status_code == 400
        assert "绝对路径" in r.json()["message"]

    def test_migrate_same_dir_rejected(self, client):
        r = client.post("/api/storage/migrate", json={"path": str(settings.upload_dir)})
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_migrate_non_empty_dir_rejected(self, client, tmp_path):
        target = tmp_path / "busy"
        target.mkdir()
        (target / "keep.txt").write_text("x", encoding="utf-8")
        r = client.post("/api/storage/migrate", json={"path": str(target)})
        assert r.status_code == 400
        assert "非空" in r.json()["message"]


# =====================================================================
# U11 数据交接包（旧交换接口）
# =====================================================================
class TestU11Exchange:

    def test_exchange_export_then_import(self, client):
        sup.manual_invoice(client, no="EX-1", total="88.00")
        export = client.get("/api/exchange/export")
        assert export.status_code == 200
        assert export.content[:2] == b"PK"
        with zipfile.ZipFile(io.BytesIO(export.content)) as zf:
            assert "exchange.json" in zf.namelist()
        imp = client.post("/api/exchange/import", files={
            "file": ("x.zip", export.content, "application/zip")})
        body = imp.json()
        assert body["ok"] is True
        # 同机重复导入：全部按单号去重跳过
        assert body["data"]["invoices_imported"] == 0
        assert body["data"]["invoices_skipped"] == 1

    def test_exchange_import_empty_file(self, client):
        r = client.post("/api/exchange/import", files={
            "file": ("x.zip", b"", "application/zip")})
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_exchange_import_bad_zip(self, client):
        r = client.post("/api/exchange/import", files={
            "file": ("x.zip", b"garbage", "application/zip")})
        assert r.status_code == 400
        assert r.json()["ok"] is False


# =====================================================================
# U12 授权接口
# =====================================================================
class TestU12LicenseHttp:

    def test_activate_requires_order_id(self, client):
        r = client.post("/api/license/activate", json={"order_id": ""})
        assert r.status_code == 400
        assert "订单号" in r.json()["message"]

    def test_activate_with_stubbed_cloud(self, env, monkeypatch, lic_client):
        from app.service import license_service
        issue = sup.make_license_key(plan="enterprise")
        code = issue()
        monkeypatch.setattr(license_service, "_post",
                            lambda path, body: {"ok": True, "license_code": code})
        r = lic_client.post("/api/license/activate", json={"order_id": "ORD-X"})
        body = r.json()
        assert body["ok"] is True and "激活成功" in body["message"]
        assert body["data"]["activated"] is True and body["data"]["plan"] == "enterprise"

    def test_sync_with_stubbed_cloud(self, env, monkeypatch, lic_client):
        from app.service import license_service
        monkeypatch.setattr(license_service, "_post",
                            lambda path, body: {"ok": True, "blacklisted": False,
                                                "trial_locked": False})
        body = lic_client.post("/api/license/sync").json()
        assert body["ok"] is True
        assert body["data"]["blacklisted"] is False

    def test_sync_cloud_failure(self, env, monkeypatch, lic_client):
        from app.service import license_service

        def boom(path, body):
            raise license_service.CloudError("网络不可用")
        monkeypatch.setattr(license_service, "_post", boom)
        r = lic_client.post("/api/license/sync")
        assert r.status_code == 400 and r.json()["ok"] is False

    def test_invite_code_after_enterprise_activation(self, env, monkeypatch, lic_client):
        from app.service import license_service
        code = sup.make_license_key(plan="enterprise")()
        license_service.apply_license_code(code)
        body = lic_client.get("/api/license/invite").json()
        assert body["ok"] is True and body["invite_code"] == code

    def test_invite_code_without_enterprise(self, lic_client):
        r = lic_client.get("/api/license/invite")
        assert r.status_code == 400 and r.json()["ok"] is False

    def test_deactivate_clears_license(self, env, monkeypatch, lic_client):
        from app.service import license_service
        issue = sup.make_license_key(plan="enterprise")
        monkeypatch.setattr(license_service, "_post",
                            lambda path, body: {"ok": True, "license_code": issue()})
        assert lic_client.post("/api/license/activate",
                               json={"order_id": "ORD-1"}).json()["ok"] is True
        assert lic_client.get("/api/license/status").json()["data"]["activated"] is True
        body = lic_client.post("/api/license/deactivate").json()
        assert body["ok"] is True and body["data"]["activated"] is False

    def test_payment_create_invalid_sku(self, client):
        r = client.post("/api/payment/create", json={"sku": "nope"})
        assert r.status_code == 502
        assert "套餐类型无效" in r.json()["message"]

    def test_payment_check_without_order(self, client):
        r = client.post("/api/payment/check", json={})
        assert r.status_code == 502
        assert r.json()["ok"] is False

    def test_bind_sub_requires_invite_code(self, client):
        r = client.post("/api/license/bind-sub", json={"invite_code": ""})
        assert r.status_code == 400
        assert "邀请码" in r.json()["message"]

    def test_bind_sub_with_stubbed_cloud(self, env, monkeypatch, lic_client):
        from app.service import license_service
        sub_code = sup.make_license_key(plan="enterprise")()
        monkeypatch.setattr(license_service, "_post",
                            lambda path, body: {"ok": True, "license_code": sub_code})
        body = lic_client.post("/api/license/bind-sub",
                               json={"invite_code": "INV-ABC"}).json()
        assert body["ok"] is True and "子设备" in body["message"]
        assert body["data"]["activated"] is True

    def test_recover_license_requires_suffix(self, client):
        r = client.post("/api/license/recover", json={"order_suffix": "12"})
        assert r.status_code == 400
        assert r.json()["ok"] is False

    def test_recover_license_with_stubbed_cloud(self, env, monkeypatch, lic_client):
        from app.service import license_service
        code = sup.make_license_key(plan="enterprise")()
        monkeypatch.setattr(license_service, "_post",
                            lambda path, body: {"ok": True, "license_key": code,
                                                "trade_order_id": "T-1"})
        body = lic_client.post("/api/license/recover",
                               json={"order_suffix": "ABCDEF"}).json()
        assert body["ok"] is True, body
        assert body["status"] == "paid"
        assert body["data"]["activated"] is True

    def test_non_admin_denied(self, finance_client):
        assert finance_client.post("/api/license/activate",
                                   json={"order_id": "X"}).status_code == 403
        assert finance_client.post("/api/license/deactivate").status_code == 403
        assert finance_client.get("/api/license/invite").status_code == 403
        assert finance_client.post("/api/license/bind-sub",
                                   json={"invite_code": "X"}).status_code == 403
        assert finance_client.post("/api/license/recover",
                                   json={"order_suffix": "ABCDEF"}).status_code == 403
        assert finance_client.post("/api/payment/create",
                                   json={"sku": "basic_lifetime"}).status_code == 403
        assert finance_client.post("/api/payment/check", json={}).status_code == 403


# =====================================================================
# U13 页面功能点（可见入口）
# =====================================================================
class TestU13PageFeatures:

    def test_security_section_has_backup_tabs(self, client):
        html = client.get("/settings/security").text
        for text in ("数据与备份", "存储与回收", "审计日志", "授权与系统信息",
                     "恢复数据", "导出交接包", "选择目录", "恢复自动选择",
                     "导出文件保存位置"):
            assert text in html, f"缺失入口: {text}"

    def test_recycle_section_widgets(self, client):
        html = client.get("/settings/security").text
        assert "回收站" in html and "自动清理" in html

    def test_invoices_page_entries(self, client):
        html = client.get("/invoices").text
        for text in ("上传发票文件", "导出"):
            assert text in html

    def test_reimburses_page_entries(self, client):
        html = client.get("/reimburses").text
        for text in ("导入报销单 Excel", "模板管理", "手动录入"):
            assert text in html

    def test_report_page_entries(self, client):
        html = client.get("/report").text
        for text in ("批量绑定到报销单", "快捷修复", "导出"):
            assert text in html

    def test_matches_page_entries(self, client):
        html = client.get("/matches").text
        assert "临时豁免" in html

    def test_plans_page_entries(self, client):
        html = client.get("/plans").text
        assert "升级" in html and "授权" in html

    def test_dashboard_quick_entries(self, client):
        html = client.get("/").text
        assert "差异报告" in html
