"""UI 层 - JSON API 路由。只做参数接收与结果返回，不含业务规则（§2 职责铁律）。"""
import json
import os
import re
import secrets
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import (FileResponse, JSONResponse, Response,
                               StreamingResponse)
from starlette.background import BackgroundTask

from app.config import FROZEN, settings
from app.service import (audit_service, auth_service, backup_service,
                         category_service, handover_service, invoice_service,
                         license_service, match_service, recycle_service,
                         reimburse_service, rematch_task_service,
                         report_service)
from app.service.mapping_service import mapping_service
from app.service.template_service import TemplateError, template_service
from app.domain.states import InvalidTransition
from app.infra.filestore import SUPPORTED_TYPES
from app.infra.logger import get_logger

logger = get_logger(__name__)

api = APIRouter(prefix="/api", tags=["api"])

# 交接包/备份包上传上限（2GB）：流式落盘，不再整包读入内存
MAX_ZIP_BYTES = 2 * 1024 ** 3
# 发票上传限制：防止员工通过超大文件/大批量文件耗尽内存或磁盘
MAX_INVOICE_FILE_BYTES = 20 * 1024 ** 2
MAX_INVOICE_FILES = 100
MAX_INVOICE_BATCH_BYTES = 200 * 1024 ** 2
# 报销单 Excel 上限（openpyxl 解析需要整表进内存，不能放开）
MAX_EXCEL_BYTES = 50 * 1024 ** 2
_UPLOAD_CHUNK = 1024 * 1024


async def _stream_upload_to_temp(file: UploadFile, max_bytes: int,
                                 suffix: str) -> tuple[Optional[Path], str]:
    """把上传内容分块写入 data/temp_uploads，返回 (路径, 错误消息)。

    大文件（备份包/交接包）不再整包读入内存；超过上限立即中断并清理。
    """
    tmp_dir = settings.data_dir / "temp_uploads"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / f"{uuid.uuid4().hex}{suffix}"
    written = 0
    try:
        with open(path, "wb") as out:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    out.close()
                    path.unlink(missing_ok=True)
                    return None, f"文件超过 {max_bytes // (1024 ** 2)}MB 上限"
                out.write(chunk)
    except OSError as e:
        path.unlink(missing_ok=True)
        logger.warning("上传文件写入临时目录失败: %s", e)
        return None, "文件写入失败：磁盘空间不足或目录无权限"
    if written == 0:
        path.unlink(missing_ok=True)
        return None, "未收到文件，请重新选择"
    return path, ""


def _cleanup_temp(path: Optional[Path]) -> None:
    try:
        if path is not None:
            path.unlink(missing_ok=True)
    except OSError:
        logger.warning("清理临时上传文件失败: %s", path)


def _j(data):
    return {"ok": True, "data": data}


def _stale(err) -> JSONResponse:
    """并发失效：409 + 固定错误码，前端据此提示「该数据已失效」并刷新。"""
    return JSONResponse(status_code=409,
                        content={"ok": False, "code": "STALE", "message": err.message})


def _version_map(raw: str, field: str = "versions") -> dict:
    """严格解析 id->非负整数版本映射，非法结构不得静默降级为空映射。"""
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            raise ValueError
        result = {}
        for key, value in data.items():
            key_text, value_text = str(key).strip(), str(value).strip()
            if (not key_text.isdigit() or isinstance(value, bool)
                    or not value_text.isdigit()):
                raise ValueError
            result[int(key_text)] = int(value_text)
        return result
    except (json.JSONDecodeError, TypeError, ValueError):
        raise ValueError(f"{field} 必须是合法的 id->版本 JSON")


def _sync_flag(raw: str) -> Optional[bool]:
    text = str(raw or "").strip()
    if text == "":
        return None
    if text not in ("0", "1"):
        raise ValueError("sync_reimburse 只能为空、0 或 1")
    return text == "1"


def _optional_version(raw: str, field: str) -> Optional[int]:
    text = str(raw or "").strip()
    if text == "":
        return None
    if not text.isdigit():
        raise ValueError(f"{field} 必须是非负整数")
    return int(text)


# ---------------------------------------------------------------- 发票
@api.post("/invoices/upload")
async def upload_invoices(request: Request, files: List[UploadFile] = File(...),
                          no_match: int = Form(0)):
    payload = []
    pre_results = []
    total_bytes = 0

    def _reject(name: str, message: str) -> dict:
        return {"file_name": name, "ok": False, "invoice_id": None,
                "status": None, "message": message}

    for index, f in enumerate(files):
        name = f.filename or f"未命名文件_{index + 1}"
        if index >= MAX_INVOICE_FILES:
            pre_results.append(_reject(
                name, f"单次最多上传 {MAX_INVOICE_FILES} 个文件，本文件未处理"))
            continue
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in SUPPORTED_TYPES:
            pre_results.append(_reject(name, "不支持的文件类型：仅支持 PDF/OFD/XML/JPG/PNG"))
            continue
        # 最多只读取上限 + 1 字节，避免超大文件被全量载入内存
        content = await f.read(MAX_INVOICE_FILE_BYTES + 1)
        if len(content) > MAX_INVOICE_FILE_BYTES:
            pre_results.append(_reject(name, "单个文件超过 20MB 上限，未导入"))
            continue
        if total_bytes + len(content) > MAX_INVOICE_BATCH_BYTES:
            pre_results.append(_reject(name, "本批文件累计超过 200MB 上限，本文件未处理"))
            continue
        total_bytes += len(content)
        payload.append((name, f.content_type or "", content))

    if payload:
        # 免费版一次性体验额度（防刷）：先原子预留整批额度，导入完成后按未入库数退回。
        # 用 try/finally 兜底：导入过程抛异常（磁盘满/数据库锁）也要退还额度。
        try:
            license_service.consume_invoice_quota(len(payload))
        except license_service.QuotaExceeded as e:
            # 体验用尽走专用错误码：前端弹「升级买断」遮罩，而不是普通报错
            return JSONResponse(status_code=403, content={
                "ok": False, "code": "TRIAL_EXPIRED", "msg": "免费体验已结束",
                "risks": license_service.trial_risks(),
                "limit": int((license_service.quota_status() or {}).get("limit") or 0),
                "message": str(e)})
        imported_count = 0
        try:
            # no_match=1: 前端逐文件上传以显示进度，导入完成后由前端统一触发一次匹配
            # 解析（尤其 OCR）耗时数秒，放线程池执行：事件循环保持畅通，删除等请求不被卡住
            imported_result = await run_in_threadpool(
                invoice_service.import_files, payload, None, bool(no_match))
            imported = [r for r in imported_result
                        if r.get("ok") and not r.get("skipped") and r.get("invoice_id")]
            imported_count = len(imported)
            if imported:
                user = getattr(request.state, "user", None)
                if not auth_service.is_staff(user):
                    invoice_service.assign_owner([r["invoice_id"] for r in imported], user["id"])
            pre_results.extend(imported_result)
        finally:
            # 未实际入库（重复跳过/解析失败/异常中断）的预留额度一律退回
            license_service.refund_invoice_quota(len(payload) - imported_count)
    return _j(pre_results)


@api.post("/invoices/manual")
async def manual_invoice(
    request: Request,
    invoice_no: str = Form(""), invoice_code: str = Form(""),
    invoice_date: str = Form(""), buyer_name: str = Form(""),
    buyer_tax_no: str = Form(""), seller_name: str = Form(""),
    seller_tax_no: str = Form(""), amount: str = Form(""),
    tax_amount: str = Form(""), total_amount: str = Form(""),
    tax_rate: str = Form(""), item_summary: str = Form(""),
):
    try:
        license_service.consume_invoice_quota(1)
    except license_service.QuotaExceeded as e:
        # 体验用尽走专用错误码：前端弹「升级买断」遮罩，而不是普通报错
        return JSONResponse(status_code=403, content={
            "ok": False, "code": "TRIAL_EXPIRED", "msg": "免费体验已结束",
            "risks": license_service.trial_risks(),
            "limit": int((license_service.quota_status() or {}).get("limit") or 0),
            "message": str(e)})
    fields = {
        "invoice_no": invoice_no, "invoice_code": invoice_code,
        "invoice_date": invoice_date, "buyer_name": buyer_name,
        "buyer_tax_no": buyer_tax_no, "seller_name": seller_name,
        "seller_tax_no": seller_tax_no, "amount": amount,
        "tax_amount": tax_amount, "total_amount": total_amount,
        "tax_rate": tax_rate, "item_summary": item_summary,
    }
    try:
        result = invoice_service.manual_create(fields)
    except Exception:
        # 入库过程异常也必须退还已预留额度
        license_service.refund_invoice_quota(1)
        raise
    if result.get("ok") and result.get("invoice_id"):
        user = getattr(request.state, "user", None)
        if not auth_service.is_staff(user):
            invoice_service.assign_owner([result["invoice_id"]], user["id"])
    else:
        # 未实际入库则退回已预留的额度
        license_service.refund_invoice_quota(1)
    return _j(result)


@api.post("/invoices/{invoice_id}/fix")
async def fix_invoice(invoice_id: int, operator: str = Form("admin"),
                      reason: str = Form(""), payload: str = Form("{}")):
    try:
        fields = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return {"ok": True, "data": {"ok": False, "message": "payload 必须是合法 JSON"}}
    return _j(invoice_service.fix_abnormal(invoice_id, fields, operator, reason))


@api.post("/invoices/{invoice_id}/confirm-not-duplicate")
async def confirm_not_duplicate(invoice_id: int, operator: str = Form("admin"),
                                reason: str = Form("")):
    return _j(invoice_service.confirm_not_duplicate(invoice_id, operator, reason))


@api.post("/invoices/{invoice_id}/update-item-summary")
async def update_item_summary(invoice_id: int, item_summary: str = Form(""),
                              operator: str = Form("admin")):
    """双击编辑"报销内容"专用，任意状态都允许。"""
    return _j(invoice_service.update_item_summary(invoice_id, item_summary, operator))


@api.post("/invoices/{invoice_id}/category")
async def set_invoice_category(invoice_id: int, category: str = Form(""),
                               operator: str = Form("admin"),
                               sync_reimburse: str = Form(""),
                               version: str = Form(""),
                               reimburse_version: str = Form("")):
    """确认/修正发票费用分类（人工决策最高优先）。

    sync_reimburse: 空=1:1 时返回 need_confirm 让前端询问；1=同步总账；0=只改明细。
    version: 乐观锁版本（列表渲染时下发），过期返回 stale 提示。
    """
    try:
        sync = _sync_flag(sync_reimburse)
    except ValueError as e:
        return _j({"ok": False, "message": str(e)})
    ver = int(version) if str(version).strip().isdigit() else None
    rver = int(reimburse_version) if str(reimburse_version).strip().isdigit() else None
    return _j(invoice_service.set_invoice_category(
        invoice_id, category, operator, sync, ver, rver))


@api.get("/invoices/{invoice_id}/similar")
def similar_unmatched_invoices(request: Request, invoice_id: int):
    """摘要相似且同为未匹配的发票（批量归类确认面板数据）。"""
    if _invoice_forbidden(request, invoice_id):
        return JSONResponse({"ok": False, "message": "无权限访问该发票"}, status_code=403)
    return _j(invoice_service.similar_unmatched(invoice_id))


@api.post("/invoices/category/batch")
async def batch_invoice_category(ids: str = Form(""), category: str = Form(""),
                                 operator: str = Form("admin"),
                                 versions: str = Form(""),
                                 sync_reimburse: str = Form(""),
                                 reimburse_versions: str = Form("")):
    """批量修改发票分类；空 sync 为预检，0/1 为确认后的明确选择。"""
    invoice_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    try:
        ver_map = _version_map(versions)
        reb_ver_map = _version_map(reimburse_versions, "reimburse_versions")
        sync = _sync_flag(sync_reimburse)
    except ValueError as e:
        return _j({"ok": False, "message": str(e)})
    return _j(invoice_service.set_invoices_category(
        invoice_ids, category, operator, ver_map,
        sync_reimburse=sync, reimburse_versions=reb_ver_map))


@api.post("/reimburses/category/batch")
async def batch_reimburse_category(ids: str = Form(""), category: str = Form(""),
                                   operator: str = Form("admin"),
                                   versions: str = Form("")):
    """批量确认报销单分类（同步全部关联发票，不学习记忆）。"""
    rid_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    try:
        ver_map = {int(k): int(v) for k, v in (json.loads(versions or "{}") or {}).items()}
    except (ValueError, TypeError, json.JSONDecodeError):
        return _j({"ok": False, "message": "versions 必须是合法的 id->版本 JSON"})
    return _j(invoice_service.set_reimburses_category(rid_list, category, operator, ver_map))


@api.post("/invoices/{invoice_id}/delete")
async def delete_invoice(invoice_id: int, operator: str = Form("admin")):
    return _j(invoice_service.delete_invoice(invoice_id, operator))


@api.post("/invoices/batch-delete")
async def batch_delete_invoices(ids: str = Form(""), operator: str = Form("admin")):
    invoice_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not invoice_ids:
        return _j({"ok": False, "message": "未选择要删除的发票"})
    return _j(invoice_service.delete_invoices(invoice_ids, operator))


@api.post("/invoices/restore")
async def restore_invoices(ids: str = Form(""), operator: str = Form("admin")):
    """20 秒撤销 / 回收站恢复：清空 deleted_at。"""
    invoice_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not invoice_ids:
        return _j({"ok": False, "message": "未指定要恢复的发票"})
    return _j(invoice_service.restore_invoices(invoice_ids, operator))


# ---------------------------------------------------------------- 报销单
@api.post("/reimburses/import")
async def import_reimburses(request: Request, file: UploadFile = File(...),
                            template_id: int = Form(None),
                            fields_config: str = Form("{}"),
                            remember_mapping: str = Form("1"),
                            on_duplicate: str = Form(""),
                            overwrite_batch_id: str = Form("")):
    """导入报销单 Excel。

    template_id: 指定模板 id（优先于默认模板）
    fields_config: JSON 字符串，临时字段映射（映射向导传入，优先级最高）
    remember_mapping: 是否回写映射缓存
    on_duplicate: 查重处置（空=先返回重复确认；skip=只导入不重复行；force=全部导入并打标）
    overwrite_batch_id: 同名文件确认后指定覆盖的有效旧批次
    """
    content = await file.read(MAX_EXCEL_BYTES + 1)
    if not content:
        return {"ok": False, "message": "未收到文件，请重新选择 Excel"}
    if len(content) > MAX_EXCEL_BYTES:
        return {"ok": False,
                "message": f"Excel 文件超过 {MAX_EXCEL_BYTES // (1024 ** 2)}MB 上限，未导入"}
    try:
        fc = json.loads(fields_config) if fields_config else None
        if fc == {}:
            fc = None
    except json.JSONDecodeError:
        return {"ok": False, "message": "fields_config 必须是合法 JSON"}
    # 免费体验：报销单一次性 1 份。先预留额度，未实际入库（重复文件/解析失败/覆盖旧批次）再退回。
    try:
        license_service.consume_reimburse_quota(1)
    except license_service.QuotaExceeded as e:
        return JSONResponse(status_code=403, content={
            "ok": False, "code": "TRIAL_EXPIRED", "msg": "免费体验已结束",
            "risks": license_service.trial_risks(),
            "limit": getattr(license_service, "TRIAL_REIMBURSE_LIMIT", 1),
            "message": str(e)})
    try:
        # Excel 解析+落库为阻塞操作，放线程池执行，避免卡住事件循环
        result = await run_in_threadpool(
            reimburse_service.import_excel,
            file.filename or "reimburses.xlsx", content,
            template_id=template_id,
            fields_config=fc,
            remember_mapping=remember_mapping == "1",
            on_duplicate=on_duplicate or None,
            overwrite_batch_id=overwrite_batch_id.strip() or None,
        )
    except Exception as e:
        license_service.refund_reimburse_quota(1)
        logger.exception("报销单导入异常")
        return {"ok": False, "message": f"导入异常：{e}"}
    # 覆盖旧批次 / 重复文件 / 零入库都不算新增一份体验报销单
    if not (result.get("ok") and int(result.get("imported", 0) or 0) > 0
            and not result.get("overwrite_performed")):
        license_service.refund_reimburse_quota(1)
    # 报销单导入属于财务操作（员工被中间件整段拦截），归属统一为共享数据
    return _j(result)


@api.get("/reimburses/templates")
async def list_templates():
    """列出所有模板。"""
    return _j(template_service.list())


@api.post("/reimburses/templates")
async def create_template(name: str = Form(...),
                          description: str = Form(""),
                          fields_config: str = Form("{}"),
                          rules_config: str = Form("[]")):
    try:
        fc = json.loads(fields_config)
        rc = json.loads(rules_config)
    except json.JSONDecodeError:
        return {"ok": False, "message": "fields_config / rules_config 必须是合法 JSON"}
    try:
        return _j(template_service.create(name, fc, rc, description))
    except TemplateError as e:
        # 锚点缺失属于用户可修正的输入问题，返回业务提示而不是 500
        return {"ok": False, "message": str(e)}


@api.put("/reimburses/templates/{template_id}")
async def update_template(template_id: int,
                          name: str = Form(None),
                          description: str = Form(None),
                          fields_config: str = Form(None),
                          rules_config: str = Form(None)):
    fc = rc = None
    try:
        if fields_config is not None:
            fc = json.loads(fields_config)
        if rules_config is not None:
            rc = json.loads(rules_config)
    except json.JSONDecodeError:
        return {"ok": False, "message": "fields_config / rules_config 必须是合法 JSON"}
    try:
        return _j(template_service.update(template_id, name, description, fc, rc))
    except TemplateError as e:
        return {"ok": False, "message": str(e)}


@api.post("/reimburses/templates/{template_id}/copy")
async def copy_template(template_id: int, new_name: str = Form(...)):
    try:
        return _j(template_service.copy(template_id, new_name))
    except TemplateError as e:
        return {"ok": False, "message": str(e)}


@api.post("/reimburses/templates/{template_id}/delete")
async def delete_template(template_id: int):
    return _j(template_service.delete(template_id))


@api.post("/reimburses/templates/{template_id}/set-default")
async def set_default_template(template_id: int):
    return _j(template_service.set_default(template_id))


@api.get("/reimburses/templates/{template_id}")
async def get_template(template_id: int):
    tpl = template_service.get(template_id)
    if tpl is None:
        return {"ok": False, "message": "模板不存在"}
    return _j(tpl)


@api.get("/reimburses/system-fields")
async def system_fields():
    """返回系统字段元数据（供前端映射向导下拉选择）。"""
    from app.service.template_service import system_fields_meta
    return _j(system_fields_meta())


@api.post("/reimburses/mapping/detect")
async def detect_mapping(file: UploadFile = File(...)):
    """上传 Excel，返回表头 + 表头所在行 + 自动映射方案（命中缓存 / 自动推断）。"""
    content = await file.read()
    from app.infra.excel import read_headers
    try:
        headers, header_row = read_headers(content)
    except Exception as e:
        return {"ok": False, "message": f"无法读取 Excel：{e}"}
    if not headers:
        return {"ok": False, "message": "无法识别表头，请确认文件含表头行"}
    result = mapping_service.detect(headers, header_row=header_row)
    return _j(result)


@api.post("/reimburses/mapping/build-fields")
async def build_fields_config(headers: str = Form("[]"), mapping: str = Form("{}"),
                              header_row: int = Form(1)):
    """由表头 + 用户映射生成 fields_config（用于动态创建模板/直接导入）。"""
    try:
        hs = json.loads(headers)
        mp = json.loads(mapping)
    except json.JSONDecodeError:
        return {"ok": False, "message": "headers / mapping 必须是合法 JSON"}
    return _j(mapping_service.build_fields_config(hs, mp, header_row))


@api.post("/reimburses/manual")
async def manual_reimburse(
    reimburse_no: str = Form(""), submitter: str = Form(""),
    reimburse_date: str = Form(""), period_start: str = Form(""),
    period_end: str = Form(""), expense_type: str = Form(""),
    amount: str = Form(""), invoice_no: str = Form(""),
    invoice_date: str = Form(""), remark: str = Form(""),
    operator: str = Form("admin"),
):
    """手动录入单条报销单（设计 §12.4 降级入口）。"""
    # 免费体验：报销单一次性 1 份（与 Excel 导入共用同一份额度）
    try:
        license_service.consume_reimburse_quota(1)
    except license_service.QuotaExceeded as e:
        return JSONResponse(status_code=403, content={
            "ok": False, "code": "TRIAL_EXPIRED", "msg": "免费体验已结束",
            "risks": license_service.trial_risks(),
            "limit": getattr(license_service, "TRIAL_REIMBURSE_LIMIT", 1),
            "message": str(e)})
    result = reimburse_service.manual_create({
        "reimburse_no": reimburse_no, "submitter": submitter,
        "reimburse_date": reimburse_date, "period_start": period_start,
        "period_end": period_end, "expense_type": expense_type,
        "amount": amount, "invoice_no": invoice_no,
        "invoice_date": invoice_date, "remark": remark,
    }, operator)
    if not result.get("ok"):
        license_service.refund_reimburse_quota(1)
    return _j(result)


@api.post("/reimburses/{reimburse_id}/category")
async def set_reimburse_category(reimburse_id: int, category: str = Form(""),
                                 operator: str = Form("admin"),
                                 mode: str = Form("sync"),
                                 version: str = Form("")):
    """报销单费用类型。

    未匹配：只改报销单自身分类，绝不影响发票；
    已匹配：强制同步全部关联发票（主从法则）；version 为乐观锁版本。
    """
    ver = int(version) if str(version).strip().isdigit() else None
    return _j(invoice_service.set_reimburse_category(
        reimburse_id, category, operator, mode, ver))


@api.post("/reimburses/{reimburse_id}/delete")
async def delete_reimburse(reimburse_id: int, operator: str = Form("admin")):
    return _j(reimburse_service.delete_reimburse(reimburse_id, operator))


@api.get("/reimburses/batch/{batch_id}/delete-summary")
async def batch_delete_summary(batch_id: str):
    return _j(reimburse_service.batch_delete_summary(batch_id))


@api.post("/reimburses/batch/{batch_id}/delete")
async def delete_batch(batch_id: str, operator: str = Form("admin")):
    return _j(reimburse_service.delete_batch(batch_id, operator))


@api.post("/reimburses/restore")
async def restore_reimburses(ids: str = Form(""), operator: str = Form("admin")):
    """20 秒撤销 / 回收站恢复：清空 deleted_at。"""
    rid_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not rid_list:
        return _j({"ok": False, "message": "未指定要恢复的报销单"})
    return _j(reimburse_service.restore_reimburses(rid_list, operator))


# ---------------------------------------------------------------- 回收站
@api.get("/recycle-bin")
async def recycle_bin(page: int = 1, page_size: int = 20):
    """回收站分页列表（软删除的发票 + 报销单）与自动清理周期。"""
    return _j(recycle_service.list_deleted(page=page, page_size=page_size))


@api.post("/recycle-bin/restore")
async def recycle_bin_restore(kind: str = Form(...), ids: str = Form(""),
                              operator: str = Form("admin")):
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    return _j(recycle_service.restore(kind, id_list))


@api.post("/recycle-bin/purge")
async def recycle_bin_purge(kind: str = Form(...), ids: str = Form(""),
                            operator: str = Form("admin")):
    """彻底删除（不可恢复）：物理删除数据库记录 + 清理本地附件。"""
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    return _j(recycle_service.purge(kind, id_list))


@api.get("/settings/recycle-days")
async def get_recycle_days():
    return _j({"days": recycle_service.get_auto_clean_days()})


@api.post("/settings/recycle-days")
async def set_recycle_days(days: int = Form(...)):
    return _j(recycle_service.set_auto_clean_days(days))


@api.get("/settings/risk")
async def get_risk_settings():
    from app.service import risk_service
    return _j(risk_service.get_settings())


@api.post("/settings/risk")
async def save_risk_settings(seq: str = Form("0"), word: str = Form("0"),
                             words: str = Form("")):
    from app.service import risk_service
    try:
        lst = json.loads(words) if words.strip() else []
        if not isinstance(lst, list):
            raise ValueError
    except Exception:
        return {"ok": False, "message": "敏感词必须是 JSON 数组"}
    return _j(risk_service.save_settings(seq == "1", word == "1",
                                         [str(w) for w in lst]))


@api.get("/reimburses/batch/{batch_id}/ids")
async def list_batch_ids(batch_id: str):
    """批次内报销单 id 列表（前端逐条删除、显示进度用）。"""
    from app.repository import db
    from app.repository.repos import reimburse_repo
    with db.tx() as conn:
        rows = reimburse_repo.list(conn, batch_id=batch_id, limit=100000)
    return _j([r["id"] for r in rows])


# ---------------------------------------------------------------- 匹配
@api.post("/match/run")
async def run_match(operator: str = Form("admin")):
    try:
        # 最多等 5 秒：后台重算正在进行时不要无限占住请求线程
        return _j(await run_in_threadpool(match_service.run_matching, operator, None, 5))
    except match_service.MatchBusy as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "MATCH_BUSY",
                                     "message": str(e)})


@api.post("/match/tasks")
async def start_match_task(operator: str = Form("admin")):
    """异步重算：立即返回 task_id，匹配在后台线程执行。"""
    task_id, message = rematch_task_service.start(operator)
    if not task_id:
        return {"ok": False, "message": message}
    return _j({"task_id": task_id})


@api.get("/match/tasks/current")
async def current_match_task():
    """当前/最近一次任务快照（刷新页面后恢复进度条用）。"""
    return _j(rematch_task_service.get_current())


@api.get("/match/tasks/{task_id}")
async def match_task_status(task_id: str):
    task = rematch_task_service.get_task(task_id)
    if task is None:
        return {"ok": False, "message": "任务不存在或已过期"}
    return _j(task)


@api.post("/match/{match_id}/confirm")
async def confirm_match(match_id: int, operator: str = Form("admin"),
                        note: str = Form(""), expect_status: str = Form(""),
                        reason_option: str = Form(""), exempt: str = Form("")):
    try:
        return _j(match_service.confirm(match_id, operator, note, expect_status,
                                        reason_option, exempt == "1"))
    except match_service.StaleError as e:
        return _stale(e)
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})


@api.post("/match/{match_id}/reject")
async def reject_match(match_id: int, operator: str = Form("admin"),
                       note: str = Form(""), expect_status: str = Form(""),
                       reason_option: str = Form("")):
    try:
        return _j(match_service.reject(match_id, operator, note, expect_status, reason_option))
    except match_service.StaleError as e:
        return _stale(e)


@api.post("/match/auto-correct")
async def auto_correct_match(match_id: int = Form(...), operator: str = Form("admin")):
    return _j(match_service.auto_correct(match_id, operator))


@api.post("/match/{match_id}/unmatch")
async def unmatch_match(match_id: int, operator: str = Form("admin"),
                        reason: str = Form(""), expect_status: str = Form(""),
                        reason_option: str = Form("")):
    try:
        return _j(match_service.unmatch(match_id, operator, reason, expect_status, reason_option))
    except match_service.StaleError as e:
        return _stale(e)


@api.post("/match/manual")
async def manual_match(invoice_id: int = Form(...), reimburse_id: int = Form(...),
                       operator: str = Form("admin"),
                       reason_option: str = Form(""), reason: str = Form(""),
                       exempt: str = Form("")):
    try:
        return _j(match_service.manual_match(invoice_id, reimburse_id, operator,
                                            reason_option, reason, exempt == "1"))
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})


@api.post("/matches/{match_id}/exempt")
async def exempt_match(match_id: int, operator: str = Form("admin"),
                       reason: str = Form("")):
    """临时豁免：管理员强制绑定被规则阻断的匹配（理由必填，强制审计）。"""
    try:
        return _j(match_service.exempt_match(match_id, operator, reason))
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})

# ---------------------------------------------------------------- 报告
@api.get("/report/data")
def report_data(filter: str = "", q: str = "", page_size: int = 20, dpage: int = 1,
                rpage: int = 1, ipage: int = 1, apage: int = 1, xpage: int = 1,
                dsize: str = "", rsize: str = "", isize: str = "",
                asize: str = "", xsize: str = ""):
    """差异报告状态驱动数据包（卡片统计 + 四类清单分页）——前端操作后全量刷新入口。

    dsize/rsize/isize/asize/xsize：各分页器独立的每页条数（主表与底部 Tab 互不干扰）。
    """
    from app.web.pages import _norm_page_size
    sizes = {"dpage": dsize, "rpage": rsize, "ipage": isize,
             "apage": asize, "xpage": xsize}
    return _j(report_service.report_payload(
        filter=filter or "", q=(q or "").strip(), page_size=_norm_page_size(page_size),
        dpage=dpage, rpage=rpage, ipage=ipage, apage=apage, xpage=xpage,
        page_sizes=sizes))


@api.get("/report/options")
def report_options(q: str = ""):
    """差异报告绑定/选票向导下拉：未占用报销单与未报销发票（支持关键词搜索）。"""
    keyword = (q or "").strip().lower()
    opts = match_service.matchable_options()
    reb_rows, inv_rows = opts["reimburses"], opts["invoices"]
    if keyword:
        reb_rows = [r for r in reb_rows
                    if keyword in " ".join(str(r.get(k) or "") for k in
                                           ("reimburse_no", "submitter", "expense_type", "amount")).lower()]
        inv_rows = [r for r in inv_rows
                    if keyword in " ".join(str(r.get(k) or "") for k in
                                           ("invoice_no", "seller_name", "item_summary",
                                            "total_amount")).lower()]
    return _j({
        "reimburses": [{"id": r["id"], "reimburse_no": r["reimburse_no"],
                        "amount": _num_or_none(r.get("amount")),
                        "submitter": r.get("submitter") or "",
                        "expense_type": r.get("expense_type") or ""}
                       for r in reb_rows],
        "invoices": [{"id": r["id"], "invoice_no": r.get("invoice_no") or "",
                      "total_amount": _num_or_none(r.get("total_amount")),
                      "invoice_date": r.get("invoice_date") or "",
                      "seller_name": r.get("seller_name") or "",
                      "item_summary": r.get("item_summary") or ""}
                     for r in inv_rows],
    })


@api.post("/report/fix-reb-no")
async def report_fix_reb_no(reimburse_id: int = Form(...), invoice_no: str = Form(...),
                            operator: str = Form("admin")):
    """盲区快捷修正：改写报销单登记发票号（可用时立即局部重匹配）。"""
    try:
        return _j(match_service.fix_registered_invoice_no(reimburse_id, invoice_no, operator))
    except match_service.StaleError as e:
        return _stale(e)
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})


def _num_or_none(v):
    """报销金额字符串 -> float（前端做汇总金额比对），空值返回 None。"""
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@api.post("/report/quick-fix")
async def report_quick_fix(
    match_id: int = Form(None), invoice_id: int = Form(None),
    reimburse_id: int = Form(None),
    invoice_no: str = Form(""), invoice_total: str = Form(""),
    reb_amount: str = Form(""), reb_invoice_no: str = Form(""),
    reb_expense_type: str = Form(""),
    category: str = Form(""), force_bind: int = Form(0),
    operator: str = Form("admin"), reason: str = Form(""),
    expect_status: str = Form(""), reason_option: str = Form(""),
    sync_reimburse: str = Form(""), category_version: str = Form(""),
    reimburse_version: str = Form(""),
):
    """快捷修复：单点重匹配（改金额/补票号/改分类/强制绑定）。"""
    try:
        sync = _sync_flag(sync_reimburse)
        cat_ver = _optional_version(category_version, "category_version")
        reb_ver = _optional_version(reimburse_version, "reimburse_version")
    except ValueError as e:
        return _j({"ok": False, "message": str(e)})
    inv_fields, reb_fields = {}, {}
    if invoice_no.strip():
        inv_fields["invoice_no"] = invoice_no.strip()
    if invoice_total.strip():
        inv_fields["total_amount"] = invoice_total.strip()
    if reb_amount.strip():
        reb_fields["amount"] = reb_amount.strip()
    if reb_invoice_no.strip():
        reb_fields["invoice_no"] = reb_invoice_no.strip()
    if reb_expense_type.strip():
        reb_fields["expense_type"] = reb_expense_type.strip()
    try:
        return _j(match_service.quick_fix(
            match_id=match_id, invoice_id=invoice_id, reimburse_id=reimburse_id,
            inv_fields=inv_fields, reb_fields=reb_fields,
            category=category.strip(), force_bind=bool(force_bind),
            operator=operator, reason=reason, expect_status=expect_status,
            reason_option=reason_option, sync_reimburse=sync,
            category_version=cat_ver, reimburse_version=reb_ver))
    except match_service.StaleError as e:
        return _stale(e)
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})


@api.post("/report/batch-bind")
async def report_batch_bind(invoice_ids: str = Form(""), reimburse_id: int = Form(...),
                            operator: str = Form("admin"),
                            reason_option: str = Form(""), reason: str = Form("")):
    """未报销发票批量绑定到报销单（复用人工匹配存法，match_type=manual）。"""
    ids = [int(x) for x in invoice_ids.split(",") if x.strip().isdigit()]
    try:
        return _j(match_service.manual_batch_bind(ids, reimburse_id, operator, reason_option, reason))
    except match_service.StaleError as e:
        return _stale(e)
    except InvalidTransition as e:
        return JSONResponse(status_code=409,
                            content={"ok": False, "code": "INVOICE_LOCKED", "message": str(e)})


@api.get("/invoices/export")
def export_invoices(request: Request, status: str = "", q: str = "", ids: str = ""):
    from datetime import datetime
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    user = getattr(request.state, "user", None)
    owner = None if auth_service.is_staff(user) else user["id"]
    stream = invoice_service.export_excel_stream(
        status=status or None, keyword=q or None, ids=id_list, owner_user_id=owner)
    fname = f"invoices_{datetime.now():%Y%m%d_%H%M}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@api.get("/report/export")
def export_report(filter: str = "", q: str = "", cols: str = ""):
    """流式导出差异报告：与当前视图（筛选/关键词/可见列）保持一致。"""
    col_keys = [c.strip() for c in cols.split(",") if c.strip()] or None
    stream = report_service.export_excel_stream(filter or "", (q or "").strip(), col_keys)
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="report.xlsx"'},
    )


# ---------------------------------------------------------------- 异步导出（带进度条）
# 桌面端 webview 下 window.location.href 触发的下载没有应用内反馈，体感是「点了没反应」。
# 统一改为后台任务：前端拿 task_id 显示悬浮进度条，完成后由 /api/downloads/{token} 取文件。
_DOWNLOAD_DIR = settings.data_dir / "downloads"
_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


_EXPORT_DIR_KV = "export_dir"


def _is_fixed_drive(root: Path) -> bool:
    """Windows 下只认本地固定磁盘（排除 U 盘/光驱/网络盘）。"""
    if not sys.platform.startswith("win"):
        return True
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(str(root)) == 3
    except Exception:
        return False


def _prepare_folder(root: Path) -> Path:
    folder = root / "发票报销核对助手" / "导出"
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / ".write_probe"
    probe.write_bytes(b"ok")
    probe.unlink()
    return folder


def _default_export_dir() -> Path:
    """默认导出位置：优先 D 盘，其次其它非系统固定盘；都没有才回退系统盘文档。

    系统盘（通常是 C:）上写文件容易被安全软件拦截，所以尽量不用。
    """
    if FROZEN and sys.platform.startswith("win"):
        sys_drive = os.environ.get("SystemDrive", "C:").upper()
        letters = ["D"] + [c for c in "EFGHIJKLMNOPQRSTUVWXYZ" if c != "D"]
        for letter in letters:
            root = Path(f"{letter}:\\")
            if sys_drive.startswith(letter + ":"):
                continue
            try:
                if not root.exists() or not _is_fixed_drive(root):
                    continue
                return _prepare_folder(root)
            except Exception:
                continue
    docs = Path.home() / "Documents"
    if FROZEN and docs.is_dir():
        return docs / "发票报销核对助手" / "导出"
    return settings.data_dir / "exports"


def _saved_export_dir() -> str:
    try:
        from app.repository import db
        from app.repository.repos import kv_repo
        with db.tx() as conn:
            return kv_repo.get(conn, _EXPORT_DIR_KV, "") or ""
    except Exception:
        return ""


def _export_dir() -> Path:
    """导出文件落到用户可见目录，桌面端才能「看见」导出结果。

    - 用户自定义过：用自定义目录
    - 打包运行（真实用户）：优先 D 盘等非系统盘，回落文档
    - 源码/测试：数据目录\\exports（不污染真实磁盘，且随测试临时目录隔离）
    """
    saved = _saved_export_dir()
    if saved:
        return Path(saved)
    return _default_export_dir()


def _unique_target(folder: Path, filename: str) -> Path:
    """同名文件不覆盖：追加 (2)(3)…"""
    target = folder / filename
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    n = 2
    while (folder / f"{stem}({n}){suffix}").exists():
        n += 1
    return folder / f"{stem}({n}){suffix}"


def _save_visible_copy(filename: str, data: bytes):
    """另存一份到可见导出目录；失败返回 None（不阻断导出本身）。"""
    try:
        folder = _export_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = _unique_target(folder, filename)
        path.write_bytes(data)
        return path
    except Exception as exc:
        logger.warning("导出文件另存到可见目录失败：%s", exc)
        return None


def _submit_download_task(kind: str, builder):
    """builder(on_progress) -> (filename: str, data: bytes)。落盘后返回 task_id。"""
    def runner(on_progress=None):
        filename, data = builder(on_progress)
        token = secrets.token_urlsafe(12)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename) or "export.bin"
        fpath = _DOWNLOAD_DIR / f"{token}_{safe}"
        fpath.write_bytes(data)
        saved = _save_visible_copy(filename, data)
        return {"filename": filename, "size": len(data),
                "download_url": f"/api/downloads/{token}",
                "saved_path": str(saved or ""),
                "folder": str(saved.parent) if saved else ""}
    return task_service.create_task(kind, runner)


@api.get("/export/settings")
def get_export_settings():
    """当前导出位置 + 默认位置（默认自动挑非系统盘）。"""
    current = _export_dir()
    return _j({"ok": True, "path": str(current),
               "default_path": str(_default_export_dir()),
               "is_custom": bool(_saved_export_dir())})


@api.post("/export/settings")
def set_export_settings(request: Request, path: str = Form("")):
    """设置导出目录；传空字符串表示恢复自动（优先非系统盘）。"""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") != "admin":
        return JSONResponse(status_code=403,
                            content={"ok": False, "code": "FORBIDDEN",
                                     "message": "仅管理员可修改导出位置"})
    from app.repository import db
    from app.repository.repos import kv_repo
    raw = (path or "").strip().strip('"')
    if not raw:
        with db.tx() as conn:
            kv_repo.delete(conn, _EXPORT_DIR_KV)
        return _j({"ok": True, "path": str(_export_dir()), "is_custom": False})
    target = Path(raw)
    if not target.is_absolute():
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "请输入绝对路径"})
    try:
        folder = _prepare_folder(target)
    except Exception as exc:
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": f"目录不可写：{exc}"})
    with db.tx() as conn:
        kv_repo.set(conn, _EXPORT_DIR_KV, str(folder))
    return _j({"ok": True, "path": str(folder), "is_custom": True})


@api.post("/export/reveal")
def reveal_export_file(path: str = Form("")):
    """在资源管理器里定位导出文件（只允许打开导出目录内的路径）。"""
    try:
        root = _export_dir().resolve()
        target = Path(path or "").resolve()
    except Exception:
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "路径无效"})
    if root != target and root not in target.parents:
        return JSONResponse(status_code=400,
                            content={"ok": False, "message": "路径不在导出目录内"})
    try:
        if target.is_file():
            if sys.platform.startswith("win"):
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target.parent)])
            return _j({"ok": True, "opened": str(target), "kind": "file"})
        folder = target if target.is_dir() else root
        folder.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(folder))
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return _j({"ok": True, "opened": str(folder), "kind": "folder"})
    except Exception as exc:
        logger.warning("打开导出目录失败：%s", exc)
        return JSONResponse(status_code=500,
                            content={"ok": False, "message": f"打开失败：{exc}"})


@api.get("/downloads/{token}")
async def download_generated(token: str):
    """下载异步任务生成的文件（一次性，取走即删）。"""
    matches = list(_DOWNLOAD_DIR.glob(f"{token}_*"))
    if not matches:
        return JSONResponse(status_code=404,
                            content={"ok": False, "message": "文件不存在或已过期"})
    fpath = matches[0]
    orig = fpath.name[len(token) + 1:]
    return FileResponse(
        str(fpath), filename=orig,
        background=BackgroundTask(lambda: fpath.unlink(missing_ok=True)))


@api.get("/export-task/{task_id}")
async def export_task_status(task_id: str):
    """导出任务状态轮询。刻意放在非 admin 前缀下，财务等非管理员也能查自己的导出任务。"""
    info = await run_in_threadpool(task_service.get_task, task_id)
    if not info:
        return JSONResponse(status_code=404,
                            content={"ok": False, "message": "任务不存在或已过期"})
    return _j({"ok": True, "task": info})


@api.post("/invoices/export")
async def export_invoices_async(request: Request, status: str = Form(""),
                                q: str = Form(""), ids: str = ""):
    """异步导出发票：返回 task_id，前端轮询 /api/export-task/{id} 拿进度。"""
    from datetime import datetime
    id_list = [int(x) for x in ids.split(",") if x.strip().isdigit()] if ids else None
    user = getattr(request.state, "user", None)
    owner = None if auth_service.is_staff(user) else user["id"]

    def builder(on_progress=None):
        on_progress(8, "正在查询发票数据…")
        data = invoice_service.export_excel(
            status=status or None, keyword=q or None,
            ids=id_list, owner_user_id=owner)
        on_progress(85, "正在生成 Excel 文件…")
        return f"发票清单_{datetime.now():%Y%m%d_%H%M}.xlsx", data

    tid = _submit_download_task("invoices_export", builder)
    return _j({"ok": True, "task_id": tid})


@api.post("/report/export")
async def export_report_async(filter: str = Form(""), q: str = Form(""), cols: str = Form("")):
    """异步导出差异报告：与当前视图（筛选/关键词/可见列）保持一致。"""
    from datetime import datetime
    col_keys = [c.strip() for c in cols.split(",") if c.strip()] or None

    def builder(on_progress=None):
        on_progress(8, "正在汇总差异数据…")
        stream = report_service.export_excel_stream(
            filter or "", (q or "").strip(), col_keys)
        on_progress(55, "正在生成 Excel 文件…")
        data = b"".join(stream)
        on_progress(85, "正在准备下载…")
        return f"差异报告_{datetime.now():%Y%m%d_%H%M}.xlsx", data

    tid = _submit_download_task("report_export", builder)
    return _j({"ok": True, "task_id": tid})


# ---------------------------------------------------------------- 发票详情抽屉
# 注意：必须声明在 GET /invoices/export 之后，避免 "export" 被当作 int 路径参数
def _invoice_forbidden(request: Request, invoice_id: int) -> bool:
    """员工越权访问他人发票（数据隔离兜底）。"""
    user = getattr(request.state, "user", None)
    if auth_service.is_staff(user):
        return False
    row = invoice_service.invoice_detail(invoice_id)
    return bool(row) and row.get("owner_user_id") != user["id"]


@api.get("/invoices/{invoice_id}")
def invoice_preview_api(request: Request, invoice_id: int):
    """抽屉详情：结构化字段 + 生效匹配记录 + 原件文件信息。"""
    if _invoice_forbidden(request, invoice_id):
        return JSONResponse({"ok": False, "message": "无权限访问该发票"}, status_code=403)
    data = invoice_service.invoice_preview(invoice_id)
    if data is None:
        return {"ok": False, "message": "发票不存在或已删除"}
    return _j(data)


# 可内联预览的原件类型（图片直接渲染，PDF 用浏览器内置查看器）
_FILE_INLINE_MIME = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


@api.get("/invoices/{invoice_id}/file")
def invoice_file_api(request: Request, invoice_id: int):
    """发票原件文件流：图片/PDF 内联预览，XML/OFD 走附件下载。"""
    if _invoice_forbidden(request, invoice_id):
        return Response("无权限访问该发票", status_code=403)
    p = invoice_service.invoice_file_path(invoice_id)
    if p is None:
        return Response("原件文件不存在", status_code=404)
    ext = p.suffix.lower()
    mime = _FILE_INLINE_MIME.get(ext)
    from app.infra.winpath import fs_path
    if mime:
        return FileResponse(fs_path(p), media_type=mime,
                            content_disposition_type="inline")
    return FileResponse(fs_path(p), media_type="application/octet-stream",
                        filename=p.name, content_disposition_type="attachment")


@api.get("/invoices/{invoice_id}/preview.png")
def invoice_pdf_preview_api(request: Request, invoice_id: int, page: int = 0):
    """PDF 原件逐页渲染为 PNG 图片（抽屉预览用，与图片发票共用同一预览组件）。"""
    if _invoice_forbidden(request, invoice_id):
        return Response("无权限访问该发票", status_code=403)
    png = invoice_service.render_pdf_page(invoice_id, page)
    if png is None:
        return Response("PDF 渲染失败", status_code=404)
    return Response(png, media_type="image/png")


# ---------------------------------------------------------------- 仪表盘
@api.get("/dashboard/expense-breakdown")
def dashboard_expense_breakdown(request: Request, date_from: str = "",
                                date_to: str = ""):
    # 数据隔离：员工只看自己上传发票的费用构成
    user = getattr(request.state, "user", None)
    owner = None if auth_service.is_staff(user) else user["id"]
    data = invoice_service.expense_breakdown(
        date_from=date_from or None,
        date_to=date_to or None,
        top_n=5,
        owner_user_id=owner,
    )
    return _j(data)


# ---------------------------------------------------------------- 分类字典（模块一）
@api.get("/categories")
def list_categories(include_disabled: int = 1):
    return _j(category_service.list_categories(bool(include_disabled)))


@api.post("/categories")
async def add_category(name: str = Form(...), merge_into: str = Form(""),
                       force: int = Form(0), operator: str = Form("admin")):
    """新增自定义分类；相似词先返回 need_confirm 提示合并。"""
    return _j(category_service.add_category(name, merge_into, bool(force), operator))


@api.post("/categories/{category_id}/toggle")
async def toggle_category(category_id: int, operator: str = Form("admin")):
    """启用/禁用分类（分类只能禁用，不能物理删除；系统预设分类锁定）。"""
    return _j(category_service.toggle_category(category_id, operator))


@api.post("/categories/{category_id}/rename")
async def rename_category(category_id: int, name: str = Form(...),
                          force: int = Form(0), operator: str = Form("admin")):
    """重命名自定义分类（仅限未被历史数据使用；系统预设分类锁定）。"""
    return _j(category_service.rename_category(category_id, name, bool(force), operator))


@api.post("/categories/{category_id}/merge")
async def merge_category(category_id: int, target_id: int = Form(...),
                         operator: str = Form("admin")):
    """合并自定义分类：历史数据改为目标分类，源分类自动禁用（系统预设分类锁定）。"""
    return _j(category_service.merge_category(category_id, target_id, operator))


# ---------------------------------------------------------------- 分类冲突（模块四）
@api.get("/conflicts")
def list_conflicts(include_resolved: int = 1):
    return _j(category_service.list_conflicts(bool(include_resolved)))


@api.post("/conflicts/{reimburse_id}/resolve")
async def resolve_conflict(reimburse_id: int, mode: str = Form(...),
                           invoice_id: str = Form(""),
                           operator: str = Form("admin"),
                           versions: str = Form(""),
                           reimburse_version: str = Form("")):
    """冲突仲裁：reimburse=以报销单为准 / invoice=以发票为准 / keep=保留差异。

    一对多且发票分类不一致时，invoice 模式必须携带 invoice_id 明确指定。
    """
    iid = int(invoice_id) if str(invoice_id).strip().isdigit() else None
    try:
        ver_map = _version_map(versions)
        rver = _optional_version(reimburse_version, "reimburse_version")
    except ValueError as e:
        return _j({"ok": False, "message": str(e)})
    return _j(category_service.resolve_conflict(
        reimburse_id, mode, operator, iid,
        versions=ver_map, reimburse_version=rver))


# ---------------------------------------------------------------- 审计日志（模块六）
@api.get("/audit")
def audit_list(limit: int = 100, target_type: str = "", action: str = "",
               keyword: str = "", date_from: str = "", date_to: str = "",
               page: int = 1, page_size: int = 20):
    return _j(audit_service.list_recent(
        limit=limit,
        target_type=target_type or None,
        action=action or None,
        keyword=keyword or None,
        date_from=date_from or None,
        date_to=date_to or None,
        page=page,
        page_size=page_size,
    ))


# ---------------------------------------------------------------- 设置
@api.post("/companies")
async def add_company(name: str = Form(...), tax_no: str = Form(...),
                      is_default: str = Form("")):
    import sqlite3

    from app.repository import db
    from app.repository.repos import company_repo
    try:
        with db.tx() as conn:
            cid = company_repo.insert(conn, name.strip(), tax_no.strip().upper(),
                                      is_default == "1")
    except sqlite3.IntegrityError:
        # uq_company_tax_no：同一税号只能建一个抬头（大小写已统一为大写）
        return _j({"ok": False, "message": "该税号已存在，请勿重复添加"})
    return _j({"id": cid})


@api.get("/settings/companies")
async def list_companies():
    """AJAX 刷新公司抬头列表（用于列表 + 弹窗模式）。"""
    from app.repository import db
    from app.repository.repos import company_repo
    with db.read() as conn:
        companies = company_repo.list(conn)
    return _j({"companies": companies})


@api.post("/companies/{company_id}/delete")
async def delete_company(company_id: int):
    from app.repository import db
    from app.repository.repos import company_repo
    with db.tx() as conn:
        company_repo.delete(conn, company_id)
    return _j({"ok": True, "deleted": company_id})


@api.post("/companies/{company_id}/default")
async def set_default_company(company_id: int):
    """设为默认抬头：先清所有 is_default 再置目标为 1。"""
    from app.repository import db
    from app.repository.repos import company_repo
    with db.tx() as conn:
        company_repo.set_default(conn, company_id)
    return _j({"ok": True, "default_id": company_id})


@api.post("/rules")
async def add_rule(name: str = Form(...), rule_type: str = Form(...),
                   scope: str = Form("invoice"), action: str = Form("block"),
                   stop_on_fail: str = Form(""), enabled: str = Form("1"),
                   tags: str = Form("[]"), config: str = Form("{}")):
    """新增规则：优先级按 10/20/30… 自动生成，保存前做同作用域逻辑冲突校验。"""
    from app.domain.dto import RuleDTO
    from app.domain.rules_engine import (SCOPE_TYPES, TAG_CONFIG_KEYS,
                                         find_conflicts)
    from app.repository import db
    from app.repository.repos import rule_repo
    try:
        cfg = json.loads(config or "{}")
        tag_list = json.loads(tags or "[]")
        if not isinstance(cfg, dict) or not isinstance(tag_list, list):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        return {"ok": False, "message": "config / tags 必须是合法 JSON"}
    if scope not in SCOPE_TYPES or rule_type not in SCOPE_TYPES[scope]:
        return {"ok": False, "message": "该规则类型不适用于所选校验作用域"}
    if rule_type in TAG_CONFIG_KEYS:
        cfg[TAG_CONFIG_KEYS[rule_type]] = [str(t).strip() for t in tag_list if str(t).strip()]

    candidate = RuleDTO(name=name.strip(), rule_type=rule_type, scope=scope,
                        action=action, config=cfg, tags=tag_list)
    with db.tx() as conn:
        existing = [RuleDTO(id=r["id"], name=r["name"], rule_type=r["rule_type"],
                            scope=r.get("scope") or "invoice",
                            action=r.get("action") or "block",
                            priority=r["priority"], config=r["config"],
                            enabled=bool(r["enabled"]))
                    for r in rule_repo.list_all(conn)]
        conflicts = find_conflicts(existing, candidate)
        if conflicts:
            return {"ok": False, "message": "规则逻辑冲突：" + "；".join(conflicts)}
        rid = rule_repo.insert(conn, {
            "name": name.strip(), "rule_type": rule_type, "scope": scope,
            "action": action, "priority": rule_repo.next_priority(conn),
            "stop_on_fail": stop_on_fail == "1", "config": cfg,
            "tags": tag_list, "enabled": enabled == "1",
        })
    return _j({"id": rid})


@api.post("/rules/reorder")
async def reorder_rules(ids: str = Form("")):
    """按前端上移/下移后的顺序重排：自动生成 10/20/30… 优先级。"""
    from app.repository import db
    from app.repository.repos import rule_repo
    order = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    if not order:
        return {"ok": False, "message": "未提供规则顺序"}
    with db.tx() as conn:
        rule_repo.reorder(conn, order)
    return _j({"ids": order})


@api.post("/rules/{rule_id}/config")
async def configure_rule(rule_id: int, config: str = Form("{}"),
                         enabled: str = Form("1"),
                         effective_from: str = Form("")):
    """核心规则弹窗配置：写入参数（税号/敏感词标签、跨期模式）并同步开关状态。

    effective_from：生效起始日（YYYY-MM-DD，空 = 不限），按发票开票日期判断，
    早于该日期的发票不套用本规则。
    """
    from datetime import date
    from app.domain.rules_engine import TAG_CONFIG_KEYS
    from app.repository import db
    from app.repository.repos import rule_repo
    try:
        cfg = json.loads(config or "{}")
        if not isinstance(cfg, dict):
            raise ValueError
    except (json.JSONDecodeError, ValueError):
        return {"ok": False, "message": "config 必须是合法 JSON"}
    eff = (effective_from or "").strip()
    if eff:
        try:
            date.fromisoformat(eff)
        except ValueError:
            return {"ok": False, "message": "生效起始日格式应为 YYYY-MM-DD"}
    with db.tx() as conn:
        rule = rule_repo.get(conn, rule_id)
        if rule is None:
            return {"ok": False, "message": "规则不存在"}
        rt = rule["rule_type"]
        if rt in TAG_CONFIG_KEYS:
            key = TAG_CONFIG_KEYS[rt]
            tags = [str(v).strip() for v in (cfg.get(key) or []) if str(v).strip()]
            if enabled == "1" and not tags:
                return {"ok": False, "message": "请至少填写一个标签后再开启"}
            cfg[key] = tags
            rule["tags"] = tags
        elif rt == "amount":
            lo, hi = cfg.get("min"), cfg.get("max")
            if lo in (None, "") and hi in (None, ""):
                return {"ok": False, "message": "请至少填写金额下限或上限"}
            try:
                if lo not in (None, "") and hi not in (None, "") and float(lo) > float(hi):
                    return {"ok": False, "message": "金额下限不能大于上限"}
            except (TypeError, ValueError):
                return {"ok": False, "message": "金额必须是数字"}
        elif rt == "cross_period":
            mode = cfg.get("mode") or "year"
            if mode not in ("period", "year", "days", "custom"):
                return {"ok": False, "message": "跨期模式不合法"}
            if mode == "days":
                try:
                    days = int(cfg.get("days") or 90)
                except (TypeError, ValueError):
                    return {"ok": False, "message": "天数必须是整数"}
                cfg = {"mode": "days", "days": days}
            elif mode == "custom":
                start = str(cfg.get("start") or "").strip()
                end = str(cfg.get("end") or "").strip()
                if not start and not end:
                    return {"ok": False, "message": "请至少填写起始或终止日期"}
                try:
                    sd = date.fromisoformat(start) if start else None
                    ed = date.fromisoformat(end) if end else None
                except ValueError:
                    return {"ok": False, "message": "日期格式应为 YYYY-MM-DD"}
                if sd and ed and sd > ed:
                    return {"ok": False, "message": "起始日期不能晚于终止日期"}
                cfg = {"mode": "custom", "start": start or None, "end": end or None}
        rule["config"] = cfg
        rule["enabled"] = enabled == "1"
        rule["effective_from"] = eff
        rule_repo.update(conn, rule_id, rule)
    return _j({"id": rule_id, "enabled": rule["enabled"], "config": cfg,
               "effective_from": eff})


@api.post("/rules/{rule_id}/toggle")
async def toggle_rule(rule_id: int):
    from app.repository import db
    from app.repository.repos import rule_repo
    with db.tx() as conn:
        rule = rule_repo.get(conn, rule_id)
        if rule is None:
            return {"ok": False, "message": "规则不存在"}
        rule["enabled"] = not rule["enabled"]
        rule_repo.update(conn, rule_id, rule)
    return _j({"id": rule_id, "enabled": rule["enabled"]})


@api.post("/rules/{rule_id}/delete")
async def delete_rule(rule_id: int):
    from app.repository import db
    from app.repository.repos import rule_repo
    with db.tx() as conn:
        rule_repo.delete(conn, rule_id)
    return _j({"ok": True, "deleted": rule_id})


# ---------------------------------------------------------------- 数据备份与恢复
@api.get("/backup")
async def download_backup():
    """一键备份：数据库 + 全部发票附件 + 配置 + 近期日志打包为 zip。

    返回 FileResponse，文件名带时间戳。前端在调用前可轮询 /backup/status
    确认当前没有备份/恢复在进行；服务端也会自己加锁。
    """
    try:
        info = await run_in_threadpool(backup_service.create_backup)
    except backup_service.BackingUpError as e:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "message": str(e)},
        )
    zip_path = info["zip_path"]
    logger.info("备份已生成: %s (inv=%d, reb=%d, att=%d, size=%s)",
                zip_path.name, info["invoices"], info["reimburses"],
                info["attachments"], info["size_human"])
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=zip_path.name,
    )


@api.get("/backup/status")
async def backup_status():
    """备份/恢复状态查询（前端轮询 + 写路径拦截）。"""
    return _j({"backing_up": backup_service.is_backing_up()})


@api.post("/backup/restore")
async def restore_backup(file: UploadFile = File(...)):
    """恢复数据：上传 zip 覆盖数据库与附件（旧数据带时间戳保底，失败自动回滚）。"""
    if not (file.filename or "").lower().endswith(".zip"):
        return _j({"ok": False, "message": "仅支持 .zip 格式的备份文件"})
    # 流式落盘：备份包可能含 GB 级附件，整包读入内存会把进程打爆
    tmp_path, error = await _stream_upload_to_temp(file, MAX_ZIP_BYTES, ".zip")
    if error:
        return _j({"ok": False, "message": error})
    try:
        result = await run_in_threadpool(backup_service.restore_backup_file, tmp_path)
    except backup_service.BackingUpError as e:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "message": str(e)},
        )
    finally:
        _cleanup_temp(tmp_path)
    return _j(result)


# ---------------------------------------------------------------- 存储容量与附件清理
@api.get("/storage")
async def storage_info():
    """存储容量：整体占用 + 回收站附件体积 + 孤儿文件体积（清理弹窗预扫描用）。"""
    try:
        info = await run_in_threadpool(backup_service.storage_usage)
        return _j({"ok": True, **info})
    except Exception as e:
        logger.exception("storage_info 失败")
        return _j({"ok": False, "message": str(e)})


@api.post("/storage/clean")
async def storage_clean(body: dict):
    """清理附件。body 例：{"recycle": true, "orphan": true, "detach_original": false}。"""
    try:
        if backup_service.is_backing_up():
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "系统正在生成备份/恢复，请稍候再清理"},
            )
        recycle = bool(body.get("recycle"))
        orphan = bool(body.get("orphan"))
        detach = bool(body.get("detach_original"))
        if not (recycle or orphan or detach):
            return _j({"ok": False, "message": "请至少选择一种清理策略"})
        result = await run_in_threadpool(
            backup_service.cleanup_attachments, recycle, orphan, detach
        )
        return _j(result)
    except Exception as e:
        logger.exception("storage_clean 失败")
        return _j({"ok": False, "message": str(e)})


# ---------------------------------------------------------------- 授权与额度
@api.get("/license")
async def license_status():
    """当前授权 + 机器码 + 本月额度（设置页授权卡片）。"""
    st = await run_in_threadpool(license_service.status)
    quota = st.get("quota") or {}
    data = dict(st)
    data["ok"] = True
    # 前端按 quota.quota 展示总量，与 quota_status 的 limit 字段对齐
    data["quota"] = {"unlimited": bool(quota.get("unlimited")),
                     "used": int(quota.get("used") or 0),
                     "quota": quota.get("limit") or 0}
    return _j(data)


# ---------------------------------------------------------------- 附件存储路径迁移（P2-4）
@api.get("/storage/path")
async def storage_path_get():
    return _j({"ok": True, **backup_service.storage_path_info()})


@api.post("/storage/path")
async def storage_path_migrate(body: dict):
    """迁移附件目录：复制 → 校验 → 配置落盘 → 旧目录保底改名，失败自动回滚。"""
    result = await run_in_threadpool(
        backup_service.migrate_upload_dir, (body or {}).get("new_path", ""))
    return _j(result)


# ---------------------------------------------------------------- 数据交接包（P2-3）
@api.get("/handover/export")
async def handover_export():
    """导出数据交接包（发票 + 报销单 + 附件），供主设备合并。"""
    try:
        result = await run_in_threadpool(handover_service.export_handover)
        zip_path = result["zip_path"]
        return FileResponse(
            path=str(zip_path),
            filename=zip_path.name,
            media_type="application/zip",
        )
    except backup_service.BackingUpError as e:
        return JSONResponse(status_code=409, content={"ok": False, "message": str(e)})
    except Exception as e:
        logger.exception("handover_export 失败")
        return _j({"ok": False, "message": str(e)})


@api.post("/handover/export")
async def handover_export_async():
    """异步导出数据交接包（带进度条）。"""
    try:
        def builder(on_progress=None):
            on_progress(8, "正在收集发票与报销单…")
            result = handover_service.export_handover()
            on_progress(55, "正在打包附件…")
            zpath = Path(result["zip_path"])
            data = zpath.read_bytes()
            on_progress(90, "正在准备下载…")
            return zpath.name, data
        tid = _submit_download_task("handover_export", builder)
        return _j({"ok": True, "task_id": tid})
    except backup_service.BackingUpError as e:
        return JSONResponse(status_code=409, content={"ok": False, "message": str(e)})


@api.post("/handover/import")
async def handover_import(file: UploadFile = File(...)):
    """导入交接包：按发票号/单号去重合并，绝不覆盖本机已有账目。"""
    filename = (file.filename or "").lower()
    if not filename.endswith(".zip"):
        return _j({"ok": False, "message": "请上传 .zip 格式的数据交接包"})
    # 流式落盘，避免 2GB 包整块进内存
    tmp_path, error = await _stream_upload_to_temp(file, MAX_ZIP_BYTES, ".zip")
    if error:
        return _j({"ok": False, "message": error})
    try:
        result = await run_in_threadpool(handover_service.import_handover_file, tmp_path)
    except Exception as e:
        logger.exception("handover_import 失败")
        return _j({"ok": False, "message": f"导入失败：{e}"})
    finally:
        _cleanup_temp(tmp_path)
    return _j(result)


# ==============================================================
# 新扩展：真实进度条 / MD5 校验 / Top10 / 诊断包 / 静默备份
# ==============================================================

from app.service import task_service  # noqa: E402  (放在末尾方便追溯)


@api.get("/backup/last")
async def backup_last():
    """读取上次成功备份时间 + 静默备份列表（Tab1 顶部状态展示）。"""
    manual = await run_in_threadpool(backup_service.get_last_backup)
    silent = await run_in_threadpool(backup_service.list_silent_backups)
    return _j({"ok": True, "manual": manual, "silent": silent})


@api.post("/tasks/backup")
async def tasks_backup():
    """异步一键备份：返回 task_id，前端轮询 GET /api/tasks/{id} 拿真实进度。"""
    task_id = await run_in_threadpool(task_service.create_task, "backup", backup_service.create_backup)
    return _j({"ok": True, "task_id": task_id})


@api.post("/tasks/restore")
async def tasks_restore(file: UploadFile = File(...)):
    """异步恢复：文件流式落盘后把路径交给后台线程；先做 MD5 比对再执行恢复。"""
    filename = (file.filename or "").lower()
    if not filename.endswith(".zip"):
        return _j({"ok": False, "message": "请上传 .zip 格式的备份文件"})
    tmp_path, error = await _stream_upload_to_temp(file, MAX_ZIP_BYTES, ".zip")
    if error:
        return _j({"ok": False, "message": error})
    # MD5 预校验：manifest.md5 是"业务载荷摘要"（排除 manifest 自身），
    # 不能用整包字节 MD5 比对，否则所有备份都会被误判为篡改。
    declared_md5 = ""
    try:
        with zipfile.ZipFile(tmp_path) as zf:
            backup_service.validate_zip_members(
                zf, metadata_names={"manifest.json"},
                max_member_bytes=backup_service.MAX_ZIP_MEMBER_BYTES)
            manifest = zf.read("manifest.json").decode("utf-8")
            declared_md5 = (json.loads(manifest).get("md5") or "").lower()
            actual_md5 = backup_service.compute_payload_md5(zf).lower()
    except backup_service.UnsafeZip as e:
        _cleanup_temp(tmp_path)
        return _j({"ok": False, "message": str(e)})
    except (KeyError, zipfile.BadZipFile, json.JSONDecodeError, OSError, RuntimeError):
        _cleanup_temp(tmp_path)
        return _j({"ok": False, "message": "备份文件无效：不是合法的备份包（或已加密）"})
    if declared_md5 and declared_md5 != actual_md5:
        _cleanup_temp(tmp_path)
        return _j({"ok": False, "md5_mismatch": True,
                   "message": "⚠️ 备份包 MD5 校验失败，文件可能被篡改或损坏，禁止恢复！"})
    # 交给后台线程；任务结束后清理临时文件
    task_id = task_service.create_task("restore", _restore_from_temp, tmp_path)
    return _j({"ok": True, "task_id": task_id})


def _restore_from_temp(tmp_path, on_progress=None) -> dict:
    try:
        return backup_service.restore_backup_file(tmp_path, on_progress=on_progress)
    finally:
        _cleanup_temp(Path(tmp_path))


@api.post("/tasks/migrate")
async def tasks_migrate(payload: dict):
    """异步附件路径迁移。payload = {"new_path": "..."}。"""
    new_path = (payload.get("new_path") or "").strip()
    if not new_path:
        return _j({"ok": False, "message": "请输入新路径"})
    task_id = await run_in_threadpool(
        task_service.create_task, "migrate",
        backup_service.migrate_upload_dir, new_path
    )
    return _j({"ok": True, "task_id": task_id})


@api.post("/tasks/clean-selected")
async def tasks_clean_selected(payload: dict):
    """异步按用户勾选清理附件。payload = {"recycle": bool, "orphan": bool, "detach_original": bool}。"""
    recycle = bool(payload.get("recycle"))
    orphan = bool(payload.get("orphan"))
    detach_original = bool(payload.get("detach_original"))
    if not (recycle or orphan or detach_original):
        return _j({"ok": False, "message": "至少勾选一项清理类型"})
    task_id = await run_in_threadpool(
        task_service.create_task, "clean",
        backup_service.cleanup_attachments, recycle, orphan, detach_original
    )
    return _j({"ok": True, "task_id": task_id})


@api.get("/tasks/{task_id}")
async def task_status(task_id: str):
    """轮询任务状态。返回值含 state/progress/message/result/error。"""
    info = await run_in_threadpool(task_service.get_task, task_id)
    if not info:
        return JSONResponse(status_code=404, content={"ok": False, "message": "任务不存在或已过期"})
    return _j({"ok": True, "task": info})


@api.get("/storage/top-attachments")
async def storage_top_attachments(limit: int = 10):
    """返回占用空间最大的前 N 个附件（清理向导左栏）。"""
    items = await run_in_threadpool(backup_service.get_top_attachments, int(limit))
    return _j({"ok": True, "items": items})


@api.get("/system/diagnose")
async def system_diagnose():
    """导出诊断包（日志 + 配置 + 系统信息 + 授权状态，不含用户业务数据）。"""
    try:
        zpath = await run_in_threadpool(backup_service.export_diagnose)
        return FileResponse(
            path=str(zpath),
            filename=zpath.name,
            media_type="application/zip",
        )
    except Exception as e:
        logger.exception("diagnose 失败")
        return _j({"ok": False, "message": f"导出失败：{e}"})


@api.post("/system/diagnose")
async def system_diagnose_async():
    """异步导出诊断包（带进度条）。"""
    def builder(on_progress=None):
        on_progress(8, "正在收集日志与配置…")
        zpath = backup_service.export_diagnose()
        on_progress(60, "正在打包…")
        data = Path(zpath).read_bytes()
        on_progress(90, "正在准备下载…")
        return Path(zpath).name, data
    tid = _submit_download_task("system_diagnose", builder)
    return _j({"ok": True, "task_id": tid})
