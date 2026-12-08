"""已知缺陷回归（v2 验收发现，现均已修复）。

原为 ``xfail`` 缺陷证据，修复后转为普通回归用例，防止缺陷复现。
编号与《BUG_REPORT_v2.md》一致；末尾附修复引入的边界用例。
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from tests import matrix_support as sup
from tests import v2_support as v2


@pytest.fixture()
def env(tmp_path, monkeypatch):
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "db_synchronous", "OFF")
    monkeypatch.setattr(settings, "dev_mode", True)
    sup.init_and_seed_admin()
    yield tmp_path
    from app.repository import db
    try:
        db.dispose()
    except Exception:
        pass
    sup.reset_caches()


@pytest.fixture()
def client(env):
    from app.main import create_app
    c = TestClient(create_app(), raise_server_exceptions=False)
    assert sup.login(c).json()["ok"] is True
    return c


# =====================================================================
# BUG-01：不存在的盘符让附件迁移陷入死循环（后台线程 100% CPU 永不返回）
# =====================================================================
def test_bug01_nonexistent_drive_migration_returns(env):
    root = Path(__file__).resolve().parent.parent
    code = textwrap.dedent(f"""
        import os, sys, tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp(prefix="mig_"))
        os.environ["FAPIAO_DATA_DIR"] = str(tmp)
        sys.path.insert(0, {str(root)!r})
        from app.config import settings
        settings.dev_mode = True
        from app.repository.db import init_schema
        init_schema()
        from app.service import backup_service
        r = backup_service.migrate_upload_dir(r"Z:\\dsh_no_such_drive\\uploads")
        print("RESULT", r.get("ok"), r.get("message"))
    """)
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, timeout=8)
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "RESULT" in proc.stdout


# =====================================================================
# BUG-02：sync_reimburse 非数字 -> 未捕获 ValueError -> 500
# =====================================================================
def test_bug02_invalid_sync_flag_not_500(client):
    iid = v2.create_invoice(client, "BUG02", "10.00")["invoice_id"]
    r = client.post(f"/api/invoices/{iid}/category",
                    data={"category": "差旅费", "sync_reimburse": "abc"})
    assert r.status_code < 500, f"{r.status_code} {r.text[:200]}"
    assert r.json().get("data", {}).get("ok") is False


# =====================================================================
# BUG-03：超大整数 id -> SQLite OverflowError -> 500（多处入口）
# =====================================================================
BIG = str(10 ** 30)


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/invoices/{id}"),
    ("GET", "/api/invoices/{id}/file"),
    ("POST", "/api/invoices/{id}/delete"),
    ("POST", "/api/match/{id}/confirm"),
    ("DELETE", "/api/team/users/{id}"),
    ("POST", "/api/companies/{id}/delete"),
    ("POST", "/api/rules/{id}/toggle"),
])
def test_bug03_huge_path_id_not_500(client, method, path):
    url = path.format(id=BIG)
    r = client.request(method, url)
    assert r.status_code < 500, f"{method} {url} -> {r.status_code}"


def test_bug03_huge_id_batch_delete_not_500(client):
    r = client.post("/api/invoices/batch-delete", data={"ids": f"1,{BIG}"})
    assert r.status_code < 500, r.text[:200]


def test_bug03_huge_page_not_500(client):
    for url in ("/api/audit?page=" + BIG, "/api/recycle-bin?page=" + BIG):
        r = client.get(url)
        assert r.status_code < 500, f"{url} -> {r.status_code}"


# =====================================================================
# BUG-04：NaN 金额 -> decimal.InvalidOperation -> 500
# =====================================================================
def test_bug04_nan_total_manual_not_500(client):
    r = client.post("/api/invoices/manual", data={
        "invoice_no": "BUG04", "invoice_date": sup.today_str(),
        "total_amount": "NaN"})
    assert r.status_code < 500, r.text[:200]
    assert r.json()["data"]["ok"] is False


def test_bug04_nan_fix_abnormal_not_500(client):
    iid = sup.seed_raw_invoice("BUG04-FIX", status="ABNORMAL")
    r = client.post(f"/api/invoices/{iid}/fix", data={
        "payload": '{"total_amount":"NaN","amount":"NaN","tax_amount":"0"}'})
    assert r.status_code < 500, r.text[:200]


# =====================================================================
# BUG-05：报销单金额 NaN 被当作合法值入库（金额列写入字符串 "NaN"）
# =====================================================================
def test_bug05_reimburse_nan_rejected(client):
    r = v2.create_reimburse(client, "BX-BUG05", "NaN")
    assert r.get("ok") is False, r
    assert sup.count_rows("reimburse", "reimburse_no='BX-BUG05'") == 0


# =====================================================================
# BUG-06：模板缺少金额锚点 -> TemplateError 未捕获 -> 500
# =====================================================================
def test_bug06_template_missing_anchor_not_500(client):
    r = client.post("/api/reimburses/templates", data={
        "name": "缺少金额", "fields_config": '{"fields":[{"excel_header":"提交人",'
                                            '"system_key":"submitter"}]}'})
    assert r.status_code < 500, r.text[:200]
    body = r.json()
    assert body.get("ok") is False or body.get("data", {}).get("ok") is False


# =====================================================================
# BUG-07：重复税号公司抬头 -> 唯一索引 IntegrityError -> 500
# =====================================================================
def test_bug07_duplicate_company_tax_no_not_500(client):
    tax = "91310000DUPLICATE01"
    assert client.post("/api/companies",
                       data={"name": "甲", "tax_no": tax}).status_code == 200
    r = client.post("/api/companies", data={"name": "乙", "tax_no": tax.lower()})
    assert r.status_code < 500, r.text[:200]
    assert r.json()["data"]["ok"] is False


# =====================================================================
# BUG-08：上传文件名为空/异常时不应 500（当前行为基线，修复后保持）
# =====================================================================
def test_bug08_empty_filename_handled(client):
    r = client.post("/api/invoices/upload",
                    files=[("files", ("", b"<x/>", "text/xml"))])
    assert r.status_code < 500


# =====================================================================
# 修复引入的边界回归（BUG_REPORT §3 重点复核项）
# =====================================================================
class TestFixBoundaries:
    """覆盖修复涉及的新分支：非有限金额、64 位边界、非法标志位、异常模板。"""

    @pytest.mark.parametrize("raw", [
        "NaN", "nan", "Infinity", "-Infinity", "inf", "-inf",
        "sNaN", "1e309", "-1e309", "1" * 400,
    ])
    def test_to_decimal_rejects_non_finite_or_huge(self, raw):
        from app.domain.normalize import to_decimal
        assert to_decimal(raw) is None, f"{raw!r} 不应被视为合法金额"

    @pytest.mark.parametrize("raw,expected", [
        ("1,234.565", "1234.57"),
        ("¥100.00", "100.00"),
        ("￥ 88", "88.00"),
        (0, "0.00"),
        ("-12.344", "-12.34"),
        (12.345, "12.35"),
    ])
    def test_to_decimal_keeps_valid_values(self, raw, expected):
        from decimal import Decimal
        from app.domain.normalize import to_decimal
        assert to_decimal(raw) == Decimal(expected)

    def test_validator_survives_none_amount(self):
        """NaN 经 to_decimal 变成 None 后，校验器只报缺失，不得抛 InvalidOperation。"""
        from app.domain.dto import InvoiceDTO
        from app.domain.normalize import to_decimal
        from app.domain.validator import InvoiceValidator
        dto = InvoiceDTO(invoice_no="N1", invoice_date=sup.today_str(),
                         amount=None, tax_amount=to_decimal("0"),
                         total_amount=to_decimal("NaN"))
        codes = {i.code for i in InvoiceValidator().validate(dto)}
        assert "MISSING_FIELD" in codes

    def test_bug03_int63_boundary(self, client):
        """2^63-1 是 SQLite 可存的最大整数（允许），2^63 必须被拒绝为 400。"""
        ok_max = client.get(f"/api/invoices/{2 ** 63 - 1}")
        assert ok_max.status_code < 500
        over = client.get(f"/api/invoices/{2 ** 63}")
        assert over.status_code == 400
        assert over.json()["code"] == "PARAM_OUT_OF_RANGE"

    def test_bug01_missing_drive_returns_business_error(self, env):
        from app.service import backup_service
        r = backup_service.migrate_upload_dir(r"Z:\dsh_no_such_drive\uploads")
        assert r["ok"] is False
        assert "不存在" in r["message"]

    def test_bug01_existing_drive_nested_path_still_migrates(self, env, tmp_path):
        """盘符存在时，迁移到「尚未创建的多级目录」必须照常成功（不能误伤正常迁移）。"""
        from app.service import backup_service
        target = tmp_path / "newstore" / "deep"
        r = backup_service.migrate_upload_dir(str(target))
        assert r["ok"] is True, r
        assert target.exists()

    def test_bug02_sync_flag_valid_values(self, client):
        iid = v2.create_invoice(client, "BUG02-OK", "10.00")["invoice_id"]
        for flag in ("", "0", "1"):
            r = client.post(f"/api/invoices/{iid}/category",
                            data={"category": "差旅费", "sync_reimburse": flag})
            assert r.status_code < 500
            assert r.json()["data"]["ok"] is not False or r.json()["data"].get("need_confirm")

    def test_bug02_invalid_sync_flag_message(self, client):
        iid = v2.create_invoice(client, "BUG02-MSG", "10.00")["invoice_id"]
        r = client.post(f"/api/invoices/{iid}/category",
                        data={"category": "差旅费", "sync_reimburse": "2"})
        body = r.json()["data"]
        assert body["ok"] is False
        assert "0 或 1" in body["message"]

    def test_bug06_template_update_and_copy_not_500(self, client):
        good = client.post("/api/reimburses/templates", data={
            "name": "边界模板",
            "fields_config": '{"fields":[{"excel_header":"金额","system_key":"amount"},'
                             '{"excel_header":"提交人","system_key":"submitter"}]}'})
        assert good.status_code < 500
        assert good.json()["data"]["ok"] is not False
        tid = good.json()["data"].get("id") or good.json()["data"].get("template_id")
        assert tid

        bad = client.put(f"/api/reimburses/templates/{tid}", data={
            "fields_config": '{"fields":[{"excel_header":"提交人",'
                             '"system_key":"submitter"}]}'})
        assert bad.status_code < 500
        bad_body = bad.json()
        assert bad_body.get("ok") is False or bad_body.get("data", {}).get("ok") is False

        cp = client.post(f"/api/reimburses/templates/{tid}/copy",
                         data={"new_name": ""})
        assert cp.status_code < 500

    def test_bug07_duplicate_tax_no_case_insensitive(self, client):
        tax = "91310000dupcase01"
        assert client.post("/api/companies",
                           data={"name": "丙", "tax_no": tax}).status_code == 200
        r = client.post("/api/companies",
                        data={"name": "丁", "tax_no": tax.upper()})
        assert r.status_code < 500
        assert r.json()["data"]["ok"] is False
