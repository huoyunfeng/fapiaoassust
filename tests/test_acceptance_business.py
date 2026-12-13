"""商业化新规 + 原有核心功能 全链路验收（完全隔离，可重复执行）。

第一部分：新商业化逻辑
  1. 体验期内 智能匹配 / 差异报告 / 数据导出 全部放行（不得 403）
  2. 第 51 张 → 403 TRIAL_EXPIRED；清库 + 重启后依然拦截（物理防刷）
  3. 团队管理 / 交接包 等企业版能力依旧拦截（不可越权）

第二部分：原有核心功能回归
  1. PDF / XML / JPG(模拟 OCR) 字段提取 + MD5 / 发票号去重
  2. 一单多票组合 [30+70] → SUSPICIOUS 不静默通过；并发抢票只允许一笔成功
  3. 主从账目联动：改发票分类只打差异标签、不覆盖总账；以报销单为准强制覆盖
  4. 备份 → 新增数据 → 恢复 = 精确回滚
"""
import os
import sys
import threading
import types
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app.config import settings
from app.infra import machine as machine_mod
from tests import matrix_support as sup
from tests.test_trial_e2e import _Server, _consume_full_trial, _manual_invoice

JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """隔离环境：临时库/附件/日志 + 临时隐藏登记簿（模拟已联网锁定）。"""
    sup.reset_caches()
    sup.configure(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "dev_mode", False)
    sup.init_and_seed_admin()
    machine_mod.save_guard({"trial_used": 0, "trial_locked": True})
    yield tmp_path
    sup.reset_caches()


# =====================================================================
# 第一部分：新商业化逻辑
# =====================================================================
def test_part1_features_unlocked_during_trial(env):
    """50 张 + 1 份报销单之后，三大高级功能仍然可用（不得因 free 被拦）。"""
    with _Server() as client:
        quota = _consume_full_trial(client)
        assert quota["used"] == int(settings.trial_invoice_quota)
        assert quota["expired"] is False

        # 智能匹配
        status, _h, text = client.request("/api/match/run", "POST", b"{}", JSON_HEADERS)
        assert status == 200, text

        # 差异报告（数据包 + Excel 导出）
        status, _h, text = client.request("/api/report/data")
        assert status == 200, text
        status, _h, text = client.request("/api/report/export")
        assert status == 200, text[:200]

        # 数据导出
        status, _h, text = client.request("/api/invoices/export")
        assert status == 200, text[:200]

        # 智能风控 + 自定义费用字典写操作
        status, _h, text = client.request("/api/rules", "POST", b"{}", JSON_HEADERS)
        assert not (status == 403 and "UPGRADE_REQUIRED" in text), text
        status, _h, text = client.request("/api/categories", "POST", b"{}", JSON_HEADERS)
        assert not (status == 403 and "UPGRADE_REQUIRED" in text), text


def test_part1_quota_exhausted_and_survives_db_wipe(env):
    """第 51 张 → TRIAL_EXPIRED；清库重启后依然拦截。"""
    from app.repository import db
    from app.service import license_service

    with _Server() as client:
        _consume_full_trial(client)
        status, _h, text = _manual_invoice(client, "OVER-001")
        assert status == 403, text
        assert client_json(text)["code"] == "TRIAL_EXPIRED"
        # 体验终结后高级接口同步锁死
        status, _h, text = client.request("/api/match/run", "POST", b"{}", JSON_HEADERS)
        assert status == 403 and client_json(text)["code"] == "TRIAL_EXPIRED"
        assert license_service.trial_expired() is True

    # 清空数据库（模拟客户删库）后重启：隐藏登记簿标记仍生效
    db.dispose()
    for suffix in ("", "-wal", "-shm"):
        p = env / f"t.db{suffix}"
        if p.exists():
            p.unlink()
    assert (env / "hidden" / "guard.json").exists()
    sup.reset_caches()
    sup.init_and_seed_admin()

    with _Server() as fresh:
        status, _h, text = _manual_invoice(fresh, "AFTER-WIPE")
        assert status == 403, text
        assert client_json(text)["code"] == "TRIAL_EXPIRED"


def test_part1_enterprise_features_still_blocked(env):
    """团队管理 / 交接包属于企业版，免费体验期内也不得越权。"""
    with _Server() as client:
        for path in ("/api/team/users", "/api/audit?page=1", "/api/handover/export"):
            status, _h, text = client.request(path)
            assert status == 403, (path, status, text[:200])
            assert client_json(text)["code"] == "UPGRADE_REQUIRED", (path, text[:200])


def client_json(text: str) -> dict:
    import json
    try:
        return json.loads(text or "{}")
    except Exception:
        return {}


# =====================================================================
# 第二部分：原有核心功能回归
# =====================================================================
# ---------------------------------------------------------------- 解析 / 去重
def _xml_invoice(no, total, amount=None, tax=None, date="2026-09-01"):
    amt = total if amount is None else amount
    tx = "0.00" if tax is None else tax
    return (f"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice><Header><InvoiceNo>{no}</InvoiceNo><InvoiceCode></InvoiceCode>
<InvoiceDate>{date}</InvoiceDate></Header>
<Buyer><BuyerName>北京示例科技有限公司</BuyerName><BuyerTaxID>91110108MA01AAAA1A</BuyerTaxID></Buyer>
<Seller><SellerName>测试供应商</SellerName><SellerTaxID>91310000MA01BBBB2B</SellerTaxID></Seller>
<Items><Item><ItemName>*办公用品*打印纸</ItemName><Amount>{amt}</Amount><TaxRate>13%</TaxRate>
<TaxAmount>{tx}</TaxAmount></Item></Items>
<Settlement><TotalTaxInclAmount>{total}</TotalTaxInclAmount></Settlement></Invoice>""").encode()


# PDF 文本层 / OCR 共用同一套字段抽取规则，这里只替换"文本来源"，抽取逻辑真实执行
INVOICE_TEXT = (
    "电子发票（普通发票）\n"
    "发票号码：24312000000123456789\n"
    "开票日期：2026年09月01日\n"
    "名称：北京示例科技有限公司\n"
    "统一社会信用代码/纳税人识别号：91110108MA01AAAA1A\n"
    "名称：测试供应商\n"
    "统一社会信用代码/纳税人识别号：91310000MA01BBBB2B\n"
    "*办公用品*打印纸 1 100.00 13.00\n"
    "合计 ¥100.00 ¥13.00\n"
    "价税合计（大写）壹佰壹拾叁圆整 （小写）￥113.00\n"
)


def _install_fake_pdfplumber(monkeypatch):
    """注入假 pdfplumber：只提供文本层，字段识别仍走真实 extract_fields_from_text。"""
    class _Page:
        def extract_text(self):
            return INVOICE_TEXT

    class _Pdf:
        pages = [_Page() for _ in range(3)]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    mod = types.ModuleType("pdfplumber")
    mod.open = lambda *_a, **_k: _Pdf()
    monkeypatch.setitem(sys.modules, "pdfplumber", mod)


def test_part2_parse_formats_and_dedup(env, monkeypatch):
    """XML / PDF / JPG(模拟 OCR) 均能提取票号与金额；MD5 与发票号去重生效。"""
    from app.domain import parsers as parsers_mod
    from app.service import invoice_service

    # ① XML：真实解析
    r = invoice_service.import_files(
        [(f"xml_{uuid.uuid4().hex[:6]}.xml", "text/xml",
          _xml_invoice("XML-1001", "113.00", amount="100.00", tax="13.00"))],
        skip_match=True)[0]
    assert r["ok"], r
    from app.repository import db
    with db.read() as conn:
        row = conn.execute("SELECT invoice_no, total_amount, status FROM invoice "
                           "WHERE id=?", (r["invoice_id"],)).fetchone()
    assert row["invoice_no"] == "XML-1001"
    assert float(row["total_amount"]) == 113.00
    assert row["status"] == "NORMAL"

    # ② PDF：真实字段抽取（仅替换文本层来源）
    _install_fake_pdfplumber(monkeypatch)
    pdf_bytes = b"%PDF-1.4 fake-invoice-for-test"
    r = invoice_service.import_files(
        [(f"pdf_{uuid.uuid4().hex[:6]}.pdf", "application/pdf", pdf_bytes)],
        skip_match=True)[0]
    assert r["ok"], r
    with db.read() as conn:
        row = conn.execute("SELECT invoice_no, total_amount FROM invoice WHERE id=?",
                           (r["invoice_id"],)).fetchone()
    assert row["invoice_no"] == "24312000000123456789"
    assert float(row["total_amount"]) == 113.00

    # ③ JPG：OCR 后端替换为"文本 → 真实抽取"，其余链路不变
    #    （用 monkeypatch 注入，测试结束自动还原，避免污染同进程其他用例）
    monkeypatch.setattr(
        parsers_mod.ocr_parser_singleton, "_backend",
        lambda _content: parsers_mod.extract_fields_from_text(INVOICE_TEXT))
    r = invoice_service.import_files(
        [(f"jpg_{uuid.uuid4().hex[:6]}.jpg", "image/jpeg", b"\xff\xd8\xff\xe0fakejpg")],
        skip_match=True)[0]
    assert r["ok"], r

    # ④ MD5 去重：同一份字节换个文件名再传 → 自动跳过
    same = _xml_invoice("XML-1001", "113.00", amount="100.00", tax="13.00")
    r2 = invoice_service.import_files(
        [(f"xml_copy_{uuid.uuid4().hex[:6]}.xml", "text/xml", same)],
        skip_match=True)[0]
    assert r2["ok"] and r2.get("skipped") is True, r2

    # ⑤ 发票号去重：内容不同但同号 → 标 DUPLICATE，不重复入账
    dup_bytes = _xml_invoice("XML-1001", "113.00", amount="100.00", tax="13.00",
                             date="2026-09-02")
    r3 = invoice_service.import_files(
        [(f"xml_dup_{uuid.uuid4().hex[:6]}.xml", "text/xml", dup_bytes)],
        skip_match=True)[0]
    assert r3["ok"], r3
    with db.read() as conn:
        status = conn.execute("SELECT status FROM invoice WHERE id=?",
                              (r3["invoice_id"],)).fetchone()["status"]
    assert status == "DUPLICATE", status


# ---------------------------------------------------------------- 匹配算法
def _import_inv(no, total, **kw):
    from app.service import invoice_service
    name = f"{no}_{uuid.uuid4().hex[:6]}.xml"
    r = invoice_service.import_files([(name, "text/xml", _xml_invoice(no, total, **kw))],
                                     skip_match=True)[0]
    assert r["ok"], r
    return r["invoice_id"]


def _add_reb(no, amount, invoice_no=""):
    from app.repository import db
    from app.service import reimburse_service
    r = reimburse_service.manual_create({
        "reimburse_no": no, "submitter": "张三", "amount": str(amount),
        "reimburse_date": "2026-09-10",
        # 报销期间必须覆盖发票日期，否则组合匹配会按期间过滤掉发票
        "period_start": "2026-09-01", "period_end": "2026-09-30",
        "invoice_no": invoice_no})
    assert r["ok"], r
    with db.read() as conn:
        return conn.execute("SELECT id FROM reimburse WHERE reimburse_no=?",
                            (no,)).fetchone()["id"]


def test_part2_combo_match_is_suspicious_not_silent(env):
    """一单 100 元 vs 30/40/50/70：必须识别 [30+70] 组合，并落在 SUSPICIOUS。"""
    from app.repository import db
    from app.service import match_service

    invs = {amt: _import_inv(f"COMBO-{amt}", f"{amt}.00") for amt in (30, 40, 50, 70)}
    _add_reb("BX-COMBO-1", "100.00")
    match_service.run_matching(wait_seconds=30)

    with db.read() as conn:
        rows = conn.execute(
            "SELECT mr.id, mr.status, mr.match_type, i.total_amount "
            "FROM match_result mr JOIN invoice i ON i.id=mr.invoice_id "
            "WHERE mr.status NOT IN ('REJECTED','FAILED')").fetchall()
    sus = [dict(r) for r in rows if r["status"] == "SUSPICIOUS"]
    assert sus, "组合匹配必须产出 SUSPICIOUS 候选，绝不能静默通过"
    used = sorted(float(r["total_amount"]) for r in sus)
    assert used == [30.0, 70.0], f"候选组合应为 30+70，实际 {used}"
    assert all(r["match_type"] in ("many_to_one", "one_to_many") for r in sus)
    # 组合不得直接生效
    with db.read() as conn:
        confirmed = conn.execute(
            "SELECT COUNT(*) AS n FROM match_result "
            "WHERE status IN ('MATCHED','CONFIRMED')").fetchone()["n"]
    assert confirmed == 0


def test_part2_concurrent_binding_only_one_wins(env):
    """2 线程同时把同一张发票绑给不同报销单：只能成功一笔。"""
    from app.repository import db
    from app.service import match_service

    inv_id = _import_inv("RACE-INV", "100.00")
    reb_a = _add_reb("BX-RACE-A", "100.00")
    reb_b = _add_reb("BX-RACE-B", "100.00")

    results = {}
    barrier = threading.Barrier(2)

    def bind(key, reb_id):
        barrier.wait()
        try:
            results[key] = match_service.manual_match(inv_id, reb_id, operator="admin")
        except Exception as e:  # 锁冲突等异常同样算"未抢到"
            results[key] = {"ok": False, "message": str(e)}

    t1 = threading.Thread(target=bind, args=("a", reb_a))
    t2 = threading.Thread(target=bind, args=("b", reb_b))
    t1.start(); t2.start(); t1.join(30); t2.join(30)

    ok = [k for k, v in results.items() if v.get("ok")]
    assert len(ok) == 1, results
    with db.read() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM match_result WHERE invoice_id=? "
            "AND status IN ('MATCHED','CONFIRMED')", (inv_id,)).fetchone()["n"]
    assert active == 1, active


# ---------------------------------------------------------------- 主从账目联动
def test_part2_master_slave_category_linkage(env):
    """1对多：改发票分类只打差异标签不覆盖总账；以报销单为准则强制覆盖全部发票。"""
    from app.repository import db
    from app.service import category_service, invoice_service, match_service

    inv1 = _import_inv("LINK-1", "30.00")
    inv2 = _import_inv("LINK-2", "70.00")
    reb = _add_reb("BX-LINK", "100.00")

    # 1 对多：一次批量绑定多张发票到同一报销单
    assert match_service.manual_batch_bind([inv1, inv2], reb).get("ok")

    # 报销单总账分类（手动指定）
    with db.tx() as conn:
        conn.execute("UPDATE reimburse SET expense_type='差旅费' WHERE id=?", (reb,))
    reb_cat_before = _reb_category(reb)
    assert reb_cat_before

    # 只改 1 张发票分类 → 不改总账
    res = invoice_service.set_invoice_category(inv1, "办公费", operator="admin")
    assert res.get("ok"), res
    assert _reb_category(reb) == reb_cat_before, "1对多修改发票分类不得覆盖报销单总账"
    assert _inv_category(inv1) == "办公费"
    # 差异必须被打标（进入分类冲突列表），不能悄悄吞掉
    conflicts = category_service.list_conflicts(include_resolved=False)
    assert any(int(c.get("reimburse_id") or 0) == int(reb) for c in conflicts), conflicts

    # 以报销单为准 → 强制覆盖该单下所有发票
    fixed = category_service.resolve_conflict(reb, mode="reimburse", operator="admin")
    assert fixed.get("ok"), fixed
    assert _inv_category(inv1) == reb_cat_before
    assert _inv_category(inv2) == reb_cat_before
    assert category_service.list_conflicts(include_resolved=False) == [] or not any(
        int(c.get("reimburse_id") or 0) == int(reb)
        for c in category_service.list_conflicts(include_resolved=False))


def _inv_category(invoice_id):
    from app.repository import db
    with db.read() as conn:
        row = conn.execute("SELECT category FROM invoice_category WHERE invoice_id=?",
                           (invoice_id,)).fetchone()
    return row["category"] if row else None


def _reb_category(reimburse_id):
    from app.repository import db
    with db.read() as conn:
        row = conn.execute("SELECT expense_type FROM reimburse WHERE id=?",
                           (reimburse_id,)).fetchone()
    return row["expense_type"] if row else None


# ---------------------------------------------------------------- 数据灾备
def test_part2_backup_restore_rolls_back(env):
    """备份 → 新增一条发票 → 恢复：精确回滚到备份时刻。"""
    from pathlib import Path

    from app.repository import db
    from app.service import backup_service

    _import_inv("BK-ONE", "11.00")
    pack = backup_service.create_backup()
    content = Path(pack["zip_path"]).read_bytes()

    inv2 = _import_inv("BK-TWO", "22.00")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM invoice WHERE deleted_at IS NULL"
                            ).fetchone()["n"] == 2

    r = backup_service.restore_backup(content)
    assert r.get("ok"), r
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM invoice WHERE deleted_at IS NULL"
                            ).fetchone()["n"] == 1
        assert conn.execute("SELECT 1 FROM invoice WHERE invoice_no='BK-ONE'").fetchone()
        assert conn.execute("SELECT 1 FROM invoice WHERE invoice_no='BK-TWO'").fetchone() is None
        assert conn.execute("SELECT 1 FROM invoice WHERE id=?", (inv2,)).fetchone() is None
