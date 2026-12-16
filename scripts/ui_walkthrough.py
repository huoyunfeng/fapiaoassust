# -*- coding: utf-8 -*-
"""安装版全页面真机走查（模拟用户逐页点击，不依赖 pytest）。

用途：每次发版前跑一遍，确认「页面能打开、数据能出现、按钮有响应」，
 catches 打包漏文件、接口 500、数据不渲染这类自动化用例覆盖不到的问题。

用法（仓库根目录）：
    python scripts\\ui_walkthrough.py
    python scripts\\ui_walkthrough.py --exe "D:\\FapiaoAssistant\\发票报销核对助手.exe"
    python scripts\\ui_walkthrough.py --no-dev-mode      # 关闭开发者模式（付费功能会受限）
    python scripts\\ui_walkthrough.py --keep             # 保留临时账套数据目录

退出码：0=全部通过；1=有失败步骤；2=环境问题（找不到 exe / 已有实例在运行）

产物：
    .screenshots/walkthrough_<时间戳>/  每步截图
    .../results.json                   机器可读结果（含控制台/接口异常）
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover
    print("缺少 playwright，请先 pip install playwright", file=sys.stderr)
    raise SystemExit(2)

DEFAULT_EXE = Path(os.environ.get(
    "FAPIAO_DESKTOP_EXE", r"D:\FapiaoAssistant\发票报销核对助手.exe"))
DEFAULT_ADMIN = "Admin@123456"

# 真实发票样本目录（PDF / 图片 / OFD）。目录不存在时自动跳过该步骤。
INVOICE_SAMPLES = Path(os.environ.get(
    "FAPIAO_INVOICE_SAMPLES", r"C:\Users\Administrator\Desktop\总\总\发票"))

# 已知且无害的非 2xx：favicon 不存在、演示页客服二维码文件缺失（页面有 onerror 兜底）、
# 登录前页面轮询任务接口返回 401。其余非 2xx 都算问题。
KNOWN_NOISE = ("/favicon.ico", "/demo/qr.png", "/api/match/tasks/current")

PAGES = [
    ("01_仪表盘", "/", "待人工处理"),
    ("02_发票列表", "/invoices", "发票管理"),
    ("03_报销单", "/reimburses", "报销单管理"),
    ("04_匹配中心", "/matches", "执行匹配"),
    ("05_差异报告", "/report", "匹配流水"),
    ("06_设置_规则", "/settings/rules", "核心高频规则"),
    ("07_授权中心", "/plans", "本机机器码"),
    ("08_帮助", "/help", "帮助"),
]

# 免费版（--no-dev-mode）下付费模块导航被锁，只能巡检可访问的页面
RESTRICTED_PAGES = [p for p in PAGES if p[1] in ("/", "/invoices", "/settings/rules", "/plans", "/help")]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_url(url: str, timeout: int = 120) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.3)
    raise RuntimeError("等待超时: " + url)


class Walker:
    def __init__(self, page, base: str, out: Path, only: str = "", restricted: bool = False):
        self.page = page
        self.base = base
        self.out = out
        self.only = only
        self.restricted = restricted
        self.results = []
        self.shots = []
        self.bad_http = []
        self.console_errors = []

    # ---------------- 基础能力 ----------------
    def shot(self, name: str) -> Path:
        path = self.out / (name + ".png")
        try:
            self.page.screenshot(path=str(path), full_page=True)
            self.shots.append(str(path))
        except Exception:
            pass
        return path

    def record(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append({"step": name, "ok": bool(ok), "detail": str(detail)[:400]})
        print(("PASS" if ok else "FAIL") + " | " + name + " | " + str(detail)[:220], flush=True)

    def step(self, name: str, fn) -> bool:
        # --only 子串过滤：便于单项迭代，避免每轮跑全量
        if self.only and self.only not in name:
            print("SKIP | " + name, flush=True)
            return True
        try:
            detail = fn() or ""
            self.record(name, True, detail)
            return True
        except Exception as exc:
            self._reset_overlays()
            self.shot("FAIL_" + re.sub(r"[^\w\-]+", "_", name))
            self.record(name, False, repr(exc)[:400])
            return False

    def _reset_overlays(self) -> None:
        """失败后强制收起抽屉/弹窗/下拉，避免遮罩连锁阻塞后续步骤。"""
        try:
            self.page.keyboard.press("Escape")
            self.page.evaluate(
                "() => {"
                " document.querySelectorAll('.dropdown-menu.open').forEach(m=>m.classList.remove('open'));"
                " const dm=document.getElementById('drawerMask'); if(dm) dm.style.display='none';"
                " const d=document.getElementById('invDrawer'); if(d) d.classList.remove('open');"
                " const mb=document.getElementById('modalBg'); if(mb) mb.style.display='none';"
                " const mo=document.getElementById('modal'); if(mo) mo.style.display='none';"
                "}")
            self.page.wait_for_timeout(300)
        except Exception:
            pass

    def nav(self, path: str) -> None:
        """从真实导航栏点击进入（设置二级页由调用方再点一次）。"""
        hrefs = {
            "/": 'a[href="/"]',
            "/invoices": 'a[href="/invoices"]',
            "/reimburses": 'a[href="/reimburses"]',
            "/matches": 'a[href="/matches"]',
            "/report": 'a[href="/report"]',
            "/settings/rules": 'a[href="/settings/rules"]',
            "/plans": 'a[href="/plans"]',
            "/help": 'a[href="/help"]',
        }
        if path == "/settings/rules" and not self.page.locator(hrefs[path]).count():
            self.nav("/")
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            self.page.click(hrefs[path])
        expect(self.page).to_have_url(re.compile(re.escape(path) + r"(?:\?.*)?$"))

    def goto_settings(self, section: str) -> None:
        """真实路径：系统设置 → 规则页 → 二级页签。"""
        self.nav("/settings/rules")
        link = self.page.locator('a[href="/settings/%s"]' % section)
        if not link.count():
            raise AssertionError(f"设置页缺少「{section}」二级入口")
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            link.first.click()

    # ---------------- 具体走查步骤 ----------------
    def run(self) -> None:
        self._setup_account()
        if self.restricted:
            self.run_restricted()
        else:
            self.run_full()

    def _setup_account(self) -> None:
        page = self.page
        page.wait_for_url("**/setup", timeout=60000)
        page.fill("#suUsername", "admin")
        page.fill("#suName", "发版走查")
        page.fill("#suPassword", DEFAULT_ADMIN)
        page.fill("#suConfirm", DEFAULT_ADMIN)
        page.click("#suBtn")
        expect(page.locator("#rcModal")).to_be_visible()
        code = page.locator("#rcCode").inner_text().strip()
        page.check("#rcChecked")
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click("#rcOk")
        expect(page).to_have_url(self.base + "/")
        self.record("初始化账号 + 应急恢复码", bool(code), "恢复码=" + code[:6] + "…")
        self.shot("00_仪表盘_初始")

    def run_full(self) -> None:
        page = self.page

        # 逐页巡检：要求正文非空、无 500/异常栈、关键内容出现
        for label, path, marker in PAGES:
            def probe(path=path, label=label, marker=marker):
                self.nav(path)
                body = page.inner_text("body")
                assert "Internal Server Error" not in body, "页面出现 500"
                assert "Traceback" not in body, "页面泄露异常栈"
                assert marker in body, f"页面缺少关键内容「{marker}」（可能数据/模板未渲染）"
                self.shot(label)
                rows = page.locator("table tbody tr").count()
                return f"正文{len(body)}字 表格行{rows}"
            self.step("页面巡检 " + label, probe)

        # 发票：真实填表录入 3 张
        def make_invoices():
            self.nav("/invoices")
            for no, amt in [("WALK2026001", "123.45"), ("WALK2026002", "88.80"),
                            ("WALK2026003", "1000.00")]:
                page.get_by_role("button", name="人工录入", exact=True).click()
                m = page.locator("#modal")
                m.locator('[name="invoice_no"]').fill(no)
                m.locator('[name="invoice_date"]').fill("2026-12-16")
                m.locator('[name="total_amount"]').fill(amt)
                m.locator('[name="buyer_name"]').fill("走查购买方")
                m.locator('[name="seller_name"]').fill("走查销售方")
                m.locator('[name="item_summary"]').fill("真实点击录入")
                with page.expect_navigation(wait_until="domcontentloaded"):
                    m.get_by_role("button", name="保存", exact=True).click()
            body = page.inner_text("body")
            assert "WALK2026001" in body and "WALK2026003" in body, "录入后列表未显示数据"
            self.shot("09_发票_录入3张")
            return "3 张发票均已出现在列表"
        self.step("发票 人工录入3张(真实点击保存)", make_invoices)

        def filter_inv():
            page.locator('#invFilterForm input[name="q"]').fill("WALK2026002")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            n = page.locator("table tbody tr", has_text="WALK2026002").count()
            assert n >= 1, "筛选后未命中目标发票"
            self.shot("10_发票_筛选")
            return f"命中 {n} 行"
        self.step("发票 关键字筛选", filter_inv)

        def inv_detail():
            row = page.locator("table tbody tr", has_text="WALK2026002").first
            row.get_by_role("button", name=re.compile("操作")).click()
            # 下拉菜单被 appendChild 到 body（position:fixed），必须全局定位
            page.locator(".dropdown-menu.open").get_by_role(
                "button", name="详情", exact=True).click()
            expect(page.locator("#invDrawer")).to_be_visible(timeout=15000)
            # 抽屉内容由 fetch 异步渲染，等标题更新
            expect(page.locator("#drawerTitle")).to_contain_text("WALK2026002", timeout=20000)
            self.shot("11_发票_详情抽屉")
            page.click(".drawer-close")
            expect(page.locator("#drawerMask")).to_be_hidden(timeout=10000)
            return "抽屉标题含发票号"
        self.step("发票 详情抽屉", inv_detail)

        def col_panel():
            page.get_by_role("button", name=re.compile("列设置")).click()
            page.wait_for_timeout(400)
            cls = page.evaluate("() => document.getElementById('colSettings').className")
            self.shot("12_发票_列设置")
            page.keyboard.press("Escape")
            assert "open" in cls, "列设置面板未展开: " + cls
            return "面板类名=" + cls
        self.step("发票 列设置面板", col_panel)

        def import_modal():
            page.get_by_role("button", name="上传发票文件").click()
            m = page.locator("#modal")
            expect(m).to_be_visible(timeout=10000)
            self.shot("13_发票_导入弹窗")
            m.get_by_role("button", name="取消", exact=True).click()
            expect(m).to_be_hidden(timeout=10000)
            return "弹窗可打开可取消"
        self.step("发票 导入弹窗", import_modal)

        # 真实发票文件（PDF / 图片 OCR / OFD）真实上传解析 + 附件预览
        def real_invoice_upload():
            if not INVOICE_SAMPLES.is_dir():
                raise AssertionError("发票样本目录不存在: " + str(INVOICE_SAMPLES))
            pdfs = sorted(INVOICE_SAMPLES.glob("*.pdf"))
            imgs = sorted(INVOICE_SAMPLES.glob("*.png")) + sorted(INVOICE_SAMPLES.glob("*.jpg"))
            ofds = sorted(INVOICE_SAMPLES.glob("*.ofd"))
            picks = ([pdfs[0]] if pdfs else []) + ([imgs[0]] if imgs else []) + \
                    ([ofds[0]] if ofds else [])
            assert picks, "样本目录下没有 PDF/图片/OFD 发票"
            self.nav("/invoices")
            # 清掉上一步遗留的关键词筛选
            reset = page.locator("#invFilterForm").get_by_role("button", name="重置")
            if page.locator('#invFilterForm input[name="q"]').input_value() and reset.count():
                with page.expect_navigation(wait_until="domcontentloaded"):
                    reset.click()
            before = page.locator("table tbody tr").count()
            page.get_by_role("button", name="上传发票文件", exact=True).click()
            page.locator('#modal input[name="files"]').set_input_files([str(p) for p in picks])
            with page.expect_navigation(wait_until="domcontentloaded", timeout=240000):
                page.locator("#modal").get_by_role("button", name="上传并解析").click()
            after = page.locator("table tbody tr").count()
            texts = page.locator("table tbody tr").all_inner_texts()
            parsed = sum(1 for t in texts if re.search(r"\d{8,}", t))
            assert after > before, f"上传 {len(picks)} 个真实发票后列表未新增（{before}→{after}）"
            assert parsed >= 1, "新增行中未看到发票号，解析可能失败"
            self.shot("13b_真实发票_上传结果")
            return f"样本={[p.suffix for p in picks]} 新增{after - before}行 含发票号{parsed}行"
        self.step("发票 真实发票上传解析(PDF/图片/OFD)", real_invoice_upload)

        def attachment_preview():
            rows = page.locator("table tbody tr")
            total = min(rows.count(), 6)
            assert total > 0, "列表无数据，无法验证附件预览"
            for i in range(total):
                # 整行点击即打开详情抽屉（td 未挂 stopPropagation），比走操作菜单更稳
                rows.nth(i).locator("td.col-invoice_no").click()
                expect(page.locator("#invDrawer")).to_be_visible(timeout=15000)
                expect(page.locator("#drawerFields")).not_to_be_empty(timeout=20000)
                img = page.locator("#previewStage img.previewImg")
                if img.count():
                    w0 = img.evaluate("e => e.style.width")
                    page.locator("#previewToolbar").get_by_role("button", name="放大").click()
                    page.wait_for_timeout(300)
                    w1 = img.evaluate("e => e.style.width")
                    self.shot("13c_真实发票_详情预览")
                    page.click(".drawer-close")
                    expect(page.locator("#drawerMask")).to_be_hidden(timeout=10000)
                    assert w0 != w1, f"点击放大后图片宽度未变化（{w0}）"
                    return f"第{i + 1}行有原件；缩放 {w0}→{w1}"
                page.click(".drawer-close")
                expect(page.locator("#drawerMask")).to_be_hidden(timeout=10000)
            raise AssertionError("前 6 行都没有可预览的发票原件")
        self.step("发票 附件预览与缩放", attachment_preview)

        def inv_filters():
            self.nav("/invoices")
            # 自定义时间范围：命中区间
            page.select_option("#rangeSelect", "custom")
            page.fill('#invFilterForm input[name="date_from"]', "2026-12-01")
            page.fill('#invFilterForm input[name="date_to"]', "2026-12-31")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            assert "date_from=2026-12-01" in page.url, "自定义时间参数未生效: " + page.url
            hit = page.locator("table tbody tr").count()
            assert hit > 0, "开票日期落在区间内却没有数据"
            # 区间外应为空
            page.select_option("#rangeSelect", "custom")
            page.fill('#invFilterForm input[name="date_from"]', "2020-01-01")
            page.fill('#invFilterForm input[name="date_to"]', "2020-01-02")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            miss = page.locator("table tbody tr").count()
            # 状态筛选：未匹配
            page.select_option('#invFilterForm select[name="status"]', "NORMAL")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            assert "status=NORMAL" in page.url, "状态参数未生效: " + page.url
            states = page.locator("table tbody tr .col-state").all_inner_texts()
            self.shot("12b_发票_状态与时间筛选")
            assert miss == 0, f"时间区间外仍显示 {miss} 行"
            assert all("未匹配" in s for s in states), "状态筛选混入其它状态: " + str(states)
            reset = page.locator("#invFilterForm").get_by_role("button", name="重置")
            with page.expect_navigation(wait_until="domcontentloaded"):
                reset.click()
            return f"区间内{hit}行/区间外{miss}行/未匹配{len(states)}行"
        self.step("发票 状态与自定义时间筛选", inv_filters)

        def batch_category():
            self.nav("/invoices")
            row = page.locator("table tbody tr", has_text="WALK2026001").first
            assert row.count(), "列表里找不到 WALK2026001"
            row.locator("input.chk-inv").check()
            expect(page.locator("#selInfo")).to_contain_text("已选 1", timeout=10000)
            page.click("#btnBatchCat")
            modal = page.locator("#modal")
            expect(modal).to_be_visible(timeout=10000)
            sel = modal.locator("#bcSel")
            target = sel.locator("option").nth(1).inner_text().strip()
            sel.select_option(index=1)
            self.shot("12c_发票_批量确认分类")
            with page.expect_navigation(wait_until="domcontentloaded", timeout=90000):
                page.click("#bcOk")
                # 命中 1:1 匹配时会弹出主从联动选择：只改发票明细
                try:
                    page.get_by_role("button", name="否，只改发票明细").click(timeout=8000)
                except Exception:
                    pass
            cell = page.locator("table tbody tr", has_text="WALK2026001").first.locator(".col-category")
            expect(cell).to_contain_text(target, timeout=20000)
            self.shot("12c_发票_批量确认分类_结果")
            return f"批量分类已改为「{target}」"
        self.step("发票 批量确认分类", batch_category)

        def batch_delete():
            self.nav("/invoices")
            page.get_by_role("button", name="人工录入", exact=True).click()
            m = page.locator("#modal")
            m.locator('[name="invoice_no"]').fill("WALK2026099")
            m.locator('[name="invoice_date"]').fill("2026-12-16")
            m.locator('[name="total_amount"]').fill("66.60")
            m.locator('[name="buyer_name"]').fill("走查购买方")
            m.locator('[name="seller_name"]').fill("走查销售方")
            with page.expect_navigation(wait_until="domcontentloaded"):
                m.get_by_role("button", name="保存", exact=True).click()
            row = page.locator("table tbody tr", has_text="WALK2026099").first
            assert row.count(), "新建的 WALK2026099 未出现在列表"
            row.locator("input.chk-inv").check()
            page.click("#btnBatchDel")
            expect(page.locator("#cfOk")).to_be_visible(timeout=15000)
            self.shot("12d_发票_批量删除_确认")
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                page.click("#cfOk")
            assert page.locator("table tbody tr", has_text="WALK2026099").count() == 0, \
                "批量删除后仍在列表"
            self.goto_settings("security")
            page.click('.tab[onclick*="sgTabStorage"]')
            expect(page.locator("#sgRecycleTbody")).to_contain_text("WALK2026099", timeout=20000)
            self.shot("12d_发票_批量删除_回收站")
            return "批量删除成功且进入回收站"
        self.step("发票 批量删除", batch_delete)

        # 报销单
        def make_reb():
            self.nav("/reimburses")
            for no, inv, amt in [("RWALK001", "WALK2026001", "123.45"),
                                 ("RWALK002", "WALK2026002", "88.80")]:
                page.get_by_role("button", name="手动录入", exact=True).click()
                page.fill("#mNo", no)
                page.fill("#mSubmitter", "走查员")
                page.fill("#mDate", "2026-12-16")
                page.fill("#mType", "差旅费")
                page.fill("#mAmount", amt)
                page.fill("#mInvoiceNo", inv)
                with page.expect_navigation(wait_until="domcontentloaded"):
                    page.locator("#manualEntry").get_by_role(
                        "button", name="保存", exact=True).click()
            # 保存后默认停在「当前批次视图」，需切回全部数据再断言
            back = page.get_by_text("切回全部数据").first
            if back.count():
                with page.expect_navigation(wait_until="domcontentloaded"):
                    back.click()
            body = page.inner_text("body")
            assert "RWALK001" in body and "RWALK002" in body, "报销单列表未显示"
            self.shot("14_报销单_录入2条")
            return "2 条报销单可见（含切回全部数据）"
        self.step("报销单 手动录入2条", make_reb)

        def reb_sort():
            self.nav("/reimburses")
            page.wait_for_timeout(1500)  # 页面内 JS 会 replace 到带 sort 参数的 URL
            first = page.evaluate("() => new URLSearchParams(location.search).get('sort')")
            assert first in ("asc", "desc"), "URL 未带排序方向: " + str(first)
            self.nav("/")
            self.nav("/reimburses")
            page.wait_for_timeout(1500)
            second = page.evaluate("() => new URLSearchParams(location.search).get('sort')")
            self.shot("14b_报销单_排序方向")
            assert second in ("asc", "desc") and second != first, \
                f"再次进入列表排序方向未轮换：{first}→{second}"
            return f"排序方向轮换 {first}→{second}"
        self.step("报销单 排序方向轮换", reb_sort)

        def reb_template():
            self.nav("/reimburses")
            page.get_by_role("button", name="模板管理", exact=True).click()
            expect(page.locator("#templateManager")).to_be_visible(timeout=15000)
            page.get_by_role("button", name="新建模板", exact=True).click()
            expect(page.locator("#templateEditor")).to_be_visible(timeout=15000)
            page.fill("#tplName", "走查模板")
            page.fill("#tplDesc", "发版走查自动创建")
            page.locator("#templateEditor").get_by_role("button", name="保存", exact=True).click()
            expect(page.locator("#templateList")).to_contain_text("走查模板", timeout=20000)
            self.shot("14c_报销单_模板管理")
            return "模板已创建并出现在模板列表"
        self.step("报销单 模板管理与新建", reb_template)

        def reb_excel_import():
            from openpyxl import Workbook

            tmp = Path(tempfile.mkdtemp(prefix="fapiao-walk-xlsx-"))
            xlsx = tmp / "走查报销单.xlsx"
            wb = Workbook()
            ws = wb.active
            ws.append(["报销单号", "金额", "提交人", "备注"])
            ws.append(["REXCEL001", 321.45, "Excel导入员", "走查模板导入"])
            ws.append(["REXCEL002", 12.00, "Excel导入员", "走查模板导入2"])
            wb.save(str(xlsx))

            self.nav("/reimburses")
            page.get_by_role("button", name="导入报销单 Excel", exact=True).click()
            expect(page.locator("#importWizard")).to_be_visible(timeout=15000)
            tpl = page.locator("#wizTemplateId")
            expect(tpl.locator("option", has_text="走查模板")).to_have_count(1, timeout=20000)
            tpl.select_option(label="走查模板")
            page.set_input_files("#wizTplFile", str(xlsx))
            page.get_by_role("button", name="下一步", exact=True).click()
            expect(page.locator("#wizStep2")).to_be_visible(timeout=15000)
            self.shot("14d_报销单_导入向导_确认")
            page.click("#wizConfirmBtn")
            expect(page.locator("#wizResult")).to_contain_text("导入完成", timeout=180000)
            self.shot("14e_报销单_导入结果")
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                page.click("#wizDoneBtn")
            body = page.inner_text("body")
            assert "REXCEL001" in body or "REXCEL002" in body, "导入后列表未显示新报销单"
            return "Excel 模板导入 2 行并出现在列表"
        self.step("报销单 Excel 模板导入", reb_excel_import)

        # 匹配 → 报告
        def run_match():
            self.nav("/matches")
            page.get_by_role("button", name=re.compile("执行匹配")).click()
            expect(page.locator("#recalcModalTitle")).to_contain_text("重算完成", timeout=120000)
            self.shot("15_匹配_重算完成")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#recalcGotoBtn")
            assert "/report" in page.url, "重算后未跳转差异报告"
            return "重算完成并跳转报告"
        self.step("匹配中心 执行匹配并跳报告", run_match)

        def report_search():
            page.fill("#qInput", "RWALK001")
            page.wait_for_timeout(1200)
            rows = page.locator("#view-details tr").count()
            body = page.inner_text("body")
            self.shot("16_差异报告_搜索")
            assert "RWALK001" in body, "报告未显示搜索目标"
            return f"报告行 {rows}"
        self.step("差异报告 搜索", report_search)

        def report_views():
            self.nav("/report")
            mapping = [("all", "details"), ("unb", "unb"), ("uninv", "uninv"), ("issues", "issues")]
            got = []
            for view, pane in mapping:
                page.locator('.rp-nav-item[data-view="%s"]' % view).click()
                page.wait_for_timeout(1500)
                cls = page.locator("#view-%s" % pane).get_attribute("class") or ""
                assert "active" in cls, f"{view} 视图未激活: {cls}"
                badge = page.locator("#badge-%s" % view).inner_text().strip()
                assert badge.isdigit(), f"{view} 计数未渲染: {badge!r}"
                got.append(f"{view}={badge}")
            # 回到匹配明细（导出只允许在该视图）
            page.locator('.rp-nav-item[data-view="all"]').click()
            page.wait_for_timeout(1200)
            self.shot("16b_差异报告_视图切换")
            return "视图切换正常 " + " ".join(got)
        self.step("差异报告 视图切换与计数", report_views)

        def report_export():
            self.nav("/report")
            page.locator('.rp-nav-item[data-view="all"]').click()
            page.wait_for_timeout(1200)
            page.click("#exportBtn")
            expect(page.locator("#exportMsg")).to_have_class(
                re.compile("ec-ok"), timeout=120000)
            msg = page.locator("#exportMsg").inner_text().strip()
            path_text = page.locator("#exportPath").inner_text().strip()
            self.shot("16c_差异报告_导出完成")
            assert re.search(r"已导出：.+\.xlsx", msg), "导出完成但未见文件名: " + msg
            assert "保存位置" in path_text, "导出完成但未显示保存位置: " + path_text
            folder = Path(path_text.replace("保存位置：", "").strip())
            assert folder.is_dir(), "导出目录不存在: " + str(folder)
            assert list(folder.glob("*.xlsx")), "导出目录下没有任何 xlsx 文件: " + str(folder)
            return f"导出 {msg.replace('✅ 已导出：', '')} 到 {folder.name}"
        self.step("差异报告 导出 Excel", report_export)

        def match_confirm_unmatch():
            self.nav("/matches")
            op_btn = page.locator('#panePending button:has-text("操作")')
            if op_btn.count():
                row = op_btn.first.locator("xpath=ancestor::tr")
                inv_no = row.locator("td").nth(3).inner_text().strip()
                op_btn.first.click()
                page.locator(".ops-item-confirm").click()
                expect(page.locator("#rmOpt")).to_be_visible(timeout=15000)
                page.select_option("#rmOpt", index=1)
                with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                    page.click("#rmOk")
                page.locator(".tabs .tab", has_text="生效匹配").click()
                active_row = page.locator("#paneActive tr", has_text=inv_no).first
                expect(active_row).to_be_visible(timeout=20000)
                self.shot("16d_匹配_确认后生效列表")

                active_row.get_by_role("button", name="解除匹配").click()
                expect(page.locator("#rmOpt")).to_be_visible(timeout=15000)
                page.select_option("#rmOpt", index=1)
                with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                    page.click("#rmOk")
                expect(page.locator("#paneActive tr", has_text=inv_no)).to_have_count(
                    0, timeout=20000)
                self.shot("16e_匹配_解除后离开生效列表")
                return f"{inv_no}：确认→生效列表；解除→离开生效列表"
            # 没有待处理候选（数据完全精确匹配会被自动通过）：改用解除已生效匹配验证同一链路
            page.locator(".tabs .tab", has_text="生效匹配").click()
            unmatch = page.locator('#paneActive button:has-text("解除匹配")')
            assert unmatch.count(), "既没有待处理匹配，也没有可解除的生效匹配"
            row = unmatch.first.locator("xpath=ancestor::tr")
            inv_no = row.locator("td").nth(3).inner_text().strip()
            unmatch.first.click()
            expect(page.locator("#rmOpt")).to_be_visible(timeout=15000)
            page.select_option("#rmOpt", index=1)
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                page.click("#rmOk")
            expect(page.locator("#paneActive tr", has_text=inv_no)).to_have_count(
                0, timeout=20000)
            self.shot("16e_匹配_解除后离开生效列表")
            return f"无待处理候选，已解除 {inv_no} 并确认其离开生效列表"
        self.step("匹配中心 单个确认与解除", match_confirm_unmatch)

        def match_manual():
            self.nav("/matches")
            page.locator(".tabs .tab", has_text="人工指定匹配").click()
            form = page.locator("#paneManual form")
            inv_sel = form.locator('select[name="invoice_id"]')
            reb_sel = form.locator('select[name="reimburse_id"]')
            expect(inv_sel.locator("option")).not_to_have_count(1, timeout=20000)
            assert reb_sel.locator("option").count() > 1, "没有可匹配的报销单"
            first = inv_sel.locator("option").nth(1)
            pick = first.get_attribute("value") or ""
            inv_no = first.inner_text().strip().split(" ")[0]
            assert pick, "人工指定匹配下拉第一项没有 value"
            inv_sel.select_option(value=pick)
            reb_sel.select_option(index=1)
            page.get_by_role("button", name="指定匹配", exact=True).click()
            expect(page.locator("#rmOpt")).to_be_visible(timeout=15000)
            page.select_option("#rmOpt", index=1)
            with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
                page.click("#rmOk")
            page.locator(".tabs .tab", has_text="生效匹配").click()
            expect(page.locator("#paneActive tr", has_text=inv_no).first).to_be_visible(
                timeout=20000)
            self.shot("16f_匹配_人工指定")
            return f"人工指定 {inv_no} 已生效"
        self.step("匹配中心 人工指定匹配", match_manual)

        # 设置：核心规则必须真实渲染（4 条内置规则）
        def core_rules():
            self.nav("/settings/rules")
            body = page.inner_text("body")
            missing = [k for k in ("税号白名单", "拦截红冲", "拦截敏感词", "限制跨期")
                       if k not in body]
            self.shot("17_设置_核心规则")
            assert not missing, "核心规则未渲染: " + ",".join(missing)
            return "4 条内置规则均已渲染"
        self.step("系统设置 核心规则渲染", core_rules)

        def core_rule_toggle():
            self.nav("/settings/rules")
            box = page.locator('input[data-type="red_flush"]')
            assert box.count(), "核心规则里没有「拦截红冲」开关"
            before = box.is_checked()
            box.click()
            expect(page.locator("#toast")).to_contain_text("红冲", timeout=15000)
            page.reload(wait_until="domcontentloaded")
            after = page.locator('input[data-type="red_flush"]').is_checked()
            self.shot("17d_核心规则_开关持久化")
            assert after != before, f"核心规则开关未持久化（{before}→{after}）"
            # 复原，避免影响后续匹配走查
            page.locator('input[data-type="red_flush"]').click()
            expect(page.locator("#toast")).to_contain_text("红冲", timeout=15000)
            return f"开关 {before}→{after} 且已复原"
        self.step("系统设置 核心规则开关持久化", core_rule_toggle)

        # 公司抬头：新增一次，再用同一税号添加，必须给出「已存在」提示（BUG-07 用户侧表现）
        def company_duplicate():
            self.nav("/settings/rules")
            page.click("#addCompanyBtn")
            page.fill("#cmName", "走查测试公司")
            page.fill("#cmTax", "91330100WALK00001X")
            assert page.input_value("#cmName") == "走查测试公司", "公司名称输入框未接受输入"
            assert page.input_value("#cmTax") == "91330100WALK00001X", "税号输入框未接受输入"
            # 首次保存必须成功：直接校验 POST 响应，避免只看到空列表却不知后端回了什么
            saved = None
            for _ in range(3):
                try:
                    with page.expect_response(
                            lambda r: "/api/companies" in r.url and r.request.method == "POST",
                            timeout=8000) as r0:
                        page.click("#cmSave")
                    saved = r0.value.json()
                    break
                except Exception:
                    if not page.locator("#cmSave").count():
                        break
            assert saved is not None, "点击保存后未发出 POST /api/companies（保存未触发）"
            data0 = saved.get("data") or {}
            assert saved.get("ok") is not False and data0.get("ok") is not False, \
                f"首次保存公司抬头失败: {saved}"
            expect(page.locator("#companyListArea")).to_contain_text("走查测试公司", timeout=20000)
            before_rows = page.locator("#companyListArea .company-row, #companyListArea tbody tr").count()

            page.click("#addCompanyBtn")
            page.fill("#cmName", "走查重复公司")
            page.fill("#cmTax", "91330100WALK00001X")
            # 直接校验这次真实点击触发的 POST 响应，避免 toast 被上一条成功提示覆盖造成误判
            with page.expect_response(
                    lambda r: "/api/companies" in r.url and r.request.method == "POST",
                    timeout=20000) as ri:
                page.click("#cmSave")
            body = ri.value.json()
            data = body.get("data") or {}
            blocked = (body.get("ok") is False) or (data.get("ok") is False)
            msg = data.get("message") or body.get("message") or ""
            self.shot("17b_公司抬头_重复税号提示")
            assert blocked, f"重复税号未被拦截: {body}"
            assert "已存在" in msg, f"提示文案异常: {body}"
            after_rows = page.locator("#companyListArea .company-row, #companyListArea tbody tr").count()
            assert after_rows == before_rows, f"重复提交后公司条数变化 {before_rows}→{after_rows}"
            return f"重复税号被拦截，提示「{msg}」，条数保持 {after_rows}"
        self.step("系统设置 公司抬头重复税号", company_duplicate)

        def company_default_delete():
            self.nav("/settings/rules")
            area = page.locator("#companyListArea")
            expect(area).to_contain_text("走查测试公司", timeout=20000)
            area.locator("tr", has_text="走查测试公司").first.get_by_role(
                "button", name="设为默认").click()
            expect(page.locator("#toast")).to_contain_text("已设为默认", timeout=15000)
            row = area.locator("tr", has_text="走查测试公司").first
            expect(row).to_contain_text("默认", timeout=20000)
            row.get_by_role("button", name="删除").click()
            expect(page.locator("#cfOk")).to_be_visible(timeout=10000)
            page.click("#cfOk")
            expect(area).not_to_contain_text("走查测试公司", timeout=20000)
            self.shot("17e_公司抬头_默认与删除")
            return "设为默认 + 删除均在页面生效"
        self.step("系统设置 公司抬头设为默认与删除", company_default_delete)

        # 敏感词：新增标签 → 保存 → 刷新后仍在（真实持久化）
        def sensitive_word():
            self.nav("/settings/rules")
            page.fill("#riskTagInput", "走查测试词")
            page.press("#riskTagInput", "Enter")
            page.get_by_role("button", name="保存风控设置").click()
            expect(page.locator("#riskMsg")).to_contain_text("已保存", timeout=15000)
            page.reload(wait_until="domcontentloaded")
            expect(page.locator("#riskTagBox")).to_contain_text("走查测试词", timeout=15000)
            self.shot("17c_敏感词_保存后持久化")
            return "敏感词已保存并在刷新后保留"
        self.step("系统设置 敏感词新增与持久化", sensitive_word)

        def risk_word_delete():
            self.nav("/settings/rules")
            box = page.locator("#riskTagBox")
            expect(box).to_contain_text("走查测试词", timeout=15000)
            box.locator("span", has_text="走查测试词").first.locator(
                "button[title='删除']").click()
            expect(box).not_to_contain_text("走查测试词", timeout=10000)
            # 顺带验证两个风控开关的保存与持久化
            page.locator("#riskWord").check()
            page.locator("#riskSeq").check()
            page.get_by_role("button", name="保存风控设置").click()
            expect(page.locator("#riskMsg")).to_contain_text("已保存", timeout=15000)
            page.reload(wait_until="domcontentloaded")
            expect(page.locator("#riskTagBox")).not_to_contain_text("走查测试词", timeout=15000)
            assert page.locator("#riskWord").is_checked() and page.locator("#riskSeq").is_checked(), \
                "风控开关刷新后未保持开启"
            self.shot("17f_敏感词删除_风控开关持久化")
            return "敏感词已删除且刷新后不复活；两个风控开关均已持久化"
        self.step("系统设置 敏感词删除与风控开关", risk_word_delete)

        def categories():
            self.goto_settings("categories")
            body = page.inner_text("body")
            self.shot("18_设置_分类字典")
            assert "新增分类" in body, "分类页缺少新增入口"
            return f"分类页正文{len(body)}字"
        self.step("系统设置 分类字典", categories)

        def category_crud():
            self.goto_settings("categories")
            page.fill("#newCatName", "走查专用类X9")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator("#pane-cats").get_by_role("button", name="新增分类").click()
            expect(page.locator("#sgCatTable")).to_contain_text("走查专用类X9", timeout=20000)
            row = page.locator("#sgCatTable tr", has_text="走查专用类X9").first
            row.get_by_role("button", name=re.compile("操作")).click()
            page.locator(".dropdown-menu.open").get_by_role("button", name="重命名").click()
            expect(page.locator("#pfInput")).to_be_visible(timeout=10000)
            page.fill("#pfInput", "走查专用类X9B")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#pfOk")
            expect(page.locator("#sgCatTable")).to_contain_text("走查专用类X9B", timeout=20000)
            row2 = page.locator("#sgCatTable tr", has_text="走查专用类X9B").first
            row2.get_by_role("button", name=re.compile("操作")).click()
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator(".dropdown-menu.open").get_by_role("button", name="禁用").click()
            expect(page.locator("#sgCatTable tr", has_text="走查专用类X9B").first).to_contain_text(
                "已禁用", timeout=20000)
            self.shot("18b_费用字典_增改禁用")
            return "新增→重命名→禁用 全部经真实点击生效"
        self.step("系统设置 费用字典增删改", category_crud)

        def team_page():
            self.goto_settings("team")
            body = page.inner_text("body")
            assert "admin" in body, "账号页未显示 admin"
            self.shot("19_设置_账号")
            return "账号页含 admin"
        self.step("系统设置 账号列表", team_page)

        def security():
            self.goto_settings("security")
            page.click('.tab[onclick*="sgTabStorage"]')
            expect(page.locator("#sgTabStorage")).to_have_class("tabpane active")
            self.shot("20_设置_存储与回收站")
            return "存储页可切换"
        self.step("系统设置 存储/回收站", security)

        def audit_log():
            self.goto_settings("security")
            page.click('.tab[onclick*="sgTabAudit"]')
            expect(page.locator("#sgTabAudit")).to_have_class(re.compile("active"), timeout=10000)
            page.get_by_role("button", name="查询", exact=True).first.click()
            rows = page.locator("#sgAuditTbody tr")
            expect(rows.first).to_be_visible(timeout=20000)
            body = page.locator("#sgAuditTbody").inner_text()
            self.shot("20b_审计日志")
            hits = [k for k in ("分类", "解除", "匹配", "备份") if k in body]
            assert hits, "审计日志没有本次操作留下的记录"
            return f"审计日志 {rows.count()} 条，命中关键词 {hits}"
        self.step("系统设置 审计日志", audit_log)

        # 删除 → 回收站 → 恢复
        def recycle_flow():
            self.nav("/invoices")
            page.locator('#invFilterForm input[name="q"]').fill("WALK2026003")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            row = page.locator("table tbody tr", has_text="WALK2026003").first
            row.get_by_role("button", name=re.compile("操作")).click()
            page.locator(".dropdown-menu.open").get_by_role(
                "button", name="删除", exact=True).click()
            expect(page.locator("#cfOk")).to_be_visible(timeout=10000)
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#cfOk")
            assert page.locator("table tbody tr", has_text="WALK2026003").count() == 0, \
                "删除后仍在列表"

            self.goto_settings("security")
            page.click('.tab[onclick*="sgTabStorage"]')
            expect(page.locator("#sgTabStorage")).to_have_class("tabpane active")
            rec = page.locator("#sgRecycleTbody tr", has_text="WALK2026003")
            expect(rec).to_be_visible(timeout=20000)
            self.shot("21_回收站_有记录")
            rec.get_by_role("button", name="恢复", exact=True).click()
            expect(page.locator("#sgRecycleTbody")).not_to_contain_text(
                "WALK2026003", timeout=20000)

            self.nav("/invoices")
            page.locator('#invFilterForm input[name="q"]').fill("WALK2026003")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.locator('#invFilterForm button[type="submit"]').click()
            assert page.locator("table tbody tr", has_text="WALK2026003").count() >= 1, \
                "恢复后未回到列表"
            self.shot("22_发票_恢复成功")
            return "删除→回收站→恢复→列表均正确"
        self.step("发票删除/回收站恢复闭环", recycle_flow)

        def plans_page():
            self.nav("/plans")
            mc = page.locator("#mc").inner_text().strip()
            cards = page.locator(".pl-card").count()
            self.shot("23_授权中心")
            assert re.match(r"^[0-9A-F]{4}(-[0-9A-F]{4}){3}$", mc), "机器码格式异常: " + mc
            assert cards == 3, f"套餐卡片数量异常: {cards}"
            return f"机器码={mc} 套餐卡片={cards}"
        self.step("授权中心 机器码/套餐卡片", plans_page)

        def help_page():
            self.nav("/help")
            body = page.inner_text("body")
            assert len(body) > 500, "帮助页内容过短"
            page.get_by_role("button", name=re.compile("复制微信号")).click()
            expect(page.get_by_role("button", name=re.compile("已复制"))).to_be_visible(
                timeout=10000)
            self.shot("24_帮助")
            return f"帮助页正文{len(body)}字，复制微信号有「已复制」反馈"
        self.step("帮助页 内容与复制微信号", help_page)

        def demo_page():
            resp = page.goto(self.base + "/demo/play", wait_until="domcontentloaded")
            assert resp is not None and resp.status == 200, \
                "演示页 HTTP " + str(resp.status if resp else None)
            page.wait_for_timeout(1500)
            broken = page.evaluate(
                "() => Array.from(document.images)"
                ".filter(i => i.complete && i.naturalWidth === 0)"
                ".map(i => i.getAttribute('src'))")
            anim = page.evaluate(
                "() => Array.from(document.querySelectorAll('*')).filter(e => {"
                " const s = getComputedStyle(e);"
                " return s.animationName && s.animationName !== 'none'; }).length")
            self.shot("25_演示页")
            return f"HTTP 200 破图={broken} CSS动画元素={anim}"
        self.step("演示页 /demo/play", demo_page)

    # ---------------- 免费版（--no-dev-mode）受限态 ----------------
    def run_restricted(self) -> None:
        page = self.page

        for label, path, marker in RESTRICTED_PAGES:
            def probe(path=path, label=label, marker=marker):
                self.nav(path)
                body = page.inner_text("body")
                assert "Internal Server Error" not in body, "页面出现 500"
                assert "Traceback" not in body, "页面泄露异常栈"
                assert marker in body, f"页面缺少关键内容「{marker}」"
                self.shot(label + "_免费版")
                return f"正文{len(body)}字"
            self.step("免费版 页面巡检 " + label, probe)

        def readonly_banner():
            self.nav("/")
            body = page.inner_text("body")
            plan = page.locator(".nav-plan").inner_text().strip()
            self.shot("26_免费版_只读横幅")
            assert "已进入只读模式" in body, "缺少只读模式横幅"
            assert "免费" in plan, "套餐徽标异常: " + plan
            return f"只读横幅可见，套餐徽标={plan}"
        self.step("免费版 只读模式横幅", readonly_banner)

        def readonly_read_ok():
            # 只读模式下读取全部放行：匹配中心 / 差异报告仍可正常打开（无锁、无 500）
            got = []
            for path, marker in (("/matches", "执行匹配"), ("/report", "匹配流水")):
                self.nav(path)
                body = page.inner_text("body")
                assert "Internal Server Error" not in body, path + " 出现 500"
                assert marker in body, path + " 缺少关键内容 " + marker
                got.append(path)
            self.shot("27_免费版_只读可读")
            return "只读模式下可读页面：" + "、".join(got)
        self.step("免费版 只读模式读取放行", readonly_read_ok)

        def rule_banner():
            self.nav("/settings/rules")
            body = page.inner_text("body")
            self.shot("28_免费版_规则页横幅")
            assert "升级" in body and ("体验已结束" in body or "免费" in body), \
                "免费版规则页没有升级引导"
            return "规则页出现免费版升级引导"
        self.step("免费版 规则页升级引导", rule_banner)


def main() -> int:
    ap = argparse.ArgumentParser(description="安装版全页面真机走查")
    ap.add_argument("--exe", default=str(DEFAULT_EXE), help="安装版 exe 路径")
    ap.add_argument("--out", default="", help="截图输出目录（默认 .screenshots/walkthrough_时间戳）")
    ap.add_argument("--no-dev-mode", action="store_true", help="关闭开发者模式（付费功能受限）")
    ap.add_argument("--only", default="", help="只跑步骤名包含该子串的用例（单项迭代用）")
    ap.add_argument("--keep", action="store_true", help="保留临时账套数据目录")
    args = ap.parse_args()

    exe = Path(args.exe)
    if not exe.is_file():
        print("找不到安装版：" + str(exe), file=sys.stderr)
        return 2

    # 单实例锁：仅探测是否已有实例，探测后立即释放（锁由桌面程序自己在运行时持有）
    try:
        from filelock import FileLock, Timeout
    except ImportError:
        FileLock = None
    if FileLock:
        probe_lock = FileLock(str(Path(tempfile.gettempdir()) / "FapiaoAssistant.lock"))
        try:
            probe_lock.acquire(timeout=0)
            probe_lock.release()
        except Timeout:
            print("已有发票报销核对助手实例在运行，请先关闭后再走查", file=sys.stderr)
            return 2

    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = Path(args.out) if args.out else Path(".screenshots") / f"walkthrough_{stamp}"
    out.mkdir(parents=True, exist_ok=True)

    root = Path(tempfile.mkdtemp(prefix="fapiao-walk-"))
    app_port, cdp_port = free_port(), free_port()
    env = os.environ.copy()
    env.update({
        "FAPIAO_DATA_DIR": str(root),
        "FAPIAO_PORT": str(app_port),
        "FAPIAO_GUI_DEBUG_PORT": str(cdp_port),
        "FAPIAO_SYNC": "OFF",
    })
    if not args.no_dev_mode:
        env["FAPIAO_DEV_MODE"] = "1"  # 仅解锁付费功能，不影响数据渲染

    base = f"http://127.0.0.1:{app_port}"
    proc = subprocess.Popen([str(exe)], cwd=str(exe.parent), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_url(base + "/health")
        wait_url(f"http://127.0.0.1:{cdp_port}/json/version")
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
            page = browser.contexts[0].pages[0]
            page.set_default_timeout(25000)

            walker = Walker(page, base, out, only=args.only, restricted=args.no_dev_mode)
            page.on("console", lambda m: walker.console_errors.append(m.text[:300])
                    if m.type == "error" else None)
            # 页面内未捕获异常（例如内联 onclick 里 ReferenceError）也必须留证
            page.on("pageerror", lambda e: walker.console_errors.append(
                "PAGEERROR " + str(e)[:300]))

            def on_resp(r):
                try:
                    if r.status >= 400 and not any(k in r.url for k in KNOWN_NOISE):
                        walker.bad_http.append(
                            f"{r.status} {r.request.method} {r.url.split(base)[-1]}")
                except Exception:
                    pass
            page.on("response", on_resp)

            walker.run()

            failed = [r for r in walker.results if not r["ok"]]
            summary = {
                "total": len(walker.results),
                "passed": len(walker.results) - len(failed),
                "failed": failed,
                "unexpected_http": sorted(set(walker.bad_http)),
                "console_errors": walker.console_errors[:30],
                "screenshots": walker.shots,
                "data_dir": str(root),
                "exe": str(exe),
                "dev_mode": not args.no_dev_mode,
                "only": args.only,
            }
            (out / "results.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
            print("\n===== SUMMARY =====", flush=True)
            print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
            print(f"\n截图目录：{out.resolve()}", flush=True)

            ok = not failed and not summary["unexpected_http"]
            return 0 if ok else 1
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        if not args.keep:
            import shutil
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
