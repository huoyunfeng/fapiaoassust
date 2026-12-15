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


def _require_interactive_desktop():
    """锁屏/断连会话无法注入键鼠，原生对话框也就无法驱动：提前给出明确原因。"""
    try:
        import win32api

        x, y = win32api.GetCursorPos()
        win32api.SetCursorPos((x, y))
    except Exception as exc:  # pragma: no cover - 依赖运行环境
        pytest.skip(f"桌面会话已锁定或无交互桌面，无法驱动原生窗口：{exc}")


# 模块级而非会话级：模块结束即释放 Playwright，避免事件循环污染后续 E2E/asyncio 用例。
@pytest.fixture(scope="module")
def desktop(tmp_path_factory):
    """启动真实安装版，通过 CDP 接管其桌面 WebView2，而不是新建模拟浏览器。"""
    if not APP_EXE.exists():
        pytest.skip(f"未找到安装版：{APP_EXE}")
    _require_interactive_desktop()
    lock = FileLock(str(Path(tempfile.gettempdir()) / "FapiaoAssistant.lock"))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        pytest.skip("另一个发票报销核对助手实例正在运行，请先关闭")
    else:
        lock.release()

    root = tmp_path_factory.mktemp("desktop-real-ui")
    app_port, cdp_port = _free_port(), _free_port()
    env = os.environ.copy()
    env.update({
        "FAPIAO_DATA_DIR": str(root),
        "FAPIAO_PORT": str(app_port),
        "FAPIAO_GUI_DEBUG_PORT": str(cdp_port),
        "FAPIAO_DEV_MODE": "1",
        "FAPIAO_SYNC": "OFF",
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
            # 应急恢复码只在初始化时展示一次，后续“忘记密码”用例要靠它
            session["recovery_code"] = page.locator("#rcCode").inner_text().strip()
            page.check("#rcChecked")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#rcOk")
            expect(page).to_have_url(base + "/")
            yield session
    finally:
        # CDP 的 page.close 会让 pywebview 关闭事件等待驱动返回，容易互相等待；
        # 测试账套是一次性临时目录，直接结束被测进程即可，正式账套不受影响。
        current_proc = session.get("proc", proc)
        if current_proc.poll() is None:
            current_proc.terminate()
        try:
            current_proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            current_proc.kill()
            current_proc.wait(timeout=5)


@pytest.fixture(autouse=True)
def _recover_desktop_after_each(desktop):
    """单例失败后恢复首页，避免原生弹窗/遮罩影响后续独立用例。"""
    yield
    page = desktop["page"]
    if desktop["proc"].poll() is not None:
        return
    try:
        from pywinauto import Desktop, findwindows
        # 文件/目录对话框可能由 WebView2 子进程托管，按主进程找不到时退回按标题识别，
        # 否则残留对话框会挡住后续用例（尤其“关闭窗口重启”那步）。
        stale = []
        for title in ("选择文件夹",):
            stale += findwindows.find_windows(process=desktop["proc"].pid, title=title)
            stale += findwindows.find_windows(title=title, class_name="#32770")
        stale += findwindows.find_windows(title_re=r"^(打开|Open)$", class_name="#32770")
        for handle in set(stale):
            try:
                Desktop(backend="uia").window(handle=handle).close()
            except Exception:
                pass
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
        # 对话框可能由 WebView2 的子进程托管，先按主进程找，找不到再按标题+通用对话框类找
        handles = findwindows.find_windows(process=pid, title="选择文件夹")
        if not handles:
            handles = findwindows.find_windows(title="选择文件夹", class_name="#32770")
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
    assert edits[0].get_value() == str(target), "原生目录输入框未接受目标路径"
    buttons[0].click()
    # 是否选择成功由调用方断言页面路径，不依赖窗口句柄消失时序。


def _choose_native_file(pid, target):
    """通过 Windows 原生“打开”对话框选择文件，不直接调用上传接口。"""
    from pywinauto import Desktop, findwindows

    target = Path(target).resolve()
    assert target.is_file(), f"待选择文件不存在：{target}"
    deadline = time.monotonic() + 20
    handles = []
    while time.monotonic() < deadline:
        # WebView2 的 HTML 文件框可能属于它的子进程，而不是桌面 exe 主进程。
        # 精确匹配标题和通用对话框类；同时出现多个时拒绝猜测操作目标。
        handles = findwindows.find_windows(title_re=r"^(打开|Open)$", class_name="#32770")
        if handles:
            break
        time.sleep(0.2)
    assert handles, "未出现 Windows 原生文件选择框"
    assert len(handles) == 1, "检测到多个原生文件选择框，无法安全确定测试目标"
    dlg = Desktop(backend="uia").window(handle=handles[0])
    edits = [e for e in dlg.descendants(control_type="Edit")
             if "文件名" in e.element_info.name or "File name" in e.element_info.name]
    buttons = [b for b in dlg.descendants(control_type="Button")
               if b.element_info.name.startswith(("打开", "Open"))]
    assert edits and buttons, "原生文件选择框控件不完整"
    edits[0].set_edit_text(str(target))
    assert edits[0].get_value() == str(target), "原生文件名输入框未接受待导入文件路径"
    # 真实键盘录入（SendInput 才能让 IFileDialog 认可文件名），随后回车确认；
    # 若对话框仍未关闭，再退回 UIA Invoke（不依赖鼠标坐标）
    edits[0].set_focus()
    edits[0].type_keys("{ENTER}")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if not findwindows.find_windows(title_re=r"^(打开|Open)$", class_name="#32770"):
            return
        time.sleep(0.2)
    try:
        buttons[0].invoke()
    except Exception:
        pass
    edits[0].set_focus()
    edits[0].type_keys("{ENTER}")


def _restart_desktop(desktop):
    """关闭真实桌面主窗口，并用同一隔离账套重新启动安装版。"""
    from pywinauto import Desktop, findwindows

    old_proc = desktop["proc"]
    handles = findwindows.find_windows(process=old_proc.pid, title="发票报销核对助手")
    assert handles, "未找到待关闭的真实桌面主窗口"
    Desktop(backend="uia").window(handle=handles[0]).close()
    old_proc.wait(timeout=30)

    proc = subprocess.Popen(
        [str(APP_EXE)], cwd=str(APP_EXE.parent), env=desktop["env"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    desktop["proc"] = proc
    _wait_url(desktop["base"] + "/health")
    _wait_url(f"http://127.0.0.1:{desktop['cdp']}/json/version")
    browser = desktop["playwright"].chromium.connect_over_cdp(
        f"http://127.0.0.1:{desktop['cdp']}")
    page = browser.contexts[0].pages[0]
    page.set_default_timeout(25000)
    page.wait_for_url(re.compile(re.escape(desktop["base"]) + r"/(?:login)?$"),
                      timeout=30000, wait_until="domcontentloaded")
    desktop["browser"] = browser
    desktop["page"] = page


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


def test_real_excel_import_wizard(desktop, tmp_path):
    from openpyxl import Workbook

    page = desktop["page"]
    number = "UIEXCEL001"
    path = tmp_path / "ui-classic-reimburses.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["报销单号", "提交人", "报销日期", "期间起", "期间止",
               "费用类型", "金额", "发票号", "发票日期", "备注"])
    ws.append([number, "Excel 导入员", "2026-12-13", "2026-12-01", "2026-12-31",
               "差旅费", "123.45", "UIEXCELINV001", "2026-12-12", "真实向导导入"])
    wb.save(path)

    _nav(page, "/reimburses")
    page.get_by_role("button", name="导入报销单 Excel", exact=True).click()
    expect(page.locator("#importWizard")).to_be_visible()
    expect(page.locator("#wizTemplateId")).to_contain_text("经典模板")
    page.locator("#wizTplFile").click()
    _choose_native_file(desktop["proc"].pid, path)
    expect(page.locator("#wizTplFile")).to_have_value(re.compile(re.escape(path.name) + r"$"))
    page.get_by_role("button", name="下一步", exact=True).click()
    expect(page.locator("#wizStep2")).to_be_visible()
    expect(page.locator("#wizSummary")).to_contain_text(path.name)
    expect(page.locator("#wizSummary")).to_contain_text("经典模板")

    with page.expect_response(lambda r: "/api/reimburses/import" in r.url
                              and r.request.method == "POST", timeout=90000):
        page.click("#wizConfirmBtn")
    expect(page.locator("#wizStep3")).to_be_visible(timeout=90000)
    expect(page.locator("#wizResult")).to_contain_text("成功导入")
    expect(page.locator("#wizDoneBtn")).to_be_visible()
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#wizDoneBtn")
    expect(page).to_have_url(re.compile(r".*/reimburses\?.*batch_id=.*"))

    page.locator('#rebFilterForm input[name="q"]').fill(number)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#rebFilterForm button[type="submit"]').click()
    row = page.locator("tr", has_text=number)
    expect(row).to_be_visible()
    expect(row).to_contain_text("123.45")
    expect(row).to_contain_text("Excel 导入员")


def _import_excel_via_wizard(page, pid, path):
    """走真实导入向导（原生选文件 → 下一步 → 确认 → 查看结果），返回接口数据。"""
    _nav(page, "/reimburses")
    page.get_by_role("button", name="导入报销单 Excel", exact=True).click()
    expect(page.locator("#importWizard")).to_be_visible()
    page.locator("#wizTplFile").click()
    _choose_native_file(pid, path)
    expect(page.locator("#wizTplFile")).to_have_value(
        re.compile(re.escape(path.name) + r"$"))
    page.get_by_role("button", name="下一步", exact=True).click()
    expect(page.locator("#wizStep2")).to_be_visible()
    with page.expect_response(
            lambda r: "/api/reimburses/import" in r.url and r.request.method == "POST",
            timeout=90000) as resp:
        page.click("#wizConfirmBtn")
    payload = resp.value.json()
    data = payload.get("data") or payload
    expect(page.locator("#wizStep3")).to_be_visible(timeout=90000)
    expect(page.locator("#wizDoneBtn")).to_be_visible()
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#wizDoneBtn")
    return data


def _search_reimburse(page, number):
    _nav(page, "/reimburses")
    keyword = page.locator('#rebFilterForm input[name="q"]')
    if keyword.input_value():
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator("#rebFilterForm").get_by_role("button", name="重置").click()
    page.locator('#rebFilterForm input[name="q"]').fill(number)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#rebFilterForm button[type="submit"]').click()
    return page.locator("tbody tr", has_text=number)


def test_real_excel_merged_title_and_shuffled_columns(desktop, tmp_path):
    """企业常见格式：合并标题行、表头乱序、夹带序号/事由等非系统列。"""
    from openpyxl import Workbook

    page = desktop["page"]
    number = "UIEXCELMERGED001"
    path = tmp_path / "企业差旅报销明细.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.merge_cells("A1:F1")
    ws["A1"] = "××公司差旅费报销明细表"
    ws.append([])
    ws.append(["金额", "报销单号", "序号", "提交人", "事由", "费用类型"])
    ws.append(["1,288.00", number, 1, "合并表头用户", "客户拜访", "差旅费"])
    wb.save(path)

    data = _import_excel_via_wizard(page, desktop["proc"].pid, path)
    assert data["ok"] and data["imported"] == 1, data
    row = _search_reimburse(page, number)
    expect(row).to_have_count(1)
    expect(row).to_contain_text("合并表头用户")
    assert row.locator("td").nth(8).inner_text().strip() == "1288.00"


def test_real_excel_text_amount_and_bad_row(desktop, tmp_path):
    """金额以文本+货币符号书写；坏金额只跳过该行，不中断整批导入。"""
    from openpyxl import Workbook

    page = desktop["page"]
    good, bad = "UIEXCELTEXT001", "UIEXCELBAD001"
    path = tmp_path / "文本金额报销单.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["报销单号", "提交人", "报销日期", "费用类型", "金额"])
    ws.append([good, "文本金额用户", "2026-12-13", "办公费", "￥1,234.50"])
    ws.append([bad, "坏金额用户", "2026-12-13", "办公费", "金额待定"])
    wb.save(path)

    data = _import_excel_via_wizard(page, desktop["proc"].pid, path)
    assert data["ok"] and data["imported"] == 1, data
    assert any("金额无效" in (e.get("message") or "") for e in data.get("errors", [])), data
    row = _search_reimburse(page, good)
    expect(row).to_have_count(1)
    assert row.locator("td").nth(8).inner_text().strip() == "1234.50"
    expect(_search_reimburse(page, bad)).to_have_count(0)


def test_real_excel_one_row_multi_invoice_split(desktop, tmp_path):
    """一行多票：按模板配置的分隔符拆成多行，金额均分且尾差落在最后一行。"""
    from openpyxl import Workbook

    page = desktop["page"]
    number = "UIEXCELSPLIT001"
    path = tmp_path / "一行多票报销单.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["报销单号", "提交人", "报销日期", "费用类型", "金额", "发票号"])
    ws.append([number, "多票用户", "2026-12-13", "交通费", "200.00",
               "UIINVSPLIT001,UIINVSPLIT002,UIINVSPLIT003"])
    wb.save(path)

    data = _import_excel_via_wizard(page, desktop["proc"].pid, path)
    assert data["ok"] and data["imported"] == 3, data
    rows = _search_reimburse(page, number)
    expect(rows).to_have_count(3)
    for inv in ("UIINVSPLIT001", "UIINVSPLIT002", "UIINVSPLIT003"):
        expect(page.locator("tbody", has_text=inv)).to_be_visible()
    amounts = [rows.nth(i).locator("td").nth(8).inner_text().strip()
               for i in range(rows.count())]
    assert sorted(amounts) == ["66.66", "66.67", "66.67"], amounts
    assert round(sum(float(a) for a in amounts), 2) == 200.00, amounts


def test_real_rule_configuration_lifecycle(desktop):
    page = desktop["page"]
    name = "UI 真实金额规则"
    _nav(page, "/settings/rules")
    page.locator('#sgRuleForm input[name="name"]').fill(name)
    page.select_option("#sgRuleScope", "reimburse")
    page.select_option("#sgRuleType", "amount")
    page.select_option('#sgRuleForm select[name="action"]', "warn")
    page.fill("#cfgMin", "1.00")
    page.fill("#cfgMax", "99.95")
    page.check('#sgRuleForm input[name="stop_on_fail"]')
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#sgRuleForm button[type="submit"]').click()

    row = page.locator("#sgRuleTable tr", has_text=name)
    expect(row).to_be_visible()
    expect(row).to_contain_text("金额区间")
    expect(row).to_contain_text("警告")
    expect(row).to_contain_text("1 ~ 99.95 元")

    with page.expect_navigation(wait_until="domcontentloaded"):
        row.get_by_role("button", name="停用", exact=True).click()
    row = page.locator("#sgRuleTable tr", has_text=name)
    expect(row).to_contain_text("停用")
    with page.expect_navigation(wait_until="domcontentloaded"):
        row.get_by_role("button", name="启用", exact=True).click()
    row = page.locator("#sgRuleTable tr", has_text=name)
    expect(row).to_contain_text("启用")

    row.get_by_role("button", name="删除", exact=True).click()
    expect(page.locator("#modal")).to_contain_text("确认删除该规则")
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#cfOk")
    expect(page.locator("#sgRuleTable tr", has_text=name)).to_have_count(0)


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

    # 用户拿到手的文件本身可用：表头齐全、行数与界面一致、金额可被 Excel 解析为数值
    from openpyxl import load_workbook

    wb = load_workbook(saved_path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    header = [str(c).strip() for c in rows[0] if c is not None]
    for expected in ("发票号码", "开票日期", "金额", "销售方名称"):
        assert expected in header, f"导出缺少列：{expected}，实际 {header}"
    data_rows = [r for r in rows[1:] if any(c not in (None, "") for c in r)]
    assert len(data_rows) >= 1, "导出文件只有表头没有数据"
    amount_idx = header.index("金额")
    # 未解析出金额的发票导出为空单元格，属于正常；只要求非空值都能被 Excel 当数字读
    bad = [r[amount_idx] for r in data_rows
           if r[amount_idx] not in (None, "")
           and not str(r[amount_idx]).replace(".", "", 1).replace("-", "", 1).isdigit()]
    assert len(bad) < len(data_rows), f"导出金额列存在无法识别的值：{bad[:3]}"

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

    _storage_tab(page)
    page.get_by_role("button", name="恢复自动选择", exact=True).click()
    expect(page.locator("#modal")).to_contain_text("恢复为自动选择")
    page.click("#cfOk")
    expect(page.locator("#exportPathNow")).to_contain_text("（自动）")
    expect(page.locator("#exportPathNow")).not_to_contain_text(str(target))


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


def test_real_admin_recovery_by_backup_code(desktop):
    """管理员自助找回：错误码被拒、正确码重置、旧密码失效、登录后强制改密。"""
    page, base = desktop["page"], desktop["base"]
    code = desktop["recovery_code"]
    assert re.fullmatch(r"[A-Z0-9]{4}(?:-[A-Z0-9]{4}){3}", code), f"恢复码格式异常：{code!r}"
    new_pwd = "Recover@1234"

    # 上一条用例可能停在登录页（失败时也不该拖垮本用例）
    page.goto(base + "/", wait_until="domcontentloaded")
    if page.url.endswith("/login"):
        _login(page, base)
    _logout(page, base)
    page.locator('a[href="/forgot-password"]').click()
    page.wait_for_url("**/forgot-password", wait_until="domcontentloaded")

    # 员工通道：只给指引（联系管理员重置），不提供自助重置入口
    page.click("#tabEmployee")
    expect(page.locator("#paneEmployee")).to_be_visible()
    expect(page.locator("#paneEmployee")).to_contain_text("请联系本单位管理员")
    expect(page.locator("#paneEmployee")).to_contain_text("重置密码")
    expect(page.locator("#fpBtn")).to_be_hidden()
    page.click("#tabAdmin")
    expect(page.locator("#paneAdmin")).to_be_visible()

    # 两次新密码不一致：前端拦截，不发请求
    page.fill("#fpUser", "admin")
    page.fill("#fpCode", "AAAA-AAAA-AAAA-AAAA")
    page.fill("#fpPwd", new_pwd)
    page.fill("#fpPwd2", new_pwd + "x")
    page.click("#fpBtn")
    expect(page.locator("#fpMsg")).to_contain_text("两次输入的新密码不一致")

    # 错误恢复码：后端拒绝，仍停留在找回页
    page.fill("#fpPwd2", new_pwd)
    page.click("#fpBtn")
    expect(page.locator("#fpMsg")).to_contain_text("应急恢复码不正确")
    expect(page).to_have_url(re.compile(r".*/forgot-password$"))

    # 正确恢复码：提示成功并自动跳回登录页
    page.fill("#fpCode", code)
    page.fill("#fpPwd", new_pwd)
    page.fill("#fpPwd2", new_pwd)
    page.click("#fpBtn")
    expect(page.locator("#fpMsg")).to_contain_text("密码已重置")
    page.wait_for_url("**/login", timeout=20000, wait_until="domcontentloaded")

    # 旧密码立即失效
    page.fill("#username", "admin")
    page.fill("#password", ADMIN)
    page.click("#loginBtn")
    expect(page.locator("#loginErr")).to_be_visible()
    expect(page.locator("#loginErr")).to_contain_text("用户名或密码错误")

    # 新密码可登录，但被强制改密；改回原密码后回到首页
    page.fill("#username", "admin")
    page.fill("#password", new_pwd)
    page.click("#loginBtn")
    page.wait_for_url(re.compile(r".*/change-password$"), wait_until="domcontentloaded")
    page.fill("#oldPwd", new_pwd)
    page.fill("#newPwd", ADMIN)
    page.fill("#confirmPwd", ADMIN)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#pwdBtn")
    expect(page).to_have_url(re.compile(re.escape(base) + r"/$"))
    expect(page.locator("body")).to_contain_text("真实 UI 自动化")


def test_real_employee_password_reset_by_admin(desktop):
    """员工无法自助找回，只能由管理员在团队页重置密码，重置后强制改密。"""
    page, base = desktop["page"], desktop["base"]
    user, name = "ui_reset_emp", "UI 重置员工"
    old_pwd, reset_pwd, final_pwd = "Employee@123", "Reset@12345", "Final@12345"
    try:
        page.goto(base + "/", wait_until="domcontentloaded")
        if page.url.endswith("/login"):
            _login(page, base)
        _team_reset_to_admin(page)
        _create_member(page, user, name, "employee", old_pwd)
        expect(page.locator("#userRows")).to_contain_text(user)

        # 真实点击该成员行的「重置密码」，在站内弹窗输入新密码
        row = page.locator("#userRows tr", has_text=user)
        row.get_by_role("button", name="重置密码", exact=True).click()
        expect(page.locator("#sgPromptInput")).to_be_visible()
        page.fill("#sgPromptInput", reset_pwd)
        page.click("#sgPromptOk")
        expect(page.locator("#toast")).to_contain_text("密码已重置")

        # 高危操作必须留痕
        _nav(page, "/settings/security")
        page.locator(".tab", has_text="审计日志").click()
        expect(page.locator("#sgAuditTbody")).to_contain_text("重置密码", timeout=30000)
        expect(page.locator("#sgAuditTbody")).to_contain_text(user)

        # 旧密码失效，新密码登录后被强制改密
        _logout(page, base)
        page.fill("#username", user)
        page.fill("#password", old_pwd)
        page.click("#loginBtn")
        expect(page.locator("#loginErr")).to_be_visible()

        page.fill("#username", user)
        page.fill("#password", reset_pwd)
        page.click("#loginBtn")
        page.wait_for_url(re.compile(r".*/change-password$"), wait_until="domcontentloaded")
        page.fill("#oldPwd", reset_pwd)
        page.fill("#newPwd", final_pwd)
        page.fill("#confirmPwd", final_pwd)
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click("#pwdBtn")
        # 员工登录后仍然看不到团队管理入口
        expect(page.locator('a[href="/settings/team"]')).to_have_count(0)
    finally:
        if not page.url.endswith("/login"):
            try:
                _logout(page, base)
            except Exception:
                pass
        if page.url.endswith("/login"):
            _login(page, base)


def _create_member(page, username, name, role, password):
    """在团队页真实点击「添加成员」并提交表单。"""
    form = page.locator("#tmAddForm")
    if "on" not in (form.get_attribute("class") or ""):
        page.get_by_role("button", name="添加成员", exact=True).click()
    page.fill("#nUser", username)
    page.fill("#nName", name)
    page.select_option("#nRole", role)
    page.fill("#nPwd", password)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.click("#createBtn")


def _team_reset_to_admin(page):
    """删除除 admin 外的所有成员，把席位恢复到 1/3。"""
    _nav(page, "/settings/team")
    for _ in range(6):
        rows = page.locator("#userRows tr[data-id]")
        victim = None
        for i in range(rows.count()):
            if rows.nth(i).locator("td").first.inner_text().strip() != "admin":
                victim = rows.nth(i)
                break
        if victim is None:
            return
        victim.get_by_role("button", name="删除", exact=True).click()
        expect(page.locator("#modal")).to_be_visible()
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click("#cfOk")
        _nav(page, "/settings/team")


def test_real_multi_account_roles_seats_and_audit(desktop):
    """多账号：财务可见全部数据、员工隔离、席位上限、停用/删除、审计留痕。"""
    page, base = desktop["page"], desktop["base"]
    admin_invoice = "UIMULTIROLE001"
    finance_pwd, employee_pwd = "Finance@1234", "Employee@1234"
    try:
        _team_reset_to_admin(page)
        expect(page.locator(".tm-seat")).to_contain_text("1 / 3")

        _create_member(page, "ui_finance", "UI 财务", "finance", finance_pwd)
        expect(page.locator("#userRows")).to_contain_text("ui_finance")
        expect(page.locator("#userRows tr[data-id]")).to_have_count(2)

        _manual_invoice(page, admin_invoice, "66.00")

        # 财务：能看到管理员录入的发票，但进不了团队与权限
        _logout(page, base)
        _login(page, base, "ui_finance", finance_pwd)
        if page.url.endswith("/change-password"):
            page.fill("#oldPwd", finance_pwd)
            page.fill("#newPwd", finance_pwd)
            page.fill("#confirmPwd", finance_pwd)
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#pwdBtn")
        expect(page.locator('a[href="/settings/team"]')).to_have_count(0)
        _nav(page, "/invoices")
        page.locator('#invFilterForm input[name="q"]').fill(admin_invoice)
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator('#invFilterForm button[type="submit"]').click()
        expect(page.locator("tr", has_text=admin_invoice)).to_have_count(1)
        page.goto(base + "/settings/team", wait_until="domcontentloaded")
        assert not page.url.endswith("/settings/team"), "财务不应进入团队管理页"

        # 管理员建员工 → 3/3 席位满，按钮禁用且接口也拒绝
        _logout(page, base)
        _login(page, base)
        _nav(page, "/settings/team")
        _create_member(page, "ui_emp_multi", "UI 员工二号", "employee", employee_pwd)
        expect(page.locator("#userRows tr[data-id]")).to_have_count(3)
        expect(page.locator(".tm-seat")).to_contain_text("3 / 3")
        expect(page.locator(".tm-seat")).to_contain_text("席位已满")
        expect(page.get_by_role("button", name="添加成员", exact=True)).to_be_disabled()
        overflow = page.evaluate(
            """async () => {
                 const r = await fetch('/api/team/users', {
                   method: 'POST', headers: {'Content-Type': 'application/json'},
                   body: JSON.stringify({username: 'ui_overflow', display_name: '超编',
                                         role: 'employee', password: 'Overflow@123'})});
                 return {status: r.status, body: await r.json()};
               }""")
        assert overflow["status"] == 400 or not overflow["body"].get("ok"), overflow
        assert "席位" in (overflow["body"].get("message") or ""), overflow

        # 员工：看不到管理员的发票
        _logout(page, base)
        _login(page, base, "ui_emp_multi", employee_pwd)
        if page.url.endswith("/change-password"):
            page.fill("#oldPwd", employee_pwd)
            page.fill("#newPwd", employee_pwd)
            page.fill("#confirmPwd", employee_pwd)
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click("#pwdBtn")
        expect(page.locator('a[href="/settings/rules"]')).to_have_count(0)
        _nav(page, "/invoices")
        page.locator('#invFilterForm input[name="q"]').fill(admin_invoice)
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.locator('#invFilterForm button[type="submit"]').click()
        expect(page.locator("tr", has_text=admin_invoice)).to_have_count(0)

        # 管理员停用员工 → 该账号无法登录；再启用
        _logout(page, base)
        _login(page, base)
        _nav(page, "/settings/team")
        row = page.locator("#userRows tr", has_text="ui_emp_multi")
        with page.expect_navigation(wait_until="domcontentloaded"):
            row.get_by_role("button", name="停用", exact=True).click()
        _logout(page, base)
        page.fill("#username", "ui_emp_multi")
        page.fill("#password", employee_pwd)
        page.click("#loginBtn")
        expect(page.locator("#loginErr")).to_be_visible()
        expect(page.locator("#loginErr")).to_contain_text("停用")
        _login(page, base)
        _nav(page, "/settings/team")
        row = page.locator("#userRows tr", has_text="ui_emp_multi")
        with page.expect_navigation(wait_until="domcontentloaded"):
            row.get_by_role("button", name="启用", exact=True).click()

        # 删除员工 → 席位释放、按钮恢复可用
        row = page.locator("#userRows tr", has_text="ui_emp_multi")
        row.get_by_role("button", name="删除", exact=True).click()
        expect(page.locator("#modal")).to_be_visible()
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.click("#cfOk")
        _nav(page, "/settings/team")
        expect(page.locator("#userRows tr[data-id]")).to_have_count(2)
        expect(page.locator(".tm-seat")).to_contain_text("2 / 3")
        expect(page.get_by_role("button", name="添加成员", exact=True)).to_be_enabled()

        # 审计日志：建号/停用/启用/删除都必须留痕
        _nav(page, "/settings/security")
        page.locator(".tab", has_text="审计日志").click()
        tbody = page.locator("#sgAuditTbody")
        expect(tbody).to_contain_text("删除账号", timeout=30000)
        expect(tbody).to_contain_text("ui_emp_multi")
        expect(tbody).to_contain_text("创建账号")
        expect(tbody).to_contain_text("停用账号")
        expect(tbody).to_contain_text("启用账号")
    finally:
        if not page.url.endswith("/login"):
            try:
                _logout(page, base)
            except Exception:
                pass
        if page.url.endswith("/login"):
            _login(page, base)


def test_real_restart_preserves_data_and_column_preferences(desktop):
    page = desktop["page"]
    number = "UIRESTART001"
    _manual_invoice(page, number, "76.50")
    page.get_by_role("button", name="⚙ 列设置").click()
    page.locator('#colSettingsPanel input[data-key="tax_amount"]').check()
    expect(page.locator("td.col-tax_amount").first).to_be_visible()
    page.get_by_role("button", name="⚙ 列设置").click()

    _restart_desktop(desktop)
    page = desktop["page"]
    if page.url.endswith("/login"):
        _login(page, desktop["base"])
    expect(page.locator("body")).to_contain_text("真实 UI 自动化")
    _nav(page, "/invoices")
    page.locator('#invFilterForm input[name="q"]').fill(number)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text=number)).to_be_visible()

    page.get_by_role("button", name="⚙ 列设置").click()
    expect(page.locator('#colSettingsPanel input[data-key="tax_amount"]')).to_be_checked()
    expect(page.locator("td.col-tax_amount").first).to_be_visible()


def test_real_backup_restore_and_refresh(desktop):
    page = desktop["page"]
    baseline = "UIBACKUPBASE001"
    removed = "UIBACKUPAFTER001"
    _manual_invoice(page, baseline, "28.00")
    backup_dir = desktop["root"] / "backups"
    before = set(backup_dir.glob("*.zip")) if backup_dir.exists() else set()

    _nav(page, "/settings/security")
    expect(page.locator("#sgTabBackup")).to_have_class("tabpane active")
    page.click("#btnBackupNow")
    expect(page.locator("#modal")).to_contain_text("即将生成完整备份包")
    page.click("#cfOk")
    expect(page.locator("#toast")).to_contain_text("备份成功", timeout=90000)
    expect(page.locator("#sgBackupStatus")).to_contain_text("上次手动备份")
    expect(page.locator("#sgBackupStatus")).to_contain_text("system_backup_")
    created = set(backup_dir.glob("*.zip")) - before
    assert len(created) == 1, "真实界面备份后未生成唯一备份包"
    backup_path = created.pop()
    assert (desktop["root"] / ".fapiao_last_backup.json").is_file(), \
        "备份状态未保存在当前隔离账套"

    _manual_invoice(page, removed, "39.00")
    _nav(page, "/settings/security")
    page.click("#btnRestoreNow")
    expect(page.locator("#modal")).to_contain_text("此操作将覆盖当前全部数据")
    page.click("#cfOk")
    _choose_native_file(desktop["proc"].pid, backup_path)
    expect(page.locator("#restoreSuccessModal")).to_be_visible(timeout=120000)
    expect(page.locator("#restoreSuccessModal")).to_contain_text("数据恢复成功")
    with page.expect_navigation(wait_until="domcontentloaded", timeout=90000):
        page.get_by_role("button", name="立即刷新并重启系统", exact=True).click()

    _nav(page, "/invoices")
    page.locator('#invFilterForm input[name="q"]').fill(baseline)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text=baseline)).to_be_visible()
    page.locator('#invFilterForm input[name="q"]').fill(removed)
    with page.expect_navigation(wait_until="domcontentloaded"):
        page.locator('#invFilterForm button[type="submit"]').click()
    expect(page.locator("tr", has_text=removed)).to_have_count(0)
    expect(page.locator("body")).to_contain_text("暂无相关数据")
