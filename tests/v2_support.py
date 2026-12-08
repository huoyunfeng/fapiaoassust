"""验收 v2 测试支撑：隔离环境、造数、轮询。

与 tests/matrix_support.py 复用隔离逻辑，但额外保证：
1. 每个用例结束 dispose 数据库连接，避免 Windows 下临时目录被锁；
2. 提供 XML / Excel / ZIP 构造器与任务轮询助手。
"""
from __future__ import annotations

import io
import json
import time
import zipfile

from openpyxl import Workbook

from app.config import settings
from tests import matrix_support as sup

REB_HEADER = ["报销单号", "提交人", "报销日期", "期间起", "期间止",
              "费用类型", "金额", "发票号", "发票日期", "备注"]


def xml_invoice(no: str, total: str, amount: str = None, tax: str = None,
                date: str = "2026-09-01", code: str = "",
                seller: str = "测试供应商",
                buyer: str = "北京示例科技有限公司",
                buyer_tax: str = "91110108MA01AAAA1A",
                item: str = "*测试*项目") -> bytes:
    amt = total if amount is None else amount
    tx = "0.00" if tax is None else tax
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Invoice><Header><InvoiceNo>{no}</InvoiceNo><InvoiceCode>{code}</InvoiceCode>
<InvoiceDate>{date}</InvoiceDate></Header>
<Buyer><BuyerName>{buyer}</BuyerName><BuyerTaxID>{buyer_tax}</BuyerTaxID></Buyer>
<Seller><SellerName>{seller}</SellerName><SellerTaxID>91310000MA01BBBB2B</SellerTaxID></Seller>
<Items><Item><ItemName>{item}</ItemName><Amount>{amt}</Amount>
<TaxRate>0%</TaxRate><TaxAmount>{tx}</TaxAmount></Item></Items>
<Settlement><TotalTaxInclAmount>{total}</TotalTaxInclAmount></Settlement></Invoice>""".encode("utf-8")


def make_excel(rows, header=None) -> bytes:
    header = header or REB_HEADER
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for row in rows:
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def data_of(resp):
    """解包统一 {ok, data} 信封；异常时返回原 body。"""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def create_invoice(client, no: str, total: str = "100.00", **kw):
    fields = dict(invoice_no=no, invoice_date=kw.pop("when", sup.today_str()),
                  buyer_name="北京示例科技有限公司",
                  buyer_tax_no="91110108MA01AAAA1A",
                  seller_name="测试供应商",
                  seller_tax_no="91310000MA01BBBB2B",
                  amount=total, tax_amount="0.00", total_amount=total,
                  tax_rate="0", item_summary=kw.pop("summary", ""),
                  invoice_code=kw.pop("code", ""))
    fields.update(kw)
    return data_of(client.post("/api/invoices/manual", data=fields))


def create_reimburse(client, no: str = "", amount: str = "100.00", **kw):
    fields = dict(reimburse_no=no, submitter="张三",
                  reimburse_date=kw.pop("when", sup.today_str()),
                  period_start=kw.pop("period_start", sup.today_str()),
                  period_end=kw.pop("period_end", sup.today_str()),
                  expense_type="差旅费", amount=amount, invoice_no="",
                  invoice_date="", remark="")
    fields.update(kw)
    return data_of(client.post("/api/reimburses/manual", data=fields))


def wait_task(client, task_id: str, timeout: float = 60.0) -> dict:
    """轮询异步任务直到结束，返回 task 体。"""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/tasks/{task_id}")
        if r.status_code != 200:
            break
        last = data_of(r).get("task") or {}
        if last.get("state") in ("succeeded", "failed"):
            return last
        time.sleep(0.15)
    return last


def make_zip(entries: dict) -> bytes:
    """{name: bytes} -> zip 字节。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")
