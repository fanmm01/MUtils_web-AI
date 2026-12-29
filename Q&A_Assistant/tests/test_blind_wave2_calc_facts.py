"""Wave 2 Worker A 1-to-1 regression tests for calculation.py and facts.py.

Covers:
- B-P1-08: Condition/exception/colon-list/double-negative guards in facts.py
- B-P1-19: Decimal formatting, ASCII unit boundaries, and date/bound negation in facts.py
- B-P1-09: Thousands-comma preservation in _iter_source_lines
- B-P1-10: Mixed Chinese/Arabic numeral bounds & ambiguous shorthand rejection
- B-P1-11: Optional 个 before known units, unsupported 个-units, slash & Chinese unit collisions
- B-P1-12: Unknown suffixes in _BARE_CONST_OP/_MUL_DIV_OP, unmodeled ops, multi-asks, conversions
- B-P1-13: Multi-table heading qualifier filtering & numeric identifier/time key columns
- B-P1-14: Chinese unary 负/零下, hyphen-glued ID rejection, and signed step polarity
- B-P1-23: Area/volume/ordinal exclusions, binary LHS symbolic arith, comparative 高/低
- B-P3-02: Exact >28-digit terminating Fraction->Decimal conversion without truncation
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from fractions import Fraction

import pytest

from qa_assistant.calculation import (
    _fraction_to_decimal,
    _operand_from_span,
    arithmetic_kind,
    derive_calculation,
    parse_number,
    resolve_calculation,
)
from qa_assistant.facts import _values, critical_fact_issues, structurally_supported
from qa_contracts.answers import Citation, SourceEvidence
from qa_contracts.knowledge import Chunk, Locator, LocatorKind


def _chunk(text: str, name: str = "c1") -> Chunk:
    return Chunk(
        chunk_id=name,
        kb_id="kb",
        version_id="v1",
        revision_id=f"rev-{name}",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
        locator=Locator(kind=LocatorKind.TEXT_LINES, start_line=1, end_line=1),
        ordinal=0,
    )


def _source(
    quote: str,
    *,
    ref: int = 1,
    chunk_id: str = "c1",
    heading: str | None = None,
) -> SourceEvidence:
    locator = Locator(
        kind=LocatorKind.MARKDOWN_LINES,
        heading=heading,
        start_line=1,
        end_line=max(1, len(quote.splitlines())),
    )
    digest = "sha256:" + hashlib.sha256(quote.encode("utf-8")).hexdigest()
    citation = Citation(
        citation_id=f"cit-{chunk_id}",
        kb_id="kb",
        chunk_id=chunk_id,
        version_id="v1",
        revision_id="r1",
        revision_digest=digest,
        content_hash=hashlib.sha256(quote.encode("utf-8")).hexdigest(),
        detail_path=f"/kb/doc/{chunk_id}",
        locator=locator,
        quote=quote,
    )
    return SourceEvidence(ref=ref, evidence_id=chunk_id, citation=citation)


# ---------------------------------------------------------------------------
# 1. B-P1-08: facts.py condition / exception / colon-list / double-negative
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("source_text", "dropped_claim"),
    [
        ("除非另行批准，可以申请退款。", "可以申请退款。"),
        ("可以申请退款，除非超过七天。", "可以申请退款。"),
        ("除了VIP会员外，需支付手续费。", "需支付手续费。"),
        ("除了法定节假日以外，每日开放。", "每日开放。"),
        ("假如审核未通过，可以重新提交。", "可以重新提交。"),
        ("倘若发生故障，立即停机。", "立即停机。"),
        ("一旦提交订单，不可取消。", "不可取消。"),
        ("可以申请退款，前提是商品未拆封。", "可以申请退款。"),
        ("以已实名认证为前提，可以提交申请。", "可以提交申请。"),
        ("Users may apply, except minors.", "Users may apply."),
        ("Users may apply except minors.", "Users may apply."),
    ],
)
def test_b_p1_08_dropped_conditions_and_exceptions_rejected(
    source_text: str, dropped_claim: str
) -> None:
    chunk = _chunk(source_text)
    assert structurally_supported(dropped_claim, [chunk]) is False
    issues = critical_fact_issues(dropped_claim, [chunk])
    assert any(issue.reason_code == "condition_mismatch" for issue in issues)


def test_b_p1_08_colon_introduced_condition_bullets_keep_governing_context() -> None:
    source_text = "仅当用户已实名认证时：\n- 可以申请退款。\n- 可以申请提现。"
    chunk = _chunk(source_text)

    assert structurally_supported("可以申请退款。", [chunk]) is False
    assert structurally_supported("可以申请提现。", [chunk]) is False
    issues = critical_fact_issues("可以申请退款。", [chunk])
    assert any(issue.reason_code == "condition_mismatch" for issue in issues)

    # Preserving the governing condition remains structurally supported
    assert structurally_supported("仅当用户已实名认证时，可以申请退款。", [chunk]) is True
    assert critical_fact_issues("仅当用户已实名认证时，可以申请退款。", [chunk]) == []

    # Neutral non-condition heading must not break standalone bullet support
    neutral = _chunk("办理说明：\n- 办理时间为15个工作日。")
    assert structurally_supported("办理时间为15个工作日。", [neutral]) is True


def test_b_p1_08_uncertain_double_negative_not_dropped() -> None:
    chunk = _chunk("非特殊情况并非不允许退款，可以提交申请。")
    assert structurally_supported("可以提交申请。", [chunk]) is False
    # Exact complete context remains supported
    assert structurally_supported("非特殊情况并非不允许退款，可以提交申请。", [chunk]) is True


# ---------------------------------------------------------------------------
# 2. B-P1-19: facts.py Decimal formatting, ASCII unit boundaries, date bounds
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("source_text", "claim_text"),
    [
        ("办理时间为10天。", "办理时间为十天。"),
        ("办理时间为十天。", "办理时间为10天。"),
        ("办理时间为100天。", "办理时间为一百天。"),
        ("Processing takes 10 days.", "Processing takes ten days."),
        ("Processing takes ten days.", "Processing takes 10 days."),
    ],
)
def test_b_p1_19_decimal_format_avoids_scientific_notation_mismatch(
    source_text: str, claim_text: str
) -> None:
    issues = critical_fact_issues(claim_text, [_chunk(source_text)])
    assert not any(issue.reason_code == "numeric_mismatch" for issue in issues)
    assert issues == []


def test_b_p1_19_ascii_unit_boundary_does_not_parse_guests_as_gram() -> None:
    _, quantities = _values("Up to 10 guests are allowed.")
    assert len(quantities) == 1
    assert quantities[0].value == "10"
    assert quantities[0].unit == ""

    _, gram_quantities = _values("Weight is 10 g.")
    assert len(gram_quantities) == 1
    assert gram_quantities[0].unit == "gram"


def test_b_p1_19_bound_phrases_do_not_trigger_false_negation_mismatch() -> None:
    issues = critical_fact_issues(
        "请截至2025年5月1日提交。", [_chunk("请不晚于2025年5月1日提交。")]
    )
    assert not any(issue.reason_code == "negation_mismatch" for issue in issues)

    issues_early = critical_fact_issues(
        "请于2025年5月1日起提交。", [_chunk("请不早于2025年5月1日提交。")]
    )
    assert not any(issue.reason_code == "negation_mismatch" for issue in issues_early)

    # Equivalent upper/lower numeric qualifiers align without false mismatch
    assert critical_fact_issues("费用最多十元。", [_chunk("费用不多于10元。")]) == []
    assert critical_fact_issues("费用不超过10元。", [_chunk("费用不高于10元。")]) == []
    assert critical_fact_issues("费用不少于10元。", [_chunk("费用不低于10元。")]) == []

    # Dropping 不高于/不低于/不多于 reports condition_mismatch, never negation_mismatch
    dropped = critical_fact_issues("费用为10元。", [_chunk("费用不高于10元。")])
    assert any(issue.reason_code == "condition_mismatch" for issue in dropped)
    assert not any(issue.reason_code == "negation_mismatch" for issue in dropped)


# ---------------------------------------------------------------------------
# 3. B-P1-09: Thousands-comma preservation in _iter_source_lines
# ---------------------------------------------------------------------------
def test_b_p1_09_thousands_comma_preserved_in_source_lines() -> None:
    src = _source("标准预算为 1,200 元。", heading="预算")
    calc = derive_calculation("标准预算翻倍是多少元？", [src])
    assert calc is not None
    assert calc.text == "2400元（1200 × 2）"

    src_million = _source("年度预算为 1,200,000 元, 有效期为 30 天。", heading="预算")
    calc_half = derive_calculation("年度预算减半是多少元？", [src_million])
    assert calc_half is not None
    assert calc_half.text == "600000元（1200000 ÷ 2）"


# ---------------------------------------------------------------------------
# 4. B-P1-10: Mixed Chinese/Arabic numerals strict bounds & shorthand guard
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("1万5", None),
        ("2亿5", None),
        ("1万0", None),
        ("2亿0", None),
        ("1万0000", None),
        ("1万10000", None),
        ("10000万", None),
        ("1万50", None),
        ("1万500", None),
        ("2亿5000", None),
        ("1万05", None),
        ("1万050", None),
        ("2亿05", None),
        ("2亿0500", None),
        ("1亿05万", None),
        ("1亿050万", None),
        ("2亿5000万05", None),
        ("2亿00000000", None),
        ("1万", Decimal("10000")),
        ("1万5000", Decimal("15000")),
        ("1万0500", Decimal("10500")),
        ("1万0005", Decimal("10005")),
        ("1万零五", Decimal("10005")),
        ("2亿5000万", Decimal("250000000")),
        ("1亿0500万", Decimal("105000000")),
        ("2亿00000500", Decimal("200000500")),
    ],
)
def test_b_p1_10_mixed_cn_numeral_validation(token: str, expected: Decimal | None) -> None:
    assert parse_number(token) == expected


def test_b_p1_10_ambiguous_mixed_numeral_in_operation_fails_closed() -> None:
    src = _source("标准预算为 5000 元。", heading="预算")
    kind, calc = resolve_calculation("标准预算增加1万5元是多少元？", [src])
    assert kind == "unsupported"
    assert calc is None


# ---------------------------------------------------------------------------
# 5. B-P1-11: 个 before known units, unsupported 个-units, slash & collisions
# ---------------------------------------------------------------------------
def test_b_p1_11_ge_before_known_unit_parses_real_unit() -> None:
    src = _source("处理时长为 2 个小时。", heading="时效")
    calc_dbl = derive_calculation("处理时长翻倍是多少小时？", [src])
    assert calc_dbl is not None
    assert calc_dbl.text == "4小时（2 × 2）"

    calc_conv = derive_calculation("处理时长换算成分钟是多少？", [src])
    assert calc_conv is not None
    assert calc_conv.text == "120分钟（2小时 × 60）"


@pytest.mark.parametrize(
    ("quote", "question"),
    [
        ("处理时长为 6 个月。", "处理时长翻倍是多少？"),
        ("合同期限为 2 个季度。", "合同期限翻倍是多少？"),
        ("交付周期为 3 个星期。", "交付周期翻倍是多少？"),
        ("利率变动为 2 个百分点。", "利率变动翻倍是多少？"),
        ("单价为 10 元 / 件。", "单价翻倍是多少元？"),
        ("单价为 10 元每件。", "单价翻倍是多少元？"),
        ("价格为 100 日元。", "价格翻倍是多少？"),
        ("重量为 10 克拉。", "重量翻倍是多少？"),
        ("零钱为 50 分钱。", "零钱翻倍是多少？"),
        ("占比为 3 分之一。", "占比翻倍是多少？"),
        ("庆典为 10 周年。", "庆典翻倍是多少？"),
        ("客流量为 500 人次。", "客流量翻倍是多少？"),
    ],
)
def test_b_p1_11_unsupported_ge_units_rates_and_prefix_collisions_fail_closed(
    quote: str, question: str
) -> None:
    src = _source(quote, heading="参数")
    assert derive_calculation(question, [src]) is None


def test_b_p1_11_target_unit_prefix_collisions_fail_closed() -> None:
    src_time = _source("办理期限为 24 小时。", heading="时效")
    kind_jpy, calc_jpy = resolve_calculation("办理期限换算成日元是多少？", [src_time])
    assert kind_jpy == "unsupported"
    assert calc_jpy is None

    src_mass = _source("样品重量为 1 千克。", heading="规格")
    kind_ct, calc_ct = resolve_calculation("样品重量换算成克拉是多少？", [src_mass])
    assert kind_ct == "unsupported"
    assert calc_ct is None


# ---------------------------------------------------------------------------
# 6. B-P1-12: Unknown suffixes, unmodeled ops, multi-questions, conversions
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("quote", "question"),
    [
        ("标准费用为 50 元。", "标准费用先增加 100 美元是多少元？"),
        ("标准费用为 50 元。", "标准费用先增加 100 美元，再翻倍是多少元？"),
        ("标准费用为 50 元。", "标准费用乘以 2 美元是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍，再扣 50 元是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍，再优惠 20 元是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍，再平分给 4 个人是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍，再均分给 4 个人是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍，再分摊给 4 个人是多少元？"),
        ("标准费用为 50 元。", "标准费用翻倍是多少元？另外展馆几点关门？"),
        ("标准费用为 50 元。", "标准费用翻倍是多少元？展馆几点关门？"),
        ("标准费用为 50 元。", "标准费用和基础费用翻倍后分别是多少元？"),
        ("设备配额为 36 米。", "设备配额转换为英尺是多少？"),
        ("设备配额为 36 米。", "设备配额翻倍后转换为英尺是多少？"),
        ("循环水箱的容量为 80 升。", "循环水箱的容量换算成升和毫升分别是多少？"),
        ("循环水箱的容量为 80 升。", "循环水箱的容量翻倍后换算成升和毫升分别是多少？"),
    ],
)
def test_b_p1_12_unmodeled_suffixes_ops_multi_asks_and_bad_conversions_fail_closed(
    quote: str, question: str
) -> None:
    src = _source(quote, heading="参数")
    kind, calc = resolve_calculation(question, [src])
    assert kind == "unsupported"
    assert calc is None


def test_b_p1_12_non_calc_multi_question_not_hijacked() -> None:
    src = _source("展馆 9 点开门，17 点关门。", heading="开放时间")
    assert resolve_calculation("展馆几点开门？另外展馆几点关门？", [src]) == ("", None)


# ---------------------------------------------------------------------------
# 7. B-P1-13: Table heading qualifier filtering & numeric identifier keys
# ---------------------------------------------------------------------------
def test_b_p1_13_table_heading_qualifier_filters_matching_table() -> None:
    t2023 = _source(
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 500 |\n| 水电 | 200 |",
        ref=1,
        chunk_id="t2023",
        heading="2023年费用表",
    )
    t2024 = _source(
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 600 |\n| 水电 | 300 |",
        ref=2,
        chunk_id="t2024",
        heading="2024年费用表",
    )
    c_sum = derive_calculation("2023年费用表的费用总和是多少元？", [t2023, t2024])
    assert c_sum is not None and not c_sum.conflict
    assert c_sum.text == "700元（500 + 200）"
    assert [s.evidence_id for s in c_sum.sources] == ["t2023"]

    c_avg = derive_calculation("2024年费用表的费用平均值是多少元？", [t2023, t2024])
    assert c_avg is not None and c_avg.text == "450元（(600 + 300) ÷ 2）"

    c_max = derive_calculation("2023年费用表中费用最高的是哪一项，是多少元？", [t2023, t2024])
    assert c_max is not None and c_max.text == "房租：500元（对比 500元、200元）"

    c_min = derive_calculation("2023年费用表中费用最低的是哪一项，是多少元？", [t2023, t2024])
    assert c_min is not None and c_min.text == "水电：200元（对比 500元、200元）"

    c_diff = derive_calculation("2023年费用表中房租比水电多多少元？", [t2023, t2024])
    assert c_diff is not None and c_diff.text == "300元（500 − 200）"


def test_b_p1_13_numeric_identifier_and_time_columns_retained_in_key_cols() -> None:
    single_tbl = _source(
        "| 年份 | 部门 | 营收（万元） |\n"
        "| --- | --- | --- |\n"
        "| 2023 | 研发部 | 100 |\n"
        "| 2024 | 研发部 | 120 |",
        heading="营收统计",
    )
    c_single = derive_calculation("各年度研发部营收总和是多少万元？", [single_tbl])
    assert c_single is not None and not c_single.conflict
    assert c_single.text == "220万元（100 + 120）"

    # Across two chunks with same 部门 but different 年份 -> sums without false conflict
    t1 = _source(
        "| 年份 | 部门 | 营收（万元） |\n| --- | --- | --- |\n| 2023 | 研发部 | 100 |",
        ref=1,
        chunk_id="y23",
        heading="营收统计",
    )
    t2 = _source(
        "| 年份 | 部门 | 营收（万元） |\n| --- | --- | --- |\n| 2024 | 研发部 | 120 |",
        ref=2,
        chunk_id="y24",
        heading="营收统计",
    )
    c_cross = derive_calculation("研发部营收总和是多少万元？", [t1, t2])
    assert c_cross is not None and not c_cross.conflict
    assert c_cross.text == "220万元（100 + 120）"

    # ID / 序号 key columns also retained
    id_tbl = _source(
        "| 序号 | ID | 部门 | 费用（元） |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | 101 | 行政 | 100 |\n"
        "| 2 | 102 | 行政 | 250 |",
        heading="费用明细",
    )
    c_id = derive_calculation("费用总和是多少元？", [id_tbl])
    assert c_id is not None and c_id.text == "350元（100 + 250）"


# ---------------------------------------------------------------------------
# 8. B-P1-14: Chinese unary 负/零下, hyphen IDs, and negative step polarity
# ---------------------------------------------------------------------------
def test_b_p1_14_chinese_unary_negative_and_hyphen_id_rejection() -> None:
    src_neg = _source("标准偏移量为负10米。", heading="偏移")
    calc = derive_calculation("标准偏移量翻倍是多少米？", [src_neg])
    assert calc is not None
    assert calc.text == "-20米（-10 × 2）"

    src_below_zero = _source("基准水位为零下 10 米。", heading="水位")
    calc_bz = derive_calculation("基准水位翻倍是多少米？", [src_below_zero])
    assert calc_bz is not None
    assert calc_bz.text == "-20米（-10 × 2）"

    # Hyphen-glued model/ID codes must return None
    assert _operand_from_span("型号为 A-100") is None
    assert _operand_from_span("产品编号为 X1-200") is None
    src_id = _source("设备型号为 A-100。", heading="规格")
    assert derive_calculation("设备型号翻倍是多少？", [src_id]) is None


def test_b_p1_14_inverse_step_polarity_propagates_sign() -> None:
    src_inline = _source(
        "基准水位为 100 米，每多一个标准排放档位减少 10 米。", heading="水位规则"
    )
    c_add = derive_calculation("基准水位增加一个标准排放档位后是多少米？", [src_inline])
    assert c_add is not None
    assert c_add.text == "90米（100 − 10）"

    c_sub = derive_calculation("基准水位减少一个标准排放档位后是多少米？", [src_inline])
    assert c_sub is not None
    assert c_sub.text == "110米（100 + 10）"

    src_two_clause = _source(
        "基准水位为 100 米。每上升一个标准海拔档位，水位下降 10 米。", heading="水位规则"
    )
    c_alt_inc = derive_calculation("基准水位增加一个标准海拔档位后是多少米？", [src_two_clause])
    assert c_alt_inc is not None
    assert c_alt_inc.text == "90米（100 − 10）"

    c_alt_up = derive_calculation("基准水位上升一个标准海拔档位后是多少米？", [src_two_clause])
    assert c_alt_up is not None
    assert c_alt_up.text == "90米（100 − 10）"

    c_alt_two = derive_calculation("基准水位上升两个标准海拔档位后是多少米？", [src_two_clause])
    assert c_alt_two is not None
    assert c_alt_two.text == "80米（100 − 2 × 10）"


# ---------------------------------------------------------------------------
# 9. B-P1-23: Area/volume/ordinal, unary negative, and adjectival 高/低
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "question",
    [
        "展厅面积是多少平方米？",
        "园区面积是多少平方千米？",
        "瓷砖面积是多少平方厘米？",
        "水池容积是多少立方米？",
        "容器容积是多少立方厘米？",
        "立方体模型是什么材质？",
        "倒数第二项是什么？",
        "温度为 -5 度时是什么等级？",
        "当温度为 -5 度时需要什么措施？",
        "高 3 米的展台是什么材质？",
        "低 2 米的门洞是什么材质？",
    ],
)
def test_b_p1_23_factual_questions_not_hijacked_as_calculations(question: str) -> None:
    src = _source("展厅面积为 120 平方米。高 3 米的展台采用钢结构。", heading="说明")
    assert resolve_calculation(question, [src]) == ("", None)
    assert arithmetic_kind(question, [src]) == ""


def test_b_p1_23_comparative_and_imperative_height_changes_still_work() -> None:
    src = _source("标准展台高度为 5 米。", heading="展台")
    for q in (
        "比标准展台高 3 米是多少米？",
        "标准展台高度增高 3 米是多少米？",
        "标准展台高度调高 3 米是多少米？",
        "标准展台高度高出 3 米是多少米？",
    ):
        kind, calc = resolve_calculation(q, [src])
        assert kind == "chain"
        assert calc is not None and calc.text == "8米（5 + 3）"

    # Real unsupported math operators remain classified as unsupported
    for bad in (
        "标准展台高度的平方是多少？",
        "标准展台高度的立方是多少？",
        "标准展台高度的倒数是多少？",
        "标准展台高度 - 2 米是多少米？",
    ):
        assert arithmetic_kind(bad, [src]) == "unsupported"


# ---------------------------------------------------------------------------
# 10. B-P3-02: Exact >28-digit terminating Fraction->Decimal conversion
# ---------------------------------------------------------------------------
def test_b_p3_02_fraction_to_decimal_no_28_digit_truncation() -> None:
    for frac in (
        Fraction(1, 2**45),
        Fraction(-1, 2**45),
        Fraction(1, 5**35),
        Fraction(10, 1),
        Fraction(3, 2),
        Fraction(0),
    ):
        dec = _fraction_to_decimal(frac)
        assert dec is not None
        assert Fraction(dec) == frac


# ---------------------------------------------------------------------------
# Wave 4B 1-to-1 regression tests (facts.py & calculation.py)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("source_text", "dropped_claim"),
    [
        ("如果审核通过；可以申请退款。", "可以申请退款。"),
        ("材料齐全后；开始受理。", "开始受理。"),
        ("特价商品除外，所有商品均可退款。", "所有商品均可退款。"),
        ("所有商品均可退款，特价商品除外。", "所有商品均可退款。"),
        ("非工作时间，不得入内。", "不得入内。"),
        ("非VIP会员；需支付手续费。", "需支付手续费。"),
        ("Users may apply provided they register.", "Users may apply."),
        ("All items qualify, excluding clearance goods.", "All items qualify."),
        ("Refunds are available as long as the seal is intact.", "Refunds are available."),
        ("仅限以下情况可以退款：\n商品未拆封\n保留原始发票", "商品未拆封"),
        ("仅限以下情况可以退款：\n商品未拆封\n保留原始发票", "保留原始发票"),
        ("满足以下条件时可退款：\n- 商品完好\n- 保留原始发票", "商品完好"),
        ("满足以下条件时可退款：\n- 商品完好\n- 保留原始发票", "保留原始发票"),
    ],
)
def test_w4b_01_facts_semicolon_chuwai_fei_english_and_multiline_colon_lists(
    source_text: str, dropped_claim: str
) -> None:
    chunk = _chunk(source_text)
    assert structurally_supported(dropped_claim, [chunk]) is False
    issues = critical_fact_issues(dropped_claim, [chunk])
    assert any(issue.reason_code == "condition_mismatch" for issue in issues)


def test_w4b_01_facts_multiline_colon_preservation_and_ge_xiaoshi_unit() -> None:
    non_bullet = _chunk("仅限以下情况可以退款：\n商品未拆封\n保留原始发票")
    assert structurally_supported("仅限以下情况可以退款：保留原始发票", [non_bullet]) is True
    assert critical_fact_issues("仅限以下情况可以退款：保留原始发票", [non_bullet]) == []

    bullet_cond = _chunk("满足以下条件时可退款：\n- 商品完好\n- 保留原始发票")
    assert structurally_supported("满足以下条件时可退款：保留原始发票", [bullet_cond]) is True
    assert critical_fact_issues("满足以下条件时可退款：保留原始发票", [bullet_cond]) == []

    # P3 note: 个小时 aligns with 小时
    assert critical_fact_issues("需要2小时。", [_chunk("需要2个小时。")]) == []
    assert critical_fact_issues("需要2个小时。", [_chunk("需要2小时。")]) == []
    assert critical_fact_issues("需要两小时。", [_chunk("需要2个小时。")]) == []


def test_w4b_02_malformed_leading_zero_mixed_cn_in_operation_fails_closed() -> None:
    src = _source("标准预算为 5000 元。", heading="预算")
    for question in (
        "标准预算增加1万05元是多少元？",
        "标准预算增加1万050元是多少元？",
        "标准预算增加1亿05万元是多少元？",
    ):
        assert resolve_calculation(question, [src]) == ("unsupported", None)


def test_w4b_03_fen_collision_and_ge_unknown_unit_blocks() -> None:
    src_time = _source("标准时长为 10 分钟。", heading="时效")
    assert resolve_calculation("标准时长翻倍和减半分别是多少？", [src_time]) == (
        "unsupported",
        None,
    )
    assert resolve_calculation("标准时长翻倍后分配给2人是多少？", [src_time]) == (
        "unsupported",
        None,
    )

    for phrase in (
        "延迟为 10 个毫秒。",
        "延迟为 10 个微秒。",
        "延迟为 10 个纳秒。",
        "面积为 10 个平方米。",
        "面积为 10 个平米。",
        "容积为 10 个立方米。",
        "预算为 100 个美元。",
        "预算为 100 个欧元。",
        "预算为 100 个英镑。",
        "长度为 10 个英尺。",
        "长度为 10 个英寸。",
        "重量为 10 个磅。",
        "重量为 10 个盎司。",
        "容量为 10 个加仑。",
        "面积为 10 个公顷。",
        "面积为 10 个亩。",
        "期限为 3 个年。",
        "容量为 5 个GB。",
        "容量为 5 个MB。",
        "容量为 5 个KB。",
        "容量为 5 个TB。",
        "延迟为 20 个ms。",
        "频率为 60 个Hz。",
    ):
        assert _operand_from_span(phrase) is None
        assert derive_calculation("该参数翻倍是多少？", [_source(phrase, heading="参数")]) is None


def test_w4b_04_qian_fanyifan_convert_and_single_op_unknown_unit() -> None:
    src_budget = _source("标准预算为 50 元。", heading="预算")
    c_qian = derive_calculation("标准预算翻倍后是多少钱？", [src_budget])
    assert c_qian is not None and c_qian.text == "100元（50 × 2）"

    c_total_qian = derive_calculation("标准预算翻倍后一共多少钱？", [src_budget])
    assert c_total_qian is not None and c_total_qian.text == "100元（50 × 2）"

    c_fanyifan = derive_calculation("标准预算翻一番是多少？", [src_budget])
    assert c_fanyifan is not None and c_fanyifan.text == "100元（50 × 2）"

    assert resolve_calculation("标准预算增加 100 美元是多少？", [src_budget]) == (
        "unsupported",
        None,
    )
    assert resolve_calculation("标准预算增加 10 元/件是多少？", [src_budget]) == (
        "unsupported",
        None,
    )

    src_len = _source("标准长度为 200 厘米。", heading="长度")
    c_conv = derive_calculation("标准长度转换为多少米？", [src_len])
    assert c_conv is not None and c_conv.text == "2米（200厘米 ÷ 100）"


def test_w4b_05_table_title_fail_closed_count_and_inline_emphasis() -> None:
    t2023 = _source(
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 500 |\n| 水电 | 200 |",
        ref=1,
        chunk_id="t2023",
        heading="2023年费用表",
    )
    t2024 = _source(
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 600 |\n| 水电 | 300 |",
        ref=2,
        chunk_id="t2024",
        heading="2024年费用表",
    )
    # Fail closed on missing qualifier even for single candidate table
    assert derive_calculation("2025年费用表的费用总和是多少元？", [t2023, t2024]) is None
    assert derive_calculation("2024年费用表的费用总和是多少元？", [t2023]) is None

    tq1 = _source(
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 100 |\n| 水电 | 50 |",
        ref=1,
        chunk_id="tq1",
        heading="Q1费用表",
    )
    assert derive_calculation("Q2费用表的费用总和是多少元？", [tq1]) is None

    # Count applies heading qualifier filtering
    c_cnt = derive_calculation("2023年费用表一共有几条？", [t2023, t2024])
    assert c_cnt is not None and c_cnt.text == "2条"
    assert [s.evidence_id for s in c_cnt.sources] == ["t2023"]
    assert derive_calculation("2025年费用表一共有几条？", [t2023, t2024]) is None

    # Markdown emphasis & trailing parentheticals stripped on inline titles
    inline_multi = _source(
        "**2023年费用表（单位：元）**\n"
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 500 |\n| 水电 | 200 |\n\n"
        "_2024年费用表_（单位：元）\n"
        "| 项目 | 费用（元） |\n| --- | --- |\n| 房租 | 600 |\n| 水电 | 300 |",
        ref=1,
        chunk_id="inline-both",
        heading="财务报表",
    )
    c_inline_sum = derive_calculation("2023年费用表的费用总和是多少元？", [inline_multi])
    assert c_inline_sum is not None and c_inline_sum.text == "700元（500 + 200）"
    c_inline_cnt = derive_calculation("2024年费用表一共有几条？", [inline_multi])
    assert c_inline_cnt is not None and c_inline_cnt.text == "2条"
    assert derive_calculation("2025年费用表的费用总和是多少元？", [inline_multi]) is None


def test_w4b_06_cn_hyphen_id_and_every_inline_verb_anchoring() -> None:
    assert _operand_from_span("标准编号为甲-100。") is None
    assert derive_calculation("标准编号翻倍是多少？", [_source("标准编号为甲-100。")]) is None

    # Legitimate unary negative directly after verb remains supported
    c_neg = derive_calculation("标准偏移量翻倍是多少米？", [_source("标准偏移量为-10米。")])
    assert c_neg is not None and c_neg.text == "-20米（-10 × 2）"

    src_obs = _source("基准水位为 100 米，每增加一个障碍物减少10米。", heading="规则")
    c_obs = derive_calculation("基准水位增加一个障碍物后是多少米？", [src_obs])
    assert c_obs is not None and c_obs.text == "90米（100 − 10）"

    src_quota = _source("基准水位为 100 米，每增加一个配额增加10米。", heading="规则")
    c_quota = derive_calculation("基准水位增加一个配额后是多少米？", [src_quota])
    assert c_quota is not None and c_quota.text == "110米（100 + 10）"


@pytest.mark.parametrize(
    "question",
    [
        "房间面积是多少平方英尺？",
        "屏幕面积是多少平方英寸？",
        "货柜容积是多少立方英尺？",
        "包装容积是多少立方英寸？",
        "冷库温度 -5 度是什么标准？",
        "第 1 - 3 章是什么内容？",
        "1+1 联名活动是什么？",
        "比原方案高 3 米的展台是什么材质？",
    ],
)
def test_w4b_11_non_calc_imperial_temp_range_brand_and_comparative_modifier(
    question: str,
) -> None:
    src = _source("冷库温度 -5 度为冷藏标准。比原方案高 3 米的展台采用钢结构。", heading="说明")
    assert resolve_calculation(question, [src]) == ("", None)
    assert arithmetic_kind(question, [src]) == ""
    assert arithmetic_kind(question) == ""


def test_w4c_parallel_conjunction_gap_and_expanded_ge_units() -> None:
    src_time = _source("标准时长为 39 分钟。", heading="时长")
    for q in (
        "标准时长翻倍和减半是多少？",
        "标准时长翻倍或减半是多少？",
        "标准时长翻倍与减半是多少？",
    ):
        assert resolve_calculation(q, [src_time]) == ("unsupported", None), q

    src_budget = _source("标准预算为 50 元。", heading="预算")
    for q in (
        "标准预算增加 10 元或减少 10 元是多少？",
        "标准预算翻倍和增加 10 元是多少？",
    ):
        assert resolve_calculation(q, [src_budget]) == ("unsupported", None), q

    for raw in ("标准面积为 10 个平方千米。", "标准容量为 10 个GiB。", "标准温度为 10 个摄氏度。"):
        src = _source(raw, heading="参数")
        assert resolve_calculation("标准参数翻倍是多少？", [src]) == ("chain", None), raw
