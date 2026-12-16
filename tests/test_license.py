"""商业化授权 / 账号体系单元测试（不接触真实云端与真实机器码）。"""
import base64
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import settings
from app.infra import machine as machine_mod
from app.repository import db


@pytest.fixture()
def env(tmp_path, monkeypatch):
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
    init_schema()
    from app.service import auth_service, license_service
    return {"key": key, "auth": auth_service, "lic": license_service,
            "db": db, "tmp": tmp_path}


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def sign(env, payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_b64e(env['key'].sign(raw))}"


def _license(env, **kw) -> str:
    payload = {"machine_code": "1111-2222-3333-4444", "plan": "enterprise",
               "role": "master", "exp": int(time.time()) + 365 * 86400,
               "sub_limit": 3, "order_id": "ORD-1"}
    payload.update(kw)
    return sign(env, payload)


# ---------------------------------------------------------------- 签名校验
class TestLicenseVerify:
    def test_valid_code(self, env):
        payload = env["lic"].verify_code(_license(env))
        assert payload["plan"] == "enterprise"

    def test_machine_mismatch(self, env):
        with pytest.raises(env["lic"].LicenseError):
            env["lic"].verify_code(_license(env, machine_code="9999-8888-7777-6666"))

    def test_expired(self, env):
        with pytest.raises(env["lic"].LicenseError):
            env["lic"].verify_code(_license(env, exp=int(time.time()) - 10))

    def test_tampered_payload(self, env):
        code = _license(env)
        data, sig = code.split(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        payload["plan"] = "free"
        payload["exp"] = int(time.time()) + 10 ** 8
        bad = _b64e(json.dumps(payload, separators=(",", ":")).encode()) + "." + sig
        with pytest.raises(env["lic"].LicenseError):
            env["lic"].verify_code(bad)

    def test_unlock_code_type(self, env):
        code = _license(env, type="unlock", exp=int(time.time()) + 3600)
        assert env["lic"].verify_code(code)["type"] == "unlock"


# ---------------------------------------------------------------- 激活 / 套餐
class TestActivation:
    def test_activate_and_status(self, env, monkeypatch):
        monkeypatch.setattr(env["lic"], "_post", lambda path, body: {
            "ok": True, "license_code": _license(env), "plan": "enterprise"})
        env["lic"].activate("ORD-1")
        st = env["lic"].status()
        assert st["activated"] and st["plan"] == "enterprise"
        assert st["features"]["team"] is True
        assert env["lic"].feature_allowed("matching") is True

    def test_expired_license_falls_back_to_free(self, env):
        with env["db"].tx() as conn:
            env["lic"].kv_repo.set(conn, env["lic"].LICENSE_KV_KEY,
                                   _license(env, exp=int(time.time()) - 10))
        st = env["lic"].status()
        assert st["plan"] == "free" and st["expired"] and not st["activated"]

    def test_cloud_error(self, env, monkeypatch):
        def boom(path, body):
            raise env["lic"].CloudError("无法连接授权服务器")
        monkeypatch.setattr(env["lic"], "_post", boom)
        with pytest.raises(env["lic"].CloudError):
            env["lic"].activate("ORD-1")

    def test_free_trial_allows_matching_until_expired(self, env):
        """免费体验期=全功能体验：匹配可用；体验用尽后立即锁死。"""
        lic = env["lic"]
        assert lic.feature_allowed("matching") is True
        assert lic.trial_expired() is False
        guard = machine_mod.load_guard()
        guard["trial_expired"] = True
        machine_mod.save_guard(guard)
        assert lic.trial_expired() is True
        assert lic.feature_allowed("matching") is False
        assert lic.feature_allowed("export") is False


# ---------------------------------------------------------------- 免费体验额度
class TestQuota:
    def test_trial_is_one_time_and_capped(self, env):
        lic = env["lic"]
        limit = lic.settings.trial_invoice_quota
        for _ in range(limit):
            lic.consume_invoice_quota(1)
        assert lic.quota_status()["used"] == limit
        with pytest.raises(lic.QuotaExceeded):
            lic.consume_invoice_quota(1)

    def test_trial_survives_db_reset(self, env):
        lic = env["lic"]
        limit = lic.settings.trial_invoice_quota
        for _ in range(limit):
            lic.consume_invoice_quota(1)
        # 清空数据库也无法把体验额度清零（额度只存隐藏登记簿）
        with env["db"].tx() as conn:
            conn.execute("DELETE FROM kv")
        assert lic.quota_status()["used"] == limit

    def test_paid_plan_unlimited(self, env):
        with env["db"].tx() as conn:
            lic = env["lic"]
            lic.kv_repo.set(conn, lic.LICENSE_KV_KEY, _license(env, plan="basic"))
        assert lic.quota_status()["unlimited"] is True
        assert lic.consume_invoice_quota(999) is None


# ---------------------------------------------------------------- 买断生命周期 / 防降级
LIFETIME_EXP = 4102444800


class TestLifecycle:
    def test_lifetime_never_expires(self, env):
        code = _license(env, plan="enterprise", lifetime=True,
                        exp=int(time.time()) - 10, maint_exp=int(time.time()) + 86400)
        payload = env["lic"].verify_code(code)
        assert payload["lifetime"] is True

    def test_buyout_cannot_downgrade_to_basic(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="enterprise", lifetime=True,
                                        exp=LIFETIME_EXP))
        with pytest.raises(lic.LicenseError):
            lic.apply_license_code(_license(env, plan="basic", lifetime=True,
                                            exp=LIFETIME_EXP))

    def test_buyout_cannot_be_replaced_by_annual(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="basic", lifetime=True,
                                        exp=LIFETIME_EXP))
        with pytest.raises(lic.LicenseError):
            lic.apply_license_code(_license(env, plan="enterprise",
                                            exp=int(time.time()) + 86400))

    def test_renewal_never_shortens_maintenance(self, env):
        lic = env["lic"]
        later = int(time.time()) + 100 * 86400
        lic.apply_license_code(_license(env, plan="basic", lifetime=True,
                                        exp=LIFETIME_EXP, maint_exp=later))
        with pytest.raises(lic.LicenseError):
            lic.apply_license_code(_license(env, plan="basic", lifetime=True,
                                            exp=LIFETIME_EXP,
                                            maint_exp=int(time.time()) + 86400))
        assert lic.maint_status()["maint_exp"] == later

    def test_buyout_never_readonly_after_maintenance_expired(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="enterprise", lifetime=True,
                                        exp=LIFETIME_EXP,
                                        maint_exp=int(time.time()) - 86400))
        assert lic.readonly_mode() is False
        assert lic.plan_key() == "enterprise"

    def test_paid_but_revoked_is_readonly(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="enterprise", lifetime=True,
                                        exp=LIFETIME_EXP))
        lic.clear_license()          # 模拟云端拉黑/退款后清除授权
        assert lic.has_paid_history() is True
        assert lic.readonly_mode() is True

    def test_trial_refund_only_unused(self, env):
        lic = env["lic"]
        lic.consume_invoice_quota(5)
        lic.refund_invoice_quota(2)
        assert lic.quota_status()["used"] == 3
        lic.refund_invoice_quota(99)
        assert lic.quota_status()["used"] == 0


class TestServerTimeSignature:
    def test_accepts_signed_time(self, env):
        nonce = "abc12345"
        ts = int(time.time())
        sig = _b64e(env["key"].sign(f"{ts}|{nonce}".encode()))
        assert env["lic"]._verify_server_time(
            {"server_time": ts, "time_sig": sig}, nonce) == ts

    def test_rejects_unsigned_time(self, env):
        assert env["lic"]._verify_server_time(
            {"server_time": int(time.time())}, "abc") == 0

    def test_rejects_wrong_nonce(self, env):
        ts = int(time.time())
        sig = _b64e(env["key"].sign(f"{ts}|nonce-a".encode()))
        assert env["lic"]._verify_server_time(
            {"server_time": ts, "time_sig": sig}, "nonce-b") == 0


# ---------------------------------------------------------------- 账号 / 会话
class TestAuth:
    def test_password_hash(self, env):
        a = env["auth"]
        h = a.hash_password("Admin@123")
        assert a.verify_password("Admin@123", h)
        assert not a.verify_password("wrong", h)

    def test_first_admin_and_recovery(self, env):
        a = env["auth"]
        info = a.create_first_admin("admin", "Admin@123", "管理员")
        assert len(info["recovery_code"]) == 19  # XXXX-XXXX-XXXX-XXXX
        assert a.verify_recovery_code(info["recovery_code"],
                                     a.get_by_username("admin")["recovery_hash"])
        assert a.recovery_pending() is True
        a.ack_recovery()
        assert a.recovery_pending() is False

    def test_login_and_session(self, env):
        a = env["auth"]
        a.create_first_admin("admin", "Admin@123")
        user = a.authenticate("admin", "Admin@123")
        token = a.make_session_token(user["id"], 30)
        assert a.parse_session_token(token) == user["id"]
        assert a.parse_session_token("bad.token") is None

    def test_duplicate_admin_forbidden(self, env):
        a = env["auth"]
        a.create_first_admin("admin", "Admin@123")
        with pytest.raises(a.AuthError):
            a.create_first_admin("admin2", "Admin@123")

    def test_create_user_roles(self, env):
        a = env["auth"]
        a.create_first_admin("admin", "Admin@123")
        # 免费版仅 1 个席位，先升级企业版（3 席位）再添加成员
        env["lic"].apply_license_code(_license(env))
        uid = a.create_user("zhangsan", "12345678", "employee", "张三")
        assert a.get_user(uid)["role"] == "employee"
        with pytest.raises(a.AuthError):
            a.create_user("zhangsan", "12345678", "employee")

    def test_seat_limit_and_release(self, env):
        """免费版 1 席位：满员拒绝新增；删除账号后释放席位。"""
        a = env["auth"]
        a.create_first_admin("admin", "Admin@123")
        with pytest.raises(a.AuthError):
            a.create_user("lisi", "12345678", "employee")
        # 升级企业版后 3 席位
        env["lic"].apply_license_code(_license(env))
        a.create_user("lisi", "12345678", "employee")
        a.create_user("wangwu", "12345678", "employee")
        with pytest.raises(a.AuthError):
            a.create_user("zhaoliu", "12345678", "employee")
        # 停用不释放席位
        a.set_active(a.get_by_username("lisi")["id"], False)
        with pytest.raises(a.AuthError):
            a.create_user("zhaoliu", "12345678", "employee")
        # 删除释放席位
        a.delete_user(a.get_by_username("lisi")["id"])
        a.create_user("zhaoliu", "12345678", "employee")

    def test_reset_by_recovery(self, env):
        a = env["auth"]
        info = a.create_first_admin("admin", "Admin@123")
        a.reset_by_recovery("admin", info["recovery_code"], "NewPass@123")
        assert a.authenticate("admin", "NewPass@123")["username"] == "admin"
        with pytest.raises(a.AuthError):
            a.authenticate("admin", "Admin@123")

    def test_readonly_mode_after_expiry(self, env, monkeypatch):
        """付费授权到期后进入只读模式：plan 回退 free，但 readonly=True。"""
        lic = env["lic"]
        lic.apply_license_code(_license(env))
        assert lic.readonly_mode() is False
        # 模拟系统时间推进到授权到期之后
        future = int(time.time()) + 400 * 86400
        monkeypatch.setattr(lic.time, "time", lambda: future)
        lic._READONLY_CACHE.update({"at": 0.0, "value": False})
        assert lic.readonly_mode() is True
        st = lic.status()
        assert st["readonly"] is True and st["plan"] == "free"

    def test_pending_order_ttl(self, env):
        """处理中订单超过 30 分钟自动清除，避免过期横幅长期挂着。"""
        lic = env["lic"]
        from app.repository.repos import kv_repo

        with env["db"].tx() as conn:
            kv_repo.set(conn, lic.PENDING_ORDER_KV, json.dumps({
                "trade_order_id": "FP-NEW", "plan": "personal", "amount": 99,
                "created_at": int(time.time())}))
        assert lic.pending_order()["trade_order_id"] == "FP-NEW"

        with env["db"].tx() as conn:
            kv_repo.set(conn, lic.PENDING_ORDER_KV, json.dumps({
                "trade_order_id": "FP-OLD", "plan": "personal", "amount": 99,
                "created_at": int(time.time()) - lic.PENDING_ORDER_TTL - 5}))
        assert lic.pending_order() is None
        with env["db"].read() as conn:
            assert kv_repo.get(conn, lic.PENDING_ORDER_KV, "") == ""

    def test_auto_sync_only_when_stale(self, env, monkeypatch):
        """付费授权距上次同步超过 6 小时才自动联网校验，否则跳过（避免误触 15 天宽限）。"""
        lic = env["lic"]
        from app.repository.repos import kv_repo

        lic.apply_license_code(_license(env))
        calls = []
        monkeypatch.setattr(lic, "sync_license",
                            lambda: calls.append(1) or {"ok": True})

        with env["db"].tx() as conn:
            kv_repo.set(conn, "last_cloud_sync_at", str(int(time.time())))
        assert lic.auto_sync() is False and not calls

        with env["db"].tx() as conn:
            kv_repo.set(conn, "last_cloud_sync_at",
                        str(int(time.time()) - lic.SYNC_INTERVAL - 60))
        assert lic.auto_sync() is True and len(calls) == 1

    def test_expiry_comes_from_cloud_without_local_stacking(self, env):
        """有效期以云端签发的 exp 为准，本地不再二次叠加；重复激活同一授权幂等。"""
        lic = env["lic"]
        lic.apply_license_code(_license(env, order_id="O-1"))
        old_exp = lic.status()["exp"]

        renewed = _license(env, order_id="O-2",
                           exp=old_exp + 365 * 86400, duration_days=365)
        lic.apply_license_code(renewed)
        assert lic.status()["exp"] == old_exp + 365 * 86400

        # 同一授权码重复激活：必须幂等成功，不得延长，也不得报错
        lic.apply_license_code(renewed)
        assert lic.status()["exp"] == old_exp + 365 * 86400
        # 订单号随授权码落地，激活后页面要能展示（换机/续费要用）
        assert lic.status()["order_id"] == "O-2"


# ---------------------------------------------------------------- 修复回归
def test_free_blocked_uses_api_prefixes():
    """免费版拦截必须以 /api 开头，否则线上导出接口不会被拦。"""
    from app.web import middleware
    blocked = dict((p, f) for p, f in middleware.FREE_BLOCKED)
    assert blocked.get("/api/invoices/export") == "export"
    assert blocked.get("/api/report/export") == "export"
    assert blocked.get("/api/match") == "matching"


def test_expired_status_keeps_exp_date(env):
    """过期授权仍要展示到期日（避免「授权已于 过期」）。"""
    with env["db"].tx() as conn:
        env["lic"].kv_repo.set(conn, env["lic"].LICENSE_KV_KEY,
                               _license(env, exp=int(time.time()) - 10))
    st = env["lic"].status()
    assert st["expired"] is True
    assert st["exp_date"] == time.strftime("%Y-%m-%d",
                                           time.localtime(int(time.time()) - 10))


def test_dev_mode_grants_enterprise_and_unlimited_quota(env, monkeypatch):
    """开发者模式：企业版权益全开、额度不限、导入不写额度计数。"""
    monkeypatch.setattr(settings, "dev_mode", True)
    lic = env["lic"]
    st = lic.status()
    assert st["dev_mode"] is True and st["activated"] is True
    assert st["plan"] == "enterprise" and st["expired"] is False
    assert lic.feature_allowed("team") and lic.feature_allowed("export")
    assert lic.quota_status()["unlimited"] is True
    lic.consume_invoice_quota(50)                      # 不扣额度
    assert lic.quota_status()["used"] == 0


def test_dev_mode_off_keeps_free_limits(env, monkeypatch):
    """关闭开发者模式后恢复免费版额度拦截。"""
    monkeypatch.setattr(settings, "dev_mode", False)
    lic = env["lic"]
    assert lic.status()["dev_mode"] is False
    assert lic.status()["plan"] == "free"
    # 体验期内高级能力全开（全功能体验），用尽后才回收
    assert lic.feature_allowed("export") is True
    with pytest.raises(lic.QuotaExceeded):
        lic.consume_invoice_quota(int(settings.trial_invoice_quota) + 1)


def test_invoice_status_counts_owner_scope(env):
    """员工统计只计算自己的发票。"""
    from app.service import invoice_service
    with env["db"].tx() as conn:
        for no, owner in (("A1", 1), ("A2", 1), ("B1", 2)):
            conn.execute(
                "INSERT INTO invoice (file_hash, file_type, parse_engine, invoice_no,"
                " status, owner_user_id) VALUES (?,?,?,?,?,?)",
                (no, "xml", "manual", no, "NORMAL", owner))
    assert invoice_service.invoice_status_counts()["NORMAL"] == 3
    assert invoice_service.invoice_status_counts(owner_user_id=1)["NORMAL"] == 2
    assert invoice_service.invoice_status_counts(owner_user_id=2)["NORMAL"] == 1


def test_session_invalid_after_password_reset(env):
    """重置密码后旧会话 token 立即失效（pv 与密码哈希绑定）。"""
    from starlette.requests import Request

    a = env["auth"]
    a.create_first_admin("admin", "Admin@123")
    user = a.authenticate("admin", "Admin@123")
    token = a.make_session_token(user["id"], 30, user["password_hash"])

    def fake_request(tok: str) -> Request:
        return Request({"type": "http", "method": "GET", "path": "/",
                        "headers": [(b"cookie", f"{a.COOKIE_NAME}={tok}".encode())]})

    assert a.user_from_request(fake_request(token))["id"] == user["id"]
    a.reset_password(user["id"], "NewPass@123")
    assert a.get_user(user["id"])["must_change_pwd"] == 1
    assert a.user_from_request(fake_request(token)) is None


def test_change_password_clears_flag(env):
    """改密成功后清除强制改密标记，并可正常登录。"""
    a = env["auth"]
    a.create_first_admin("admin", "Admin@123")
    user = a.authenticate("admin", "Admin@123")
    a.reset_password(user["id"], "NewPass@123")
    a.change_password(user["id"], "NewPass@123", "NewPass@456")
    assert a.get_user(user["id"])["must_change_pwd"] == 0
    assert a.authenticate("admin", "NewPass@456")["username"] == "admin"
    with pytest.raises(a.AuthError):
        a.change_password(user["id"], "wrong-old", "NewPass@999")


def test_similar_endpoint_checks_ownership(monkeypatch):
    """similar 接口必须复用员工归属校验（越权返回 403）。"""
    from app.web import api as api_mod

    monkeypatch.setattr(api_mod, "_invoice_forbidden",
                        lambda request, invoice_id: True)
    resp = api_mod.similar_unmatched_invoices(
        type("R", (), {"state": type("S", (), {"user": {"id": 1}})()})(), 2)
    assert resp.status_code == 403 and resp.body


def test_cloud_get_license_never_extends_expiry(tmp_path, monkeypatch):
    """同一订单重复换码不能续期（首次激活时间固定）。"""
    import importlib

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM,
                            serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    monkeypatch.setenv("CLOUD_PRIVATE_KEY_PEM", pem)
    monkeypatch.setenv("CLOUD_DATA_DIR", str(tmp_path / "cloud"))
    monkeypatch.setenv("XUNHUPAY_APPSECRET", "test-secret")
    import cloud.license_server as srv
    importlib.reload(srv)

    data_dir = tmp_path / "cloud"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "orders.json").write_text(json.dumps({
        "orders": {"ORD-1": {"plan": "personal", "days": 365}}}), encoding="utf-8")

    def _req():
        return type("R", (), {"client": type("C", (), {"host": "1.2.3.4"})()})()

    body = {"order_id": "ORD-1", "machine_code": "M-1"}
    first = srv.get_license(srv.LicenseReq(**body), _req())
    second = srv.get_license(srv.LicenseReq(**body), _req())
    assert first["ok"] and second["ok"]
    assert first["exp"] == second["exp"]


# ---------------------------------------------------------------- 云端支付闭环
def _cloud_srv(tmp_path, monkeypatch, orders: dict):
    """用临时私钥与临时数据目录重新加载云端服务模块。"""
    import importlib

    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("CLOUD_PRIVATE_KEY_PEM",
                       key.private_bytes(serialization.Encoding.PEM,
                                         serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()).decode())
    monkeypatch.setenv("CLOUD_DATA_DIR", str(tmp_path / "cloud"))
    monkeypatch.setenv("XUNHUPAY_APPSECRET", "test-secret")
    import cloud.license_server as srv
    importlib.reload(srv)
    d = tmp_path / "cloud"
    d.mkdir(parents=True, exist_ok=True)
    (d / "orders.json").write_text(json.dumps({"orders": orders}, ensure_ascii=False),
                                   encoding="utf-8")
    return srv


def _fake_request(host: str = "1.2.3.4"):
    return type("R", (), {"client": type("C", (), {"host": host})()})()


def test_cloud_recover_by_order_suffix(tmp_path, monkeypatch):
    """付款后关掉页面也能用订单号后 6 位找回授权；换机则拒绝。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP1762A1B2C3": {"plan": "personal", "days": 365, "status": "paid",
                         "machine_code": "M-1", "license_key": "CODE-1", "amount": 1},
    })
    r = srv.payment_recover(
        srv.PayRecoverReq(order_suffix="a1b2c3", machine_code="M-1"), _fake_request())
    assert r["ok"] and r["license_key"] == "CODE-1"

    with pytest.raises(Exception) as exc:
        srv.payment_recover(
            srv.PayRecoverReq(order_suffix="A1B2C3", machine_code="M-2"), _fake_request())
    assert "其他设备" in str(getattr(exc.value, "detail", exc.value))


def test_cloud_recover_rejects_unpaid_archived_order(tmp_path, monkeypatch):
    """归档为 expired/failed 的未支付订单不能凭订单号白拿授权（越权漏洞回归）。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP1762A1B2C3": {"plan": "personal", "days": 365, "status": "expired",
                         "machine_code": "M-1", "license_key": "", "amount": 1},
    })
    monkeypatch.setattr(srv, "_query_gateway",
                        lambda oid: {"status": "WP", "total_fee": "0.01"})
    with pytest.raises(Exception) as exc:
        srv.payment_recover(
            srv.PayRecoverReq(order_suffix="A1B2C3", machine_code="M-1"), _fake_request())
    assert "尚未支付" in str(getattr(exc.value, "detail", exc.value))
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert orders["FP1762A1B2C3"]["license_key"] == ""


def test_cloud_recover_issues_for_late_paid_order(tmp_path, monkeypatch):
    """归档后补付的订单仍能凭订单号找回授权（不能因归档丢码）。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP1762A1B2C3": {"plan": "personal", "days": 365, "status": "expired",
                         "machine_code": "M-1", "license_key": "", "amount": 1},
    })
    monkeypatch.setattr(srv, "_query_gateway",
                        lambda oid: {"status": "OD", "total_fee": "0.01",
                                     "transaction_id": "T-LATE"})
    r = srv.payment_recover(
        srv.PayRecoverReq(order_suffix="A1B2C3", machine_code="M-1"), _fake_request())
    assert r["ok"] and r["license_key"]
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert orders["FP1762A1B2C3"]["status"] == "paid"


def test_cloud_archive_expires_old_pending_only(tmp_path, monkeypatch):
    """归档只动过期单：7 天未付 pending→expired、1 小时卡住 creating→failed，
    新鲜 pending 与已支付订单保持不变，且记录不删除。"""
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 8 * 86400))
    old_c = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 7200))
    fresh = time.strftime("%Y-%m-%d %H:%M:%S")
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-OLD": {"plan": "personal", "status": "pending", "amount": 1,
                   "created_at": old},
        "FP-STUCK": {"plan": "personal", "status": "creating", "amount": 1,
                     "created_at": old_c},
        "FP-NEW": {"plan": "personal", "status": "pending", "amount": 1,
                   "created_at": fresh},
        "FP-PAID": {"plan": "personal", "status": "paid", "amount": 1,
                    "license_key": "CODE", "created_at": old},
    })
    monkeypatch.setattr(srv, "_query_gateway",
                        lambda oid: {"status": "WP", "total_fee": "0.01"})
    assert srv._archive_stale_orders() == 2
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert orders["FP-OLD"]["status"] == "expired"
    assert orders["FP-STUCK"]["status"] == "failed"
    assert orders["FP-NEW"]["status"] == "pending"
    assert orders["FP-PAID"]["status"] == "paid"
    assert len(orders) == 4          # 只改状态，不删记录


def test_cloud_finalize_paid_accepts_archived_order(tmp_path, monkeypatch):
    """归档后订单补付成功时仍必须发码（回调晚到也不能丢单）。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-OLD": {"plan": "personal", "days": 365, "status": "expired",
                   "machine_code": "M-1", "amount": 1, "license_key": "",
                   "created_at": time.strftime("%Y-%m-%d %H:%M:%S")},
    })
    order = srv._finalize_paid("FP-OLD", {"status": "OD", "total_fee": "0.01",
                                          "transaction_id": "T-LATE"})
    assert order["status"] == "paid" and order["license_key"]


def test_cloud_finalize_stacks_previous_license(tmp_path, monkeypatch):
    """有效期统一由云端叠加签发：同机器历史授权最晚到期日为基准，并带 duration_days。"""
    future = int(time.time()) + 100 * 86400
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-OLD": {"plan": "personal", "status": "paid", "machine_code": "M-1",
                   "exp": future, "license_key": "OLD", "amount": 9900},
        "FP-NEW": {"plan": "enterprise", "status": "pending", "machine_code": "M-1",
                   "amount": 49900,
                   "created_at": time.strftime("%Y-%m-%d %H:%M:%S")},
    })
    order = srv._finalize_paid("FP-NEW", {"status": "OD", "total_fee": "499.00"})
    payload = srv.verify_code(order["license_key"])
    assert payload["exp"] == future + 365 * 86400
    assert payload["duration_days"] == 365


def test_cloud_get_license_rejects_archived_unpaid_order(tmp_path, monkeypatch):
    """归档状态（expired/failed）的未支付订单不能通过换码接口白拿授权。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-EXP": {"plan": "personal", "days": 365, "status": "expired"},
        "FP-FAIL": {"plan": "personal", "days": 365, "status": "failed"},
        "FP-OK": {"plan": "personal", "days": 365, "status": "paid"},
    })
    for oid in ("FP-EXP", "FP-FAIL"):
        with pytest.raises(Exception) as exc:
            srv.get_license(srv.LicenseReq(order_id=oid, machine_code="M-1"),
                            _fake_request())
        assert "尚未支付" in str(getattr(exc.value, "detail", exc.value))
    assert srv.get_license(srv.LicenseReq(order_id="FP-OK", machine_code="M-1"),
                           _fake_request())["ok"]


def _invite(srv, parent: str = "P-1", sub_limit: int = 2) -> str:
    return srv.sign_payload({
        "machine_code": parent, "plan": "enterprise", "role": "master",
        "exp": srv._now() + 365 * 86400, "sub_limit": sub_limit,
        "order_id": "O-P"})


def _seed_devices(tmp_path, srv, devices: dict) -> "object":
    d = tmp_path / "cloud" / "devices.json"
    d.write_text(json.dumps({"devices": devices}, ensure_ascii=False), encoding="utf-8")
    return d


def test_cloud_sub_bind_allows_expired_rebind(tmp_path, monkeypatch):
    """旧绑定已过期时允许重新绑定：续费/换机重装后不能被 409 永久卡死。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    d = _seed_devices(tmp_path, srv, {"M-SUB": {
        "parent": "P-1", "plan": "enterprise", "exp": srv._now() - 3600,
        "order_id": "O-OLD", "at": "2026-01-01 00:00:00"}})
    r = srv.sub_bind(srv.BindReq(invite_code=_invite(srv), machine_code="M-SUB"))
    assert r["ok"] and r["license_code"]
    devices = json.loads(d.read_text(encoding="utf-8"))["devices"]
    assert devices["M-SUB"]["order_id"] == "O-P"


def test_cloud_sub_bind_rejects_live_other_parent(tmp_path, monkeypatch):
    """本机仍在效期内的其他主设备授权不允许被直接覆盖。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    _seed_devices(tmp_path, srv, {"M-SUB": {
        "parent": "P-OTHER", "plan": "enterprise", "exp": srv._now() + 86400,
        "order_id": "O-X", "at": "2026-01-01 00:00:00"}})
    with pytest.raises(Exception) as exc:
        srv.sub_bind(srv.BindReq(invite_code=_invite(srv), machine_code="M-SUB"))
    assert "其他设备" in str(getattr(exc.value, "detail", exc.value))


def test_cloud_status_revokes_refunded_orders(tmp_path, monkeypatch):
    """订单已退款时同步直接判定授权失效，不必等客服手动拉黑。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-REFUND": {"plan": "enterprise", "status": "refunded",
                      "machine_code": "M-1", "lifetime": True, "amount": 49900},
    })
    r = srv.status(srv.StatusReq(machine_code="M-1", nonce="n1"))
    assert r["ok"] and r["blacklisted"] is True
    assert "退款" in r["reason"]


def test_cloud_status_keeps_user_with_another_valid_order(tmp_path, monkeypatch):
    """只退掉重复/错误订单但仍有有效订单的客户，不能被误封。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-OK": {"plan": "basic", "status": "used", "machine_code": "M-1",
                  "lifetime": True, "amount": 19900},
        "FP-REFUND": {"plan": "enterprise", "status": "refunded",
                      "machine_code": "M-1", "lifetime": True, "amount": 49900},
    })
    r = srv.status(srv.StatusReq(machine_code="M-1", nonce="n1"))
    assert r["blacklisted"] is False


def test_cloud_status_revokes_sub_when_parent_refunded(tmp_path, monkeypatch):
    """主设备订单全部退款后，子设备同步同样失效。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-P": {"plan": "enterprise", "status": "refunded",
                 "machine_code": "P-1", "lifetime": True, "amount": 49900},
    })
    _seed_devices(tmp_path, srv, {"M-SUB": {
        "parent": "P-1", "plan": "enterprise", "exp": srv._now() + 86400}})
    r = srv.status(srv.StatusReq(machine_code="M-SUB", nonce="n1"))
    assert r["blacklisted"] is True and "主设备" in r["reason"]


def test_cloud_admin_api_disabled_without_token(tmp_path, monkeypatch):
    """未配置管理员令牌时管理接口一律拒绝，杜绝公开默认令牌被白嫖。"""
    monkeypatch.setenv("CLOUD_ADMIN_TOKEN", "")
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    with pytest.raises(Exception) as exc:
        srv.unlock_code(srv.UnlockReq(machine_code="M-1"),
                        x_admin_token="fapiao-admin-2026")
    assert getattr(exc.value, "status_code", None) == 503


def test_cloud_admin_api_rejects_default_token(tmp_path, monkeypatch):
    """即使配置了强令牌，旧的公开默认令牌也必须失效。"""
    monkeypatch.setenv("CLOUD_ADMIN_TOKEN", "strong-token-for-test")
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    with pytest.raises(Exception) as exc:
        srv.set_blacklist(srv.BlacklistReq(machine_code="M-1"),
                          x_admin_token="fapiao-admin-2026")
    assert getattr(exc.value, "status_code", None) == 401
    assert srv.set_blacklist(srv.BlacklistReq(machine_code="M-1"),
                             x_admin_token="strong-token-for-test")["ok"]


def test_cloud_reconcile_issues_for_stale_paid_order(tmp_path, monkeypatch):
    """对账兜底：pending 超时订单主动查单为已支付后静默补发授权码。"""
    old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 1200))
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP1": {"plan": "enterprise", "days": 365, "status": "pending",
                "machine_code": "M-1", "amount": 49900, "created_at": old},
    })
    monkeypatch.setattr(srv, "_query_gateway", lambda oid: {
        "status": "OD", "total_fee": "499.00", "transaction_id": "T9"})
    assert srv._reconcile_pending() == 1
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert orders["FP1"]["status"] == "paid" and orders["FP1"]["license_key"]


def test_cloud_reconcile_skips_fresh_and_unpaid(tmp_path, monkeypatch):
    """未超时的 pending 与仍未支付的订单都不应被补发。"""
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    srv = _cloud_srv(tmp_path, monkeypatch, {
        "FP-NEW": {"plan": "personal", "status": "pending", "amount": 1,
                   "created_at": now_s},
        "FP-OLD": {"plan": "personal", "status": "pending", "amount": 1,
                   "created_at": time.strftime("%Y-%m-%d %H:%M:%S",
                                               time.localtime(time.time() - 1200))},
    })
    monkeypatch.setattr(srv, "_query_gateway",
                        lambda oid: {"status": "WP", "total_fee": "0.01"})
    assert srv._reconcile_pending() == 0
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert all(o["status"] == "pending" for o in orders.values())


def test_cloud_create_reuses_pending_qr(tmp_path, monkeypatch):
    """同一机器同套餐重复下单：复用旧二维码，不重复请求网关（防刷单）。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    calls = []

    def fake_post(url, data):
        calls.append(url)
        return {"errcode": 0, "url_qrcode": "https://qr/1.png", "url": "https://pay/1"}

    monkeypatch.setattr(srv, "_http_post_form", fake_post)
    first = srv.payment_create(srv.PayCreateReq(plan_type="personal", machine_code="M-1"))
    second = srv.payment_create(srv.PayCreateReq(plan_type="personal", machine_code="M-1"))
    assert first["trade_order_id"] == second["trade_order_id"]
    assert second["reused"] is True and len(calls) == 1
    assert first["amount_fen"] == 9900 and first["amount"] == 99.0

    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    order = orders[first["trade_order_id"]]
    assert order["status"] == "pending" and order["amount"] == 9900
    assert order["url_qrcode"] == "https://qr/1.png"


def test_cloud_create_rolls_back_placeholder_on_gateway_error(tmp_path, monkeypatch):
    """网关下单失败必须清掉占位单，不能留下永远 pending 的僵尸订单。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})

    def boom(url, data):
        raise RuntimeError("网关不可用")

    monkeypatch.setattr(srv, "_http_post_form", boom)
    with pytest.raises(Exception):
        srv.payment_create(srv.PayCreateReq(plan_type="enterprise", machine_code="M-2"))
    orders = json.loads((tmp_path / "cloud" / "orders.json").read_text(encoding="utf-8"))["orders"]
    assert orders == {}


def test_cloud_create_requires_appsecret(tmp_path, monkeypatch):
    """未配置商户密钥时必须显式报错，而不是用空密钥静默签名。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    monkeypatch.setattr(srv, "XUNHUPAY_APPSECRET", "")
    monkeypatch.setattr(srv, "_http_post_form",
                        lambda url, data: {"errcode": 0, "url_qrcode": "https://qr/x"})
    with pytest.raises(Exception) as exc:
        srv.payment_create(srv.PayCreateReq(plan_type="personal", machine_code="M-3"))
    assert "XUNHUPAY_APPSECRET" in str(exc.value)


def test_cloud_query_uses_out_trade_order(tmp_path, monkeypatch):
    """查单必须用 out_trade_order 字段，否则虎皮椒返回 Invalid open_order_id。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    seen = {}

    def fake_post(url, data):
        seen.update(data)
        return {"errcode": 0, "data": {"status": "WP"}}

    monkeypatch.setattr(srv, "_http_post_form", fake_post)
    info = srv._query_gateway("FP20260101ABCD")
    assert seen["out_trade_order"] == "FP20260101ABCD"
    assert "trade_order_id" not in seen
    assert info["status"] == "WP"


# ---------------------------------------------------------------- 免费额度云端锁（防无限白嫖）
def test_cloud_status_records_trial_locked(tmp_path, monkeypatch):
    """客户端第一次向云端发请求就自动锁住该机器的免费额度状态。"""
    srv = _cloud_srv(tmp_path, monkeypatch, {})
    # 第一次请求 → 云端自动记录
    r1 = srv.status(srv.StatusReq(machine_code="M-TRIAL-1", nonce="n1"))
    assert r1["trial_locked"] is True
    assert r1["trial_first_seen"] > 0
    # 第二次请求 → 同一个机器码仍返回 locked=True（幂等）
    r2 = srv.status(srv.StatusReq(machine_code="M-TRIAL-1", nonce="n2"))
    assert r2["trial_locked"] is True
    assert r2["trial_first_seen"] == r1["trial_first_seen"]  # first_seen 不变
    # trials.json 真实落盘
    trials_path = tmp_path / "cloud" / "trials.json"
    assert trials_path.exists()
    data = json.loads(trials_path.read_text(encoding="utf-8"))["trials"]
    assert "M-TRIAL-1" in data and data["M-TRIAL-1"]["locked"] is True


def test_client_consume_requires_first_cloud_lock(env, monkeypatch):
    """客户端首次消耗额度前必须先同步云端；离线时只允许 OFFLINE_TRIAL_MAX 张。"""
    lic = env["lic"]
    from app.infra import machine as machine_mod

    # 模拟离线：sync_license 抛 CloudError
    def offline():
        raise lic.CloudError("网络不可用")
    monkeypatch.setattr(lic, "sync_license", offline)

    max_offline = lic.OFFLINE_TRIAL_MAX  # 当前默认 10 张
    # 前 max_offline 张都能正常消耗
    for _ in range(max_offline):
        lic.consume_invoice_quota(1)
    assert lic.quota_status()["used"] == max_offline

    # 第 max_offline+1 张应该触发离线硬上限
    with pytest.raises(lic.QuotaExceeded) as exc:
        lic.consume_invoice_quota(1)
    assert "离线" in str(exc.value) or "联网" in str(exc.value)

    # 当云端锁住后（guard 写 trial_locked），即使离线也能继续用（因为已锁过）
    guard = machine_mod.load_guard()
    guard["trial_locked"] = True
    machine_mod.save_guard(guard)
    lic.consume_invoice_quota(3)   # 此时已经锁过了，走正常 50 张上限
    assert lic.quota_status()["used"] == max_offline + 3
    # 继续正常判定上限（不是硬上限）
    remaining_total = 50 - (max_offline + 3)
    with pytest.raises(lic.QuotaExceeded):
        lic.consume_invoice_quota(remaining_total + 1)  # 多 1 张应该超 50


def test_client_sync_writes_trial_locked(env, monkeypatch):
    """sync_license 收到云端 trial_locked=true 后必须写入本地 guard。"""
    lic = env["lic"]
    from app.infra import machine as machine_mod
    # 模拟云端返回 trial_locked
    monkeypatch.setattr(lic, "_post",
                        lambda path, body: {
                            "ok": True, "blacklisted": False,
                            "server_time": int(time.time()), "nonce": body.get("nonce", ""),
                            "time_sig": "x", "trial_locked": True})
    # 绕过签名校验（测试里不验证）
    monkeypatch.setattr(lic, "_verify_server_time", lambda resp, nonce: int(time.time()))

    lic.sync_license()
    guard = machine_mod.load_guard()
    assert guard.get("trial_locked") is True


# ---------------------------------------------------------------- 本地支付落地
def test_payment_check_writes_license_before_success(env, monkeypatch):
    """查单成功必须先落库，再返回 paid（防丢码）。"""
    lic = env["lic"]
    monkeypatch.setattr(lic, "_post", lambda path, body: {
        "ok": True, "status": "paid", "license_key": _license(env),
        "trade_order_id": "T1"})
    r = lic.payment_check("T1")
    assert r["status"] == "paid"
    assert lic.current()["plan"] == "enterprise"


def test_recover_license_saves_to_db(env, monkeypatch):
    """自助找回同样要验签并写入数据库后才算成功。"""
    lic = env["lic"]
    monkeypatch.setattr(lic, "_post", lambda path, body: {
        "ok": True, "license_key": _license(env), "trade_order_id": "FP1",
        "plan": "enterprise"})
    r = lic.recover_license("A1B2C3")
    assert r["status"] == "paid" and r["trade_order_id"] == "FP1"
    assert lic.current()["plan"] == "enterprise"


def test_recover_license_rejects_short_suffix(env):
    with pytest.raises(env["lic"].CloudError):
        env["lic"].recover_license("ABC")


# ---------------------------------------------------------------- 主/子设备身份
class TestDeviceRole:
    """子设备身份必须持久化：授权码被云端清除后仍要能整机锁定业务数据。"""

    def test_sub_role_persists_after_license_cleared(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="enterprise", role="sub"))
        assert lic.device_role() == "sub"
        lic.clear_license()
        assert lic.device_role() == "sub"      # 拉黑清码后仍记得自己是子设备
        lic.clear_paid_history()               # 管理员主动注销 → 回到主设备
        assert lic.device_role() == "master"

    def test_master_role_default(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, role="master"))
        assert lic.device_role() == "master"


# ---------------------------------------------------------------- 企业邀请码 / 子设备绑定
class TestInviteCodeAndSubBind:
    """多设备协同：主设备发邀请码、子设备凭邀请码绑定（云端交互用桩函数覆盖）。"""

    def test_invite_requires_enterprise(self, env):
        lic = env["lic"]
        with pytest.raises(lic.LicenseError) as exc:
            lic.invite_code()
        assert "企业版" in str(exc.value)

    def test_invite_returns_master_code(self, env):
        lic = env["lic"]
        code = _license(env, plan="enterprise", role="master")
        lic.apply_license_code(code)
        assert lic.invite_code() == code      # 邀请码即本机授权码原文，供子设备绑定

    def test_sub_device_cannot_issue_invite(self, env):
        lic = env["lic"]
        lic.apply_license_code(_license(env, plan="enterprise", role="sub"),
                               allow_core_match=True)
        with pytest.raises(lic.LicenseError) as exc:
            lic.invite_code()
        assert "子设备" in str(exc.value)

    def test_bind_rejects_empty_code(self, env):
        with pytest.raises(env["lic"].CloudError) as exc:
            env["lic"].bind_sub_device("")
        assert "邀请码" in str(exc.value)

    def test_bind_reports_cloud_rejection(self, env, monkeypatch):
        lic = env["lic"]
        monkeypatch.setattr(lic, "_post", lambda path, body: {
            "ok": False, "message": "邀请码无效或已过期"})
        with pytest.raises(lic.CloudError) as exc:
            lic.bind_sub_device("INVALID-CODE")
        assert "邀请码无效" in str(exc.value)

    def test_bind_success_applies_sub_license(self, env, monkeypatch):
        lic = env["lic"]
        sub_code = _license(env, plan="enterprise", role="sub")
        monkeypatch.setattr(lic, "_post", lambda path, body: {
            "ok": True, "license_code": sub_code})
        lic.bind_sub_device("MASTER-CODE")
        assert lic.device_role() == "sub"
        assert lic.current()["plan"] == "enterprise"

