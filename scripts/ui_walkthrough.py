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
    def __init__(self, page, base: str, out: Path):
        self.page = page
        self.base = base
        self.out = out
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
        page = self.page

        # 首次初始化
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
                rows.nth(i).get_by_role("button", name=re.compile("操作")).click()
                page.locator(".dropdown-menu.open").get_by_role(
                    "button", name="详情", exact=True).click()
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

        # 公司抬头：新增一次，再用同一税号添加，必须给出「已存在」提示（BUG-07 用户侧表现）
        def company_duplicate():
            page.click("#addCompanyBtn")
            page.fill("#cmName", "走查测试公司")
            page.fill("#cmTax", "91330100WALK00001X")
            page.click("#cmSave")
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

        def categories():
            self.goto_settings("categories")
            body = page.inner_text("body")
            self.shot("18_设置_分类字典")
            assert "新增分类" in body, "分类页缺少新增入口"
            return f"分类页正文{len(body)}字"
        self.step("系统设置 分类字典", categories)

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
            self.shot("24_帮助")
            assert len(body) > 500, "帮助页内容过短"
            return f"帮助页正文{len(body)}字"
        self.step("帮助页", help_page)

        def demo_page():
            resp = page.goto(self.base + "/demo/play", wait_until="domcontentloaded")
            assert resp is not None and resp.status == 200, \
                "演示页 HTTP " + str(resp.status if resp else None)
            page.wait_for_timeout(1500)
            broken = page.evaluate(
                "() => Array.from(document.images)"
                ".filter(i => i.complete && i.naturalWidth === 0)"
                ".map(i => i.getAttribute('src'))")
            self.shot("25_演示页")
            return f"HTTP 200 破图={broken}"
        self.step("演示页 /demo/play", demo_page)


def main() -> int:
    ap = argparse.ArgumentParser(description="安装版全页面真机走查")
    ap.add_argument("--exe", default=str(DEFAULT_EXE), help="安装版 exe 路径")
    ap.add_argument("--out", default="", help="截图输出目录（默认 .screenshots/walkthrough_时间戳）")
    ap.add_argument("--no-dev-mode", action="store_true", help="关闭开发者模式（付费功能受限）")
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

            walker = Walker(page, base, out)
            page.on("console", lambda m: walker.console_errors.append(m.text[:300])
                    if m.type == "error" else None)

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
