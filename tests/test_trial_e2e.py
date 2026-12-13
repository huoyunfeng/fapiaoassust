"""免费体验版商业闭环 E2E（隔离 tmp_path，不接触真实数据库/注册表）。

覆盖用户设定的三条验收：
1. 免费版导入 50 张发票 + 1 份报销单后，匹配接口仍然可用（200）；
2. 第 51 张发票导入 → 403 TRIAL_EXPIRED；
3. 清空数据库 + 重启系统 → 依然判定体验已用尽（物理防重置）。

实现方式与原有权重测试一致：uvicorn（lifespan=off）起真实 ASGI 应用，
再用标准库 urllib 发请求，不额外引入测试依赖。
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import uvicorn

from app.config import settings
from app.infra import machine as machine_mod
from tests import matrix_support as sup


# ---------------------------------------------------------------- 夹具
@pytest.fixture()
def env(tmp_path, monkeypatch):
    """免费体验版环境：临时库 + 临时隐藏登记簿 + 模拟「已联网锁定」。"""
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "dev_mode", False)
    sup.init_and_seed_admin()
    # 模拟首次消耗前已成功联网锁（避免测试里真的请求云端）
    machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
    yield tmp_path
    sup.reset_caches()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """最小 HTTP 客户端（cookiejar 保持登录态，保留 302 现场）。"""

    def __init__(self, base):
        self.base = base
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())

    def request(self, path, method="GET", body=None, headers=None):
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers=headers or {})
        try:
            with self.opener.open(req, timeout=60) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read().decode("utf-8", "ignore")

    def post_form(self, path, fields):
        body = urllib.parse.urlencode(fields or {}).encode()
        return self.request(path, "POST", body,
                            {"Content-Type": "application/x-www-form-urlencoded"})

    def post_json(self, path, payload=None):
        return self.request(path, "POST",
                            json.dumps(payload or {}).encode(),
                            {"Content-Type": "application/json"})

    def login(self, username=sup.ADMIN_USER, password=sup.ADMIN_PWD):
        status, _h, text = self.post_json(
            "/api/auth/login", {"username": username, "password": password})
        assert status == 200 and json.loads(text).get("ok"), text
        return self


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Server:
    """真实 ASGI 服务（lifespan=off，不触发 OCR 预热与后台线程）。"""

    def __init__(self):
        from app.main import create_app

        self.port = _free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(), host="127.0.0.1", port=self.port, lifespan="off",
            log_level="error", access_log=False))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        c = Client(f"http://127.0.0.1:{self.port}")
        for _ in range(100):
            try:
                if c.request("/health")[0] == 200:
                    break
            except Exception:
                pass
            time.sleep(0.1)
        else:  # pragma: no cover
            self.stop()
            raise RuntimeError("测试服务启动失败")
        c.login()
        return c

    def __exit__(self, *exc):
        self.stop()
        return False

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


def _manual_invoice(client, no):
    return client.post_form("/api/invoices/manual", {
        "invoice_no": no, "invoice_code": "", "invoice_date": sup.today_str(),
        "buyer_name": "北京示例科技有限公司",
        "buyer_tax_no": "91110108MA01AAAA1A",
        "seller_name": "测试供应商", "seller_tax_no": "91310000MA01BBBB2B",
        "amount": "10.00", "tax_amount": "1.30", "total_amount": "11.30",
        "tax_rate": "13", "item_summary": "办公用品",
    })


def _consume_full_trial(client):
    """走真实接口导入 50 张发票 + 1 份报销单。"""
    total = int(settings.trial_invoice_quota)
    for i in range(total):
        status, _h, text = _manual_invoice(client, f"TRIAL-{i:03d}")
        assert status == 200, text
        assert json.loads(text).get("ok", True), text
    status, _h, text = client.post_form("/api/reimburses/manual", {
        "reimburse_no": "BX-TRIAL-0001", "submitter": "张三",
        "reimburse_date": sup.today_str(), "period_start": sup.today_str(),
        "period_end": sup.today_str(), "expense_type": "差旅费",
        "amount": "10.00",
    })
    assert status == 200, text
    from app.service import license_service
    return license_service.quota_status()


# ---------------------------------------------------------------- 验收 1 + 2
def test_free_trial_full_feature_then_expired(env):
    """50 张 + 1 份报销单后匹配仍可用；第 51 张起返回 TRIAL_EXPIRED。"""
    with _Server() as client:
        quota = _consume_full_trial(client)
        assert quota["used"] == int(settings.trial_invoice_quota)
        assert quota["reimburse_used"] == 1
        assert quota["expired"] is False

        # ① 额度未超限：高级功能（匹配）必须放行
        status, _h, text = client.request("/api/match/run", "POST", b"{}",
                                          {"Content-Type": "application/json"})
        assert status == 200, text

        # ② 第 51 张：403 TRIAL_EXPIRED
        status, _h, text = _manual_invoice(client, "TRIAL-OVER")
        assert status == 403, text
        body = json.loads(text)
        assert body["code"] == "TRIAL_EXPIRED"
        assert body["limit"] == int(settings.trial_invoice_quota)
        assert isinstance(body["risks"], int)

        # ③ 体验用尽后：匹配等高级接口一并拦截
        status, _h, text = client.request("/api/match/run", "POST", b"{}",
                                          {"Content-Type": "application/json"})
        assert status == 403, text
        assert json.loads(text)["code"] == "TRIAL_EXPIRED"

        # ④ 报销单也拿不到第 2 份
        status, _h, text = client.post_form("/api/reimburses/manual", {
            "amount": "10.00", "submitter": "李四",
            "reimburse_date": sup.today_str()})
        assert status == 403, text
        assert json.loads(text)["code"] == "TRIAL_EXPIRED"


# ---------------------------------------------------------------- 验收 3
def test_trial_expired_survives_db_wipe_and_restart(env):
    """清空数据库 + 重启：隐藏登记簿里的硬标记仍然生效（物理防重置）。"""
    from app.repository import db
    from app.service import license_service

    with _Server() as client:
        _consume_full_trial(client)
        status, _h, text = _manual_invoice(client, "TRIAL-OVER")
        assert status == 403 and json.loads(text)["code"] == "TRIAL_EXPIRED"
        assert license_service.trial_expired() is True

    # ---- 模拟客户删库重装：释放连接 + 删除数据库文件 + 重新建库 ----
    db.dispose()
    for suffix in ("", "-wal", "-shm"):
        path = env / f"t.db{suffix}"
        if path.exists():
            path.unlink()
    assert not (env / "t.db").exists()
    # 隐藏登记簿（LOCALAPPDATA 级目录）不在数据库里，必须仍然存在
    assert (env / "hidden" / "guard.json").exists()

    sup.reset_caches()
    sup.init_and_seed_admin()          # 新数据库 = 全新账号，额度标记不在库里

    with _Server() as fresh:           # 新 app 实例 = 重启
        status, _h, text = _manual_invoice(fresh, "AFTER-RESET")
        assert status == 403, text
        assert json.loads(text)["code"] == "TRIAL_EXPIRED"
        assert license_service.trial_expired() is True
