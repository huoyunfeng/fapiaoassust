"""登录、角色隔离与商业化拦截中间件。

职责（对应设计第四部分）：
1. 首次启动无账号 -> 只能访问初始化页；
2. 未登录 -> 页面跳登录，接口返回 401；
3. 普通员工：只保留「仪表盘 / 我的发票」，其余页面与写接口一律 403；
4. 免费体验版：体验期内**全部高级能力放行**（匹配/报销单/差异报告/导出/风控/自定义字典），
   50 张发票 + 1 份报销单用尽后统一返回 403 TRIAL_EXPIRED；
5. 团队管理：仅管理员，且要求企业版。
"""
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.infra.request_context import set_current_operator
from app.service import auth_service, backup_service, license_service

PUBLIC_PAGES = {"/login", "/setup", "/forgot-password", "/recover", "/health",
                # 演示页免登录：客户可直接点开看效果，不触达任何业务数据
                "/demo/play", "/demo/qr.png"}
PUBLIC_API = {
    "/api/auth/login", "/api/auth/setup", "/api/auth/forgot", "/api/auth/recover",
    "/api/auth/logout",
    # 桌面端优雅退出：仅启动器持有随机令牌，鉴权在接口内部完成
    "/api/_shutdown",
}
# 员工可访问页面（其余业务页面均需财务及以上）
EMPLOYEE_PAGES = {"/", "/invoices", "/plans", "/recovery-code",
                  "/change-password", "/help"}
EMPLOYEE_API_PREFIX = (
    "/api/auth/", "/api/license/status", "/api/license/plans",
    "/api/dashboard/expense-breakdown",
    "/api/invoices/upload", "/api/invoices/manual", "/api/invoices/",
)
# 员工允许的写接口（仅发票上传与手工录入；分类修改/删除等均属财务操作）
EMPLOYEE_WRITE_PREFIX = (
    "/api/auth/", "/api/invoices/upload", "/api/invoices/manual",
)
FREE_BLOCKED = (
    # 导出必须排在 /api/report 之前，否则会被 report 能力先匹配
    ("/api/invoices/export", "export"), ("/api/report/export", "export"),
    ("/api/match", "matching"), ("/matches", "matching"),
    ("/api/reimburses", "reimburse"), ("/reimburses", "reimburse"),
    ("/api/report", "report"), ("/report", "report"),
    ("/api/rules", "rules"),
    ("/api/audit", "audit"),
    ("/api/handover", "handover"),
)
# 只读模式下仍允许的写接口（续费激活、退出等系统动作）
# 查看/导出/下载备份都是 GET，天然放行；**恢复备份**（POST）必须禁止：
# 只读期若允许整库覆盖，等于给了绕过授权的后门。
READONLY_WRITE_WHITELIST = (
    "/api/auth/", "/api/license/", "/api/payment/", "/api/_shutdown",
)
# 只读期子设备整机锁定：业务数据一律不可访问，但必须保留重新绑定/续费入口，
# 否则父设备续费后子设备永远无法重新激活（死锁）。
SUB_LOCK_ALLOW_PAGES = {"/plans", "/help", "/change-password", "/health"}
SUB_LOCK_ALLOW_API = ("/api/auth/", "/api/license/", "/api/payment/", "/api/_shutdown")
# 会员能力的中文名（403 提示 / 升级引导用词一致）
FREE_FEATURE_CN = {"matching": "智能匹配中心", "reimburse": "报销单管理",
                   "report": "差异报告", "export": "数据导出", "team": "团队与权限",
                   "rules": "智能风控规则", "audit": "审计日志",
                   "handover": "数据交接包", "custom_categories": "自定义费用字典"}


def _html_403(message: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><meta charset="utf-8"><title>无权限</title>
        <div style="font-family:system-ui;padding:60px;text-align:center;color:#303133">
        <h2 style="font-size:18px">无权限访问</h2>
        <p style="color:#909399;margin-top:10px">{message}</p>
        <a href="/" style="display:inline-block;margin-top:20px;color:#2563eb">返回仪表盘</a>
        </div>""",
        status_code=403,
    )


def _is_api(path: str) -> bool:
    return path.startswith("/api/")


def _trial_expired_json() -> JSONResponse:
    """免费体验已结束：统一 403 TRIAL_EXPIRED，前端据此弹「升级买断」遮罩。"""
    risks = license_service.trial_risks()
    return JSONResponse(
        {"ok": False, "code": "TRIAL_EXPIRED", "risks": risks,
         "msg": "免费体验已结束",
         "message": (f"50张发票全流程体验已结束。系统为您发现了 {risks} 处风险。"
                     "升级 199 元买断版，无限次使用。")},
        status_code=403)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        user = auth_service.user_from_request(request)
        request.state.user = user
        # 写入请求级操作人：审计/状态日志以其为准，前端传值仅作兜底
        set_current_operator((user or {}).get("username") or "")

        # 0. 数据恢复期间排空其他请求：恢复会强制断开所有数据库连接并替换文件，
        #    此时继续处理业务请求只会抛 "closed database"/锁错误。
        if backup_service.is_restoring() and not (
                path in ("/health", "/api/_shutdown", "/api/backup/status")
                or path.startswith(("/api/tasks/", "/api/auth/"))):
            message = "系统正在恢复数据，请稍候（页面会在恢复完成后自动刷新）"
            if _is_api(path):
                return JSONResponse({"ok": False, "code": "RESTORING",
                                     "message": message}, status_code=503)
            return HTMLResponse(
                f"""<!doctype html><meta charset="utf-8"><title>恢复中</title>
                <div style="font-family:system-ui;padding:60px;text-align:center;color:#303133">
                <h2 style="font-size:18px">系统正在恢复数据</h2>
                <p style="color:#909399;margin-top:10px">{message}</p>
                </div>""",
                status_code=503)

        # 1. 首次启动：没有账号时只允许初始化
        if not auth_service.has_users():
            if path in ("/setup", "/api/auth/setup", "/health"):
                return await call_next(request)
            return (JSONResponse({"ok": False, "message": "系统尚未初始化"},
                                 status_code=401)
                    if _is_api(path) else RedirectResponse("/setup"))

        # 2. 公开路由
        if path in PUBLIC_PAGES or path in PUBLIC_API:
            return await call_next(request)

        if not user:
            if _is_api(path):
                return JSONResponse({"ok": False, "code": "NO_LOGIN",
                                     "message": "登录已失效，请重新登录"},
                                    status_code=401)
            next_q = f"?next={path}" if path and path != "/" else ""
            return RedirectResponse(f"/login{next_q}")

        # 3. 首次初始化必须确认已保存恢复码（客户端弹窗 + 服务端兜底）
        if (user.get("role") == "admin" and auth_service.recovery_pending()
                and path not in ("/recovery-code", "/logout")
                and not path.startswith("/api/auth/")):
            if _is_api(path):
                return JSONResponse({"ok": False, "code": "RECOVERY_ACK",
                                     "message": "请先确认已保存应急恢复码"},
                                    status_code=428)
            return RedirectResponse("/recovery-code")

        # 4a. 强制改密：密码被重置后，除改密/退出外的入口一律拦截
        if user.get("must_change_pwd") and path not in ("/change-password", "/logout") \
                and not path.startswith("/api/auth/"):
            if _is_api(path):
                return JSONResponse({"ok": False, "code": "CHANGE_PASSWORD",
                                     "message": "请先修改初始密码"},
                                    status_code=428)
            return RedirectResponse("/change-password")

        # 4. 员工数据隔离：只放行仪表盘 / 我的发票，禁止任何删改
        if user.get("role") == "employee":
            if path.startswith("/api/"):
                # 员工无权接触财务侧数据（报销单 / 报告 / 导出 / 匹配）
                if path.startswith(("/api/reimburses", "/api/report",
                                    "/api/reports", "/api/match", "/api/matches",
                                    "/api/invoices/export", "/api/settings",
                                    "/api/audit")):
                    return JSONResponse({"ok": False, "message": "无权限访问该接口"},
                                        status_code=403)
                mutating = request.method not in ("GET", "HEAD", "OPTIONS")
                if mutating and not path.startswith(EMPLOYEE_WRITE_PREFIX):
                    return JSONResponse({"ok": False,
                                         "message": "普通员工无删除/修改权限"},
                                        status_code=403)
                if not path.startswith(EMPLOYEE_API_PREFIX):
                    return JSONResponse({"ok": False, "message": "无权限访问该接口"},
                                        status_code=403)
            elif path not in EMPLOYEE_PAGES and not path.startswith("/invoices/"):
                return _html_403("普通员工仅可访问仪表盘与我的发票")

        # 4b. 授权失效只读模式：主设备管理员可登录、查看、导出、下载备份，写操作统一拦截；
        #     员工强制退出登录；子设备整机锁定业务（仅保留重新绑定/续费入口）。
        readonly = license_service.readonly_mode()
        request.state.readonly = readonly
        if readonly and user.get("role") == "employee":
            message = "企业授权已失效，请联系管理员续费后再登录"
            if _is_api(path):
                resp = JSONResponse({"ok": False, "code": "LICENSE_REVOKED",
                                     "message": message}, status_code=401)
            else:
                resp = RedirectResponse("/login?reason=license")
            resp.delete_cookie(auth_service.COOKIE_NAME)
            return resp
        # 子设备（非主设备管理员）在授权失效后整机锁定业务功能；仅保留
        # 登录/授权/支付/升级页，保证父设备续费后能重新绑定，不会死锁。
        if readonly and license_service.device_role() == "sub" and not (
                path.startswith(SUB_LOCK_ALLOW_API) or path in SUB_LOCK_ALLOW_PAGES):
            message = "企业授权已失效，请联系管理员续费后再使用"
            if _is_api(path):
                return JSONResponse({"ok": False, "code": "LICENSE_REVOKED",
                                     "message": message}, status_code=401)
            return RedirectResponse("/plans?reason=license")
        if readonly and request.method not in ("GET", "HEAD", "OPTIONS") \
                and not path.startswith(READONLY_WRITE_WHITELIST):
            return JSONResponse(
                {"ok": False, "code": "READONLY",
                 "message": "授权已失效，系统处于只读模式。数据可查看/导出备份，"
                            "请在「升级 / 授权」中重新激活后继续操作"},
                status_code=403)

        # 4c. 备份/恢复期间锁定业务写入口，保证快照一致（备份任务本身不受影响）
        if request.method not in ("GET", "HEAD", "OPTIONS") \
                and path.startswith(("/api/invoices", "/api/reimburses",
                                     "/api/match", "/api/matches", "/api/recycle",
                                     "/api/categories", "/api/settings",
                                     "/api/team", "/api/rules")) \
                and backup_service.is_backing_up():
            return JSONResponse(
                {"ok": False, "code": "BACKING_UP",
                 "message": "系统正在生成备份/恢复数据，请稍候再操作"},
                status_code=503)

        # 5. 免费体验版：体验期内高级能力全部放行（feature_allowed 已按体验状态判定），
        #    只有在体验用尽后才会拦截；用尽时统一返回 TRIAL_EXPIRED 引导买断（防抓包绕过）。
        for prefix, feature in FREE_BLOCKED:
            if readonly and request.method in ("GET", "HEAD", "OPTIONS"):
                break
            if path.startswith(prefix) and not license_service.feature_allowed(feature):
                if license_service.trial_expired() \
                        and feature in license_service.TRIAL_FEATURES:
                    return (_trial_expired_json() if _is_api(path)
                            else RedirectResponse("/plans?trial=expired"))
                if _is_api(path):
                    return JSONResponse(
                        {"ok": False, "code": "UPGRADE_REQUIRED",
                         "feature": feature,
                         "msg": "需要升级才能使用",
                         "message": f"{FREE_FEATURE_CN.get(feature, '该功能')}为付费能力，升级后立即解锁"},
                        status_code=403)
                return RedirectResponse(f"/plans?feature={feature}")

        # 5b. 自定义费用字典：体验期内可自由维护，体验用尽后写操作一律拦截
        if path.startswith("/api/categories") \
                and request.method not in ("GET", "HEAD", "OPTIONS") \
                and not license_service.feature_allowed("custom_categories"):
            if license_service.trial_expired():
                return _trial_expired_json()
            return JSONResponse(
                {"ok": False, "code": "UPGRADE_REQUIRED",
                 "feature": "custom_categories", "msg": "需要升级才能使用",
                 "message": "自定义费用字典为付费能力，升级后立即解锁"},
                status_code=403)

        # 6. 管理员专属：团队与权限 / 数据备份与恢复 / 存储迁移与清理 /
        #    诊断包 / 多设备交接包 / 数据交接与存储迁移（含账号表，财务不可触达）
        #    免费版允许打开「团队与权限」页面（展示升级引导），只拦截真正的读写接口
        admin_prefix = ("/team", "/settings/team", "/api/team",
                        "/api/exchange", "/api/storage", "/api/handover",
                        "/api/backup", "/api/tasks", "/api/system")
        if path.startswith(admin_prefix):
            if not auth_service.can_manage_team(user):
                if _is_api(path):
                    return JSONResponse({"ok": False, "message": "仅管理员可操作"},
                                        status_code=403)
                # 页面统一回到业务规则；员工无权进任何设置页，直接回仪表盘
                if user.get("role") == "employee":
                    return RedirectResponse("/", status_code=302)
                return RedirectResponse("/settings/rules", status_code=302)
            if path.startswith("/api/team") \
                    and not license_service.feature_allowed("team"):
                return JSONResponse(
                    {"ok": False, "code": "UPGRADE_REQUIRED",
                     "feature": "team",
                     "msg": "需要升级才能使用",
                     "message": "团队多账号为企业版专属能力，请升级"},
                    status_code=403)

        return await call_next(request)
