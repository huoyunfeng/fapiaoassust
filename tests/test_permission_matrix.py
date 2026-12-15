"""三版本权限矩阵 + 商业化拦截逻辑测试。

覆盖：
- 套餐能力矩阵（free / basic / enterprise）
- 中间件拦截：页面 302、接口 403（含错误码）
- 免费额度耗尽 LIMIT_EXCEEDED
- 设置页门控 UI（眼馋展示、模糊遮罩、大锁）
- 导航金色 👑 锁标记

实现方式：用 uvicorn（lifespan=off）在临时线程里拉起真实 ASGI 应用，
再用标准库 urllib 发请求，避免引入额外测试依赖。
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import settings
from app.infra import machine as machine_mod
from app.repository import db


# ---------------------------------------------------------------- 夹具
@pytest.fixture()
def env(tmp_path, monkeypatch):
    """独立数据目录 + 独立签名密钥 + 已初始化管理员。"""
    monkeypatch.setattr(settings, "db_path", tmp_path / "t.db")
    monkeypatch.setattr(settings, "upload_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "log_dir", tmp_path / "logs")
    monkeypatch.setattr(machine_mod, "registry_dir", lambda: tmp_path / "hidden")
    monkeypatch.setattr(machine_mod, "machine_code", lambda: "1111-2222-3333-4444")

    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(settings, "license_public_key_pem",
                        key.public_key().public_bytes(
                            serialization.Encoding.PEM,
                            serialization.PublicFormat.SubjectPublicKeyInfo))

    from app.repository.db import init_schema
    from app.service import auth_service, license_service

    init_schema()
    auth_service.create_first_admin("admin", "Admin@123456", "管理员")
    auth_service.ack_recovery()
    return {"key": key, "lic": license_service, "auth": auth_service, "db": db}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """保留 302 现场，便于断言服务端跳转目标。"""

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base):
        self.base = base
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())

    def request(self, path, method="GET", body=None, headers=None):
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers=headers or {})
        try:
            with self.opener.open(req, timeout=20) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8", "ignore")

    def get_json(self, path):
        status, _h, text = self.request(path)
        try:
            return status, json.loads(text)
        except Exception:
            return status, {}

    def post_json(self, path, payload=None):
        status, _h, text = self.request(
            path, "POST", json.dumps(payload or {}).encode(),
            {"Content-Type": "application/json"})
        try:
            return status, json.loads(text)
        except Exception:
            return status, {}

    def login(self, username="admin", password="Admin@123456"):
        status, data = self.post_json("/api/auth/login",
                                      {"username": username, "password": password})
        assert status == 200 and data.get("ok"), data
        return self


def _b64e(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _code(env, plan: str) -> str:
    payload = {"machine_code": "1111-2222-3333-4444", "plan": plan,
               "role": "master", "exp": int(time.time()) + 365 * 86400,
               "duration_days": 365, "sub_limit": 3, "order_id": f"ORD-{plan}"}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_b64e(env['key'].sign(raw))}"


def _activate(env, plan: str):
    env["lic"].apply_license_code(_code(env, plan))


def _free_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def client(env):
    """真实 ASGI 应用：跳过 lifespan（避免 OCR 预热），直接提供 HTTP 服务。"""
    from app.main import create_app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        create_app(), host="127.0.0.1", port=port, lifespan="off",
        log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    c = Client(f"http://127.0.0.1:{port}")
    for _ in range(80):
        try:
            if c.request("/health")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(0.1)
    else:  # pragma: no cover
        server.should_exit = True
        raise RuntimeError("测试服务启动失败")

    c.login()
    yield c
    server.should_exit = True
    thread.join(timeout=3)


def _upload(client):
    boundary = "----matrix"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
        "filename=\"x.pdf\"\r\nContent-Type: application/pdf\r\n\r\nhello\r\n"
        f"--{boundary}--\r\n"
    ).encode()
    return client.request("/api/invoices/upload", "POST", body,
                          {"Content-Type": f"multipart/form-data; boundary={boundary}"})


# ---------------------------------------------------------------- 套餐矩阵
class TestPlanMatrix:
    def test_free_matrix(self, env):
        f = env["lic"].PLANS["free"]
        assert f["monthly_invoice_quota"] is None
        assert f["trial_invoices"] == 50
        # 免费体验 = 全功能体验：高级能力在体验期内全开，用尽后由 feature_allowed 回收
        for key in ("matching", "reimburse", "report", "export",
                    "rules", "custom_categories"):
            assert f[key] is True, key
        # 多账号协同/审计/交接仍为企业版专属
        for key in ("team", "audit", "handover"):
            assert f[key] is False, key

    def test_basic_matrix(self, env):
        p = env["lic"].PLANS["basic"]
        for key in ("matching", "reimburse", "report", "export",
                    "rules", "custom_categories"):
            assert p[key] is True, key
        for key in ("team", "audit", "handover"):
            assert p[key] is False, key
        assert p["monthly_invoice_quota"] is None

    def test_enterprise_matrix(self, env):
        e = env["lic"].PLANS["enterprise"]
        for key in ("matching", "reimburse", "report", "export", "team",
                    "rules", "audit", "handover", "custom_categories"):
            assert e[key] is True, key
        assert e["devices"] == 3

    def test_feature_allowed_follows_plan(self, env):
        lic = env["lic"]
        assert lic.feature_allowed("audit") is False
        _activate(env, "basic")
        assert lic.feature_allowed("matching") is True
        assert lic.feature_allowed("team") is False
        _activate(env, "enterprise")
        assert lic.feature_allowed("audit") is True

    def test_blocked_table_covers_all_paid_features(self):
        from app.service.license_service import PLANS, TRIAL_FEATURES
        from app.web.middleware import FREE_BLOCKED

        features = {f for _prefix, f in FREE_BLOCKED}
        assert features == {"matching", "reimburse", "report", "export",
                            "rules", "audit", "handover"}
        for f in features:
            if f in TRIAL_FEATURES:
                # 体验期内全开，只在体验用尽后拦截
                assert PLANS["free"][f] is True, f
            else:
                assert PLANS["free"][f] is False, f


# ---------------------------------------------------------------- 免费体验版：全功能放行 / 用尽后拦截
class TestFreeTrial:
    @pytest.mark.parametrize("path", ["/matches", "/reimburses", "/report"])
    def test_trial_pages_open(self, client, path):
        """体验期内匹配中心 / 报销单 / 差异报告页面全部可进（不得置灰或跳升级页）。"""
        status, headers, _ = client.request(path)
        assert status == 200, (path, status, headers.get("location"))

    @pytest.mark.parametrize("path,method", [
        ("/api/match/run", "POST"),
        ("/api/rules", "POST"),
    ])
    def test_trial_feature_apis_not_blocked(self, client, path, method):
        status, _h, text = client.request(path, method, b"{}",
                                          {"Content-Type": "application/json"})
        body = json.loads(text or "{}")
        assert not (status == 403
                    and body.get("code") in ("UPGRADE_REQUIRED", "TRIAL_EXPIRED"))

    def test_trial_categories_write_allowed(self, client):
        status, _h, text = client.request("/api/categories", "POST", b"{}",
                                          {"Content-Type": "application/json"})
        body = json.loads(text or "{}")
        assert not (status == 403 and body.get("code") == "UPGRADE_REQUIRED")
        # GET 也不受限
        status, _h, _ = client.request("/api/categories")
        assert status != 403

    def test_audit_still_enterprise_only(self, client):
        """审计日志属于企业版专属，体验期也不开放（避免误导）。"""
        status, _h, text = client.request("/api/audit?page=1")
        body = json.loads(text or "{}")
        assert status == 403
        assert body["code"] == "UPGRADE_REQUIRED"

    def test_trial_expired_blocks_features(self, client):
        guard = machine_mod.load_guard()
        guard["trial_expired"] = True
        machine_mod.save_guard(guard)

        # 接口：403 TRIAL_EXPIRED（不再是 UPGRADE_REQUIRED）
        status, _h, text = client.request("/api/match/run", "POST", b"{}",
                                          {"Content-Type": "application/json"})
        body = json.loads(text or "{}")
        assert status == 403
        assert body["code"] == "TRIAL_EXPIRED"
        assert "risks" in body

        # 页面：跳升级页并带体验结束标记
        status, headers, _ = client.request("/report")
        assert status in (302, 307)
        assert headers.get("location") == "/plans?trial=expired"

        # 恢复现场，避免影响同一用例里的后续断言
        guard = machine_mod.load_guard()
        guard.pop("trial_expired", None)
        machine_mod.save_guard(guard)

    def test_quota_exhausted_returns_trial_expired(self, client, env):
        # 体验额度为一次性 50 张（隐藏登记簿 + 注册表双写），直接把已用额度写满
        guard = machine_mod.load_guard()
        guard["trial_used"] = int(settings.trial_invoice_quota)
        machine_mod.save_guard(guard)

        status, _h, text = _upload(client)
        body = json.loads(text)
        assert status == 403
        assert body["code"] == "TRIAL_EXPIRED"
        assert body["limit"] == int(settings.trial_invoice_quota)

    def test_team_page_reachable_for_free(self, client):
        # 允许进入页面（内部用遮罩引导升级），不再整页重定向
        status, _h, html = client.request("/settings/team")
        assert status == 200
        assert "gate-overlay" in html

    def test_free_device_can_enter_enterprise_invite(self, client):
        """新电脑（免费版）必须有邀请码绑定入口，否则跨设备授权无法落地。"""
        status, _h, html = client.request("/plans")
        assert status == 200
        assert 'id="inviteInput"' in html
        assert "绑定本机为子设备" in html

    def test_enterprise_master_sees_invite_generation(self, client, env):
        _activate(env, "enterprise")
        status, _h, html = client.request("/plans")
        assert status == 200
        assert "生成企业邀请码" in html
        # 主设备不应出现「绑定本机为子设备」，避免把自己的 code 绑成子设备
        assert 'id="inviteInput"' not in html


# ---------------------------------------------------------------- 个人版拦截
class TestPersonalBlocking:
    def test_business_pages_open(self, client, env):
        _activate(env, "basic")
        for path in ("/matches", "/reimburses", "/report"):
            status, _h, _ = client.request(path)
            assert status == 200, path

    def test_team_api_blocked(self, client, env):
        _activate(env, "basic")
        status, body = client.post_json("/api/team/users",
                                        {"username": "u1", "password": "Aa123456!"})
        assert status == 403
        assert body["code"] == "UPGRADE_REQUIRED"
        assert body["feature"] == "team"

    def test_audit_api_blocked(self, client, env):
        _activate(env, "basic")
        status, body = client.get_json("/api/audit?page=1")
        assert status == 403
        assert body["code"] == "UPGRADE_REQUIRED"

    def test_rules_allowed_for_personal(self, client, env):
        _activate(env, "basic")
        status, _h, html = client.request("/settings/rules")
        assert status == 200
        # 只看实际落在 pane 上的类名，避免命中 <style> 里的规则定义
        assert 'class="sg-pane active rule-locked"' not in html


# ---------------------------------------------------------------- 企业版放行
class TestEnterprise:
    def test_team_api_not_license_blocked(self, client, env):
        _activate(env, "enterprise")
        status, body = client.post_json("/api/team/users", {})
        # 业务校验可能 400/422，但绝不能再是「需要升级」
        assert not (status == 403 and body.get("code") == "UPGRADE_REQUIRED")

    def test_audit_api_not_license_blocked(self, client, env):
        _activate(env, "enterprise")
        status, body = client.get_json("/api/audit?page=1")
        assert not (status == 403 and body.get("code") == "UPGRADE_REQUIRED")

    def test_nav_has_no_locks(self, client, env):
        _activate(env, "enterprise")
        _s, _h, html = client.request("/")
        # 只断言导航真实属性，避免命中脚本里的选择器字符串
        for feature in ("reimburse", "matching", "report"):
            assert f'data-locked-feature="{feature}"' not in html


# ---------------------------------------------------------------- 设置页 UI
class TestSettingsGatingUI:
    def test_free_trial_rules_unlocked(self, client):
        """体验期内风控规则页必须完全解锁（无遮罩、无 👑 横幅）。"""
        status, _h, html = client.request("/settings/rules")
        assert status == 200
        assert '"sg-pane active rule-locked" id="pane-rules"' not in html
        assert "升级基础版即可解锁智能风控拦截" not in html

    def test_free_trial_rules_locked_after_expired(self, client):
        guard = machine_mod.load_guard()
        guard["trial_expired"] = True
        machine_mod.save_guard(guard)
        try:
            _s, _h, html = client.request("/settings/rules")
            assert '"sg-pane active rule-locked" id="pane-rules"' in html
            assert "升级基础版即可解锁智能风控拦截" in html
        finally:
            guard = machine_mod.load_guard()
            guard.pop("trial_expired", None)
            machine_mod.save_guard(guard)

    def test_free_team_overlay(self, client):
        _s, _h, html = client.request("/settings/team")
        assert "gate-overlay" in html and "解锁企业级协同" in html
        assert "支持多账号权限隔离与防内鬼追溯，请升级企业版" in html

    def test_free_audit_empty_lock(self, client):
        _s, _h, html = client.request("/settings/security")
        assert "系统无审计记录" in html
        assert "数据交接包为企业版专属能力" in html

    def test_free_categories_readonly(self, client):
        """体验期内费用字典可自定义（全功能体验），不再置灰。"""
        _s, _h, html = client.request("/settings/categories")
        assert '"sg-pane active cat-locked" id="pane-cats"' not in html

    def test_basic_team_overlay_copy(self, client, env):
        _activate(env, "basic")
        _s, _h, html = client.request("/settings/team")
        assert "基础版仅限单人单机使用，如需多账号协同，请升级企业版" in html
        assert "👑 企业版" in html

    def test_basic_audit_blur_gate(self, client, env):
        _activate(env, "basic")
        _s, _h, html = client.request("/settings/security")
        assert "audit-blur" in html
        assert "升级企业版，永久保留合规审计日志，防员工乱改账目" in html


# ---------------------------------------------------------------- 导航锁标记
class TestNavLocks:
    def test_free_trial_nav_has_no_lock(self, client):
        """体验期内导航不得出现任何 👑 锁图标或置灰（全功能体验）。"""
        _s, _h, html = client.request("/")
        for feature in ("reimburse", "matching", "report"):
            assert f'data-nav-feature="{feature}"' in html
            assert f'data-locked-feature="{feature}"' not in html
        assert 'class="lock-tag"' not in html

    def test_free_nav_relocks_after_expired(self, client):
        guard = machine_mod.load_guard()
        guard["trial_expired"] = True
        machine_mod.save_guard(guard)
        try:
            _s, _h, html = client.request("/")
            for feature in ("reimburse", "matching", "report"):
                assert f'data-locked-feature="{feature}"' in html
        finally:
            guard = machine_mod.load_guard()
            guard.pop("trial_expired", None)
            machine_mod.save_guard(guard)

    def test_basic_nav_no_locks(self, client, env):
        _activate(env, "basic")
        _s, _h, html = client.request("/")
        assert 'data-locked-feature="matching"' not in html
        assert 'data-locked-feature="reimburse"' not in html


class TestSubDeviceReadonlyLock:
    """子设备授权失效后整机锁定业务数据，但必须保留重新绑定/续费入口。"""

    def _make_sub_expired(self, env):
        lic = env["lic"]
        lic._mark_paid({"plan": "enterprise", "lifetime": True})
        lic._remember_device_role({"role": "sub"})
        lic._READONLY_CACHE.update({"at": 0.0, "value": False})

    def test_business_pages_and_apis_blocked(self, client, env):
        self._make_sub_expired(env)
        status, headers, _text = client.request("/invoices")
        assert status in (302, 307)
        assert "/plans" in headers.get("location", "")
        status, data = client.get_json("/api/dashboard/expense-breakdown")
        assert status == 401 and data.get("code") == "LICENSE_REVOKED"

    def test_rebind_entry_kept(self, client, env):
        self._make_sub_expired(env)
        status, data = client.get_json("/api/license/status")
        assert status == 200 and data.get("ok")
        status, _h, _html = client.request("/plans")
        assert status == 200


class TestAccountAudit:
    """账号类高危操作必须落审计，否则偷建管理员账号无从追溯。"""

    def test_crud_actions_are_audited(self, env):
        from app.service import audit_service

        _activate(env, "enterprise")
        auth = env["auth"]
        uid = auth.create_user("zhang3", "Zhang@123456", "employee", "张三")
        auth.set_active(uid, False)
        auth.set_active(uid, True)
        auth.set_role(uid, "finance")
        auth.reset_password(uid, "Zhang@654321")

        rows = audit_service.list_recent(limit=100)["items"]
        actions = [r["action"] for r in rows]
        for expected in ("user_create", "user_disable", "user_enable",
                         "user_role_change", "user_reset_password"):
            assert expected in actions, actions

        create_row = [r for r in rows if r["action"] == "user_create"][0]
        assert create_row["target_label"] == "zhang3"
        assert create_row["new_value"] == "employee"
        role_row = [r for r in rows if r["action"] == "user_role_change"][0]
        assert role_row["old_value"] == "员工" and role_row["new_value"] == "财务"
        assert "重置密码" in [r for r in rows
                              if r["action"] == "user_reset_password"][0]["detail"]

