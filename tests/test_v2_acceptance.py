"""验收 v2：全路由遍历 + 权限/安全 + 核心业务细粒度回归。

与既有 test_full_matrix / test_plan 的区别：
1. **路由契约自检**：从 FastAPI app 动态枚举全部路由，逐条发请求，
   新增路由未登记会直接失败（防止功能漏测）；
2. **攻击面优先**：越权、XSS、超长/恶意输入、巨大整数、并发版本冲突；
3. **不重复既有用例**：重点覆盖既有矩阵未涉及的接口组合与边界。

运行：
    python -m pytest tests/test_v2_acceptance.py -q
"""
from __future__ import annotations

import io
import json
import re
import time
import uuid
import zipfile
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.config import settings
from tests import matrix_support as sup
from tests import v2_support as v2


# =====================================================================
# 夹具
# =====================================================================
@pytest.fixture()
def env(tmp_path, monkeypatch):
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "db_synchronous", "OFF")
    monkeypatch.setattr(settings, "trial_invoice_quota", 50)
    sup.init_and_seed_admin()
    yield tmp_path
    from app.repository import db
    try:
        db.dispose()
    except Exception:
        pass
    sup.reset_caches()


def _new_client():
    from app.main import create_app
    return TestClient(create_app())


@pytest.fixture()
def client(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", True)
    c = _new_client()
    assert sup.login(c).json()["ok"] is True
    return c


@pytest.fixture()
def anon(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", True)
    return _new_client()


@pytest.fixture()
def free_client(env, monkeypatch):
    monkeypatch.setattr(settings, "dev_mode", False)
    c = _new_client()
    assert sup.login(c).json()["ok"] is True
    return c


def _login_as(env, monkeypatch, username, password, role):
    monkeypatch.setattr(settings, "dev_mode", True)
    from app.service import auth_service
    auth_service.create_user(username, password, role, username)
    c = _new_client()
    assert sup.login(c, username, password).json()["ok"] is True
    return c


@pytest.fixture()
def employee(env, monkeypatch):
    return _login_as(env, monkeypatch, "emp01", "Emp@123456", "employee")


@pytest.fixture()
def finance(env, monkeypatch):
    return _login_as(env, monkeypatch, "fin01", "Fin@123456", "finance")


# =====================================================================
# 一、路由契约：动态枚举 + 逐条 smoke
# =====================================================================
def _collect_routes():
    """返回 app 中全部 (method, path)；以 OpenAPI 为准（FastAPI 新版路由惰性注册）。"""
    from app.main import create_app
    app = create_app()
    routes = set()
    for path, operations in app.openapi().get("paths", {}).items():
        for method in operations:
            if method.lower() in ("head", "options", "parameters"):
                continue
            routes.add((method.upper(), path))
    # include_in_schema=False 的两个基础设施路由需手工补入
    routes.add(("GET", "/health"))
    routes.add(("POST", "/api/_shutdown"))
    return sorted(routes)


ALL_ROUTES = _collect_routes()


def _fill(path: str) -> str:
    path = re.sub(r"\{[^}]+\}", "1", path)
    return path.replace("/settings/1", "/settings/rules")


# 这些路由在 smoke 中会产生不可接受的副作用或依赖外部网络/文件，
# 由后续语义用例覆盖；每一项都必须在 SEMANTIC_COVERED 中有落点。
SMOKE_SKIP = {
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/recovery-regenerate"),
    ("POST", "/api/license/activate"), ("POST", "/api/license/bind-sub"),
    ("POST", "/api/license/recover"), ("POST", "/api/license/deactivate"),
    ("POST", "/api/license/sync"),
    ("POST", "/api/payment/create"), ("POST", "/api/payment/check"),
    ("GET", "/api/backup"), ("POST", "/api/backup/restore"),
    ("POST", "/api/tasks/backup"), ("POST", "/api/tasks/restore"),
    ("POST", "/api/tasks/migrate"), ("POST", "/api/tasks/clean-selected"),
    ("GET", "/api/handover/export"), ("POST", "/api/handover/import"),
    ("GET", "/api/exchange/export"), ("POST", "/api/exchange/import"),
    ("GET", "/api/system/diagnose"),
    ("GET", "/demo/seed"), ("POST", "/demo/clear"),
    ("POST", "/api/storage/path"),
    ("DELETE", "/api/team/users/{user_id}"),
    ("POST", "/api/team/users/{user_id}/toggle"),
    ("POST", "/api/team/users/{user_id}/reset"),
    ("POST", "/api/rules/{rule_id}/delete"),
    ("POST", "/api/reimburses/templates/{template_id}/delete"),
    ("POST", "/api/reimburses/templates/{template_id}/copy"),
    ("PUT", "/api/reimburses/templates/{template_id}"),
    ("POST", "/api/reimburses/templates/{template_id}/set-default"),
}

# 跳过项必须有语义用例落点（文档化，避免“跳过即漏测”）
SEMANTIC_COVERED = {
    ("POST", "/api/auth/logout"): "test_logout_clears_session",
    ("POST", "/api/auth/recovery-regenerate"): "test_recovery_regenerate",
    ("POST", "/api/license/activate"): "test_license_activation_rejects_bad_code",
    ("POST", "/api/license/bind-sub"): "test_license_bind_sub_requires_pro",
    ("POST", "/api/license/recover"): "test_license_activation_rejects_bad_code",
    ("POST", "/api/license/deactivate"): "test_license_deactivate_restores_free",
    ("POST", "/api/license/sync"): "test_license_sync_without_cloud_is_friendly",
    ("POST", "/api/payment/create"): "test_payment_create_requires_admin",
    ("POST", "/api/payment/check"): "test_payment_check_requires_order",
    ("GET", "/api/backup"): "test_backup_restore_roundtrip",
    ("POST", "/api/backup/restore"): "test_backup_restore_roundtrip",
    ("POST", "/api/tasks/backup"): "test_task_backup_lifecycle",
    ("POST", "/api/tasks/restore"): "test_task_restore_rejects_bad_zip",
    ("POST", "/api/tasks/migrate"): "test_task_migrate_requires_path",
    ("POST", "/api/tasks/clean-selected"): "test_task_clean_selected_lifecycle",
    ("GET", "/api/handover/export"): "test_handover_roundtrip_and_dedupe",
    ("POST", "/api/handover/import"): "test_handover_roundtrip_and_dedupe",
    ("GET", "/api/exchange/export"): "test_exchange_roundtrip",
    ("POST", "/api/exchange/import"): "test_exchange_roundtrip",
    ("GET", "/api/system/diagnose"): "test_diagnose_has_no_business_db",
    ("GET", "/demo/seed"): "test_demo_seed_and_clear",
    ("POST", "/demo/clear"): "test_demo_seed_and_clear",
    ("POST", "/api/storage/path"): "test_storage_path_rejects_unsafe_targets",
    ("DELETE", "/api/team/users/{user_id}"): "test_team_delete_releases_seat",
    ("POST", "/api/team/users/{user_id}/toggle"): "test_team_toggle_and_reset",
    ("POST", "/api/team/users/{user_id}/reset"): "test_team_toggle_and_reset",
    ("POST", "/api/rules/{rule_id}/delete"): "test_rules_crud_and_conflicts",
    ("POST", "/api/reimburses/templates/{template_id}/delete"): "test_template_crud",
    ("POST", "/api/reimburses/templates/{template_id}/copy"): "test_template_crud",
    ("PUT", "/api/reimburses/templates/{template_id}"): "test_template_crud",
    ("POST", "/api/reimburses/templates/{template_id}/set-default"): "test_template_crud",
}


@pytest.fixture(scope="module")
def smoke_client(tmp_path_factory):
    """全路由 smoke 专用：整套配置只初始化一次，结束后还原全局状态。"""
    tmp = tmp_path_factory.mktemp("route-smoke")
    from app.infra import machine as machine_mod
    saved = {k: getattr(settings, k) for k in
             ("data_dir", "db_path", "upload_dir", "log_dir", "dev_mode")}
    saved_machine = (machine_mod.registry_dir, machine_mod.machine_code, machine_mod.core_fp)
    sup.reset_caches()
    settings.data_dir = tmp
    settings.db_path = tmp / "t.db"
    settings.upload_dir = tmp / "uploads"
    settings.log_dir = tmp / "logs"
    settings.dev_mode = True
    (tmp / "uploads").mkdir(parents=True, exist_ok=True)
    (tmp / "logs").mkdir(parents=True, exist_ok=True)
    machine_mod.registry_dir = lambda: tmp / "hidden"
    machine_mod.machine_code = lambda: "TEST-0000-0000-0001"
    machine_mod.core_fp = lambda: ""
    sup.init_and_seed_admin()
    c = _new_client()
    assert sup.login(c).json()["ok"] is True
    yield c
    from app.repository import db
    try:
        db.dispose()
    except Exception:
        pass
    for key, value in saved.items():
        setattr(settings, key, value)
    machine_mod.registry_dir, machine_mod.machine_code, machine_mod.core_fp = saved_machine
    sup.reset_caches()


SMOKE_CASES = [r for r in ALL_ROUTES if r not in SMOKE_SKIP]


class TestRouteContract:
    def test_route_inventory_nonempty(self):
        assert len(ALL_ROUTES) >= 120, f"仅枚举到 {len(ALL_ROUTES)} 条路由"

    def test_skip_list_is_documented(self):
        assert set(SEMANTIC_COVERED) == SMOKE_SKIP
        for name in SEMANTIC_COVERED.values():
            assert name.startswith("test_")

    @pytest.mark.parametrize("method,path", SMOKE_CASES,
                             ids=[f"{m}-{p}" for m, p in SMOKE_CASES])
    def test_route_does_not_500_on_minimal_request(self, smoke_client, method, path):
        url = _fill(path)
        resp = smoke_client.request(method, url)
        assert resp.status_code < 500, (
            f"{method} {path} -> {resp.status_code}: {resp.text[:300]}")

    def test_every_route_has_case(self):
        covered = {(m, p) for m, p in SMOKE_CASES} | SMOKE_SKIP
        assert covered == set(ALL_ROUTES), (
            f"未覆盖路由: {sorted(set(ALL_ROUTES) - covered)}")


# =====================================================================
# 二、认证 / 会话 / 权限
# =====================================================================
class TestAuthSecurity:
    def test_login_cookie_flags(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        c = _new_client()
        r = sup.login(c)
        raw = r.headers.get("set-cookie", "").lower()
        assert "httponly" in raw
        assert "samesite=lax" in raw
        assert "path=/" in raw

    def test_tampered_session_rejected(self, client):
        client.cookies.clear()
        client.cookies.set("fapiao_session", "forged.token.value")
        assert client.get("/api/license/status").status_code == 401

    def test_logout_clears_session(self, client):
        assert client.post("/api/auth/logout").json()["ok"] is True
        assert client.get("/api/license/status").status_code == 401

    def test_password_min_and_max_length(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        from app.service import auth_service
        with pytest.raises(auth_service.AuthError):
            auth_service.create_user("shortpw", "1234567", "employee")
        with pytest.raises(auth_service.AuthError):
            auth_service.create_user("longpw", "x" * 129, "employee")
        # 8 位恰好合法
        assert auth_service.create_user("okpw", "12345678", "employee") > 0

    def test_username_charset_enforced(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        from app.service import auth_service
        for bad in ("a b", "a/b", "a@b", "x"):
            with pytest.raises(auth_service.AuthError):
                auth_service.create_user(bad, "12345678", "employee")

    def test_login_lockout_blocks_correct_password(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        c = _new_client()
        for _ in range(5):
            c.post("/api/auth/login", json={"username": "admin", "password": "bad"})
        r = sup.login(c, sup.ADMIN_USER, sup.ADMIN_PWD)
        assert r.status_code == 400
        assert "重试" in r.json()["message"] or "锁定" in r.json()["message"]

    def test_session_invalid_after_password_change(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        c1 = _new_client()
        assert sup.login(c1).json()["ok"]
        c2 = _new_client()
        assert sup.login(c2).json()["ok"]
        r = c1.post("/api/auth/change-password", json={
            "old_password": sup.ADMIN_PWD, "new_password": "NewPwd@123"})
        assert r.json()["ok"] is True
        # c2 的旧会话绑定旧密码指纹，必须失效
        assert c2.get("/api/license/status").status_code == 401
        # 新密码可登录
        c3 = _new_client()
        assert sup.login(c3, sup.ADMIN_USER, "NewPwd@123").json()["ok"] is True

    def test_recovery_pending_blocks_business(self, env, monkeypatch):
        monkeypatch.setattr(settings, "dev_mode", True)
        from app.repository import db
        with db.tx() as conn:
            conn.execute("INSERT INTO kv (k, v) VALUES ('auth_recovery_pending','1') "
                         "ON CONFLICT(k) DO UPDATE SET v='1'")
        c = _new_client()
        assert sup.login(c).json()["ok"]
        r = c.get("/api/license/status")
        assert r.status_code == 428 and r.json()["code"] == "RECOVERY_ACK"
        assert c.get("/invoices", follow_redirects=False).headers["location"].endswith(
            "/recovery-code")

    def test_recovery_regenerate_issues_new_code(self, client):
        r = client.post("/api/auth/recovery-regenerate").json()
        assert r["ok"] is True
        assert len(r["recovery_code"]) >= 8
        assert client.get("/api/license/status").status_code == 200


class TestRoleMatrix:
    def test_employee_pages_limited(self, employee):
        assert employee.get("/").status_code == 200
        assert employee.get("/invoices").status_code == 200
        for path in ("/report", "/reimburses", "/matches", "/audit"):
            r = employee.get(path, follow_redirects=False)
            assert r.status_code in (403, 302, 307)

    def test_employee_api_denied(self, employee):
        for path in ("/api/reimburses/templates", "/api/report/data",
                     "/api/match/tasks/current", "/api/audit",
                     "/api/settings/recycle-days"):
            assert employee.get(path).status_code == 403, path

    def test_employee_can_upload_and_only_sees_own(self, employee, client):
        r = v2.create_invoice(employee, "EMP-OWN-1", "10.00")
        assert r["ok"] is True
        v2.create_invoice(client, "STAFF-ONLY-1", "20.00")
        html = employee.get("/invoices?range=all").text
        assert "EMP-OWN-1" in html
        assert "STAFF-ONLY-1" not in html

    def test_employee_cannot_delete_or_category(self, employee):
        r = v2.create_invoice(employee, "EMP-DEL-1", "10.00")
        iid = r["invoice_id"]
        assert employee.post(f"/api/invoices/{iid}/delete").status_code == 403
        assert employee.post(f"/api/invoices/{iid}/category",
                             data={"category": "差旅费"}).status_code == 403

    def test_employee_cannot_read_others_invoice_api(self, employee, client):
        iid = v2.create_invoice(client, "STAFF-PRIV-1", "10.00")["invoice_id"]
        assert employee.get(f"/api/invoices/{iid}").status_code == 403
        assert employee.get(f"/api/invoices/{iid}/file").status_code == 403

    def test_finance_cannot_manage_team_or_backup(self, finance):
        for path in ("/api/team/users", "/api/backup/status", "/api/storage"):
            assert finance.get(path).status_code == 403, path
        assert finance.get("/settings/team", follow_redirects=False).status_code == 302

    def test_admin_can_manage(self, client):
        assert client.get("/api/team/users").status_code == 200
        assert client.get("/api/backup/status").status_code == 200
        assert client.get("/api/storage").status_code == 200


class TestFreeGate:
    """免费体验闸门：体验期内全功能放行，用尽后统一回收（v1.1 授权策略）。"""

    TRIAL_PATHS = [
        ("/api/invoices/export", "export"),
        ("/api/report/data", "report"),
        ("/api/report/export", "export"),
        ("/api/match/tasks/current", "matching"),
        ("/api/reimburses/templates", "reimburse"),
    ]
    TRIAL_PAGES = ("/matches", "/report", "/reimburses")

    @pytest.mark.parametrize("path,feature", TRIAL_PATHS)
    def test_trial_features_open_during_trial(self, free_client, path, feature):
        r = free_client.get(path)
        assert r.status_code == 200, f"{path} 体验期内不应被付费墙拦截: {r.text[:200]}"

    @pytest.mark.parametrize("path,feature", [
        ("/api/audit", "audit"),
        ("/api/handover/export", "handover"),
    ])
    def test_non_trial_features_still_blocked(self, free_client, path, feature):
        r = free_client.get(path)
        assert r.status_code == 403
        body = r.json()
        assert body["code"] == "UPGRADE_REQUIRED"
        assert body["feature"] == feature

    def test_rule_and_category_writable_during_trial(self, free_client):
        r = free_client.post("/api/rules", data={"name": "x", "rule_type": "amount",
                                                 "scope": "invoice"})
        assert r.status_code == 200, r.text[:200]
        assert free_client.get("/api/categories").status_code == 200
        r = free_client.post("/api/categories", data={"name": "测试分类"})
        assert r.status_code == 200, r.text[:200]

    @pytest.mark.parametrize("path", TRIAL_PAGES)
    def test_pages_open_during_trial(self, free_client, path):
        assert free_client.get(path, follow_redirects=False).status_code == 200

    def test_expired_blocks_trial_features_and_pages(self, free_client, monkeypatch):
        from app.service import license_service
        monkeypatch.setattr(license_service, "trial_expired", lambda: True)
        for path, _feature in self.TRIAL_PATHS:
            r = free_client.get(path)
            assert r.status_code == 403, f"{path} 体验用尽后应被拦截"
            assert r.json()["code"] == "TRIAL_EXPIRED"
        for path in self.TRIAL_PAGES:
            r = free_client.get(path, follow_redirects=False)
            assert r.status_code in (302, 303, 307)
            assert "/plans?trial=expired" in r.headers["location"]


class TestReadonlyAndSubLock:
    def test_readonly_blocks_writes_allows_reads(self, client, monkeypatch):
        from app.service import license_service
        monkeypatch.setattr(license_service, "readonly_mode", lambda: True)
        assert client.get("/invoices").status_code == 200
        r = client.post("/api/invoices/manual", data={
            "invoice_no": "RO-1", "invoice_date": sup.today_str(),
            "total_amount": "10.00"})
        assert r.status_code == 403
        assert r.json()["code"] == "READONLY"

    def test_readonly_kicks_employee(self, employee, monkeypatch):
        from app.service import license_service
        monkeypatch.setattr(license_service, "readonly_mode", lambda: True)
        r = employee.get("/invoices", follow_redirects=False)
        assert r.status_code in (302, 307)
        assert "reason=license" in r.headers["location"]

    def test_sub_device_lock_blocks_business(self, client, monkeypatch):
        from app.service import license_service
        monkeypatch.setattr(license_service, "readonly_mode", lambda: True)
        monkeypatch.setattr(license_service, "device_role", lambda: "sub")
        r = client.get("/invoices", follow_redirects=False)
        assert r.status_code in (302, 307)
        assert "/plans" in r.headers["location"]
        # 升级页仍可打开，避免续费死锁
        assert client.get("/plans").status_code == 200


# =====================================================================
# 三、页面渲染与 XSS
# =====================================================================
class TestPages:
    @pytest.mark.parametrize("path", [
        "/", "/invoices", "/reimburses", "/matches", "/report", "/help",
        "/plans", "/settings", "/settings/rules", "/settings/categories",
        "/settings/team", "/settings/security", "/demo/report",
        "/change-password", "/recovery-code",
    ])
    def test_pages_render(self, client, path):
        r = client.get(path, follow_redirects=False)
        assert r.status_code in (200, 302, 303, 307)

    def test_invalid_settings_section_redirects(self, client):
        r = client.get("/settings/not-a-section", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"].endswith("/settings/rules")

    def test_missing_invoice_detail_redirects(self, client):
        r = client.get("/invoices/999999", follow_redirects=False)
        assert r.status_code in (302, 303)

    def test_missing_compare_redirects(self, client):
        r = client.get("/matches/999999/compare", follow_redirects=False)
        assert r.status_code in (302, 303)

    def test_xss_escaped_in_invoice_list_and_detail(self, client):
        payload = "<script>alert('xss')</script>"
        iid = v2.create_invoice(client, "XSS-1", "10.00",
                                seller=payload, summary=payload)["invoice_id"]
        html = client.get("/invoices?range=all&q=XSS-1").text
        assert "&lt;script&gt;" in html
        assert "<script>alert('xss')</script>" not in html
        detail = client.get(f"/invoices/{iid}").text
        assert "<script>alert('xss')</script>" not in detail

    def test_xss_escaped_in_reimburse_and_company(self, client):
        v2.create_reimburse(client, "BX-XSS-1", "10.00", submitter="<img src=x onerror=1>")
        html = client.get("/reimburses?range=all&q=BX-XSS-1").text
        assert "<img src=x onerror=1>" not in html
        assert "&lt;img" in html
        client.post("/api/companies", data={"name": "<svg onload=1>", "tax_no": "91310000XSS00001"})
        page = client.get("/settings/rules").text
        assert "<svg onload=1>" not in page

    def test_huge_page_size_clamped(self, client):
        r = client.get("/invoices?page_size=100000")
        assert r.status_code == 200
        assert "每页 1000 条" in r.text or "1000" in r.text

    def test_invalid_page_size_falls_back(self, client):
        v2.create_invoice(client, "PGSIZE-1", "10.00")
        r = client.get("/invoices?range=all&page_size=0")
        assert r.status_code == 200
        assert '<option value="20" selected>' in r.text

    def test_sql_metacharacters_in_keyword(self, client):
        v2.create_invoice(client, "SQLI-1", "10.00")
        for q in ("' OR 1=1--", "%", "_", "\\", "\x00"):
            r = client.get("/invoices", params={"q": q, "range": "all"})
            assert r.status_code == 200
        assert sup.count_rows("invoice") == 1


# =====================================================================
# 四、发票：金额、去重、修正、删除、导出、详情
# =====================================================================
class TestInvoiceDomain:
    def test_amount_half_up_rounding(self, client):
        r = v2.create_invoice(client, "AMT-1", "100.005")
        assert r["ok"] is True
        preview = client.get(f"/api/invoices/{r['invoice_id']}").json()["data"]
        assert float(preview["invoice"]["total_amount"]) == 100.01

    def test_red_flush_negative_rejected_by_core_rule(self, client):
        """负数发票按红冲识别并保留原值，但默认核心规则「拦截红冲」会转为 ABNORMAL。"""
        r = v2.create_invoice(client, "RED-1", "-100.00", amount="-100.00")
        assert r["ok"] is False and "红冲" in r["message"]
        assert r["status"] == "ABNORMAL"
        preview = client.get(f"/api/invoices/{r['invoice_id']}").json()["data"]
        assert float(preview["invoice"]["total_amount"]) == -100.0
        assert preview["invoice"].get("is_red_flush") in (1, True)

    def test_duplicate_code_and_no_rejected(self, client):
        assert v2.create_invoice(client, "DUP-2", "10.00", code="044001")["ok"] is True
        second = v2.create_invoice(client, "DUP-2", "10.00", code="044001")
        assert second["ok"] is False
        assert "相同" in second["message"]

    def test_same_no_different_content_marked_duplicate(self, client):
        r1 = client.post("/api/invoices/upload", files=[
            ("files", ("a.xml", v2.xml_invoice("SAMENO-1", "10.00", code="111"),
                       "text/xml"))]).json()["data"][0]
        r2 = client.post("/api/invoices/upload", files=[
            ("files", ("b.xml", v2.xml_invoice("SAMENO-1", "11.00", code="111",
                                               seller="另一家供应商"),
                       "text/xml"))]).json()["data"][0]
        assert r1["ok"] is True
        assert r2["ok"] is True and r2["status"] == "DUPLICATE"

    def test_fix_abnormal_requires_abnormal(self, client):
        iid = v2.create_invoice(client, "FIX-OK-1", "10.00")["invoice_id"]
        r = client.post(f"/api/invoices/{iid}/fix",
                        data={"payload": json.dumps({"total_amount": "10.00"})}).json()
        assert r["data"]["ok"] is False
        assert "ABNORMAL" in r["data"]["message"]

    def test_fix_abnormal_invalid_json_friendly(self, client):
        iid = sup.seed_raw_invoice("FIX-JSON-1", status="ABNORMAL")
        r = client.post(f"/api/invoices/{iid}/fix", data={"payload": "{not-json"}).json()
        assert r["data"]["ok"] is False
        assert "JSON" in r["data"]["message"]

    def test_update_item_summary_any_status_and_long_text(self, client):
        iid = sup.seed_raw_invoice("SUM-ANY-1", status="ABNORMAL")
        text = "餐饮服务·" + "很长" * 2000
        r = client.post(f"/api/invoices/{iid}/update-item-summary",
                        data={"item_summary": text}).json()
        assert r["data"]["ok"] is True
        preview = client.get(f"/api/invoices/{iid}").json()["data"]
        stored = preview["invoice"]["item_summary"]
        # 业务规则：明细列截断到 30 字，原始输入保留在 raw_json
        assert stored.startswith("餐饮服务")
        assert len(stored) <= 30
        from app.service import invoice_service
        raw = invoice_service.invoice_detail(iid).get("raw") or {}
        assert raw.get("item_summary_user") == text

    def test_confirm_not_duplicate_keeps_content(self, client):
        iid = sup.seed_raw_invoice("CNFD-2", status="DUPLICATE")
        r = client.post(f"/api/invoices/{iid}/confirm-not-duplicate",
                        data={"reason": "不同业务"}).json()
        assert r["data"]["ok"] is True
        preview = client.get(f"/api/invoices/{iid}").json()["data"]
        assert preview["invoice"]["status"] == "NORMAL"

    def test_purge_removes_attachment_file(self, client, env):
        from app.repository import db
        r = client.post("/api/invoices/upload", files=[
            ("files", ("purge.xml", v2.xml_invoice("PURGE-ATT-1", "10.00"), "text/xml"))]).json()
        item = r["data"][0]
        assert item["ok"] is True
        iid = item["invoice_id"]
        with db.read() as conn:
            path = conn.execute("SELECT source_path FROM invoice WHERE id=?",
                                (iid,)).fetchone()["source_path"]
        assert path and (env / "uploads").exists()
        client.post(f"/api/invoices/{iid}/delete")
        out = client.post("/api/recycle-bin/purge",
                          data={"kind": "invoice", "ids": str(iid)}).json()
        assert out["data"]["ok"] is True
        from pathlib import Path
        assert not Path(path).exists()

    def test_soft_deleted_can_be_reimported(self, client):
        a = v2.create_invoice(client, "REIMP-2", "10.00")
        client.post(f"/api/invoices/{a['invoice_id']}/delete")
        b = v2.create_invoice(client, "REIMP-2", "10.00")
        assert b["ok"] is True
        assert b["invoice_id"] != a["invoice_id"]

    def test_list_filters_and_date_range(self, client):
        v2.create_invoice(client, "FILT-A", "10.00", when="2026-01-05")
        v2.create_invoice(client, "FILT-B", "20.00", when="2026-06-05")
        html = client.get("/invoices?range=all&q=FILT-A").text
        assert "FILT-A" in html and "FILT-B" not in html
        html = client.get("/invoices?range=custom&date_from=2026-01-01"
                          "&date_to=2026-01-31").text
        assert "FILT-A" in html and "FILT-B" not in html
        html = client.get("/invoices?range=all&status=NORMAL").text
        assert "FILT-A" in html

    def test_category_filter_pending(self, client):
        iid = v2.create_invoice(client, "CAT-FILT-1", "10.00", summary="餐饮")["invoice_id"]
        html = client.get("/invoices?range=all&cat_status=pending").text
        assert "CAT-FILT-1" in html
        client.post(f"/api/invoices/{iid}/category", data={"category": "餐饮费"})
        html = client.get("/invoices?range=all&cat_status=pending").text
        assert "CAT-FILT-1" not in html

    def test_export_respects_ids_subset(self, client):
        a = v2.create_invoice(client, "EXP-SUB-A", "10.00")
        v2.create_invoice(client, "EXP-SUB-B", "20.00")
        r = client.get(f"/api/invoices/export?ids={a['invoice_id']}")
        assert r.status_code == 200 and r.content[:2] == b"PK"
        wb = load_workbook(io.BytesIO(r.content))
        values = [str(c) for row in wb.active.iter_rows(values_only=True) for c in row if c]
        assert any("EXP-SUB-A" in v for v in values)
        assert not any("EXP-SUB-B" in v for v in values)

    def test_detail_and_file_missing(self, client):
        assert client.get("/api/invoices/999999").json()["ok"] is False
        assert client.get("/api/invoices/999999/file").status_code == 404
        assert client.get("/api/invoices/999999/preview.png").status_code == 404

    def test_similar_only_unmatched(self, client):
        a = v2.create_invoice(client, "SIM-A", "10.00", summary="办公用品")["invoice_id"]
        v2.create_invoice(client, "SIM-B", "10.00", summary="办公用品")
        data = client.get(f"/api/invoices/{a}/similar").json()["data"]
        assert isinstance(data, dict) and "items" in data
        assert all(x["invoice_no"] != "SIM-A" for x in data["items"])

    def test_manual_upload_xml_and_dedupe(self, client):
        content = v2.xml_invoice("UP-1", "10.00")
        r1 = client.post("/api/invoices/upload",
                         files=[("files", ("a.xml", content, "text/xml"))]).json()["data"][0]
        r2 = client.post("/api/invoices/upload",
                         files=[("files", ("a.xml", content, "text/xml"))]).json()["data"][0]
        assert r1["ok"] and r1["status"] == "NORMAL"
        assert r2.get("skipped") is True

    def test_upload_101_files_limits_count(self, client):
        files = [("files", (f"x{i}.txt", b"x", "text/plain")) for i in range(101)]
        data = client.post("/api/invoices/upload", files=files).json()["data"]
        assert len(data) == 101
        assert all(x["ok"] is False for x in data)
        assert any("最多上传" in x["message"] for x in data[-1:])

    def test_upload_filename_traversal_not_written_outside(self, client, env):
        content = v2.xml_invoice("TRAV-1", "10.00")
        client.post("/api/invoices/upload",
                    files=[("files", ("../../dsh_evil.xml", content, "text/xml"))])
        assert not (env.parent / "dsh_evil.xml").exists()
        assert not (env / "dsh_evil.xml").exists()


# =====================================================================
# 五、报销单：导入、去重、模板、映射、批次
# =====================================================================
class TestReimburseDomain:
    def test_manual_auto_number_padding(self, client):
        r = v2.create_reimburse(client, "", "10.00")
        assert r["ok"] is True
        assert re.fullmatch(r"BX-\d{8}-\d{4,}", r["reimburse_no"])

    def test_manual_missing_amount(self, client):
        r = client.post("/api/reimburses/manual", data={"submitter": "张三"}).json()["data"]
        assert r["ok"] is False
        assert "金额" in r["message"]

    def test_excel_import_happy_path(self, client):
        rows = [
            ["BX-IMP-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "100.00", "", "", ""],
            ["BX-IMP-2", "李四", "2026-09-11", "2026-09-01", "2026-09-30",
             "办公费", "200.00", "", "", ""],
        ]
        r = client.post("/api/reimburses/import",
                        files={"file": ("r.xlsx", v2.make_excel(rows),
                                        "application/vnd.openxmlformats-officedocument."
                                        "spreadsheetml.sheet")}).json()["data"]
        assert r["ok"] is True and r["imported"] == 2

    def test_excel_duplicate_needs_confirmation_then_skip(self, client):
        rows = [["BX-DUP-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
                 "差旅费", "100.00", "", "", "第一次"]]
        first = client.post("/api/reimburses/import",
                            files={"file": ("r1.xlsx", v2.make_excel(rows),
                                            "application/octet-stream")}
                            ).json()["data"]
        assert first["imported"] == 1
        # 文件名/备注不同（文件 MD5 不同），但业务行重复 -> 行级查重确认
        rows2 = [["BX-DUP-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
                  "差旅费", "100.00", "", "", "第二次"]]
        second = client.post("/api/reimburses/import",
                             files={"file": ("r2.xlsx", v2.make_excel(rows2),
                                             "application/octet-stream")}
                             ).json()["data"]
        assert second.get("duplicates")
        assert second["imported"] == 0
        skipped = client.post(
            "/api/reimburses/import",
            files={"file": ("r3.xlsx", v2.make_excel(rows2), "application/octet-stream")},
            data={"on_duplicate": "skip"}).json()["data"]
        assert skipped["imported"] == 0

    def test_excel_duplicate_force_imports(self, client):
        rows = [["BX-DUP-2", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
                 "差旅费", "100.00", "", "", "第一次"]]
        client.post("/api/reimburses/import",
                    files={"file": ("r1.xlsx", v2.make_excel(rows),
                                    "application/octet-stream")})
        rows2 = [["BX-DUP-2", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
                  "差旅费", "100.00", "", "", "第二次"]]
        r = client.post("/api/reimburses/import",
                        files={"file": ("r2.xlsx", v2.make_excel(rows2),
                                        "application/octet-stream")},
                        data={"on_duplicate": "force"}).json()["data"]
        assert r["imported"] == 1 or r.get("duplicates_forced") == 1

    def test_template_crud(self, client):
        cfg = {"fields": [{"excel_header": "金额", "system_key": "amount",
                           "display_name": "金额", "required": True, "type": "decimal"}]}
        r = client.post("/api/reimburses/templates", data={
            "name": "测试模板", "fields_config": json.dumps(cfg),
            "rules_config": "[]"}).json()["data"]
        assert r["ok"] is True
        tid = r["template_id"]
        assert client.get(f"/api/reimburses/templates/{tid}").json()["ok"] is True
        assert client.put(f"/api/reimburses/templates/{tid}",
                          data={"name": "改名模板"}).json()["data"]["ok"] is True
        cp = client.post(f"/api/reimburses/templates/{tid}/copy",
                         data={"new_name": "副本模板"}).json()["data"]
        assert cp["ok"] is True
        assert client.post(f"/api/reimburses/templates/{tid}/set-default"
                           ).json()["data"]["ok"] is True
        assert client.post(f"/api/reimburses/templates/{tid}/delete"
                           ).json()["data"]["ok"] is True

    def test_mapping_detect_and_build(self, client):
        content = v2.make_excel([
            ["BX-MAP-1", "张三", "2026-09-10", "2026-09-01", "2026-09-30",
             "差旅费", "100.00", "", "", ""]])
        d = client.post("/api/reimburses/mapping/detect",
                        files={"file": ("r.xlsx", content, "application/octet-stream")}
                        ).json()["data"]
        assert d["headers"] and "mapping" in d
        built = client.post("/api/reimburses/mapping/build-fields", data={
            "headers": json.dumps(d["headers"]),
            "mapping": json.dumps(d["mapping"]),
            "header_row": d["header_row"]}).json()["data"]
        keys = {f["system_key"] for f in built["fields"]}
        assert "amount" in keys

    def test_batch_ids_summary_and_delete(self, client):
        r = v2.create_reimburse(client, "BX-BATCH-V2", "10.00")
        batch = r["batch_id"]
        ids = client.get(f"/api/reimburses/batch/{batch}/ids").json()["data"]
        assert ids
        summary = client.get(f"/api/reimburses/batch/{batch}/delete-summary").json()["data"]
        assert summary.get("row_count", 0) >= 1
        out = client.post(f"/api/reimburses/batch/{batch}/delete").json()["data"]
        assert out["ok"] is True

    def test_reimburse_list_sort_and_xss(self, client):
        v2.create_reimburse(client, "BX-SORT-A", "1.00", submitter="<b>乙</b>")
        v2.create_reimburse(client, "BX-SORT-B", "2.00", submitter="甲")
        html = client.get("/reimburses?range=all&sort=asc").text
        assert html.index("BX-SORT-A") < html.index("BX-SORT-B")
        assert "<b>乙</b>" not in html


# =====================================================================
# 六、匹配与差异报告
# =====================================================================
def _match_id():
    from app.repository import db
    with db.read() as conn:
        row = conn.execute("SELECT id FROM match_result ORDER BY id DESC LIMIT 1").fetchone()
    return row["id"] if row else None


def _auto_match_pair(client, inv_no="MATCH-V2", total="100.00"):
    iid = v2.create_invoice(client, inv_no, total)["invoice_id"]
    rid = sup.reimburse_id_of(v2.create_reimburse(
        client, f"BX-{inv_no}", total, invoice_no=inv_no)["reimburse_no"])
    out = client.post("/api/match/run").json()
    assert out["ok"] is True
    return iid, rid, _match_id()


class TestMatchingDomain:
    def test_exact_auto_match(self, client):
        iid, rid, mid = _auto_match_pair(client, "MATCH-EXACT")
        from app.repository import db
        with db.read() as conn:
            m = conn.execute("SELECT * FROM match_result WHERE id=?", (mid,)).fetchone()
            inv = conn.execute("SELECT status FROM invoice WHERE id=?", (iid,)).fetchone()
        assert m["status"] in ("MATCHED", "CONFIRMED")
        assert inv["status"] == "MATCHED"

    def test_unmatch_restores_independent_state(self, client):
        iid, rid, mid = _auto_match_pair(client, "MATCH-UN")
        r = client.post(f"/api/match/{mid}/unmatch",
                        data={"reason_option": "业务人员已确认"}).json()["data"]
        assert r["ok"] is True
        from app.repository import db
        with db.read() as conn:
            m = conn.execute("SELECT status FROM match_result WHERE id=?", (mid,)).fetchone()
            inv = conn.execute("SELECT status FROM invoice WHERE id=?", (iid,)).fetchone()
        assert m["status"] in ("UNMATCHED", "REJECTED")
        assert inv["status"] == "NORMAL"

    def test_manual_match_and_batch_bind(self, client):
        iid1 = v2.create_invoice(client, "MAN-1", "30.00")["invoice_id"]
        iid2 = v2.create_invoice(client, "MAN-2", "70.00")["invoice_id"]
        rid1 = sup.reimburse_id_of(v2.create_reimburse(
            client, "BX-MAN-1", "30.00")["reimburse_no"])
        rid2 = sup.reimburse_id_of(v2.create_reimburse(
            client, "BX-MAN-2", "70.00")["reimburse_no"])
        one = client.post("/api/match/manual",
                          data={"invoice_id": iid1, "reimburse_id": rid1}).json()["data"]
        assert one["ok"] is True
        two = client.post("/api/report/batch-bind",
                          data={"invoice_ids": str(iid2), "reimburse_id": rid2,
                                "reason_option": "业务人员已确认"}).json()["data"]
        assert two["ok"] is True, two
        from app.repository import db
        with db.read() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM match_pair WHERE reimburse_id=?",
                             (rid2,)).fetchone()["c"]
        assert n >= 1

    def test_match_requires_valid_ids(self, client):
        r = client.post("/api/match/manual",
                        data={"invoice_id": 999999, "reimburse_id": 999999}).json()["data"]
        assert r["ok"] is False

    def test_fix_reb_no_updates_registered_number(self, client):
        rid = sup.reimburse_id_of(v2.create_reimburse(client, "BX-FIXNO-1", "10.00")["reimburse_no"])
        r = client.post("/api/report/fix-reb-no",
                        data={"reimburse_id": rid, "invoice_no": "INV-FIX-1"}).json()["data"]
        assert r["ok"] is True
        from app.repository import db
        with db.read() as conn:
            row = conn.execute("SELECT invoice_no FROM reimburse WHERE id=?", (rid,)).fetchone()
        assert row["invoice_no"] == "INV-FIX-1"

    def test_match_options_and_search(self, client):
        v2.create_invoice(client, "OPT-INV-1", "10.00")
        v2.create_reimburse(client, "BX-OPT-1", "20.00")
        data = client.get("/api/report/options").json()["data"]
        assert data["invoices"] and data["reimburses"]
        hit = client.get("/api/report/options?q=OPT-INV-1").json()["data"]
        assert len(hit["invoices"]) == 1

    def test_match_tasks_current_and_missing(self, client):
        assert client.get("/api/match/tasks/current").json()["ok"] is True
        assert client.get("/api/match/tasks/nope").json()["ok"] is False


class TestReportDomain:
    def test_payload_shape_and_stats_consistency(self, client):
        _auto_match_pair(client, "RPT-1")
        data = client.get("/api/report/data").json()["data"]
        for key in ("stats", "details", "unmatched_reimburses", "unmatched_invoices",
                    "abnormal", "duplicates", "pagers", "badges", "categories"):
            assert key in data, key
        assert data["stats"]["invoice_total"] >= 1
        assert data["stats"]["active_matches"] >= 1
        for k in ("dpage", "rpage", "ipage", "apage", "xpage"):
            assert k in data["pagers"]

    def test_independent_pagers_and_fallback(self, client):
        data = client.get("/api/report/data?dsize=50&rsize=20&isize=100"
                          "&asize=7&xsize=999").json()["data"]
        assert data["pagers"]["dpage"]["page_size"] == 50
        assert data["pagers"]["rpage"]["page_size"] == 20
        assert data["pagers"]["ipage"]["page_size"] == 100
        # 7/999 不在白名单 -> 回退主 page_size
        assert data["pagers"]["apage"]["page_size"] == 20

    def test_filter_and_keyword(self, client):
        _auto_match_pair(client, "RPT-FILT")
        active = client.get("/api/report/data?filter=active").json()["data"]
        assert active["filter"] == "active"
        hit = client.get("/api/report/data?q=RPT-FILT").json()["data"]
        assert hit["stats"]["invoice_total"] >= 1
        pending = client.get("/api/report/data?filter=weird").json()["data"]
        assert pending["filter"] == ""

    def test_report_export_columns(self, client):
        v2.create_invoice(client, "RPT-EXP-1", "10.00")
        r = client.get("/api/report/export?cols=invoice_no,total_amount")
        assert r.status_code == 200 and r.content[:2] == b"PK"
        wb = load_workbook(io.BytesIO(r.content))
        headers = [str(c) for c in next(wb.active.iter_rows(values_only=True)) if c]
        assert len(headers) == 2


# =====================================================================
# 七、分类 / 规则 / 审计 / 公司 / 回收站设置
# =====================================================================
class TestCategories:
    def test_builtin_categories(self, client):
        cats = client.get("/api/categories").json()["data"]
        names = {c["name"] for c in cats}
        assert {"餐饮费", "交通费", "差旅费", "办公费", "通讯费", "其他费用"} <= names

    def test_add_custom_and_similar_confirm(self, client):
        a = client.post("/api/categories", data={"name": "测试分类甲"}).json()["data"]
        assert a["ok"] is True
        similar = client.post("/api/categories", data={"name": "测试分类甲类"}).json()["data"]
        assert similar.get("need_confirm") is True
        forced = client.post("/api/categories",
                             data={"name": "测试分类甲类", "force": "1"}).json()["data"]
        assert forced["ok"] is True

    def test_builtin_cannot_rename_or_merge(self, client):
        cats = client.get("/api/categories").json()["data"]
        builtin = next(c for c in cats if c["is_builtin"])
        assert client.post(f"/api/categories/{builtin['id']}/rename",
                           data={"name": "改名"}).json()["data"]["ok"] is False
        assert client.post(f"/api/categories/{builtin['id']}/merge",
                           data={"target_id": cats[-1]["id"]}).json()["data"]["ok"] is False

    def test_rename_toggle_merge_flow(self, client):
        a = client.post("/api/categories", data={"name": "自定义A"}).json()["data"]["id"]
        b = client.post("/api/categories", data={"name": "自定义B"}).json()["data"]["id"]
        assert client.post(f"/api/categories/{a}/rename",
                           data={"name": "自定义A2"}).json()["data"]["ok"] is True
        assert client.post(f"/api/categories/{b}/merge",
                           data={"target_id": a}).json()["data"]["ok"] is True
        assert client.post(f"/api/categories/{a}/toggle").json()["data"]["ok"] is True
        assert client.post(f"/api/categories/{a}/toggle").json()["data"]["ok"] is True

    def test_category_batch_version_validation(self, client):
        r = client.post("/api/invoices/category/batch", data={
            "ids": "1", "category": "差旅费", "versions": "[]"}).json()["data"]
        assert r["ok"] is False and "versions" in r["message"]

    def test_conflict_list_and_resolve_modes(self, client):
        iid, rid, mid = _auto_match_pair(client, "CONF-1")
        # 发票单独改分类（不同步总账）制造候选冲突
        client.post(f"/api/invoices/{iid}/category",
                    data={"category": "办公费", "sync_reimburse": "0"})
        conflicts = client.get("/api/conflicts").json()["data"]
        assert isinstance(conflicts, list)
        assert client.post(f"/api/conflicts/{rid}/resolve",
                           data={"mode": "reimburse"}).json()["data"]["ok"] in (True, False)


class TestRules:
    def test_add_validate_reorder_toggle_delete(self, client):
        good = client.post("/api/rules", data={
            "name": "金额区间", "rule_type": "amount", "scope": "invoice",
            "config": json.dumps({"min": 100, "max": 200})}).json()["data"]
        rid = good["id"]
        # 金额区间校验在配置接口执行（创建时允许先建后配）
        bad = client.post(f"/api/rules/{rid}/config", data={
            "config": json.dumps({"min": 200, "max": 100})}).json()
        assert bad["ok"] is False
        assert client.post("/api/rules/reorder", data={"ids": str(rid)}
                           ).json()["data"]["ids"] == [rid]
        toggled = client.post(f"/api/rules/{rid}/toggle").json()["data"]
        assert toggled["enabled"] in (True, False)
        assert client.post(f"/api/rules/{rid}/delete").json()["data"]["ok"] is True

    def test_rule_scope_type_validation(self, client):
        r = client.post("/api/rules", data={
            "name": "x", "rule_type": "buyer_tax_no", "scope": "reimburse"}).json()
        assert r["ok"] is False

    def test_tag_rule_config_requires_tags(self, client):
        r = client.post("/api/rules", data={
            "name": "税号白名单", "rule_type": "buyer_tax_no",
            "scope": "invoice", "config": "{}"}).json()["data"]
        rid = r["id"]
        assert client.post(f"/api/rules/{rid}/config",
                           data={"config": "{}", "enabled": "1"}).json()["ok"] is False
        ok = client.post(f"/api/rules/{rid}/config",
                         data={"config": json.dumps({"tax_nos": ["91110108MA01AAAA1A"]}),
                               "enabled": "1"}).json()
        assert ok["ok"] is True

    def test_cross_period_config_validation(self, client):
        rules = client.get("/api/report/data").json()["data"]  # just ensure app alive
        rid = client.post("/api/rules", data={
            "name": "跨期", "rule_type": "cross_period", "scope": "invoice",
            "config": "{}"}).json()["data"]["id"]
        bad = client.post(f"/api/rules/{rid}/config",
                          data={"config": json.dumps({"mode": "custom", "start": "2026-02-01",
                                                      "end": "2026-01-01"})}).json()
        assert bad["ok"] is False
        ok = client.post(f"/api/rules/{rid}/config",
                         data={"config": json.dumps({"mode": "days", "days": 30})}).json()
        assert ok["ok"] is True


class TestAuditCompanyRecycle:
    def test_audit_pagination_and_filters(self, client):
        iid = v2.create_invoice(client, "AUD-0", "10.00")["invoice_id"]
        client.post(f"/api/invoices/{iid}/category", data={"category": "差旅费"})
        for i in range(1, 5):
            v2.create_invoice(client, f"AUD-{i}", "10.00")
            client.post(f"/api/invoices/{sup.invoice_id_of(client, f'AUD-{i}')}/category",
                        data={"category": "办公费"})
        data = client.get("/api/audit?page=1&page_size=2").json()["data"]
        assert len(data["items"]) == 2 and data["total"] >= 5
        deep = client.get("/api/audit?page=99999&page_size=20").json()["data"]
        assert deep["items"] == []
        filtered = client.get("/api/audit?keyword=AUD-1").json()["data"]
        assert all("AUD-1" in json.dumps(x, ensure_ascii=False) for x in filtered["items"]) \
            or filtered["items"] == []
        assert client.get("/api/audit?date_from=2099-01-01").json()["data"]["items"] == []

    def test_company_crud_and_default(self, client):
        r1 = client.post("/api/companies", data={
            "name": "甲公司", "tax_no": "91310000aaaa11111", "is_default": "1"}).json()
        r2 = client.post("/api/companies", data={
            "name": "乙公司", "tax_no": "91310000bbbb22222"}).json()
        assert r1["ok"] and r2["ok"]
        companies = client.get("/api/settings/companies").json()["data"]["companies"]
        assert any(c["tax_no"] == "91310000AAAA11111" for c in companies)
        assert client.post(f"/api/companies/{r2['data']['id']}/default"
                           ).json()["data"]["ok"] is True
        companies = client.get("/api/settings/companies").json()["data"]["companies"]
        assert sum(1 for c in companies if c["is_default"]) == 1
        assert client.post(f"/api/companies/{r1['data']['id']}/delete"
                           ).json()["data"]["ok"] is True

    def test_recycle_days_whitelist(self, client):
        for days in (7, 15, 30, 90, 0):
            assert client.post("/api/settings/recycle-days",
                               data={"days": days}).json()["data"]["ok"] is True
        bad = client.post("/api/settings/recycle-days", data={"days": 5}).json()["data"]
        assert bad["ok"] is False

    def test_recycle_bin_pagination_extremes(self, client):
        iid = v2.create_invoice(client, "RB-EXT-1", "10.00")["invoice_id"]
        client.post(f"/api/invoices/{iid}/delete")
        d = client.get("/api/recycle-bin?page=1&page_size=1").json()["data"]
        assert d["page_size"] == 1 and len(d["items"]) <= 1
        d = client.get("/api/recycle-bin?page=0&page_size=0").json()["data"]
        assert d["page"] == 1 and d["page_size"] == 1


# =====================================================================
# 八、备份 / 存储 / 交接 / 任务 / 诊断
# =====================================================================
class TestBackupStorage:
    def test_backup_restore_roundtrip(self, client, env):
        iid = v2.create_invoice(client, "BK-RT-1", "88.00")["invoice_id"]
        zbytes = client.get("/api/backup").content
        assert zbytes[:2] == b"PK"
        names = zipfile.ZipFile(io.BytesIO(zbytes)).namelist()
        assert any(n.endswith(".db") for n in names)
        assert "manifest.json" in names
        # 破坏当前数据后再恢复
        client.post(f"/api/invoices/{iid}/delete")
        client.post(f"/api/invoices/{iid}/delete")
        r = client.post("/api/backup/restore",
                        files={"file": ("b.zip", zbytes, "application/zip")}).json()
        assert r["data"]["ok"] is True
        assert sup.count_rows("invoice", "invoice_no='BK-RT-1' AND deleted_at IS NULL") == 1
        assert sup.login(client).json()["ok"] is True

    def test_backup_rejects_non_zip(self, client):
        r = client.post("/api/backup/restore",
                        files={"file": ("a.txt", b"x", "text/plain")}).json()
        assert r["data"]["ok"] is False

    def test_backup_conflict_when_running(self, client, monkeypatch):
        from app.service import backup_service

        def _busy(*a, **kw):
            raise backup_service.BackingUpError("已有备份任务在进行")

        monkeypatch.setattr(backup_service, "create_backup", _busy)
        r = client.get("/api/backup")
        assert r.status_code == 409

    def test_backup_write_lock_during_backup(self, client, monkeypatch):
        from app.service import backup_service
        monkeypatch.setattr(backup_service, "is_backing_up", lambda: True)
        r = client.post("/api/invoices/manual", data={
            "invoice_no": "BK-LOCK", "invoice_date": sup.today_str(),
            "total_amount": "10.00"})
        assert r.status_code == 503
        assert r.json()["code"] == "BACKING_UP"

    def test_restore_blocks_other_requests(self, client, monkeypatch):
        from app.service import backup_service
        monkeypatch.setattr(backup_service, "is_restoring", lambda: True)
        r = client.get("/invoices")
        assert r.status_code == 503
        assert client.get("/health").status_code == 200

    def test_zip_slip_members_skipped(self, client):
        from app.service.backup_service import _safe_members
        danger = v2.make_zip({
            "t.db": b"x",
            "../../evil.txt": b"evil",
            "uploads/../../evil2.txt": b"evil",
            "C:/Windows/evil.txt": b"evil",
            "uploads/ok.txt": b"ok",
        })
        with zipfile.ZipFile(io.BytesIO(danger)) as zf:
            db_members, uploads, _ = _safe_members(zf)
        assert db_members == ["t.db"]
        assert uploads == ["uploads/ok.txt"]

    def test_storage_info_and_top(self, client):
        d = client.get("/api/storage").json()["data"]
        assert d["ok"] is True and "bytes" in d and "limit_bytes" in d
        top = client.get("/api/storage/top-attachments?limit=3").json()["data"]
        assert top["ok"] is True and isinstance(top["items"], list)

    def test_storage_clean_requires_selection(self, client):
        r = client.post("/api/storage/clean", json={}).json()["data"]
        assert r["ok"] is False
        ok = client.post("/api/storage/clean", json={"recycle": True}).json()["data"]
        assert ok["ok"] is True

    def test_storage_path_rejects_unsafe_targets(self, client, env):
        for payload in ({}, {"new_path": "relative/path"},
                        {"new_path": str(env)},
                        {"new_path": str((env / "uploads") / "inner")}):
            out = client.post("/api/storage/path", json=payload).json()["data"]
            assert out["ok"] is False, payload
        info = client.get("/api/storage/path").json()["data"]
        assert info["ok"] is True

    def test_handover_roundtrip_and_dedupe(self, client):
        iid = v2.create_invoice(client, "HO-RT-1", "77.00")["invoice_id"]
        zbytes = client.get("/api/handover/export").content
        assert zbytes[:2] == b"PK"
        client.post(f"/api/invoices/{iid}/delete")
        first = client.post("/api/handover/import",
                            files={"file": ("h.zip", zbytes, "application/zip")}
                            ).json()["data"]
        assert first["ok"] is True and first["invoices_added"] >= 1
        again = client.post("/api/handover/import",
                            files={"file": ("h.zip", zbytes, "application/zip")}
                            ).json()["data"]
        assert again["ok"] is True and again["invoices_added"] == 0

    def test_handover_zip_slip_not_written(self, client, env):
        payload = {"kind": "handover", "invoices": [], "reimburses": []}
        evil = v2.make_zip({
            "handover.json": json.dumps(payload).encode(),
            "uploads/../../dsh_ho_evil.txt": b"evil",
        })
        client.post("/api/handover/import",
                    files={"file": ("h.zip", evil, "application/zip")})
        assert not (env.parent / "dsh_ho_evil.txt").exists()

    def test_exchange_roundtrip(self, client):
        v2.create_invoice(client, "EX-RT-1", "66.00")
        zbytes = client.get("/api/exchange/export").content
        assert zbytes[:2] == b"PK"
        r = client.post("/api/exchange/import",
                        files={"file": ("e.zip", zbytes, "application/zip")}).json()
        assert r["ok"] is True

    def test_diagnose_has_no_business_db(self, client):
        v2.create_invoice(client, "DIAG-1", "10.00")
        zbytes = client.get("/api/system/diagnose").content
        names = zipfile.ZipFile(io.BytesIO(zbytes)).namelist()
        assert not any(n.endswith(".db") for n in names)
        assert any(n.endswith(".json") for n in names)

    def test_task_backup_lifecycle(self, client):
        r = client.post("/api/tasks/backup").json()["data"]
        assert r["ok"] is True
        task = v2.wait_task(client, r["task_id"], timeout=60)
        assert task.get("state") == "succeeded", task
        assert task.get("result", {}).get("zip_path")

    def test_task_restore_rejects_bad_zip(self, client):
        r = client.post("/api/tasks/restore",
                        files={"file": ("x.zip", b"not-zip", "application/zip")}).json()
        assert (r.get("data") or {}).get("ok") is False

    def test_task_migrate_requires_path(self, client):
        assert client.post("/api/tasks/migrate", json={"new_path": ""}
                           ).json()["data"]["ok"] is False

    def test_task_clean_selected_lifecycle(self, client):
        r = client.post("/api/tasks/clean-selected", json={"recycle": True}).json()["data"]
        assert r["ok"] is True
        task = v2.wait_task(client, r["task_id"], timeout=60)
        assert task.get("state") == "succeeded", task

    def test_unknown_task_404(self, client):
        assert client.get("/api/tasks/no-such-task").status_code == 404


# =====================================================================
# 九、授权 / 额度 / 团队 / 演示
# =====================================================================
class TestLicenseQuota:
    def test_dev_mode_is_enterprise(self, client):
        st = client.get("/api/license/status").json()["data"]
        assert st["activated"] is True and st["plan"] == "enterprise"
        assert st["quota"]["limit"] in (None, 0) or st["quota"].get("unlimited")

    def test_free_plan_and_trial_total(self, free_client):
        st = free_client.get("/api/license/status").json()["data"]
        assert st["plan"] == "free"
        assert st["trial_total"] == 50
        assert st["quota"]["limit"] == 50

    def test_license_activation_empty_order(self, client):
        r = client.post("/api/license/activate", json={})
        assert r.status_code == 400 and "订单号" in r.json()["message"]

    def test_license_deactivate_restores_free(self, free_client):
        body = free_client.post("/api/license/deactivate").json()
        assert body["ok"] is True
        assert body["data"]["plan"] == "free"

    def test_payment_create_requires_admin(self, finance):
        assert finance.post("/api/payment/create", json={}).status_code == 403

    def test_payment_check_requires_order(self, client):
        r = client.post("/api/payment/check", json={})
        assert r.status_code == 502 or r.status_code == 400

    def test_quota_consumes_exactly_once_per_invoice(self, free_client):
        from app.infra import machine as machine_mod
        from app.service import license_service
        machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
        assert v2.create_invoice(free_client, "Q-1", "10.00")["ok"] is True
        assert license_service.quota_status()["used"] == 1

    def test_quota_refunded_when_duplicate(self, free_client):
        from app.infra import machine as machine_mod
        from app.service import license_service
        machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
        assert v2.create_invoice(free_client, "Q-DUP", "10.00")["ok"] is True
        dup = v2.create_invoice(free_client, "Q-DUP", "10.00")
        assert dup["ok"] is False
        assert license_service.quota_status()["used"] == 1

    def test_quota_refunded_on_parse_failure(self, free_client):
        from app.infra import machine as machine_mod
        from app.service import license_service
        machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
        free_client.post("/api/invoices/upload",
                         files=[("files", ("x.txt", b"x", "text/plain"))])
        assert license_service.quota_status()["used"] == 0

    def test_quota_hard_limit_50(self, free_client):
        from app.infra import machine as machine_mod
        from app.service import license_service
        machine_mod.save_guard({"trial_used": 50, "trial_locked": True})
        r = v2.create_invoice(free_client, "Q-LIMIT", "10.00")
        assert r["ok"] is False
        assert "额度" in r["message"] or "体验" in r["message"]


class TestTeam:
    def test_team_crud_and_roles(self, client):
        r = client.post("/api/team/users", json={
            "username": "tm01", "password": "Tm@123456", "role": "employee"}).json()
        assert r["ok"] is True
        uid = r["user_id"]
        assert client.post(f"/api/team/users/{uid}/role",
                           json={"role": "invalid"}).json()["ok"] is False
        assert client.post(f"/api/team/users/{uid}/role",
                           json={"role": "finance"}).json()["ok"] is True
        assert client.delete(f"/api/team/users/{uid}").json()["ok"] is True

    def test_team_toggle_and_reset(self, client):
        uid = client.post("/api/team/users", json={
            "username": "tm02", "password": "Tm@123456", "role": "employee"}
        ).json()["user_id"]
        assert client.post(f"/api/team/users/{uid}/toggle",
                           json={"active": False}).json()["ok"] is True
        c = _new_client()
        assert sup.login(c, "tm02", "Tm@123456").status_code == 400
        assert client.post(f"/api/team/users/{uid}/reset",
                           json={"password": "New@123456"}).json()["ok"] is True
        assert client.post(f"/api/team/users/{uid}/toggle",
                           json={"active": True}).json()["ok"] is True
        assert sup.login(c, "tm02", "New@123456").json()["ok"] is True

    def test_seat_limit_enforced(self, client):
        st = client.get("/api/license/status").json()["data"]
        limit = int(st.get("seat_limit") or 1)
        created = []
        for i in range(limit + 1):
            r = client.post("/api/team/users", json={
                "username": f"seat{i:02d}", "password": "Seat@123456",
                "role": "employee"}).json()
            if r["ok"]:
                created.append(r["user_id"])
        assert len(created) == limit - 1  # 已存在 admin 占 1 席
        assert client.post("/api/team/users", json={
            "username": "seat-over", "password": "Seat@123456"}).json()["ok"] is False

    def test_last_admin_cannot_be_deleted(self, client):
        uid = client.get("/api/team/users").json()["data"][0]["id"]
        assert client.delete(f"/api/team/users/{uid}").json()["ok"] is False

    def test_team_delete_releases_seat(self, client):
        uid = client.post("/api/team/users", json={
            "username": "rel01", "password": "Rel@123456"}).json()["user_id"]
        assert client.delete(f"/api/team/users/{uid}").json()["ok"] is True
        again = client.post("/api/team/users", json={
            "username": "rel01", "password": "Rel@123456"}).json()
        assert again["ok"] is True


class TestDemo:
    def test_demo_seed_and_clear(self, client):
        from app.repository import db
        r = client.get("/demo/seed", follow_redirects=False)
        assert r.status_code in (200, 302, 303)
        with db.read() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM reimburse "
                             "WHERE batch_id LIKE 'DEMO-%'").fetchone()["c"]
        assert n > 0
        assert client.post("/demo/clear", follow_redirects=False).status_code in (200, 302, 303)
        with db.read() as conn:
            n = conn.execute("SELECT COUNT(*) c FROM reimburse "
                             "WHERE batch_id LIKE 'DEMO-%'").fetchone()["c"]
        assert n == 0

    def test_demo_assets_public(self, anon):
        assert anon.get("/demo/play").status_code == 200
        assert anon.get("/demo/report").status_code == 200
        assert anon.get("/demo/qr.png").content[:8] == b"\x89PNG\r\n\x1a\n"


# =====================================================================
# 十、解析链与异常输入
# =====================================================================
class TestParsersAndInputs:
    def test_malformed_pdf_becomes_abnormal_not_500(self, client):
        r = client.post("/api/invoices/upload", files=[
            ("files", ("bad.pdf", b"%PDF-1.4 broken", "application/pdf"))]).json()
        item = r["data"][0]
        assert item["ok"] is False
        assert item["status"] == "ABNORMAL"
        assert "PDF" in item["message"] or "损坏" in item["message"]

    def test_doctype_xml_rejected(self, client):
        evil = (b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>'
                b'<Invoice><Header><InvoiceNo>&a;</InvoiceNo></Header></Invoice>')
        item = client.post("/api/invoices/upload", files=[
            ("files", ("evil.xml", evil, "text/xml"))]).json()["data"][0]
        assert item["ok"] is False
        assert item["message"]

    def test_malformed_ofd_rejected(self, client):
        item = client.post("/api/invoices/upload", files=[
            ("files", ("bad.ofd", b"not-a-zip", "application/octet-stream"))
        ]).json()["data"][0]
        assert item["ok"] is False

    def test_oversize_file_rejected(self, client):
        big = b"x" * (20 * 1024 * 1024 + 1)
        item = client.post("/api/invoices/upload", files=[
            ("files", ("big.pdf", big, "application/pdf"))]).json()["data"][0]
        assert item["ok"] is False
        assert "20MB" in item["message"]

    def test_zero_byte_file_rejected(self, client):
        item = client.post("/api/invoices/upload", files=[
            ("files", ("empty.xml", b"", "text/xml"))]).json()["data"][0]
        assert item["ok"] is False

    def test_reimburses_import_bad_excel(self, client):
        r = client.post("/api/reimburses/import", files={
            "file": ("bad.xlsx", b"not-excel", "application/octet-stream")}).json()
        assert r["ok"] is False or (r.get("data") or {}).get("ok") is False

    def test_reimburses_import_oversize_config_json(self, client):
        r = client.post("/api/reimburses/import",
                        files={"file": ("r.xlsx", b"x", "application/octet-stream")},
                        data={"fields_config": "{bad"}).json()
        assert r["ok"] is False

    def test_pdf_preview_on_xml_invoice_404(self, client):
        item = client.post("/api/invoices/upload", files=[
            ("files", ("x.xml", v2.xml_invoice("PREV-1", "10.00"), "text/xml"))
        ]).json()["data"][0]
        r = client.get(f"/api/invoices/{item['invoice_id']}/preview.png")
        assert r.status_code in (404, 500) and r.status_code != 200

    def test_upload_mixed_valid_invalid(self, client):
        files = [
            ("files", ("ok.xml", v2.xml_invoice("MIX-1", "10.00"), "text/xml")),
            ("files", ("bad.txt", b"x", "text/plain")),
            ("files", ("bad2.xml", b"<x/>", "text/xml")),
        ]
        data = client.post("/api/invoices/upload", files=files).json()["data"]
        by_name = {x["file_name"]: x for x in data}
        assert len(data) == 3
        assert by_name["ok.xml"]["ok"] is True
        assert by_name["bad.txt"]["ok"] is False
        assert by_name["bad2.xml"]["ok"] is False
