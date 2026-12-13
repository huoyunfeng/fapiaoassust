"""真实安装版桌面 UI 自动化：WebView2 + Windows 原生控件。

运行方式：pytest tests/test_desktop_ui.py -v
默认启动 D:\\FapiaoAssistant 下的安装版，并用独立临时数据目录初始化。
可用 FAPIAO_DESKTOP_EXE 指定其他安装包；不会读写正式账套。
"""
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

import pytest

pytest.importorskip("playwright")
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="桌面 UI 测试仅支持 Windows")

from filelock import FileLock, Timeout
from playwright.sync_api import expect, sync_playwright


ADMIN = "Admin@123456"
APP_EXE = Path(os.environ.get(
    "FAPIAO_DESKTOP_EXE", r"D:\FapiaoAssistant\发票报销核对助手.exe"))


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_url(url, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"等待桌面服务超时：{url}")


@pytest.fixture(scope="session")
def desktop(tmp_path_factory):
    """启动真实安装版，通过 CDP 接管其桌面 WebView2，而不是新建模拟浏览器。"""
    if not APP_EXE.exists():
        pytest.skip(f"未找到安装版：{APP_EXE}")
    lock = FileLock(str(Path(tempfile.gettempdir()) / "FapiaoAssistant.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        pytest.skip("另一个发票报销核对助手实例正在运行，请先关闭")
    else:
        lock.release()

    root = tmp_path_factory.mktemp("desktop-real-ui")
    app_port, cdp_port = _free_port(), _free_port()
    for isolated_dir in ("home", "appdata", "localappdata"):
        (root / isolated_dir).mkdir()
    env = os.environ.copy()
    env.update({
        "FAPIAO_DATA_DIR": str(root),
        "FAPIAO_PORT": str(app_port),
        "FAPIAO_GUI_DEBUG_PORT": str(cdp_port),
        "FAPIAO_DEV_MODE": "1",
        "FAPIAO_SYNC": "OFF",
        # 连备份状态、WebView2 Cookie/localStorage 等也限制在临时目录，
        # 避免测试读写真实用户目录中的任何应用状态。
        "HOME": str(root / "home"),
        "USERPROFILE": str(root / "home"),
        "APPDATA": str(root / "appdata"),
        "LOCALAPPDATA": str(root / "localappdata"),
    })
    proc = subprocess.Popen(
        [str(APP_EXE)], cwd=str(APP_EXE.parent), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{app_port}"
    session = {"proc": proc, "root": root, "base": base, "cdp": cdp_port, "env": env}
    try:
        _wait_url(base + "/health")
        _wait_url(f"http://127.0.0.1:{cdp_port}/json/version")
        with sync_playwright() as p:
            session["playwright"] = p
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
            session["browser"] = browser
            page = browser.contexts[0].pages[0]
            page.set_default_timeout(25000)
            session["page"] = page
            page.wait_for_url("**/setup", timeout=30000)
            page.fill("#suUsername", "admin")
            page.fill("#suName", "真实 UI 自动化")
            page.fill("#suPassword", ADMIN)
            page.fill("#suConfirm", ADMIN)
            page.click("#suBtn")
            expect(page.locator("#rcModal")).to_be_visible()
            page.check("#rcChecked")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#rcOk")
            expect(page).to_have_url(base + "/")
            yield session
    finally:
        # CDP 的 page.close 会让 pywebview 关闭事件等待驱动返回，容易互相等待；
        # 测试账套是一次性临时目录，直接结束被测进程即可，正式账套不受影响。
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(autouse=True)
def _recover_desktop_after_each(desktop):
    """单例失败后恢复首页，避免原生弹窗/遮罩影响后续独立用例。"""
    yield
    page = desktop["page"]
    if desktop["proc"].poll() is not None:
        return
    try:
        from pywinauto import Desktop, findwindows
        for handle in findwindows.find_windows(
                process=desktop["proc"].pid, title="选择文件夹"):
            Desktop(backend="uia").window(handle=handle).close()
    except Exception:
        pass
    try:
        page.goto(desktop["base"] + "/", wait_until="domcontentloaded", timeout=15000)
    except Exception:
        pass


def _nav(page, path):
    """从真实导航栏点击进入目标页面。"""
    hrefs = {
        "/": 'a[href="/"]',
        "/invoices": 'a[href="/invoices"]',
        "/reimburses": 'a[href="/reimburses"]',
        "/matches": 'a[href="/matches"]',
        "/report": 'a[href="/report"]',
        "/settings/rules": 'a[href="/settings/rules"]',
        "/settings/security": 'a[href="/settings/security"]',
        "/settings/team": 'a[href="/settings/team"]',
    }
    if path not in hrefs:
        raise ValueError(path)
    if path == "/settings/security" and not page.locator(hrefs[path]).count():
        _nav(page, "/settings/rules")
    if path == "/settings/team" and not page.locator(hrefs[path]).count():
        _nav(page, "/settings/rules")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click(hrefs[path])
    expect(page).to_have_url(re.compile(re.escape(path) + r"(?:\?.*)?$"))


def _logout(page, base):
    page.get_by_role("button", name="退出", exact=True).click()
    page.wait_for_url("**/login", wait_until="domcontentloaded")


def _login(page, base, username="admin", password=ADMIN):
    page.fill("#username", username)
    page.fill("#password", password)
    page.click("#loginBtn")
    page.wait_for_url("**/", timeout=25000, wait_until="domcontentloaded")


def _manual_invoice(page, number, amount="12.34"):
    _nav(page, "/invoices")
    keyword = page.locator('#invFilterForm input[name="q"]')
    if keyword.input_value():
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator("#invFilterForm").get_by_role("button", name="重置").click()
    page.get_by_role("button", name="人工录入", exact=True).click()
    modal = page.locator("#modal")
    modal.locator('[name="invoice_no"]').fill(number)
    modal.locator('[name="invoice_date"]').fill("2026-12-13")
    modal.locator('[name="total_amount"]').fill(amount)
    modal.locator('[name="buyer_name"]').fill("UI 自动化购买方")
    modal.locator('[name="seller_name"]').fill("UI 自动化销售方")
    modal.locator('[name="item_summary"]').fill("真实桌面交互测试")
    with page.expect_navigation(wait_until="domcontentloaded"):
        modal.get_by_role("button", name="保存", exact=True).click()
    page.locator('#invFilterForm input[name="q"]').fill(number)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text=number)).to_be_visible()


def _manual_reimburse(page, number, invoice_no="", amount="12.34"):
    _nav(page, "/reimburses")
    keyword = page.locator('#rebFilterForm input[name="q"]')
    if keyword.input_value():
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator("#rebFilterForm").get_by_role("button", name="重置").click()
    page.get_by_role("button", name="手动录入", exact=True).click()
    page.fill("#mNo", number)
    page.fill("#mSubmitter", "UI 测试员")
    page.fill("#mDate", "2026-12-13")
    page.fill("#mType", "测试费用")
    page.fill("#mAmount", amount)
    page.fill("#mInvoiceNo", invoice_no)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator("#manualEntry").get_by_role("button", name="保存", exact=True).click()
    page.locator('#rebFilterForm input[name="q"]').fill(number)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#rebFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text=number)).to_be_visible()


def _storage_tab(page):
    _nav(page, "/settings/security")
    page.click('.tab[onclick*="sgTabStorage"]')
    expect(page.locator("#sgTabStorage")).to_have_class("tabpane active")


def _choose_native_folder(pid, target):
    """驱动安装版弹出的 Windows IFileDialog，不调用后端替身。"""
    from pywinauto import Desktop, findwindows

    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 20
    handles = []
    while time.monotonic() < deadline:
        handles = findwindows.find_windows(process=pid, title="选择文件夹")
        if handles:
            break
        time.sleep(0.2)
    assert handles, "未出现 Windows 原生目录选择框"
    dlg = Desktop(backend="uia").window(handle=handles[0])
    edits = [e for e in dlg.descendants(control_type="Edit")
             if e.element_info.name == "文件夹:"]
    buttons = [b for b in dlg.descendants(control_type="Button")
               if b.element_info.name == "选择文件夹"]
    assert edits and buttons, "原生目录选择框控件不完整"
    edits[0].set_edit_text(str(target))
    buttons[0].click_input()
    # 对话框销毁在不同 Windows/WebView2 版本上可能稍有延迟；
    # 是否选择成功由调用方断言页面路径，不依赖窗口句柄消失时序。


def test_real_desktop_login_logout(desktop):
    page = desktop["page"]
    assert desktop["proc"].poll() is None
    expect(page).to_have_title("发票报销核对助手")
    _logout(page, desktop["base"])
    page.fill("#username", "admin")
    page.fill("#password", "wrong-password")
    page.click("#loginBtn")
    expect(page.locator("#loginErr")).to_be_visible()
    _login(page, desktop["base"])
    expect(page.locator("body")).to_contain_text("真实 UI 自动化")


def test_real_invoice_entry_detail_and_columns(desktop):
    page = desktop["page"]
    _manual_invoice(page, "UIENTRY001")
    row = page.locator("tr", has_text="UIENTRY001")
    row.locator("td.col-invoice_no").click()
    expect(page.locator("#drawerFields")).to_contain_text("UIENTRY001")
    page.locator("#invDrawer .drawer-close").click()

    page.get_by_role("button", name="⚙ 列设置").click()
    box = page.locator('#colSettingsPanel input[data-key="tax_amount"]')
    box.check()
    expect(page.locator("td.col-tax_amount").first).to_be_visible()
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("td.col-tax_amount").first).to_be_visible()


def test_real_upload_filter_and_pager_memory(desktop, tmp_path):
    page = desktop["page"]
    sample = Path("scripts/sample_invoices/inv_match.xml").read_text(encoding="utf-8")
    files = []
    for i in range(25):
        path = tmp_path / f"ui-upload-{i}.xml"
        content = sample.replace("241200000001", f"UIUPLOAD{i:04d}").replace(
            "2026-06-05", "2026-12-13")
        path.write_text(content, encoding="utf-8")
        files.append(str(path))

    _nav(page, "/invoices")
    page.get_by_role("button", name="上传发票文件", exact=True).click()
    page.locator('#modal input[name="files"]').set_input_files(files)
    with page.expect_navigation(wait_until="domcontentloaded", timeout=120000):
        page.locator("#modal").get_by_role("button", name="上传并解析").click()
    page.locator('#invFilterForm input[name="q"]').fill("UIUPLOAD")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator(".pager")).to_contain_text("共 25 条")

    page.locator(".pager select").select_option("custom")
    page.locator(".pager-custom-input").fill("7")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator(".pager-custom").get_by_role("button", name="确定").click()
    expect(page).to_have_url(re.compile(r".*page_size=7.*"))
    expect(page.locator(".pager")).to_contain_text("第 1 / 4 页")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator(".pager").get_by_role("button", name="下一页").click()
    expect(page).to_have_url(re.compile(r".*page=2.*"))
    expect(page.locator("tbody tr")).to_have_count(7)

    _nav(page, "/")
    _nav(page, "/invoices")
    expect(page).to_have_url(re.compile(r".*page_size=7.*"))
    expect(page.locator(".pager select")).to_have_value("custom")
    expect(page.locator(".pager-custom-input")).to_have_value("7")


def test_real_native_storage_migration(desktop):
    page = desktop["page"]
    source = desktop["root"] / "uploads"
    before = {str(p.relative_to(source)): p.stat().st_size
              for p in source.rglob("*") if p.is_file()} if source.exists() else {}
    target = desktop["root"] / "native-migrated-uploads"
    _storage_tab(page)
    page.get_by_role("button", name="选择目录", exact=True).click()
    _choose_native_folder(desktop["proc"].pid, target)
    expect(page.locator("#uploadPathNew")).to_have_text(str(target))
    expect(page.locator("#btnMigrate")).to_be_enabled()
    page.click("#btnMigrate")
    expect(page.locator("#modal")).to_contain_text("确认迁移全部附件")
    page.click("#cfOk")
    expect(page.locator("#uploadPathNow")).to_have_text(str(target), timeout=90000)
    expect(page.locator("#btnMigrate")).to_be_disabled()
    for relative, size in before.items():
        migrated = target / relative
        assert migrated.is_file(), f"迁移后缺少附件：{relative}"
        assert migrated.stat().st_size == size


def test_real_reimburse_template_crud(desktop):
    page = desktop["page"]
    _nav(page, "/reimburses")
    page.get_by_role("button", name="模板管理", exact=True).click()
    page.locator("#templateManager").get_by_role("button", name="新建模板").click()
    page.fill("#tplName", "UI 真实模板")
    page.fill("#tplDesc", "初始描述")
    with page.expect_response(lambda r: "/api/reimburses/templates" in r.url
                              and r.request.method == "GET"):
        page.locator("#templateEditor").get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#templateEditor")).not_to_be_visible()
    expect(page.locator("#templateList")).to_contain_text("UI 真实模板")

    row = page.locator("#templateList tr", has_text="UI 真实模板")
    row.get_by_role("button", name="编辑").click()
    page.fill("#tplDesc", "已通过真实桌面修改")
    with page.expect_response(lambda r: "/api/reimburses/templates" in r.url
                              and r.request.method == "GET"):
        page.locator("#templateEditor").get_by_role("button", name="保存", exact=True).click()
    expect(page.locator("#templateEditor")).not_to_be_visible()
    row = page.locator("#templateList tr", has_text="UI 真实模板")
    row.get_by_role("button", name="编辑").click()
    expect(page.locator("#tplDesc")).to_have_value("已通过真实桌面修改")
    page.locator("#templateEditor").get_by_role("button", name="取消").click()

    row = page.locator("#templateList tr", has_text="UI 真实模板")
    row.get_by_role("button", name="删除").click()
    page.click("#cfOk")
    expect(page.locator("#templateList")).not_to_contain_text("UI 真实模板")
    page.keyboard.press("Escape")


def test_real_match_and_report(desktop):
    page = desktop["page"]
    _manual_invoice(page, "UIMATCH001", "88.80")
    _manual_reimburse(page, "UIRMATCH001", "UIMATCH001", "88.80")
    _nav(page, "/matches")
    page.get_by_role("button", name=re.compile("执行匹配")).click()
    expect(page.locator("#recalcModalTitle")).to_contain_text("重算完成", timeout=90000)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#recalcGotoBtn")
    expect(page).to_have_url(re.compile(r".*/report.*"))
    page.fill("#qInput", "UIRMATCH001")
    matched = page.locator("#view-details tr", has_text="UIRMATCH001")
    expect(matched).to_be_visible(timeout=15000)
    expect(matched).to_contain_text("已匹配")


def test_real_reimburse_delete_and_recycle_restore(desktop):
    page = desktop["page"]
    _manual_reimburse(page, "UIDELETE001", amount="66.00")
    row = page.locator("tr", has_text="UIDELETE001")
    row.get_by_role("button", name="删除", exact=True).click()
    expect(page.locator("#modal")).to_contain_text("确认删除该报销单")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#cfOk")
    expect(page.locator("tr", has_text="UIDELETE001")).to_have_count(0)

    _storage_tab(page)
    recycled = page.locator("#sgRecycleTbody tr", has_text="UIDELETE001")
    expect(recycled).to_be_visible(timeout=30000)
    recycled.get_by_role("button", name="恢复", exact=True).click()
    expect(page.locator("#sgRecycleTbody")).not_to_contain_text("UIDELETE001")
    _nav(page, "/reimburses")
    page.locator('#rebFilterForm input[name="q"]').fill("UIDELETE001")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#rebFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text="UIDELETE001")).to_be_visible()


def test_real_native_export_and_reveal(desktop):
    page = desktop["page"]
    target = desktop["root"] / "native-exports"
    _storage_tab(page)
    page.get_by_role("button", name="选择保存目录", exact=True).click()
    _choose_native_folder(desktop["proc"].pid, target)
    expect(page.locator("#exportPathNow")).to_contain_text(str(target))

    _nav(page, "/invoices")
    page.get_by_role("button", name=re.compile("导出 Excel")).click()
    page.get_by_text("📊 导出全部数据", exact=True).click()
    expect(page.locator("#exportSaved")).to_be_visible(timeout=90000)
    expect(page.locator("#exportPct")).to_have_text("100%")
    expect(page.locator("#exportMsg")).to_contain_text("已导出")
    exported = list(target.rglob("*.xlsx"))
    assert exported, "真实界面导出后未找到 xlsx 文件"
    saved_path = page.evaluate("() => ExportProgress._savedPath")
    assert saved_path and Path(saved_path).is_file(), "导出按钮未保留真实文件路径"

    from pywinauto import Desktop, findwindows

    def explorer_states():
        return {h: Desktop(backend="uia").window(handle=h).window_text()
                for h in findwindows.find_windows(class_name="CabinetWClass")}

    before = explorer_states()
    page.click("#exportReveal")
    expected_title = exported[0].parent.name
    deadline = time.monotonic() + 15
    opened = set()
    while time.monotonic() < deadline:
        current = explorer_states()
        opened = {h for h, title in current.items()
                  if expected_title in title
                  and (h not in before or title != before[h])}
        if opened:
            break
        time.sleep(0.2)
    assert opened, f"资源管理器未定位到导出目录：{expected_title}"
    # 只关闭本次新开的窗口；若 Windows 复用了用户已有窗口，不强行关闭。
    for handle in opened - set(before):
        Desktop(backend="uia").window(handle=handle).close()


def test_real_employee_permission_boundary(desktop):
    page = desktop["page"]
    _nav(page, "/settings/team")
    page.get_by_role("button", name="添加成员", exact=True).click()
    page.fill("#nUser", "ui_employee")
    page.fill("#nName", "UI 员工")
    page.select_option("#nRole", "employee")
    page.fill("#nPwd", "Employee@123")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#createBtn")
    expect(page.locator("#userRows")).to_contain_text("ui_employee")

    _logout(page, desktop["base"])
    page.fill("#username", "ui_employee")
    page.fill("#password", "Employee@123")
    page.click("#loginBtn")
    page.wait_for_url(re.compile(r".*/(change-password)?$"), wait_until="domcontentloaded")
    if page.url.endswith("/change-password"):
        page.fill("#oldPwd", "Employee@123")
        page.fill("#newPwd", "Employee@1234")
        page.fill("#confirmPwd", "Employee@1234")
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click("#pwdBtn")
    expect(page.locator('a[href="/settings/rules"]')).to_have_count(0)
    _manual_invoice(page, "UIEMPLOYEE001", "18.00")
    expect(page.locator("body")).to_contain_text("UIEMPLOYEE001")
    page.locator('#invFilterForm input[name="q"]').fill("UIMATCH001")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator("body")).to_contain_text("暂无相关数据")
    expect(page.locator("tr", has_text="UIMATCH001")).to_have_count(0)

    _logout(page, desktop["base"])
    _login(page, desktop["base"])
    expect(page.locator('a[href="/settings/rules"]')).to_be_visible()
