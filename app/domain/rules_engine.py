"""规则引擎：可配置业务规则（rule 表），与内置校验（InvoiceValidator）叠加。

规则按 priority 升序执行（数值越小越先执行），stop_on_fail=1 时失败即短路。
两类作用域：
- invoice   针对单张发票（发票导入校验、匹配时逐张发票检查）
- reimburse 针对单笔报销单（匹配时对报销单检查）

支持类型：buyer_tax_no / seller_blacklist / sensitive_words / period /
amount / cross_period / red_flush；兼容旧数据中的 dedup / custom。
"""
from datetime import date
from decimal import Decimal
from typing import List, Optional

from app.domain.dto import InvoiceDTO, Issue, ReimburseDTO, RuleDTO

# 各作用域允许的规则类型（保存时校验，防止配出永不适用的规则）
SCOPE_TYPES = {
    "invoice": {"buyer_tax_no", "seller_blacklist", "sensitive_words",
                "period", "amount", "cross_period", "red_flush", "dedup", "custom"},
    "reimburse": {"sensitive_words", "amount", "period", "custom"},
}

# 标签型规则 -> config 字段名
TAG_CONFIG_KEYS = {
    "buyer_tax_no": "tax_nos",
    "seller_blacklist": "sellers",
    "sensitive_words": "words",
}


def rule_severity(rule: RuleDTO) -> str:
    """规则命中后的严重级别：阻断 -> ERROR；警告 -> WARN。"""
    return "ERROR" if (rule.action or "block") == "block" else "WARN"


def _norm(text: str) -> str:
    """比对用归一化：去空白、转小写（敏感词/销方名称匹配不区分大小写与空格）。"""
    return "".join(str(text or "").split()).lower()


class RuleEngine:
    """纯函数：DTO + 规则列表 -> [Issue]。"""

    def validate(self, dto, rules: List[RuleDTO]) -> List[Issue]:
        """按 DTO 类型自动选取作用域（InvoiceDTO -> invoice，ReimburseDTO -> reimburse）。"""
        scope = "reimburse" if isinstance(dto, ReimburseDTO) else "invoice"
        return self._run(dto, scope, rules)

    def validate_pair(self, invoice: InvoiceDTO, reimburse: Optional[ReimburseDTO],
                      rules: List[RuleDTO]) -> List[Issue]:
        """匹配时的完整检查：发票侧规则 + 报销单侧规则 + 跨期规则。"""
        issues = self._run(invoice, "invoice", rules)
        if reimburse is not None:
            issues.extend(self._run(reimburse, "reimburse", rules))
        issues.extend(self._check_cross_period(invoice, reimburse, rules))
        return issues

    # ------------------------------------------------------------ 内部
    def _run(self, dto, scope: str, rules: List[RuleDTO]) -> List[Issue]:
        issues: List[Issue] = []
        ordered = sorted((r for r in rules
                          if r.enabled and (r.scope or "invoice") == scope),
                         key=lambda r: r.priority)
        for rule in ordered:
            failed = False
            try:
                failed = self._apply(rule, dto, issues)
            except Exception as e:  # 规则配置错误不应中断校验流程
                issues.append(Issue("RULE_ERROR", f"规则 [{rule.name}] 执行异常: {e}", "WARN"))
                failed = False
            if failed and rule.stop_on_fail:
                break
        return issues

    def _apply(self, rule: RuleDTO, dto, issues: List[Issue]) -> bool:
        cfg = rule.config or {}
        rt = rule.rule_type
        sev = rule_severity(rule)

        # 生效起始日门禁：开票日期早于该日期的发票不套用本规则（空 = 不限）
        eff = (rule.effective_from or "").strip()
        if eff:
            d = getattr(dto, "invoice_date" if isinstance(dto, InvoiceDTO)
                        else "reimburse_date", None)
            if d and str(d)[:10] < eff:
                return False

        if rt == "buyer_tax_no":
            if not isinstance(dto, InvoiceDTO):
                return False
            tax_nos = {str(t).strip().upper() for t in cfg.get("tax_nos", []) if str(t).strip()}
            if tax_nos and dto.buyer_tax_no and dto.buyer_tax_no.upper() not in tax_nos:
                issues.append(Issue(
                    "BUYER_TAX_NO_NOT_ALLOWED",
                    f"该【单张发票】购买方税号（{dto.buyer_tax_no}）不在白名单内（规则：{rule.name}）",
                    sev))
                return True
            return False

        if rt == "seller_blacklist":
            if not isinstance(dto, InvoiceDTO):
                return False
            keywords = [str(s).strip() for s in cfg.get("sellers", []) if str(s).strip()]
            if not keywords:
                return False
            seller = _norm(dto.seller_name)
            tax = _norm(dto.seller_tax_no)
            for kw in keywords:
                n = _norm(kw)
                if not n:
                    continue
                if n in seller or n == tax:
                    # 阻断优先：命中销方黑名单时，即便购买方税号在白名单内也强制阻断
                    issues.append(Issue(
                        "SELLER_BLACKLISTED",
                        f"该【单张发票】销方（{dto.seller_name or dto.seller_tax_no}）在黑名单内（规则：{rule.name}）",
                        "ERROR"))
                    return True
            return False

        if rt == "sensitive_words":
            words = [str(w).strip() for w in cfg.get("words", []) if str(w).strip()]
            text, label = _sensitive_text(dto)
            if not words:
                return False
            if not text:
                # 缺失数据防误杀：摘要为空无法比对 -> 只告警，不阻断
                issues.append(Issue(
                    "SENSITIVE_TEXT_MISSING",
                    f"因摘要缺失，敏感词规则未生效（规则：{rule.name}）",
                    "WARN"))
                return False
            normalized = _norm(text)
            for w in words:
                if _norm(w) in normalized:
                    issues.append(Issue(
                        "SENSITIVE_WORD_HIT",
                        f"该【{label}】摘要/内容命中敏感词（{w}）（规则：{rule.name}）",
                        sev))
                    return True
            return False

        if rt == "period":
            d = getattr(dto, "invoice_date" if isinstance(dto, InvoiceDTO) else "reimburse_date", None)
            start = cfg.get("start") or None
            end = cfg.get("end") or None
            if d and (start or end):
                if start and d < start:
                    issues.append(Issue(
                        "PERIOD_BEFORE",
                        f"该【{_target_label(dto)}】日期（{d}）早于允许期间 {start}"
                        f"（规则：{rule.name}）",
                        sev))
                    return True
                if end and d > end:
                    issues.append(Issue(
                        "PERIOD_AFTER",
                        f"该【{_target_label(dto)}】日期（{d}）晚于允许期间 {end}"
                        f"（规则：{rule.name}）",
                        sev))
                    return True
            return False

        if rt == "amount":
            amount = dto.total_amount if isinstance(dto, InvoiceDTO) else dto.amount
            if amount is None:
                return False
            lo = cfg.get("min")
            hi = cfg.get("max")
            if lo not in (None, "") and amount < _dec(lo):
                issues.append(Issue(
                    "AMOUNT_BELOW_MIN",
                    f"该【{_target_label(dto)}】金额（{_fmt(amount)}）低于规则限制（{_fmt(lo)}）",
                    sev))
                return True
            if hi not in (None, "") and amount > _dec(hi):
                issues.append(Issue(
                    "AMOUNT_ABOVE_MAX",
                    f"该【{_target_label(dto)}】价税合计（{_fmt(amount)}）超过规则限制（{_fmt(hi)}）",
                    sev))
                return True
            return False

        if rt == "red_flush" or rt == "dedup":
            if not isinstance(dto, InvoiceDTO):
                return False
            enabled = cfg.get("disallow_red_flush")
            if rt == "red_flush" and enabled is None:
                enabled = True
            if enabled and dto.is_red_flush:
                issues.append(Issue(
                    "RED_FLUSH_NOT_ALLOWED",
                    f"该【单张发票】为红冲（负数）发票，禁止参与报销（规则：{rule.name}）",
                    sev))
                return True
            return False

        if rt == "cross_period" and isinstance(dto, InvoiceDTO):
            # 跨期属核心风控，默认开启即生效：未显式配置模式时按「本年度」校验。
            # 不默认用 period（报销期间内），否则发票日期早于报销期间的正常场景会被误伤。
            mode = str(cfg.get("mode") or "year")
            inv_date = _as_date(dto.invoice_date)
            if mode in ("year", "days", "custom") and inv_date is not None:
                if mode == "year" and inv_date.year != date.today().year:
                    issues.append(Issue(
                        "CROSS_PERIOD",
                        f"该【单张发票】开票日期（{inv_date}）不在本年度内（规则：{rule.name}）",
                        sev))
                    return True
                if mode == "days":
                    try:
                        limit = int(cfg.get("days") or 90)
                    except (TypeError, ValueError):
                        limit = 90
                    if (date.today() - inv_date).days > limit:
                        issues.append(Issue(
                            "CROSS_PERIOD",
                            f"该【单张发票】开票日期（{inv_date}）超出最近 {limit} 天"
                            f"（规则：{rule.name}）",
                            sev))
                        return True
                if mode == "custom":
                    sd = _as_date(cfg.get("start"))
                    ed = _as_date(cfg.get("end"))
                    if sd and inv_date < sd:
                        issues.append(Issue(
                            "CROSS_PERIOD",
                            f"该【单张发票】开票日期（{inv_date}）早于自定义起始日期 {sd}"
                            f"（规则：{rule.name}）",
                            sev))
                        return True
                    if ed and inv_date > ed:
                        issues.append(Issue(
                            "CROSS_PERIOD",
                            f"该【单张发票】开票日期（{inv_date}）晚于自定义终止日期 {ed}"
                            f"（规则：{rule.name}）",
                            sev))
                        return True
            return False

        # custom：预留类型，暂不产生问题
        return False

    def _check_cross_period(self, invoice: InvoiceDTO, reimburse: Optional[ReimburseDTO],
                            rules: List[RuleDTO]) -> List[Issue]:
        if reimburse is None:
            return []
        start, end = reimburse.period_range
        if not invoice.invoice_date or not (start or end):
            return []
        issues: List[Issue] = []
        for rule in sorted((r for r in rules
                            if r.enabled and (r.scope or "invoice") == "invoice"
                            and r.rule_type == "cross_period"),
                           key=lambda r: r.priority):
            # year / days / custom 模式不依赖报销期间，已在 _apply 中处理；
            # 只有显式选择「报销期间内」才在此按报销单起止日期校验
            if str((rule.config or {}).get("mode") or "") != "period":
                continue
            # 生效起始日门禁：早于规则生效日的发票不套用该规则
            eff = (rule.effective_from or "").strip()
            if eff and str(invoice.invoice_date)[:10] < eff:
                continue
            if start and invoice.invoice_date < start:
                issues.append(Issue(
                    "CROSS_PERIOD",
                    f"该【单张发票】开票日期（{invoice.invoice_date}）早于报销期间 {start} ~ {end or '未填'}",
                    rule_severity(rule)))
            elif end and invoice.invoice_date > end:
                issues.append(Issue(
                    "CROSS_PERIOD",
                    f"该【单张发票】开票日期（{invoice.invoice_date}）超出报销期间 {start or '未填'} ~ {end}",
                    rule_severity(rule)))
        return issues


def find_conflicts(rules: List[RuleDTO], candidate: RuleDTO) -> List[str]:
    """保存前的逻辑死锁防御：同一作用域内的规则区间互相重叠时拒绝保存。

    典型冲突：同作用域同时存在「金额 ≤ 5000」与「金额 ≤ 10000」两条区间规则，
    命中顺序与判定结果不稳定，视为规则逻辑冲突。
    """
    conflicts: List[str] = []
    if candidate.rule_type != "amount":
        return conflicts
    lo, hi = _range_of(candidate)
    for r in rules:
        if not r.enabled or r.rule_type != "amount":
            continue
        if (r.scope or "invoice") != (candidate.scope or "invoice"):
            continue
        if r.id and r.id == candidate.id:
            continue
        olo, ohi = _range_of(r)
        if _overlap(lo, hi, olo, ohi):
            conflicts.append(
                f"「{r.name}」的金额区间（{_fmt(olo)} ~ {_fmt(ohi)}）与"
                f"「{candidate.name}」的区间（{_fmt(lo)} ~ {_fmt(hi)}）重叠")
    return conflicts


# ---------------------------------------------------------------- 辅助
def _sensitive_text(dto) -> tuple:
    """取用于敏感词比对的文本：发票取项目摘要；报销单取备注/事由/费用类型。"""
    if isinstance(dto, InvoiceDTO):
        return (dto.item_summary or ""), "单张发票"
    parts = [dto.remark, dto.reason, dto.expense_type]
    return "".join(str(p or "") for p in parts), "单笔报销单"


def _target_label(dto) -> str:
    return "单张发票" if isinstance(dto, InvoiceDTO) else "单笔报销单"


def _as_date(v) -> Optional[date]:
    """宽松解析开票日期：支持 date 对象与 'YYYY-MM-DD...' 字符串。"""
    if isinstance(v, date):
        return v
    if not v:
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _range_of(rule: RuleDTO) -> tuple:
    cfg = rule.config or {}
    lo = cfg.get("min")
    hi = cfg.get("max")
    return (None if lo in (None, "") else _dec(lo),
            None if hi in (None, "") else _dec(hi))


def _overlap(a_lo, a_hi, b_lo, b_hi) -> bool:
    """两个区间是否重叠（None 表示无界）。"""
    if a_lo is not None and a_hi is not None and b_lo is not None and b_hi is not None:
        return a_lo <= b_hi and b_lo <= a_hi
    if a_hi is not None and b_lo is not None and b_lo > a_hi:
        return False
    if b_hi is not None and a_lo is not None and a_lo > b_hi:
        return False
    return True


def _fmt(v) -> str:
    """金额展示：去掉多余小数位。"""
    if v is None:
        return "不限"
    try:
        d = Decimal(str(v))
    except Exception:
        return str(v)
    s = format(d.normalize(), "f")
    return s


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v))
    except Exception:
        return Decimal("0")
