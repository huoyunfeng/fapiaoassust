"""核心引擎单元测试：状态机 / 标准化 / 校验 / 去重 / 匹配 / 规则。

运行: python -m pytest tests/ -v
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from app.domain.dedup import DedupEngine, Fingerprint
from app.domain.dto import InvoiceDTO, ReimburseDTO, RuleDTO
from app.domain.matcher import MatchEngine
from app.domain.normalize import NormalizeEngine, parse_date, to_decimal
from app.domain.rules_engine import RuleEngine
from app.domain.states import (InvoiceStatus, InvalidTransition,
                               assert_invoice_transition, assert_match_transition)
from app.domain.validator import InvoiceValidator


# ---------------------------------------------------------------- 状态机
class TestStateMachine:
    def test_happy_path(self):
        assert_invoice_transition("PARSING", "PARSED")
        assert_invoice_transition("PARSED", "NORMAL")
        assert_invoice_transition("NORMAL", "MATCHED")
        assert_invoice_transition("NORMAL", "DUPLICATE")
        assert_invoice_transition("ABNORMAL", "NORMAL")
        assert_invoice_transition("DUPLICATE", "NORMAL")

    def test_forbidden_jumps(self):
        with pytest.raises(InvalidTransition):
            assert_invoice_transition("PARSING", "NORMAL")       # 跳过 PARSED
        with pytest.raises(InvalidTransition):
            assert_invoice_transition("ABNORMAL", "MATCHED")     # 跳转
        with pytest.raises(InvalidTransition):
            assert_invoice_transition("DUPLICATE", "MATCHED")
        with pytest.raises(InvalidTransition):
            assert_match_transition("PENDING", "CONFIRMED")      # 必须经 SUSPICIOUS/CONFLICT

    def test_match_machine(self):
        assert_match_transition("PENDING", "MATCHED")
        assert_match_transition("PENDING", "SUSPICIOUS")
        assert_match_transition("PENDING", "CONFLICT")
        assert_match_transition("PENDING", "UNMATCHED")
        assert_match_transition("SUSPICIOUS", "CONFIRMED")
        assert_match_transition("SUSPICIOUS", "REJECTED")
        assert_match_transition("CONFLICT", "CONFIRMED")


# ---------------------------------------------------------------- 标准化
class TestNormalize:
    def test_to_decimal(self):
        assert to_decimal("1,234.50") == Decimal("1234.50")
        assert to_decimal("￥99.9") == Decimal("99.90")
        assert to_decimal("") is None
        assert to_decimal(None) is None
        assert to_decimal("abc") is None
        assert to_decimal("-56.789") == Decimal("-56.79")

    def test_parse_date(self):
        assert parse_date("2026-01-05") == "2026-01-05"
        assert parse_date("2026/1/5") == "2026-01-05"
        assert parse_date("2026年1月5日") == "2026-01-05"
        assert parse_date("20260105") == "2026-01-05"
        assert parse_date("2026.1.5") == "2026-01-05"
        assert parse_date("垃圾") is None
        assert parse_date("") is None

    def test_clean_tax_no(self):
        ne = NormalizeEngine()
        assert ne._clean_tax_no(" 91 1100-MA5x ") == "911100MA5X"

    def test_roundtrip(self):
        ne = NormalizeEngine()
        dto = ne.normalize(InvoiceDTO(invoice_no=" 24120 ", invoice_date="2026/3/1",
                                      total_amount="￥1,000.00"))
        assert dto.invoice_no == "24120"
        assert dto.invoice_date == "2026-03-01"
        assert dto.total_amount == Decimal("1000.00")


# ---------------------------------------------------------------- 校验
class TestValidator:
    def _ok(self, **kw):
        base = dict(invoice_no="24120001", invoice_date="2026-06-01",
                    amount=Decimal("88.00"), tax_amount=Decimal("12.00"),
                    total_amount=Decimal("100.00"))
        base.update(kw)
        return InvoiceDTO(**base)

    def test_valid(self):
        assert InvoiceValidator().validate(self._ok()) == []

    def test_c1_missing(self):
        issues = InvoiceValidator().validate(self._ok(invoice_no=""))
        assert any(i.code == "MISSING_FIELD" for i in issues)

    def test_c2_amount_mismatch(self):
        issues = InvoiceValidator().validate(self._ok(total_amount=Decimal("101.00")))
        assert any(i.code == "AMOUNT_MISMATCH" for i in issues)

    def test_c2_tolerance(self):
        # ±0.01 容差内不报错
        assert not any(i.code == "AMOUNT_MISMATCH"
                       for i in InvoiceValidator().validate(self._ok(total_amount=Decimal("100.01"))))

    def test_c3_tax_no_format(self):
        issues = InvoiceValidator().validate(self._ok(buyer_tax_no="123"))
        assert any(i.code == "TAX_NO_FORMAT" and i.severity == "WARN" for i in issues)

    def test_c4_future_date(self):
        issues = InvoiceValidator().validate(self._ok(invoice_date="2099-01-01"))
        assert any(i.code == "FUTURE_DATE" and i.severity == "ERROR" for i in issues)

    def test_c4_too_old(self):
        issues = InvoiceValidator().validate(self._ok(invoice_date="2000-01-01"))
        assert any(i.code == "TOO_OLD" and i.severity == "WARN" for i in issues)

    def test_c5_red_flush(self):
        dto = self._ok(amount=Decimal("-100.00"), tax_amount=Decimal("0"),
                       total_amount=Decimal("-100.00"))
        issues = InvoiceValidator().validate(dto)
        assert dto.is_red_flush is True
        issues2 = InvoiceValidator().validate(self._ok(amount=Decimal("100.00"),
                                                       total_amount=Decimal("-100.00")))
        assert any(i.code == "SIGN_MISMATCH" for i in issues2)


# ---------------------------------------------------------------- 去重
class TestDedup:
    def test_file_hash(self):
        hit = DedupEngine().check(
            Fingerprint("hash1", "", "NO1"),
            [(5, "hash1", "CODE", "NO1")])
        assert hit and hit.kind == "file_hash" and hit.existing_id == 5

    def test_code_no(self):
        hit = DedupEngine().check(
            Fingerprint("hash2", "CODE", "NO1"),
            [(5, "hash1", "CODE", "NO1")])
        assert hit and hit.kind == "code_no"

    def test_no_hit(self):
        assert DedupEngine().check(
            Fingerprint("hash2", "CODE", "NO2"),
            [(5, "hash1", "CODE", "NO1")]) is None

    def test_codeless_invoice_matched_by_no(self):
        # 数电发票无代码：仅按发票号判重
        hit = DedupEngine().check(
            Fingerprint("hash2", "", "NO1"),
            [(5, "hash1", "", "NO1")])
        assert hit and hit.kind == "code_no"

    def test_code_mismatch_no_hit(self):
        # 一方有代码一方无代码：不判重
        assert DedupEngine().check(
            Fingerprint("hash2", "", "NO1"),
            [(5, "hash1", "CODE", "NO1")]) is None


# ---------------------------------------------------------------- 匹配
class TestMatcher:
    def _inv(self, **kw):
        base = dict(invoice_no="NO100", invoice_date="2026-06-01",
                    total_amount=Decimal("100.00"))
        base.update(kw)
        return InvoiceDTO(**base)

    def _reb(self, **kw):
        base = dict(reimburse_no="R1", amount=Decimal("100.00"), invoice_no="NO100",
                    period_start="2026-06-01", period_end="2026-06-30")
        base.update(kw)
        return ReimburseDTO(**base)

    def test_exact_auto_match(self):
        ps = MatchEngine().score_pair(self._inv(), self._reb())
        assert ps.match_type == "exact"
        assert ps.score >= 0.95
        assert MatchEngine().decide_status(ps) == "MATCHED"

    def test_conflict_on_no_diff(self):
        """裁决2：号不一致但金额一致 + 日期相近 → 疑似填错，推 SUSPICIOUS（不是 CONFLICT）。"""
        ps = MatchEngine().score_pair(
            self._inv(invoice_no="NO999"), self._reb(invoice_no="NO100"))
        # 新架构：号不一致但金额/日期全中 → 疑似号填错 → SUSPICIOUS，不是 CONFLICT
        assert MatchEngine().decide_status(ps) == "SUSPICIOUS"
        assert ps.suspected_no_error and ps.is_conflict

    def test_conflict_on_amount(self):
        """唯一键金额冲突：号一致但金额差大（>1 元容差）→ CONFLICT。"""
        ps = MatchEngine().score_pair(
            self._inv(), self._reb(amount=Decimal("150.00"), invoice_no="NO100"))
        # 短路逻辑：号一致 + 金额差 50 > 1 元 → 情况 C → conflict_fields=["amount"]
        assert "amount" in ps.conflict_fields
        assert MatchEngine().decide_status(ps) == "CONFLICT"

    def test_suspicious_fuzzy(self):
        ps = MatchEngine().score_pair(
            self._inv(invoice_no="NO1001"), self._reb(invoice_no="NO100"))
        assert MatchEngine().decide_status(ps) == "SUSPICIOUS"

    def test_no_invoice_no_amount_only(self):
        ps = MatchEngine().score_pair(self._inv(), self._reb(invoice_no=""))
        assert MatchEngine().decide_status(ps) == "SUSPICIOUS"

    def test_out_of_period_penalty(self):
        """第二阶段日期扣分：唯一键未命中时（报销单不填号），日期超出期间应降分。"""
        # 报销单不填号 → 走第二阶段多维打分，日期维度正常参与
        ps_in = MatchEngine().score_pair(self._inv(), self._reb(invoice_no=""))
        ps_out = MatchEngine().score_pair(
            self._inv(invoice_date="2026-01-01"), self._reb(invoice_no=""))
        assert ps_out.score < ps_in.score

    def test_registered_invoice_date_outside_single_day_window(self):
        """报销单未填期间但登记了发票日期：按登记日期判定，不被报销日期单日窗口误杀。"""
        ps = MatchEngine().score_pair(
            self._inv(invoice_no="NO100", invoice_date="2026-06-13"),
            ReimburseDTO(amount=Decimal("100.00"), invoice_no="NO999",
                         reimburse_date="2026-06-01", invoice_date="2026-06-13"))
        assert ps.raw_scores["date"] == 1.0
        assert ps.suspected_no_error
        assert MatchEngine().decide_status(ps) == "SUSPICIOUS"

    def test_many_to_one(self):
        eng = MatchEngine()
        combo = eng.find_many_to_one(
            [self._inv(invoice_no="A", total_amount=Decimal("60.00")),
             self._inv(invoice_no="B", total_amount=Decimal("40.00"))],
            self._reb())
        assert combo is not None and len(combo) == 2

    def test_many_to_one_single_not_allowed(self):
        eng = MatchEngine()
        combo = eng.find_many_to_one(
            [self._inv(invoice_no="A", total_amount=Decimal("100.00"))], self._reb())
        assert combo is None

    def test_score_range(self):
        # I10: score ∈ [0,1]
        ps = MatchEngine().score_pair(self._inv(), self._reb())
        assert 0.0 <= ps.score <= 1.0


# ---------------------------------------------------------------- 规则
class TestRules:
    def test_buyer_tax_no(self):
        rule = RuleDTO(name="白名单", rule_type="buyer_tax_no",
                       config={"tax_nos": ["91110000AAAA"]})
        issues = RuleEngine().validate(InvoiceDTO(buyer_tax_no="OTHER"), [rule])
        assert any(i.code == "BUYER_TAX_NO_NOT_ALLOWED" for i in issues)
        assert RuleEngine().validate(InvoiceDTO(buyer_tax_no="91110000AAAA"), [rule]) == []

    def test_period(self):
        rule = RuleDTO(name="期间", rule_type="period",
                       config={"start": "2026-01-01", "end": "2026-12-31"})
        issues = RuleEngine().validate(InvoiceDTO(invoice_date="2025-06-01"), [rule])
        assert any(i.code == "PERIOD_BEFORE" for i in issues)

    def test_amount_bounds(self):
        rule = RuleDTO(name="上限", rule_type="amount", config={"max": 1000})
        issues = RuleEngine().validate(InvoiceDTO(total_amount=Decimal("2000")), [rule])
        assert any(i.code == "AMOUNT_ABOVE_MAX" for i in issues)

    def test_priority_and_stop(self):
        r1 = RuleDTO(name="r1", rule_type="buyer_tax_no", priority=1,
                     stop_on_fail=True, config={"tax_nos": ["X"]})
        r2 = RuleDTO(name="r2", rule_type="amount", priority=2, config={"max": 10})
        issues = RuleEngine().validate(
            InvoiceDTO(buyer_tax_no="Y", total_amount=Decimal("999")), [r1, r2])
        # r1 失败且短路 -> r2 不执行
        assert len(issues) == 1

    def test_effective_from_skips_older_invoices(self):
        """生效起始日按开票日期判断：早于该日的发票不套用规则，之后正常校验。"""
        rule = RuleDTO(name="白名单", rule_type="buyer_tax_no",
                       effective_from="2026-01-01",
                       config={"tax_nos": ["91110000AAAA"]})
        old = InvoiceDTO(buyer_tax_no="OTHER", invoice_date="2025-12-31")
        new = InvoiceDTO(buyer_tax_no="OTHER", invoice_date="2026-01-02")
        assert RuleEngine().validate(old, [rule]) == []
        assert any(i.code == "BUYER_TAX_NO_NOT_ALLOWED"
                   for i in RuleEngine().validate(new, [rule]))

    def test_effective_from_skips_cross_period(self):
        """跨期规则同样受生效起始日约束（匹配阶段校验）。"""
        rule = RuleDTO(name="跨期", rule_type="cross_period",
                       effective_from="2026-02-01",
                       config={"mode": "period"})
        reb = ReimburseDTO(reimburse_no="BX", amount=Decimal("100"),
                           period_start="2026-03-01", period_end="2026-03-31")
        old = InvoiceDTO(invoice_no="A", invoice_date="2026-01-15",
                         total_amount=Decimal("100"))
        new = InvoiceDTO(invoice_no="B", invoice_date="2026-02-15",
                         total_amount=Decimal("100"))
        assert RuleEngine().validate_pair(old, reb, [rule]) == []
        assert any(i.code == "CROSS_PERIOD"
                   for i in RuleEngine().validate_pair(new, reb, [rule]))

    # ---- 6.2 后端执行逻辑 ----
    def test_seller_blacklist_beats_tax_whitelist(self):
        """黑白名单冲突：命中销方黑名单时即便税号白名单通过也强制阻断。"""
        white = RuleDTO(name="白名单", rule_type="buyer_tax_no", priority=1,
                        config={"tax_nos": ["91110000AAAA"]})
        black = RuleDTO(name="黑名单", rule_type="seller_blacklist", priority=2,
                        config={"sellers": ["某某贸易"]})
        dto = InvoiceDTO(buyer_tax_no="91110000AAAA", seller_name="某某贸易有限公司")
        issues = RuleEngine().validate(dto, [white, black])
        hits = [i for i in issues if i.code == "SELLER_BLACKLISTED"]
        assert hits and hits[0].severity == "ERROR"

    def test_sensitive_word_hit(self):
        rule = RuleDTO(name="敏感词", rule_type="sensitive_words",
                       config={"words": ["礼品"]})
        issues = RuleEngine().validate(InvoiceDTO(item_summary="办公用品礼品"), [rule])
        assert any(i.code == "SENSITIVE_WORD_HIT" for i in issues)
        assert issues[0].severity == "ERROR"

    def test_sensitive_word_missing_summary_only_warns(self):
        """缺失数据防误杀：摘要为空时只告警，不阻断。"""
        rule = RuleDTO(name="敏感词", rule_type="sensitive_words",
                       config={"words": ["礼品"]})
        issues = RuleEngine().validate(InvoiceDTO(item_summary=""), [rule])
        assert any(i.code == "SENSITIVE_TEXT_MISSING" and i.severity == "WARN"
                   for i in issues)
        assert not any(i.severity == "ERROR" for i in issues)

    def test_warn_action_returns_warning(self):
        rule = RuleDTO(name="金额上限", rule_type="amount", action="warn",
                       config={"max": 5000})
        issues = RuleEngine().validate(InvoiceDTO(total_amount=Decimal("6500")), [rule])
        assert issues and issues[0].severity == "WARN"
        assert "价税合计（6500）超过规则限制（5000）" in issues[0].message

    def test_amount_block_message_format(self):
        """6.3 阻断反馈文案：该【单张发票】价税合计（6500）超过规则限制（5000）。"""
        rule = RuleDTO(name="金额上限", rule_type="amount", config={"max": 5000})
        issues = RuleEngine().validate(InvoiceDTO(total_amount=Decimal("6500")), [rule])
        assert issues[0].severity == "ERROR"
        assert issues[0].message.startswith("该【单张发票】价税合计（6500）超过规则限制（5000）")

    def test_cross_period(self):
        # 显式设置为「报销期间内」才校验；空配置视为未设置条件，不拦截
        rule = RuleDTO(name="跨期", rule_type="cross_period", config={"mode": "period"})
        inv = InvoiceDTO(invoice_date="2026-03-01", total_amount=Decimal("100"))
        reb = ReimburseDTO(period_start="2026-01-01", period_end="2026-01-31")
        issues = RuleEngine().validate_pair(inv, reb, [rule])
        assert any(i.code == "CROSS_PERIOD" for i in issues)
        assert RuleEngine().validate_pair(
            InvoiceDTO(invoice_date="2026-01-15"), reb, [rule]) == []
        # 未配置 mode：默认按「本年度」校验——跨年发票拦截，同年发票通过
        from datetime import date as _d
        blank = RuleDTO(name="跨期", rule_type="cross_period")
        last_year = InvoiceDTO(invoice_date="2025-06-01",
                               total_amount=Decimal("100"))
        this_year = InvoiceDTO(invoice_date=f"{_d.today().year}-06-01",
                               total_amount=Decimal("100"))
        assert any(i.code == "CROSS_PERIOD"
                   for i in RuleEngine().validate(last_year, [blank]))
        assert RuleEngine().validate(this_year, [blank]) == []

    def test_scope_filter(self):
        """作用域生效：报销单作用域的规则不作用于发票。"""
        rule = RuleDTO(name="报销金额", rule_type="amount", scope="reimburse",
                       config={"max": 5000})
        assert RuleEngine().validate(InvoiceDTO(total_amount=Decimal("9000")), [rule]) == []
        issues = RuleEngine().validate(ReimburseDTO(amount=Decimal("9000")), [rule])
        assert any(i.code == "AMOUNT_ABOVE_MAX" for i in issues)

    def test_disabled_rule_skipped(self):
        rule = RuleDTO(name="停用", rule_type="amount", enabled=False, config={"max": 1})
        assert RuleEngine().validate(InvoiceDTO(total_amount=Decimal("100")), [rule]) == []

    def test_find_conflicts_on_overlapping_amount(self):
        """6.2 逻辑死锁防御：同作用域金额区间重叠 -> 判定冲突。"""
        from app.domain.rules_engine import find_conflicts
        existing = [RuleDTO(id=1, name="全额5000", rule_type="amount",
                            scope="invoice", config={"max": 5000})]
        candidate = RuleDTO(name="金额<10000", rule_type="amount",
                            scope="invoice", config={"max": 10000})
        conflicts = find_conflicts(existing, candidate)
        assert conflicts and "重叠" in conflicts[0]
        # 不同作用域不算冲突
        other_scope = RuleDTO(name="报销上限", rule_type="amount",
                              scope="reimburse", config={"max": 10000})
        assert find_conflicts(existing, other_scope) == []


class TestMultiInvoiceSplit:
    """一行多票拆分：金额必须与报销单一致，尾差落在最后一行。"""

    def test_remainder_lands_on_last_row(self):
        from app.infra.excel import split_multi_invoice

        rows = [{"row_index": 2, "amount": "200.00",
                 "invoice_no": "A,B,C", "reimburse_no": "BX1"}]
        parts = split_multi_invoice(rows, ",")
        amounts = [p["amount"] for p in parts]
        assert amounts == [66.67, 66.67, 66.66], amounts
        assert round(sum(amounts), 2) == 200.00

    def test_even_split_has_no_remainder(self):
        from app.infra.excel import split_multi_invoice

        rows = [{"row_index": 3, "amount": "100.00", "invoice_no": "X,Y"}]
        parts = split_multi_invoice(rows, ",")
        assert [p["amount"] for p in parts] == [50.0, 50.0]
        assert all(p["split_type"] == "one_to_many" for p in parts)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
