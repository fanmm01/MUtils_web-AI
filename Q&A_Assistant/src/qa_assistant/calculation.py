"""Deterministic, source-cited server-side calculation engine.

Supports:
- Multi-step chained arithmetic (named steps, constants, percentages, multiply/divide)
- Dimensional unit conversion (pure conversion, explicit identity conversion, mixed-unit math)
- Single-table and cross-table Markdown numeric aggregation (sum/avg/max/min/diff/count)
- Strict fail-closed refusals for unsupported operators, division by zero,
  cross-dimension mismatches, missing operands, or conflicting values.

Zero external dependencies: relies exclusively on the Python standard library
(`fractions.Fraction` for exact intermediate arithmetic, `decimal.Decimal` for
public value types and display formatting).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation, localcontext
from fractions import Fraction
from typing import Literal

from qa_contracts.answers import SourceEvidence

# ---------------------------------------------------------------------------
# Dimensional Unit Registry (exact Fraction conversion factors to canonical unit)
# ---------------------------------------------------------------------------
_UNIT_SPEC: dict[str, tuple[str, Fraction]] = {
    # Length -> canonical: 米
    "毫米": ("length", Fraction(1, 1000)),
    "mm": ("length", Fraction(1, 1000)),
    "厘米": ("length", Fraction(1, 100)),
    "cm": ("length", Fraction(1, 100)),
    "分米": ("length", Fraction(1, 10)),
    "dm": ("length", Fraction(1, 10)),
    "米": ("length", Fraction(1)),
    "m": ("length", Fraction(1)),
    "千米": ("length", Fraction(1000)),
    "公里": ("length", Fraction(1000)),
    "km": ("length", Fraction(1000)),
    # Volume -> canonical: 升 (case-sensitive: allow mL/ml and L/l, reject M/G/T/ML)
    "毫升": ("volume", Fraction(1, 1000)),
    "ml": ("volume", Fraction(1, 1000)),
    "mL": ("volume", Fraction(1, 1000)),
    "升": ("volume", Fraction(1)),
    "l": ("volume", Fraction(1)),
    "L": ("volume", Fraction(1)),
    # Mass -> canonical: 千克
    "毫克": ("mass", Fraction(1, 1000000)),
    "mg": ("mass", Fraction(1, 1000000)),
    "克": ("mass", Fraction(1, 1000)),
    "g": ("mass", Fraction(1, 1000)),
    "千克": ("mass", Fraction(1)),
    "公斤": ("mass", Fraction(1)),
    "kg": ("mass", Fraction(1)),
    "吨": ("mass", Fraction(1000)),
    "t": ("mass", Fraction(1000)),
    # Time -> canonical: 秒 (Note: 工作日 is intentionally a separate dimension!)
    "秒": ("time", Fraction(1)),
    "分钟": ("time", Fraction(60)),
    "分": ("time", Fraction(60)),
    "小时": ("time", Fraction(3600)),
    "天": ("time", Fraction(86400)),
    "日": ("time", Fraction(86400)),
    "周": ("time", Fraction(604800)),
    # Currency -> canonical: 元
    "元": ("currency", Fraction(1)),
    "万元": ("currency", Fraction(10000)),
    # Discrete / non-convertible dimensions
    "个工作日": ("workday", Fraction(1)),
    "工作日": ("workday", Fraction(1)),
    "件": ("count_item", Fraction(1)),
    "个": ("count_unit", Fraction(1)),
    "次": ("count_time", Fraction(1)),
    "页": ("count_page", Fraction(1)),
    "人": ("count_person", Fraction(1)),
    "台": ("count_device", Fraction(1)),
    "套": ("count_set", Fraction(1)),
    "条": ("count_row", Fraction(1)),
    "": ("scalar", Fraction(1)),
}

_UNIT_CANONICAL_DISPLAY: dict[str, str] = {
    "mm": "毫米", "cm": "厘米", "dm": "分米", "m": "米", "km": "千米",
    "ml": "毫升", "mL": "毫升", "l": "升", "L": "升",
    "mg": "毫克", "g": "克", "kg": "千克", "t": "吨",
    "个工作日": "工作日",
}

# Longer units first so regex prefers 毫米/厘米/千米/个工作日/工作日/分钟/小时/万元 over 米/分/元
_CN_UNITS_ORDERED = sorted(
    (u for u in _UNIT_SPEC if u and not u.isascii()), key=len, reverse=True
)
_CN_NON_GE_UNITS_ORDERED = [u for u in _CN_UNITS_ORDERED if u != "个"]
_ASCII_UNITS_ORDERED = sorted(
    (u for u in _UNIT_SPEC if u and u.isascii()), key=len, reverse=True
)
_ASCII_UNIT_BOUNDARY = r"(?![A-Za-z0-9²³⁴·^]|\s*/|\s*每[\u4e00-\u9fff])"
_CN_UNIT_BOUNDARY = r"(?![²³⁴·^]|\s*/|\s*每[\u4e00-\u9fff])"
_GE_BLOCKED_UNKNOWN_UNITS = (
    r"月|季度|季|星期|礼拜|百分点|世纪|年代|字节|比特|半|人次|周年|日元|克拉|分钱|分之一|"
    r"毫秒|微秒|纳秒|平方|平米|立方|美元|欧元|英镑|英尺|英寸|磅|盎司|加仑|公顷|亩|年|"
    r"摄氏度|华氏度|开尔文|千瓦|瓦特|伏特|安培|焦耳|帕斯卡|牛顿|"
    r"(?:(?i:gb|mb|kb|tb|gib|mib|kib|tib|ms|hz|mhz|ghz|kwh|usd|eur|gbp|jpy))(?![A-Za-z0-9])"
)
_GE_BLOCKED_STEP_RE = re.compile(rf"^(?:{_GE_BLOCKED_UNKNOWN_UNITS})$")
_CN_UNIT_EXTRA_BLOCK: dict[str, str] = {
    "日": r"(?!元|期|程|志)",
    "克": r"(?!拉|朗)",
    "分": r"(?!别|配|析|摊|成|为|类|段|享|数|钟|米|钱|之|贝)",
    "周": r"(?!年|岁|期|长)",
    "人": r"(?!次|民币|均)",
    "次": r"(?!方)",
    "个": (
        rf"(?!\s*(?:{_GE_BLOCKED_UNKNOWN_UNITS}|"
        + "|".join(re.escape(u) for u in _CN_NON_GE_UNITS_ORDERED)
        + r"))"
    ),
}


def _cn_unit_pat(unit: str) -> str:
    return re.escape(unit) + _CN_UNIT_EXTRA_BLOCK.get(unit, "") + _CN_UNIT_BOUNDARY


_ALL_UNITS_PATTERN = (
    "(?:(?:"
    + "|".join(_cn_unit_pat(u) for u in _CN_UNITS_ORDERED)
    + ")|(?:"
    + "|".join(re.escape(u) for u in _ASCII_UNITS_ORDERED)
    + ")"
    + _ASCII_UNIT_BOUNDARY
    + ")"
)
_NON_GE_UNITS_PATTERN = (
    "(?:(?:"
    + "|".join(_cn_unit_pat(u) for u in _CN_NON_GE_UNITS_ORDERED)
    + ")|(?:"
    + "|".join(re.escape(u) for u in _ASCII_UNITS_ORDERED)
    + ")"
    + _ASCII_UNIT_BOUNDARY
    + ")"
)
_TAIL_UNIT_RE = re.compile(rf"(?:个\s*{_NON_GE_UNITS_PATTERN}|{_ALL_UNITS_PATTERN})")

_TAIL_ALLOWED_CHARS = frozenset(
    "，,。？?之后以总一共具体最终还剩有是为等于约多少几什么多大长重久的钱呢啊吗吧"
)

# Bounds to prevent Overflow / huge-number DoS
_MAX_INT_DIGITS = 12
_MAX_FRAC_DIGITS = 6
_MAX_ABS_EXP = 12
_MAX_MAGNITUDE = Fraction(10**24)
_MIN_SCALAR_MAG = Fraction(1, 10**12)
_MAX_RESULT_DENOM = 10**100
_MAX_PARSE_LEN = 64
MAX_CHAIN_STEPS = 6

_CN_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "俩": 2,
    "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_MULTIPLIERS: dict[str, int] = {"十": 10, "百": 100, "千": 1000, "万": 10000, "亿": 100000000}
_NON_FINITE_TOKENS = frozenset({
    "nan", "+nan", "-nan", "snan", "+snan", "-snan",
    "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity",
})

_NON_SUP_RE = re.compile(r"[^²³⁴]+")
_CN_CHAR_CLASS = r"零〇一二两俩三四五六七八九十百千万亿"
_INT_GROUP_PAT = r"(?:\d{1,3}(?:,\d{3}){1,3}|\d{1,12})"
_STRICT_ARABIC_RE = re.compile(
    rf"^[-+]?{_INT_GROUP_PAT}(?:\.\d{{1,6}})?(?:[eE][-+]?\d{{1,3}})?$"
)
_NUM_TOKEN_PAT = (
    rf"(?:(?<![A-Za-z0-9.,]){_INT_GROUP_PAT}(?:\.\d{{1,6}})?(?:[eE][-+]?\d{{1,3}})?"
    rf"(?!,\d|\.\d|[A-Za-z0-9]|\^\d|/\d)"
    rf"|(?<![A-Za-z0-9.,])\d{{1,4}}[万亿][{_CN_CHAR_CLASS}0-9]{{0,24}}"
    rf"(?!,\d|\.\d|[A-Za-z0-9]|\^\d|/\d)"
    rf"|[{_CN_CHAR_CLASS}]{{1,32}}(?:点[零〇一二三四五六七八九]{{1,6}})?"
    rf"(?!,\d|\.\d|[A-Za-z0-9]|\^\d|/\d)"
    rf"|半)"
)
_PCT_PAT = (
    rf"(?:(?<![A-Za-z0-9.,])(?P<pct_ar>\d{{1,12}}(?:\.\d{{1,6}})?)"
    rf"(?!,\d|\.\d|[A-Za-z0-9])\s*%|百分之\s*(?P<pct_cn>{_NUM_TOKEN_PAT}))"
)

_MINUS_BEFORE_DIGIT_RE = re.compile(r"(?<!\d)[−–—](?=\d)")
_ARABIC_NUM = re.compile(
    rf"(?<![A-Za-z0-9.,])(?<![eE][-+])[-+]?{_INT_GROUP_PAT}"
    rf"(?:\.\d{{1,6}})?(?:[eE][-+]?\d{{1,3}})?"
    rf"(?=(?:{_ALL_UNITS_PATTERN}|(?![A-Za-z0-9²³⁴/·^.]|,\d)))"
)
_VALUE_RE = re.compile(
    rf"(?P<number>{_ARABIC_NUM.pattern})\s*"
    rf"(?:个\s*(?P<ge_unit>{_NON_GE_UNITS_PATTERN})|(?P<unit>{_ALL_UNITS_PATTERN}))?"
)
_UNIT_PREFIX_RE = re.compile(rf"^\s*{_ALL_UNITS_PATTERN}")
_MD_BAD_ARG_RE = re.compile(
    r"(?:乘以|乘|除以)\s*[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d{1,3})?(?![eE][-+]?\d)[A-Za-z]"
)
_ALLOWED_AFTER_BARE_NUM_RE = re.compile(
    r"^(?:$|\s*(?:[，,、。；;？?]|之后|以后|后|再|然后|随后|接着|并|且|是|为|有|还|总|一共|共|"
    r"等于|约|多少|几|换算|折合|转成|转换|可得|得|结果|最终|具体|的|了|翻倍|加倍|翻一番|"
    r"减半|取半|乘以|乘|除以|加上|减去|增加|减少|加|减|扩大|提高|上浮|增长|缩小|降低|下调|下降))"
)
_MULTI_QUESTION_RE = re.compile(r"[？?]\s*\S|另外")
_COMPARATIVE_BEFORE_RE = re.compile(r"比[^，,。？?；;]{1,30}$")
_CN_UNARY_NEG_RE = re.compile(r"(?:(?<![正自背担减胜])负|零下)\s*$")
_CN_AMBIG_SIGN_RE = re.compile(r"(?:正负|±|(?:负|零下|[-+−–—])\s*(?:负|零下))\s*$")
_HYPHEN_ID_PREFIX_RE = re.compile(r"[A-Za-z0-9][-−–—]$")
_HAN_BEFORE_NEG_ALLOWED_RE = re.compile(
    r"(?:为|是|等于|约为|约|达到|达|低于|高于|小于|大于|超过|至|到|在|从|含|计|记|取|有)$"
)

# Trailing unknown unit/currency/percent/compound suffixes rejected instead of dropped to scalar ""
_UNKNOWN_SUFFIX_RE = re.compile(
    r"^\s*(?:"
    r"[%％‰‱°℃℉Ωμµ$€£¥￥²³⁴/^·]|"
    r"[A-Za-z0-9/·²³⁴^]+|"
    r"(?!(?:是|为|的|即|属于|表示|对应|作为|代表|作为基准)(?![/·²³⁴^]))"
    r"[\u3400-\u9fff]+(?:/[\u3400-\u9fffA-Za-z0-9²³⁴]+)?|"
    r"[\u3400-\u9fff]+/[\u3400-\u9fffA-Za-z0-9²³⁴]+"
    r")"
)
_PREFIX_CURRENCY_RE = re.compile(r"[$€£¥￥]\s*$")

# Contextual unit disambiguation
_CLOTHING_SIZE_CONTEXT_RE = re.compile(
    r"尺码|码数|号型|服装|衣物|上衣|裤子|外套|鞋码|S/M/L|(?<![A-Za-z])(?:XL|XXL|XS|XXXL)(?![A-Za-z])"
)
_SCORE_CONTEXT_RE = re.compile(
    r"成绩|得分|满分|评分|分数|扣分|加分|及格|考了|总分|均分|考评|评定|绩效|评价|满意度|手续费|角度|误差"
)
_DATE_CONTEXT_RE = re.compile(
    r"每月|每年|每逢|号|日期|截止|发布|生效|到期|开业|闭馆|\d{1,2}月|第\s*\d+\s*日|开会|活动|会议"
)

# Guardrails: operators we explicitly refuse rather than approximate
_EXPLICIT_UNSUPPORTED = re.compile(
    r"平方根|开方|开根号|根号|立方根|平方(?!米|千米|公里|厘米|毫米|分米|英尺|英寸)|"
    r"立方(?!米|千米|公里|厘米|毫米|分米|英尺|英寸|体)|对数|方差|标准差|中位数|众数|复利|次方|幂|阶乘|"
    r"正弦|余弦|正切|方程|倒数(?!第)|取整|四舍五入|绝对值|\^|"
    r"(?!翻一番)翻\s*[一二三四五六七八九十两\d]+\s*(?:倍|番)|"
    r"(?:乘以|乘|除以|加|减|加上|减去|增加|减少|扩大|提高|降低|缩小|上浮|下调|增长|下降)"
    r"(?:\s*了)?\s*[-+]?\d+(?:\.\d+)?\s*/\s*[-+]?\d+(?:\.\d+)?|"
    r"除以\s*(?:(?:[-+−–—]|负)\s*)?(?:0(?:\.0+)?|零)(?![0-9.])"
)
_SYMBOLIC_OP_RE = re.compile(r"(?P<op>[+×÷/−–—-])(?P<sp>\s*)(?=\d)")
_UNARY_SIGN_BEFORE_RE = re.compile(
    r"(?:^|(?:为|是|在|到|至|达|达到|低于|高于|小于|大于|等于|不低于|不高于|不超过|不少于|"
    r"约|约为|从|当|若|如果|有|含|计|记|温度|气温|室温|水温|库温|零下|[：:=,，；;、(\[（【]))\s*$"
)
_ORDINAL_RANGE_RE = re.compile(r"第\s*\d+\s*[-–—−]\s*\d+\s*[章节目条项页款卷部册回期批次轮组]")
_BRAND_PLUS_RE = re.compile(
    r"(?<!\d)\d+\+\d+(?!\d)\s*"
    r"(?!(?:=|等于|是多少|是几|为多少|有几|有多少|的?(?:结果|值|和|总和|合计|数)))"
    r"(?P<noun>[\u4e00-\u9fff]{2,})"
)
_ADJECTIVAL_MODIFIER_AFTER_RE = re.compile(r"^\s*的\s*[\u4e00-\u9fffA-Za-z]")
_NON_NUMERIC_ATTR_ASK_RE = re.compile(
    r"是什么\s*(?:材质|材料|颜色|色彩|名称|名字|类型|种类|类别|品牌|型号|规格|结构|工艺|款式|风格|用途|方案|标准|内容)"
    r"\s*[？?]?\s*$"
)
_BINARY_LHS_CHAR_RE = re.compile(r"(?:\d|[)）\u4e00-\u9fff]|[A-Za-z](?=\s))\s*$")
_SIGNED_PCT_RE = re.compile(
    r"(?:扩大|增加|提高|上浮|增长|加上|加|减少|缩小|降低|下调|下降|减去|减|的)"
    r"(?:\s*了)?\s*(?:"
    r"(?:[-+−–—]|负)\s*\d{1,12}(?:\.\d{1,6})?\s*%"
    r"|百分之\s*(?:[-+−–—]|负)\s*(?:\d{1,12}(?:\.\d{1,6})?|[零〇一二两俩三四五六七八九十百千万亿]+)"
    r")"
    r"|(?:扩大|增加|提高|上浮|增长|加上|加|减少|缩小|降低|下调|下降|减去|减|乘以|乘|除以)"
    r"(?:\s*了)?\s*负\s*\d"
)
_OVERSIZED_OP_NUM_RE = re.compile(
    r"(?:乘以|乘|除以|扩大|增加|提高|上浮|增长|减少|缩小|降低|下调|下降|加上|减去|加|减)"
    r"(?:\s*了)?\s*[-+]?(?:\d{13,}|\d+(?:\.\d+)?[eE][-+]?\d{3,}|\d+\.\d{7,}|"
    r"\d+,\d{1,2}(?!\d)|\d+,\d{4,}|\d{4,},\d+)"
)
_CHANGE_AMOUNT = re.compile(r"(?:增加|减少|相差|差)(?:了|要|有)?(?:多少|几)")
_CONDITION = re.compile(r"只有|仅当|若|如果|除非|且|才可|前必须")
_NEGATION_SPAN_RE = re.compile(
    r"不是|并非|不等于|不超过|不能超过|不可超过|不含|不到|小于|大于|禁止|未"
    r"|非(?=\s*[-+]?\d|标准|正式)"
)
_NEGATION_SUPPORT_RE = re.compile(r"暂未|尚未|未公布|未确定|未明确|待定|不是|并非|不等于")
_STEP_DELTA_RE = re.compile(
    r"每.{0,30}(?:差|增加|减少|减去|需加|上涨|上升|下降|提高|提升|降低|调高|调低|上调|下调|加了|减了|增|减)"
    r"|增加|减少|减去|需加|上涨|上升|下降|提高|提升|降低|调高|调低|上调|下调|加了|减了"
)
_INQUIRY_RE = re.compile(
    r"(?<!为)什么|多少|(?<!为)几|求|合计|总计|总和|一共|平均|均值|最高|最大|最多|最低|最小|最少|换算|折合"
)
_PROCEDURAL_PRIORITY_RE = re.compile(r"为什么|为何|如何|怎么|是否")
_PROCEDURAL_RE = re.compile(r"如何|怎么|是否|能否|可否|在哪里|在哪|为什么|为何")
_ADD_SUB_BEFORE_PART_RE = re.compile(
    r"(?:扩大|增加|提高|上浮|增长|加上|加|减少|缩小|降低|下调|下降|减去|减)"
    r"(?:\s*了)?(?:\s*(?:其(?:中)?|原来|原有|原本|本身|它|该值|这一项|这个值))?\s*$"
)

# Operator residue guards (symmetric across prefix/gap/tail; allow hyphens in IDs like A-1)
_OP_RESIDUE_COMMON = re.compile(
    r"加|减|乘|除|(?<!多少)(?<!几)(?<!毫)升|降|高(?!度|温|压|速|空|峰|级|档|层|铁)|"
    r"低(?!温|压|速|谷|级|档)|倍|半|%|百分|开方|开根号|根号|"
    r"平方(?!米|千米|公里|厘米|毫米|分米)|立方(?!米|千米|公里|厘米|毫米|分米|体)|"
    r"折|倒数(?!第)|去掉|取整|四舍五入|绝对值|不是|而不是|翻(?!译)|"
    r"上调|下调|上涨|下降|增长|提升|降低|平分|均分|分摊|分别|另外|"
    rf"(?:扣|优惠)\s*(?:\d|[{_CN_CHAR_CLASS}])|"
    r"[+×÷−–—/^]|(?:(?<![A-Za-z0-9])-|-(?![A-Za-z0-9]))"
)
_OP_RESIDUE_GAP = re.compile(
    _OP_RESIDUE_COMMON.pattern + r"|扣|优惠|求|算|或者|还是|和|或|与|及|\d"
)
_TAIL_DISALLOWED_START_RE = re.compile(
    r"^\s*(?:,\d|\.\d|[A-Za-z0-9²³⁴/·^%+×÷−–—=]|-(?![A-Za-z]))"
)
_TAIL_UNKNOWN_UNIT_ASK_RE = re.compile(
    rf"(?:多少|几)\s*(?!(?:(?:个\s*)?{_NON_GE_UNITS_PATTERN}|{_ALL_UNITS_PATTERN}|钱)"
    r"(?:\s*[呢啊吗吧]?[？?]?$))(?![呢啊吗吧]?[？?]?$)[^\s，,。；;？?]+"
)

# Named step: e.g. 增加一个标准装水刻度 / 高两个八度 / 减少 3 个标准绳索配额 / 上升一个标准海拔档位
_NAMED_STEP_OP = re.compile(
    rf"(?P<verb>增加|减少|加上|减去|上升|下降|提高|降低|上调|下调|升高|加|减|高|低)\s*"
    rf"(?P<count>{_NUM_TOKEN_PAT})\s*个\s*"
    rf"(?P<step_name>[^，,。？?]+?)"
    rf"(?=(?:之后|以后|后|再|然后|随后|接着|是多少|一共|总共|为多少|有几|有多少|是几|[，,。？?]|总|具体|还有|的|$))"
)
# Explicit percentage change: 扩大百分之三十五 / 增加 35% / 加 20% / 减 10%
_PCT_CHANGE_OP = re.compile(
    rf"(?P<verb>扩大|增加|提高|上浮|增长|加上|加|减少|缩小|降低|下调|下降|减去|减)"
    rf"(?:\s*了)?\s*{_PCT_PAT}"
)
# Percentage-of: 的 35% / 的百分之三十五
_PCT_OF_OP = re.compile(rf"的\s*{_PCT_PAT}")
# Multiply / divide / double / halve (exclude route/line/floor nouns like 乘 3 路公交车)
_MUL_DIV_OP = re.compile(
    rf"(?P<doubled>加倍|翻倍|翻一番)|"
    rf"(?P<halved>减半(?!\s*(?:个\s*)?{_NON_GE_UNITS_PATTERN})|取半|的一半)|"
    rf"(?P<md_verb>乘以|乘|除以)\s*(?P<md_num>{_NUM_TOKEN_PAT})(?!\s*[%个路号楼线层])|"
    rf"(?:扩大|增加|提高)到\s*(?:原来的)?\s*(?P<scale_num>{_NUM_TOKEN_PAT})\s*倍"
)
# Constant add/sub with known unit (optional 个 before non-个 units, e.g. 增加 2 个小时)
_CONST_ADD_SUB_OP = re.compile(
    rf"(?P<verb>增加|减少|加上|减去|增高|调高|提高|升高|高出|调低|降低|加|减|高|低)\s*"
    rf"(?P<num>{_NUM_TOKEN_PAT})\s*(?:个\s*)?(?P<unit>{_NON_GE_UNITS_PATTERN})"
)
# Explicit dimensionless constant add/sub after a chain connector: 先加 10 / 再减 5
_BARE_CONST_OP = re.compile(
    rf"(?:先|再|然后|随后|接着)\s*(?P<verb>加上|减去|增加|减少|加|减)\s*"
    rf"(?P<num>{_NUM_TOKEN_PAT})(?!\s*%)"
)
# Single-op add/sub detector to fail closed when followed by unknown or compound units
_SINGLE_ADD_SUB_NUM_OP = re.compile(
    rf"(?P<verb>加上|减去|增加|减少|增高|调高|提高|升高|高出|调低|降低|"
    rf"(?<![参更施])加(?!班|工|急|油|速|入|载|密|强|深|重|快|大|热|温|湿|压|权)|"
    rf"(?<![缩衰递])减(?!免|轻|速|弱|缓|肥))\s*"
    rf"(?P<num>{_NUM_TOKEN_PAT})(?!\s*%)"
)

# Pure unit conversion cues
_EXPLICIT_CONVERT_CUE = re.compile(r"换算成|折合成|转成|转换为|等于多少|合多少")
_CONVERT_UNIT_ANCHORED = re.compile(
    rf"^\s*(?:(?:多少|几)\s*)?(?:个\s*(?P<ge_unit>{_NON_GE_UNITS_PATTERN})|(?P<unit>{_ALL_UNITS_PATTERN}))"
)
_CONVERT_MULTI_UNIT_AFTER = re.compile(r"^\s*(?:和|与|及|或|或者|、|/|以及)\s*\S")
_EXPLICIT_CONVERT = re.compile(
    rf"(?:换算成|折合成|转成|转换为|等于多少|合多少)\s*"
    rf"(?:(?:多少|几)\s*)?(?:个\s*(?P<ge_unit>{_NON_GE_UNITS_PATTERN})|(?P<unit>{_ALL_UNITS_PATTERN}))"
)
_TARGET_UNIT_ASK = re.compile(
    rf"(?:多少|几)\s*(?:个\s*(?P<ge_unit>{_NON_GE_UNITS_PATTERN})|(?P<unit>{_ALL_UNITS_PATTERN}))"
    r"(?:[？?]?)$"
)

# Table aggregation cues
_TABLE_STRICT_RE = re.compile(r"表格|表中|清单|总和|合计|总计|平均值|均值|之和|加起来")
_TABLE_SUM_RE = re.compile(
    r"总和|合计|总计|一共(?:有|是|为)?多少|总共(?:有|是|为)?多少|之和|加起来"
)
_TABLE_AVG_RE = re.compile(r"平均值|平均(?:是|为)?多少|均值")
_TABLE_MAX_RE = re.compile(
    r"(?:最高|最大|最多|最长|最重)(?:的)?[^？?]{0,16}(?:是多少|是什么|为多少|是哪|几)"
)
_TABLE_MIN_RE = re.compile(
    r"(?:最低|最小|最少|最短|最轻)(?:的)?[^？?]{0,16}(?:是多少|是什么|为多少|是哪|几)"
)
_TABLE_DIFF_RE = re.compile(
    r"(?P<a>[^，,。？?]{1,20}?)\s*比\s*(?P<b>[^，,。？?]{1,20}?)\s*(?P<dir>多|少|高|低|贵|便宜)(?:了)?多少|"
    r"(?P<x>[^，,。？?]{1,20}?)\s*(?:与|和)\s*(?P<y>[^，,。？?]{1,20}?)\s*(?:的)?(?:相差|差值|差)(?:了)?多少"
)
_TABLE_COUNT_RE = re.compile(r"(?:表格|表中|列表|清单|一共|总共|共)[^？?]{0,10}有几(?:行|条|个|项)")
_TOTAL_ROW_RE = re.compile(
    r"^(?:合计|总计|小计|汇总|总量|total|subtotal)"
    r"(?:\s*(?:[（(][^）)]*[)）]|[:：].*))?$",
    re.IGNORECASE,
)
_MD_SEP_PAT = re.compile(r"^\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?$")
_ENTITY_KIND_RE = re.compile(r"[A-Za-z0-9甲乙丙丁戊己庚辛]+号([㐀-鿿]{1,6})")
_ASK_EACH_ENTITY_RE = re.compile(r"各\s*([㐀-鿿]{1,6}?)(?:的|$)")
_KEY_COLUMN_HEADER_RE = re.compile(
    r"年份|年度|编号|序号|(?<![a-z0-9])id(?![a-z0-9])|日期|月份|季度|批次|期次",
    re.IGNORECASE,
)
_TABLE_GENERIC_SUFFIX_RE = re.compile(
    r"(?:费用|销售|营收|收入|支出|成本|报价|价格|资产|人员|项目|产品|设备|数据|"
    r"统计|明细|汇总|一览)?(?:清单|列表|明细|统计|汇总|表格|表)$"
)
_TABLE_QUALIFIER_SPAN_RE = re.compile(
    r"\d{4}年(?:\d{1,2}月|q[1-4]|第[一二三四1-4]季度)?|"
    r"(?<!\d)\d{4}(?!\d)|"
    r"第[一二三四1-4]季度|(?<![a-z0-9])q[1-4](?![a-z0-9])|"
    r"[a-z0-9]+(?:区|部|部门|组|班|车间|分部|分公司|门店|仓库|号[\u4e00-\u9fff]{1,4})|"
    r"[\u4e00-\u9fff]{1,4}(?:区|部|部门|组|车间|分公司|门店|仓库|分部|项目|阶段|版本|季度|月份)|"
    r"(?<![a-z0-9])[a-z][a-z0-9_-]+(?![a-z0-9])"
)
_INLINE_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$")
_INLINE_TABLE_TITLE_RE = re.compile(r"^[^|。！？!?]{2,30}(?:表|清单|明细|统计|汇总|览表)[:：]?$")

_ALLOWED_BETWEEN = re.compile(r"^[\s，,、。；;之后以后再然后随后接着并且的了]*$")


@dataclass(frozen=True)
class Calculation:
    text: str
    sources: tuple[SourceEvidence, ...]
    conflict: bool = False


@dataclass(frozen=True)
class Quantity:
    value: Decimal
    unit: str
    dimension: str


@dataclass(frozen=True)
class _ExactQuantity:
    value: Fraction
    unit: str
    dimension: str


@dataclass(frozen=True)
class _ParsedOp:
    start: int
    end: int
    kind: Literal[
        "add_step", "sub_step", "add_const", "sub_const",
        "pct_up", "pct_down", "pct_of", "mul", "div",
    ]
    number: Fraction
    unit: str = ""
    step_name: str = ""


@dataclass(frozen=True)
class _TableRow:
    source: SourceEvidence
    table_idx: int
    heading: str
    headers: tuple[str, ...]
    cells: tuple[str, ...]


def _dedupe_sources(items: list[SourceEvidence]) -> tuple[SourceEvidence, ...]:
    seen: dict[str, SourceEvidence] = {}
    for src in items:
        seen.setdefault(src.evidence_id, src)
    return tuple(seen.values())


def _nfkc_keep_sup(text: str) -> str:
    """Apply NFKC normalization while preserving superscript exponents ²/³/⁴."""
    return _NON_SUP_RE.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), text)


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def _heading(source: SourceEvidence) -> str:
    return (source.citation.locator.heading or "") if source.citation.locator else ""


def _has_multi_question(q: str) -> bool:
    return bool(_MULTI_QUESTION_RE.search(q)) or (q.count("?") + q.count("？") > 1)


def _has_symbolic_arith(q: str) -> bool:
    """Detect binary symbolic arithmetic while ignoring unary negative literals, IDs, and dates."""
    range_spans = [m.span() for m in _ORDINAL_RANGE_RE.finditer(q)]
    brand_spans = [
        m.span()
        for m in _BRAND_PLUS_RE.finditer(q)
        if not _UNIT_PREFIX_RE.match(m.group("noun"))
    ]
    for m in _SYMBOLIC_OP_RE.finditer(q):
        op = m.group("op")
        before = q[: m.start()]
        if op in {"×", "÷"}:
            return True
        if op == "+" and any(start <= m.start() < end for start, end in brand_spans):
            continue
        if op in {"-", "−", "–", "—"} and any(
            start <= m.start() < end for start, end in range_spans
        ):
            continue
        if op == "/":
            # Require spacing around `/` so dates (2025/05/01) and ratios aren't misflagged
            if (m.group("sp") or (before and before[-1].isspace())) and _BINARY_LHS_CHAR_RE.search(
                before
            ):
                return True
            continue
        if op in {"-", "−", "–", "—"} and before and before[-1].isascii() and before[-1].isalnum():
            # Hyphen glued to ASCII ID/model code (A-100), ISO date (2025-05), or range (3-5)
            if m.group("sp") and before[-1].isdigit():
                return True
            continue
        if not m.group("sp") and _UNARY_SIGN_BEFORE_RE.search(before):
            continue
        if _BINARY_LHS_CHAR_RE.search(before):
            return True
    return False


def _is_allowed_tail(tail: str) -> bool:
    """Linear-time non-backtracking scanner replacing the exponential _ALLOWED_TAIL regex."""
    idx = 0
    length = len(tail)
    while idx < length:
        m = _TAIL_UNIT_RE.match(tail, idx)
        if m is not None:
            idx = m.end()
            continue
        ch = tail[idx]
        if ch.isspace() or ch in _TAIL_ALLOWED_CHARS:
            idx += 1
            continue
        return False
    return True


def _check_fraction_bounds(value: Fraction) -> bool:
    if abs(value) > _MAX_MAGNITUDE:
        return False
    return value.denominator <= _MAX_RESULT_DENOM


def _fraction_to_decimal(value: Fraction) -> Decimal | None:
    """Convert a bounded Fraction to Decimal without silent 28-digit truncation."""
    if not _check_fraction_bounds(value):
        return None
    if value == 0:
        return Decimal(0)
    try:
        # Exact terminating decimal path: factor out 2s and 5s from denominator
        denom = value.denominator
        c2 = 0
        while denom % 2 == 0:
            denom //= 2
            c2 += 1
        c5 = 0
        while denom % 5 == 0:
            denom //= 5
            c5 += 1
        if denom == 1:
            scale = max(c2, c5)
            scaled = value.numerator * (2 ** (scale - c2)) * (5 ** (scale - c5))
            if scale == 0:
                return Decimal(scaled)
            sign = "-" if scaled < 0 else ""
            digits = str(abs(scaled)).rjust(scale + 1, "0")
            int_part, frac_part = digits[:-scale], digits[-scale:].rstrip("0")
            if not frac_part:
                return Decimal(f"{sign}{int_part}")
            return Decimal(f"{sign}{int_part}.{frac_part}")
        with localcontext() as ctx:
            ctx.prec = 40
            ctx.rounding = ROUND_HALF_UP
            result = Decimal(value.numerator) / Decimal(value.denominator)
            return Decimal(0) if result == 0 else result
    except (ArithmeticError, DecimalException, ValueError):
        return None


def _anchor_matches(question: str, value: str) -> bool:
    latin = {
        token for token in re.findall(r"[a-z][a-z0-9.-]+", question.casefold())
        if token not in {
            "what", "when", "where", "who", "which", "how", "the", "does", "can",
            "should", "are", "was", "were", "you", "this", "that", "for", "with",
        }
    }
    value_words = set(re.findall(r"[a-z][a-z0-9.-]+", value.casefold()))
    if latin & value_words:
        return True
    q_norm, v_norm = _normalized(question), _normalized(value)
    generic = {
        "一个", "什么", "多少", "可以", "是否", "哪些",
        "需要", "顺序", "资料", "在哪", "原文", "按照",
    }
    grams = {
        run[index : index + 2]
        for run in re.findall(r"[㐀-鿿]+", q_norm)
        for index in range(len(run) - 1)
    } - generic
    return len({gram for gram in grams if gram in v_norm}) >= 2


# ---------------------------------------------------------------------------
# Number Parsing (Bounded Arabic + Scientific + Thousands + Sectioned Chinese)
# ---------------------------------------------------------------------------
def _parse_cn_under_10000(text: str, *, allow_leading_zero: bool = False) -> int | None:
    """Parse an integer in [0, 9999] from Chinese numerals or bounded ASCII digits."""
    if not text:
        return None
    if text.isascii() and text.isdigit():
        if len(text) > 4:
            return None
        val = int(text)
        if val >= 10000:
            return None
        if allow_leading_zero:
            if val == 0 or len(text) != 4:
                return None
        elif len(text) > 1 and text[0] == "0":
            return None
        return val

    last_mult = 10000
    had_zero = False
    section = 0
    current: int | None = None
    seen = False
    for ch in text:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            if digit == 0:
                if current is not None or had_zero:
                    return None
                if section == 0 and not allow_leading_zero:
                    return None
                had_zero = True
                seen = True
            else:
                if current is not None:
                    return None
                current = digit
                seen = True
        elif ch in {"十", "百", "千"}:
            mult = _CN_MULTIPLIERS[ch]
            if mult >= last_mult:
                return None
            if had_zero and mult >= last_mult // 10:
                return None
            if current is None:
                if mult != 10:
                    return None
                digit = 1
            else:
                if current == 0:
                    return None
                digit = current
            section += digit * mult
            current = None
            had_zero = False
            last_mult = mult
            seen = True
        else:
            return None
    if not seen:
        return None
    if current is not None:
        # Reject ambiguous shorthand like 三千五 / 一百二 without explicit 零 or unit
        if last_mult in {100, 1000} and not had_zero:
            return None
        section += current
    elif had_zero:
        return None
    return section


def _parse_cn_with_wan(text: str, *, allow_leading_zero: bool = False) -> int | None:
    """Parse a sub-亿 section with at most one 万."""
    if not text or text.count("万") > 1:
        return None
    if "万" in text:
        hi, lo = text.split("万", 1)
        if not hi:
            return None
        hi_val = _parse_cn_under_10000(hi, allow_leading_zero=allow_leading_zero)
        if hi_val is None or hi_val == 0:
            return None
        if not lo:
            return hi_val * 10000
        # Reject ambiguous colloquial shorthand like 两万五 / 三万二 / 1万5 and trailing 1万0
        if len(lo) == 1 and (
            (lo in _CN_DIGITS and _CN_DIGITS[lo] != 0)
            or (lo.isascii() and lo.isdigit())
        ):
            return None
        lo_val = _parse_cn_under_10000(lo, allow_leading_zero=True)
        if lo_val is None:
            return None
        return hi_val * 10000 + lo_val
    return _parse_cn_under_10000(text, allow_leading_zero=allow_leading_zero)


def _parse_cn_int(raw: str) -> int | None:
    """Parse Chinese/mixed integers with strict 亿 / 万 sectioning."""
    if not raw or raw.count("亿") > 1:
        return None
    if all(ch in {"零", "〇"} for ch in raw):
        return 0
    if raw[-1] in {"零", "〇"}:
        return None
    if "亿" in raw:
        left, right = raw.split("亿", 1)
        if not left:
            return None
        left_val = _parse_cn_with_wan(left)
        if left_val is None or left_val == 0:
            return None
        if not right:
            val = left_val * 100000000
            return val if val <= 10**_MAX_INT_DIGITS else None
        if len(right) == 1 and (
            (right in _CN_DIGITS and _CN_DIGITS[right] != 0)
            or (right.isascii() and right.isdigit())
        ):
            return None
        if "万" not in right and right.isascii() and right.isdigit():
            if len(right) != 8:
                return None
            right_val = int(right)
            if right_val == 0:
                return None
            val = left_val * 100000000 + right_val
            return val if val <= 10**_MAX_INT_DIGITS else None
        right_val = _parse_cn_with_wan(right, allow_leading_zero=True)
        if right_val is None:
            return None
        val = left_val * 100000000 + right_val
        return val if val <= 10**_MAX_INT_DIGITS else None
    val = _parse_cn_with_wan(raw)
    if val is None or val > 10**_MAX_INT_DIGITS:
        return None
    return val


def _parse_fraction(token: str) -> Fraction | None:
    """Parse an Arabic, scientific, or Chinese number token into a bounded exact Fraction."""
    raw = unicodedata.normalize("NFKC", token).strip()
    if not raw or len(raw) > _MAX_PARSE_LEN:
        return None
    raw = _MINUS_BEFORE_DIGIT_RE.sub("-", raw)
    if raw.casefold() in _NON_FINITE_TOKENS:
        return None
    if raw == "半":
        return Fraction(1, 2)

    if _STRICT_ARABIC_RE.fullmatch(raw):
        cleaned = raw.replace(",", "")
        exp_match = re.search(r"[eE]([-+]?\d+)$", cleaned)
        if exp_match:
            exp_val = int(exp_match.group(1))
            if abs(exp_val) > _MAX_ABS_EXP:
                return None
        try:
            dec = Decimal(cleaned)
            if not dec.is_finite():
                return None
            if dec == 0:
                return Fraction(0)
            frac = Fraction(cleaned)
            if not _check_fraction_bounds(frac):
                return None
            if frac != 0 and abs(frac) < _MIN_SCALAR_MAG:
                return None
            return frac
        except (ArithmeticError, DecimalException, ValueError, InvalidOperation):
            return None

    # Chinese decimal: e.g. 一点五 / 三点一四
    if "点" in raw:
        parts = raw.split("点", 1)
        if "点" in parts[1]:
            return None
        int_val = _parse_cn_int(parts[0]) if parts[0] else 0
        if int_val is None or not parts[1] or len(parts[1]) > _MAX_FRAC_DIGITS:
            return None
        frac_digits: list[str] = []
        for ch in parts[1]:
            if ch in _CN_DIGITS:
                frac_digits.append(str(_CN_DIGITS[ch]))
            elif ch.isascii() and ch.isdigit():
                frac_digits.append(ch)
            else:
                return None
        try:
            frac = Fraction(int_val) + Fraction(int("".join(frac_digits)), 10 ** len(frac_digits))
            return frac if _check_fraction_bounds(frac) else None
        except (ArithmeticError, ValueError):
            return None

    cn_val = _parse_cn_int(raw)
    if cn_val is None:
        return None
    return Fraction(cn_val)


def parse_number(token: str) -> Decimal | None:
    """Parse an Arabic or Chinese number token into a finite, bounded Decimal."""
    frac = _parse_fraction(token)
    if frac is None:
        return None
    return _fraction_to_decimal(frac)


# ---------------------------------------------------------------------------
# Dimensional Unit Helpers
# ---------------------------------------------------------------------------
def canonical_unit(unit: str) -> str:
    norm = unicodedata.normalize("NFKC", unit).strip()
    if not norm:
        return ""
    # Exact match first so uppercase M/G/T/ML are never folded to m/g/t/ml
    if norm in _UNIT_CANONICAL_DISPLAY:
        return _UNIT_CANONICAL_DISPLAY[norm]
    if norm in _UNIT_SPEC:
        return norm
    return ""


def unit_info(unit: str) -> tuple[str, Fraction] | None:
    u = canonical_unit(unit)
    return _UNIT_SPEC.get(u)


def make_quantity(value: Decimal | Fraction | int, unit: str) -> Quantity | None:
    u = canonical_unit(unit)
    spec = _UNIT_SPEC.get(u)
    if spec is None:
        return None
    try:
        dec = _fraction_to_decimal(value) if isinstance(value, Fraction) else Decimal(value)
        if dec is None or not dec.is_finite():
            return None
        if dec == 0:
            dec = Decimal(0)
    except (ArithmeticError, DecimalException, ValueError):
        return None
    return Quantity(value=dec, unit=u, dimension=spec[0])


def _make_exact_quantity(value: Fraction, unit: str) -> _ExactQuantity | None:
    u = canonical_unit(unit)
    spec = _UNIT_SPEC.get(u)
    if spec is None or not _check_fraction_bounds(value):
        return None
    return _ExactQuantity(value=value, unit=u, dimension=spec[0])


def _convert_exact(q: _ExactQuantity, target_unit: str) -> _ExactQuantity | None:
    t_unit = canonical_unit(target_unit)
    if t_unit == q.unit:
        return q
    src_spec = _UNIT_SPEC.get(q.unit)
    dst_spec = _UNIT_SPEC.get(t_unit)
    if src_spec is None or dst_spec is None or src_spec[0] != dst_spec[0]:
        return None
    try:
        converted = (q.value * src_spec[1]) / dst_spec[1]
    except (ArithmeticError, ValueError):
        return None
    if not _check_fraction_bounds(converted):
        return None
    return _ExactQuantity(value=converted, unit=t_unit, dimension=dst_spec[0])


def _canonical_value(q: _ExactQuantity) -> Fraction | None:
    spec = _UNIT_SPEC.get(q.unit)
    if spec is None:
        return None
    try:
        val = q.value * spec[1]
    except (ArithmeticError, ValueError):
        return None
    return val if _check_fraction_bounds(val) else None


def convert_quantity(q: Quantity, target_unit: str) -> Quantity | None:
    """Convert a Quantity to another unit within the same physical dimension."""
    try:
        if not q.value.is_finite():
            return None
        exact = _make_exact_quantity(Fraction(q.value), q.unit)
    except (ArithmeticError, DecimalException, ValueError):
        return None
    if exact is None:
        return None
    converted = _convert_exact(exact, target_unit)
    if converted is None:
        return None
    dec = _fraction_to_decimal(converted.value)
    if dec is None:
        return None
    return Quantity(value=dec, unit=converted.unit, dimension=converted.dimension)


def _format_fraction(value: Fraction) -> tuple[str, bool]:
    """Format an exact Fraction cleanly without trailing zeros or -0.

    Returns (text, was_rounded). Never rounds a tiny non-zero value to "0".
    """
    if value == 0:
        return "0", False

    # Check whether the exact decimal terminates
    denom = value.denominator
    c2 = 0
    while denom % 2 == 0:
        denom //= 2
        c2 += 1
    c5 = 0
    while denom % 5 == 0:
        denom //= 5
        c5 += 1

    if denom == 1:
        scale = max(c2, c5)
        scaled = value.numerator * (2 ** (scale - c2)) * (5 ** (scale - c5))
        sign = "-" if scaled < 0 else ""
        if scale == 0:
            return f"{sign}{abs(scaled)}", False
        digits = str(abs(scaled)).rjust(scale + 1, "0")
        int_p, frac_p = digits[:-scale], digits[-scale:].rstrip("0")
        if not frac_p:
            return f"{sign}{int_p}", False
        if len(frac_p) <= 4:
            return f"{sign}{int_p}.{frac_p}", False
        # Preserve tiny exact non-zero values (e.g. 0.00002, 0.000002) without rounding to 0
        if abs(value) < Fraction(1, 10000):
            if len(frac_p) <= 12:
                return f"{sign}{int_p}.{frac_p}", False
            # Exact scientific notation for tiny terminating decimals without rounding
            stripped = frac_p.lstrip("0")
            exp = -(len(frac_p) - len(stripped) + 1)
            if len(stripped) <= 12:
                mantissa = (
                    stripped[0] if len(stripped) == 1 else f"{stripped[0]}.{stripped[1:]}"
                )
                return f"{sign}{mantissa}e{exp}", False

    # Round to 4 decimal places using Decimal ROUND_HALF_UP
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            ctx.rounding = ROUND_HALF_UP
            dec = Decimal(value.numerator) / Decimal(value.denominator)
            rounded = dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if rounded != 0:
                r_fixed = format(rounded.normalize(), "f")
                if "." in r_fixed:
                    r_int, r_frac = r_fixed.split(".", 1)
                    r_frac = r_frac.rstrip("0")
                    return (f"{r_int}.{r_frac}" if r_frac else r_int), True
                return r_fixed, True
            # Tiny non-zero value that would round to 0 at 4 decimals: scientific format
            sci = format(dec, ".4e")
            mantissa, exp = sci.split("e")
            if "." in mantissa:
                mantissa = mantissa.rstrip("0").rstrip(".")
            exp_int = int(exp)
            return f"{mantissa}e{exp_int}", True
    except (ArithmeticError, DecimalException, ValueError):
        return "0", True


def _extract_percent(match: re.Match[str]) -> Fraction | None:
    raw = match.group("pct_ar") or match.group("pct_cn")
    return _parse_fraction(raw) if raw else None


def _parse_operations(question: str) -> tuple[list[_ParsedOp], str, bool]:
    """Extract ordered arithmetic operations from question.

    Returns (ops, subject_prefix, has_unrecognized_math).
    """
    question = _nfkc_keep_sup(question)
    if (
        _SIGNED_PCT_RE.search(question)
        or _OVERSIZED_OP_NUM_RE.search(question)
        or _MD_BAD_ARG_RE.search(question)
    ):
        return [], "", True

    candidates: list[_ParsedOp] = []
    suspicious = False

    def add_if_non_overlapping(op: _ParsedOp) -> None:
        for existing in candidates:
            if not (op.end <= existing.start or op.start >= existing.end):
                return
        candidates.append(op)

    # Priority 1: Percentage changes & percentage-of
    for m in _PCT_CHANGE_OP.finditer(question):
        pct = _extract_percent(m)
        if pct is None:
            suspicious = True
            continue
        verb = m.group("verb")
        kind: Literal["pct_up", "pct_down"] = (
            "pct_up"
            if verb in {"扩大", "增加", "提高", "上浮", "增长", "加上", "加"}
            else "pct_down"
        )
        add_if_non_overlapping(_ParsedOp(m.start(), m.end(), kind, pct))

    for m in _PCT_OF_OP.finditer(question):
        if _ADD_SUB_BEFORE_PART_RE.search(question[: m.start()]):
            suspicious = True
            continue
        pct = _extract_percent(m)
        if pct is not None:
            add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "pct_of", pct))

    # Priority 2: Multiply / divide / double / halve (before add/sub so 减半/翻倍 stay intact)
    for m in _MUL_DIV_OP.finditer(question):
        if m.group("doubled"):
            add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "mul", Fraction(2)))
        elif m.group("halved"):
            if m.group("halved") == "的一半" and _ADD_SUB_BEFORE_PART_RE.search(
                question[: m.start()]
            ):
                suspicious = True
                continue
            add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "div", Fraction(2)))
        elif m.group("scale_num"):
            val = _parse_fraction(m.group("scale_num"))
            if val is None:
                suspicious = True
                continue
            add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "mul", val))
        elif m.group("md_verb"):
            if _UNIT_PREFIX_RE.match(question[m.end() :]) or not _ALLOWED_AFTER_BARE_NUM_RE.match(
                question[m.end() :]
            ):
                suspicious = True
                continue
            val = _parse_fraction(m.group("md_num"))
            if val is None:
                suspicious = True
                continue
            if m.group("md_verb") == "除以":
                add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "div", val))
            else:
                add_if_non_overlapping(_ParsedOp(m.start(), m.end(), "mul", val))

    # Priority 3: Constant add/sub with known unit (before named step: 增加 2 个小时)
    for m in _CONST_ADD_SUB_OP.finditer(question):
        verb = m.group("verb")
        if verb in {"高", "低"}:
            if not _COMPARATIVE_BEFORE_RE.search(question[: m.start()]):
                continue
            if _ADJECTIVAL_MODIFIER_AFTER_RE.match(
                question[m.end() :]
            ) and _NON_NUMERIC_ATTR_ASK_RE.search(question):
                continue
        val = _parse_fraction(m.group("num"))
        unit = canonical_unit(m.group("unit"))
        if val is None or not unit:
            suspicious = True
            continue
        c_kind: Literal["add_const", "sub_const"] = (
            "sub_const" if verb in {"减少", "减去", "减", "低", "调低", "降低"} else "add_const"
        )
        add_if_non_overlapping(_ParsedOp(m.start(), m.end(), c_kind, val, unit=unit))

    # Priority 4: Named step operations (e.g. 增加一个标准装水刻度 / 高两个八度)
    for m in _NAMED_STEP_OP.finditer(question):
        verb = m.group("verb")
        if verb in {"高", "低"}:
            if not _COMPARATIVE_BEFORE_RE.search(question[: m.start()]):
                continue
            if _ADJECTIVAL_MODIFIER_AFTER_RE.match(
                question[m.end() :]
            ) and _NON_NUMERIC_ATTR_ASK_RE.search(question):
                continue
        cnt = _parse_fraction(m.group("count"))
        step_name = _normalized(re.split(r"后|的|时$", m.group("step_name").strip(), maxsplit=1)[0])
        if _GE_BLOCKED_STEP_RE.match(step_name):
            if not _PROCEDURAL_RE.search(question) and _INQUIRY_RE.search(question):
                suspicious = True
            continue
        if cnt is None or cnt <= 0 or not (1 < len(step_name) <= 24):
            continue
        op_kind: Literal["add_step", "sub_step"] = (
            "sub_step"
            if verb in {"减少", "减去", "减", "低", "下降", "降低", "下调"}
            else "add_step"
        )
        add_if_non_overlapping(_ParsedOp(m.start(), m.end(), op_kind, cnt, step_name=step_name))

    # Priority 5: Bare constant after chain connector (e.g. 先加 10 / 再减 5)
    for m in _BARE_CONST_OP.finditer(question):
        if any(not (m.end() <= e.start or m.start() >= e.end) for e in candidates):
            continue
        if not _ALLOWED_AFTER_BARE_NUM_RE.match(question[m.end() :]):
            suspicious = True
            continue
        val = _parse_fraction(m.group("num"))
        if val is None:
            suspicious = True
            continue
        verb = m.group("verb")
        b_kind: Literal["add_const", "sub_const"] = (
            "sub_const" if verb in {"减少", "减去", "减"} else "add_const"
        )
        add_if_non_overlapping(_ParsedOp(m.start(), m.end(), b_kind, val, unit=""))

    # Priority 6: Unmatched single-op add/sub followed by unknown or compound units
    if not suspicious and not _PROCEDURAL_RE.search(question) and _INQUIRY_RE.search(question):
        if not _NON_NUMERIC_ATTR_ASK_RE.search(question):
            for m in _SINGLE_ADD_SUB_NUM_OP.finditer(question):
                if any(not (m.end() <= e.start or m.start() >= e.end) for e in candidates):
                    continue
                if not _ALLOWED_AFTER_BARE_NUM_RE.match(question[m.end() :]):
                    suspicious = True
                    break

    candidates.sort(key=lambda op: op.start)
    if not candidates:
        return [], "", suspicious

    # Validate prefix, gaps between consecutive ops, and tail symmetrically
    if _has_multi_question(question) or "分别" in question:
        suspicious = True

    if not suspicious:
        _, invalid_target = _inspect_target_unit(question, in_chain=True)
        if invalid_target:
            suspicious = True

    prefix = question[: candidates[0].start].strip()
    if not suspicious and _OP_RESIDUE_COMMON.search(prefix):
        suspicious = True

    if not suspicious:
        for prev_op, next_op in zip(candidates, candidates[1:], strict=False):
            gap = question[prev_op.end : next_op.start]
            if not _ALLOWED_BETWEEN.fullmatch(gap) and _OP_RESIDUE_GAP.search(gap):
                suspicious = True
                break

    if not suspicious:
        tail = question[candidates[-1].end :]
        if not _is_allowed_tail(tail) and (
            _OP_RESIDUE_GAP.search(tail)
            or _TAIL_DISALLOWED_START_RE.match(tail)
            or _TAIL_UNKNOWN_UNIT_ASK_RE.search(tail)
        ):
            suspicious = True

    return candidates, prefix, suspicious


def _inspect_target_unit(question: str, *, in_chain: bool = False) -> tuple[str, bool]:
    """Return (canonical_target_unit, is_invalid_or_ambiguous)."""
    q = _nfkc_keep_sup(question)
    cues = list(_EXPLICIT_CONVERT_CUE.finditer(q))
    if len(cues) > 1:
        return "", True
    if len(cues) == 1:
        cue = cues[0]
        cue_txt = cue.group()
        rest = q[cue.end() :]
        if cue_txt == "等于多少" and re.fullmatch(r"\s*[呢啊吗吧]?[？?。]?\s*", rest):
            return "", False
        is_strict_cue = cue_txt in {"换算成", "折合成", "合多少", "等于多少"}
        is_convert_intent = in_chain or is_strict_cue or (
            bool(re.search(r"多少|几", rest)) and not _PROCEDURAL_RE.search(q)
        )
        m_unit = _CONVERT_UNIT_ANCHORED.match(rest)
        if m_unit is None:
            return ("", True) if is_convert_intent else ("", False)
        raw_u = m_unit.group("ge_unit") or m_unit.group("unit") or ""
        unit = canonical_unit(raw_u)
        after_unit = rest[m_unit.end() :]
        if (
            _CONVERT_MULTI_UNIT_AFTER.match(after_unit)
            or "分别" in q
            or _has_multi_question(q)
        ):
            return "", True
        return unit, False

    ask = _TARGET_UNIT_ASK.search(q.strip())
    if ask:
        raw_u = ask.group("ge_unit") or ask.group("unit") or ""
        return canonical_unit(raw_u), False
    return "", False


def _target_unit_in_question(question: str) -> str:
    unit, invalid = _inspect_target_unit(question)
    return "" if invalid else unit


def _operand_from_span(span: str, *, context: str = "") -> _ExactQuantity | None:
    norm_span = _nfkc_keep_sup(span)
    norm_span = _MINUS_BEFORE_DIGIT_RE.sub("-", norm_span)
    matches = list(_VALUE_RE.finditer(norm_span))
    if len(matches) != 1:
        return None
    m = matches[0]
    prefix_before_num = norm_span[: m.start()]
    num_str = m.group("number")
    # Reject hyphen-glued model/ID codes (e.g. A-100, X1-200)
    if _HYPHEN_ID_PREFIX_RE.search(prefix_before_num):
        return None
    # Reject ambiguous or doubled Chinese/ASCII signs (e.g. 正负 10, 负 -10, − 10, --10)
    if _CN_AMBIG_SIGN_RE.search(prefix_before_num):
        return None
    cn_neg = bool(_CN_UNARY_NEG_RE.search(prefix_before_num))
    if num_str and num_str[0] in "+-":
        if cn_neg or re.search(r"[-+−–—]\s*$", prefix_before_num):
            return None
        if (
            num_str[0] == "-"
            and prefix_before_num
            and "㐀" <= prefix_before_num[-1] <= "鿿"
            and not _HAN_BEFORE_NEG_ALLOWED_RE.search(prefix_before_num)
        ):
            return None
    elif re.search(r"[-+−–—]\s+$", prefix_before_num):
        return None
    if _PREFIX_CURRENCY_RE.search(prefix_before_num):
        return None
    raw_unit = m.group("ge_unit") or m.group("unit") or ""
    if not raw_unit and _UNKNOWN_SUFFIX_RE.search(norm_span[m.end() :]):
        return None

    # Disambiguate L/l (clothing size), bare 分 (score), and bare 日 (calendar date)
    ctx_text = _nfkc_keep_sup(f"{norm_span} {context}")
    if raw_unit in {"L", "l"} and _CLOTHING_SIZE_CONTEXT_RE.search(ctx_text):
        return None
    if raw_unit == "分" and _SCORE_CONTEXT_RE.search(ctx_text):
        return None
    if raw_unit == "日" and _DATE_CONTEXT_RE.search(ctx_text):
        return None

    val = _parse_fraction(num_str)
    if val is None:
        return None
    if cn_neg:
        val = -val
    return _make_exact_quantity(val, raw_unit)


def _same_section(a: SourceEvidence, b: SourceEvidence) -> bool:
    if a.evidence_id == b.evidence_id:
        return True
    return (
        a.citation.kb_id == b.citation.kb_id
        and a.citation.version_id == b.citation.version_id
        and (
            a.expanded_from_chunk_id == b.evidence_id
            or b.expanded_from_chunk_id == a.evidence_id
            or (
                a.expanded_from_chunk_id is not None
                and a.expanded_from_chunk_id == b.expanded_from_chunk_id
            )
        )
        and a.citation.revision_id == b.citation.revision_id
        and bool(_heading(a))
        and _heading(a) == _heading(b)
    )


def _iter_source_lines(quote: str) -> list[tuple[str, list[list[str]]]]:
    """Split source quote into indexed lines, sentences, and clauses."""
    result: list[tuple[str, list[list[str]]]] = []
    for line in quote.splitlines():
        sentences = [
            [clause for clause in re.split(r"(?:(?<!\d),|,(?!\d)|，)+", sent) if clause.strip()]
            for sent in re.split(r"[。；;]+", line)
            if sent.strip()
        ]
        result.append((line, sentences))
    return result


def _extract_base_candidates(
    subject_raw: str, sources: list[SourceEvidence], *, allow_octaves: bool = False
) -> list[tuple[SourceEvidence, _ExactQuantity]]:
    subject = re.sub(
        r"^(?:按原文[，,]?\s*|根据原文[，,]?\s*|比|把|将|如果将|如果把)",
        "",
        subject_raw.strip(),
    )
    subject = re.sub(r"(?:首先|先|原|的)+$", "", subject).strip()
    subject_key = _normalized(subject)
    if allow_octaves:
        subject_key = re.sub(r"(?:音符|音高|音)$", "", subject_key)

    rows: list[tuple[SourceEvidence, _ExactQuantity]] = []
    for source in sources:
        heading = _heading(source)
        heading_norm = _normalized(heading)
        for line, sentences in _iter_source_lines(source.citation.quote):
            if _CONDITION.search(line) or _NEGATION_SUPPORT_RE.search(line):
                continue
            for clauses in sentences:
                for span in clauses:
                    if _NEGATION_SPAN_RE.search(span) or _STEP_DELTA_RE.search(span):
                        continue
                    qty = _operand_from_span(span, context=line)
                    if qty is None:
                        continue
                    span_norm = _normalized(span)
                    topic_hit = (
                        _anchor_matches(subject, span)
                        or (len(subject_key) >= 2 and subject_key in span_norm)
                        or (bool(heading) and _anchor_matches(subject, heading))
                    )
                    if not topic_hit and allow_octaves and len(subject_key) >= 2:
                        # Allow numberless appositive sibling clause (e.g. "C4 = 60，中央 C")
                        topic_hit = any(
                            other is not span
                            and _operand_from_span(other) is None
                            and not _ARABIC_NUM.search(other)
                            and subject_key in _normalized(other)
                            for other in clauses
                        )
                    if topic_hit and "的" in subject:
                        entity_part = subject.rsplit("的", 1)[0].strip()
                        entity_key = _normalized(entity_part)
                        if len(entity_key) >= 2:
                            entity_hit = (
                                entity_key in span_norm
                                or _anchor_matches(entity_part, span)
                                or (
                                    bool(heading_norm)
                                    and (
                                        entity_key in heading_norm
                                        or _anchor_matches(entity_part, heading)
                                    )
                                )
                            )
                            if not entity_hit:
                                topic_hit = False
                    if topic_hit and re.search(r"为|是|=|：|:|最多|可达|暂存|期限|容量", span):
                        rows.append((source, qty))
    return rows


_POS_STEP_VERB = r"增加|上升|上涨|提高|提升|上调|调高|需加|加了|加|增|差"
_NEG_STEP_VERB = r"减少|减去|下降|降低|下调|调低|减了|减"
_NEG_STEP_VERBS = frozenset({"减少", "减去", "下降", "降低", "下调", "调低", "减了", "减"})
_STEP_EFFECT_VERB_RE = re.compile(rf"(?P<verb>{_POS_STEP_VERB}|{_NEG_STEP_VERB})")
_STEP_EFFECT_TAIL_RE = re.compile(r"^(?:了)?\s*(?:约)?\s*$")
_EVERY_PREV_RE = re.compile(r"每(?P<every>.{1,30})")
_NEG_TRIGGER_RE = re.compile(r"减少|下降|降低|下调|调低|减去|减|低|少")
_POS_TRIGGER_RE = re.compile(r"增加|上升|上涨|提高|提升|上调|调高|加上|加|增|高|多")


def _extract_step_candidates(
    step_name: str, sources: list[SourceEvidence]
) -> list[tuple[SourceEvidence, _ExactQuantity]]:
    rows: list[tuple[SourceEvidence, _ExactQuantity]] = []
    for source in sources:
        for line, sentences in _iter_source_lines(source.citation.quote):
            if _CONDITION.search(line) or _NEGATION_SUPPORT_RE.search(line):
                continue
            for clauses in sentences:
                for c_idx, span in enumerate(clauses):
                    if _NEGATION_SPAN_RE.search(span):
                        continue
                    qty = _operand_from_span(span, context=line)
                    if qty is None or qty.value <= 0:
                        continue
                    norm_span = _nfkc_keep_sup(span)
                    every_clause = ""
                    effect_verb = ""
                    val_match = _VALUE_RE.search(_MINUS_BEFORE_DIGIT_RE.sub("-", norm_span))
                    prefix_to_num = norm_span[: val_match.start()] if val_match else norm_span
                    mei_idx = prefix_to_num.find("每")
                    if mei_idx != -1:
                        verb_matches = list(
                            _STEP_EFFECT_VERB_RE.finditer(prefix_to_num, mei_idx + 1)
                        )
                        if verb_matches and _STEP_EFFECT_TAIL_RE.match(
                            prefix_to_num[verb_matches[-1].end() :]
                        ):
                            raw_every = prefix_to_num[mei_idx + 1 : verb_matches[-1].start()]
                            if 1 <= len(raw_every) <= 30:
                                every_clause = _normalized(raw_every)
                                effect_verb = verb_matches[-1].group("verb")
                    elif c_idx > 0:
                        verb_matches = list(_STEP_EFFECT_VERB_RE.finditer(prefix_to_num))
                        if verb_matches:
                            m_prev = _EVERY_PREV_RE.search(clauses[c_idx - 1])
                            if m_prev:
                                every_clause = _normalized(m_prev.group("every"))
                                effect_verb = verb_matches[-1].group("verb")
                    if every_clause and step_name in every_clause and effect_verb:
                        trigger_prefix = every_clause.split(step_name, 1)[0]
                        trigger_sign = (
                            -1
                            if _NEG_TRIGGER_RE.search(trigger_prefix)
                            and not _POS_TRIGGER_RE.search(trigger_prefix)
                            else 1
                        )
                        effect_sign = -1 if effect_verb in _NEG_STEP_VERBS else 1
                        polarity = trigger_sign * effect_sign
                        signed_qty = _ExactQuantity(
                            value=qty.value * polarity,
                            unit=qty.unit,
                            dimension=qty.dimension,
                        )
                        rows.append((source, signed_qty))
    return rows


# ---------------------------------------------------------------------------
# Markdown Table Extraction & Cross-Table Aggregation
# ---------------------------------------------------------------------------
def _split_md_row(line: str) -> tuple[str, ...]:
    """Strip at most one unescaped leading/trailing pipe and split on unescaped pipes."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        bs = 0
        idx = len(s) - 2
        while idx >= 0 and s[idx] == "\\":
            bs += 1
            idx -= 1
        if bs % 2 == 0:
            s = s[:-1]

    parts: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            bs = 0
            while i < n and s[i] == "\\":
                bs += 1
                i += 1
            if i < n and s[i] == "|":
                buf.append("\\" * (bs // 2))
                if bs % 2 == 1:
                    buf.append("|")
                else:
                    parts.append("".join(buf).strip())
                    buf = []
                i += 1
            else:
                buf.append("\\" * bs)
        elif ch == "|":
            parts.append("".join(buf).strip())
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    parts.append("".join(buf).strip())
    return tuple(parts)


def _clean_inline_title(line: str) -> str:
    """Strip Markdown emphasis (**...**, _..._), trailing colons, and trailing parentheticals."""
    s = line.strip()
    s = re.sub(r"\*{1,3}([^*]+?)\*{1,3}", r"\1", s)
    for _ in range(3):
        prev = s
        s = s.rstrip(":：").strip()
        m_emp = re.fullmatch(r"(_+)(.+?)\1", s)
        if m_emp:
            s = m_emp.group(2).strip()
        s = re.sub(r"\s*[（(][^）()]*[)）]\s*$", "", s).strip()
        if s == prev:
            break
    return s


def _extract_markdown_tables(sources: list[SourceEvidence]) -> list[_TableRow]:
    rows: list[_TableRow] = []
    for source in sources:
        lines = [line.strip() for line in source.citation.quote.splitlines() if line.strip()]
        idx = 0
        table_idx = 0
        inline_heading = ""
        while idx < len(lines) - 1:
            if "|" in lines[idx] and _MD_SEP_PAT.fullmatch(lines[idx + 1]):
                headers = _split_md_row(lines[idx])
                tbl_heading = inline_heading or _heading(source)
                idx += 2
                while idx < len(lines) and "|" in lines[idx]:
                    # Stop cleanly on separator rows or back-to-back table headers
                    if _MD_SEP_PAT.fullmatch(lines[idx]):
                        break
                    if idx + 1 < len(lines) and _MD_SEP_PAT.fullmatch(lines[idx + 1]):
                        break
                    cells = _split_md_row(lines[idx])
                    if len(cells) == len(headers):
                        rows.append(
                            _TableRow(
                                source=source,
                                table_idx=table_idx,
                                heading=tbl_heading,
                                headers=headers,
                                cells=cells,
                            )
                        )
                    idx += 1
                table_idx += 1
            else:
                m_hdr = _INLINE_HEADING_RE.match(lines[idx])
                if m_hdr:
                    inline_heading = _clean_inline_title(m_hdr.group(1))
                else:
                    cleaned_title = _clean_inline_title(lines[idx])
                    if _INLINE_TABLE_TITLE_RE.match(cleaned_title):
                        inline_heading = cleaned_title
                idx += 1
    return rows


def _is_total_row(row: _TableRow) -> bool:
    return any(_TOTAL_ROW_RE.fullmatch(cell.strip()) for cell in row.cells)


def _table_agg_kind(question: str) -> str:
    hits: list[str] = []
    if _TABLE_DIFF_RE.search(question):
        hits.append("diff")
    if _TABLE_AVG_RE.search(question):
        hits.append("avg")
    if _TABLE_SUM_RE.search(question):
        hits.append("sum")
    if _TABLE_MAX_RE.search(question):
        hits.append("max")
    if _TABLE_MIN_RE.search(question):
        hits.append("min")
    if _TABLE_COUNT_RE.search(question):
        hits.append("count")
    return hits[0] if len(hits) == 1 else ""


def _parse_cell_quantity(cell: str, header: str) -> _ExactQuantity | None:
    """Parse a table cell into an exact quantity, inheriting known unit from header."""
    qty = _operand_from_span(cell, context=header)
    if qty is None:
        return None
    if qty.unit:
        return qty
    hdr_paren = re.search(r"[（(]\s*([^）)]+)\s*[)）]", header)
    if hdr_paren:
        paren_txt = _nfkc_keep_sup(hdr_paren.group(1)).strip()
        u = canonical_unit(paren_txt)
        if u:
            return _make_exact_quantity(qty.value, u)
        if paren_txt:
            return None
    return qty


def _is_key_column_header(header: str) -> bool:
    clean = re.sub(r"[（(][^）)]*[)）]", "", _nfkc_keep_sup(header)).strip()
    return bool(_KEY_COLUMN_HEADER_RE.search(clean))


def _heading_qualifier_tokens(heading: str) -> set[str]:
    h_norm = _normalized(heading)
    if not h_norm:
        return set()
    tokens: set[str] = {h_norm}
    stripped = _TABLE_GENERIC_SUFFIX_RE.sub("", h_norm)
    if len(stripped) >= 2:
        tokens.add(stripped)
    for m in _TABLE_QUALIFIER_SPAN_RE.finditer(h_norm):
        tok = m.group()
        if len(tok) >= 2:
            tokens.add(tok)
    return tokens


def _token_in_question(token: str, q_norm: str) -> bool:
    if len(token) < 2:
        return False
    if token.isascii() and token.isdigit():
        return bool(re.search(rf"(?<!\d){re.escape(token)}(?!\d)", q_norm))
    if token.isascii():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", q_norm))
    return token in q_norm


_QUAL_QUARTER_MAP = {
    "一": "1", "二": "2", "三": "3", "四": "4",
    "1": "1", "2": "2", "3": "3", "4": "4",
}
_QUAL_DOMAIN_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?:年)?(?!\d)")
_QUAL_DOMAIN_QUARTER_RE = re.compile(
    r"第([一二三四1-4])季度|(?<![a-z0-9])q([1-4])(?![a-z0-9])"
)
_QUAL_DOMAIN_MONTH_RE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])月")
_QUAL_DOMAIN_SUFFIX_RE = re.compile(
    r"(?<![a-z0-9])"
    r"([a-z0-9]+号?|[^\W\d_年月日的中里内和与及或按在对从把将各全每本该表单，,。？?：:；;（）()]{1,3})"
    r"(区|部门|部|组|班|车间|分部|分公司|门店|仓库|阶段|版本)"
)
_QUAL_GENERIC_PREFIX = frozenset(
    {
        "各", "全", "所有", "全部", "总", "每", "两", "多",
        "本", "该", "上述", "以下", "哪些", "哪个", "几",
    }
)


def _extract_heading_domains(text: str) -> dict[str, set[str]]:
    norm = _normalized(text)
    if not norm:
        return {}
    domains: dict[str, set[str]] = {}
    for m in _QUAL_DOMAIN_YEAR_RE.finditer(norm):
        domains.setdefault("year", set()).add(m.group(1))
    for m in _QUAL_DOMAIN_QUARTER_RE.finditer(norm):
        q_digit = _QUAL_QUARTER_MAP[m.group(1) or m.group(2)]
        domains.setdefault("quarter", set()).add(f"q{q_digit}")
    for m in _QUAL_DOMAIN_MONTH_RE.finditer(norm):
        domains.setdefault("month", set()).add(str(int(m.group(1))))
    for m in _QUAL_DOMAIN_SUFFIX_RE.finditer(norm):
        prefix = m.group(1)
        if prefix in _QUAL_GENERIC_PREFIX:
            continue
        suf = "部" if m.group(2) == "部门" else m.group(2)
        domains.setdefault(f"suffix:{suf}", set()).add(f"{prefix}{suf}")
    return domains


def _filter_tables_by_heading_qualifier(
    question: str,
    candidates: list[tuple[tuple[str, int], list[_TableRow], int]],
) -> list[tuple[tuple[str, int], list[_TableRow], int]]:
    """Filter table candidates by heading qualifiers; fail closed when an explicit domain misses."""
    if not candidates:
        return candidates

    headings = [rows[0].heading for _, rows, _ in candidates]
    q_domains = _extract_heading_domains(question)
    table_domains = [_extract_heading_domains(h) for h in headings]

    # Fail closed if the question names qualifiers from a domain used in table headings
    if q_domains:
        active_candidates = list(candidates)
        active_domains = list(table_domains)
        for dom, q_vals in q_domains.items():
            if not any(dom in td for td in active_domains):
                continue
            matched_pairs = [
                (item, td)
                for item, td in zip(active_candidates, active_domains, strict=True)
                if td.get(dom, set()) & q_vals
            ]
            covered_vals: set[str] = set()
            for _, td in matched_pairs:
                covered_vals |= td.get(dom, set()) & q_vals
            if not matched_pairs or not (q_vals <= covered_vals):
                return []
            active_candidates = [item for item, _ in matched_pairs]
            active_domains = [td for _, td in matched_pairs]
        candidates = active_candidates
        headings = [rows[0].heading for _, rows, _ in candidates]

    if len(candidates) <= 1:
        return candidates
    distinct_headings = {_normalized(h) for h in headings if _normalized(h)}
    if len(distinct_headings) < 2:
        return candidates

    token_sets = [_heading_qualifier_tokens(h) for h in headings]
    non_empty_sets = [ts for ts in token_sets if ts]
    shared = set.intersection(*non_empty_sets) if len(non_empty_sets) == len(candidates) else set()

    q_norm = _normalized(question)
    matched: list[tuple[tuple[str, int], list[_TableRow], int]] = []
    for item, ts in zip(candidates, token_sets, strict=True):
        distinctive = ts - shared
        if any(_token_in_question(tok, q_norm) for tok in distinctive):
            matched.append(item)

    if 0 < len(matched) < len(candidates):
        return matched
    return candidates


def _select_target_column_from_headers(
    question: str,
    headers: tuple[str, ...],
    data_rows: list[_TableRow],
) -> int | None:
    q_norm = _normalized(question)
    scored_non_key: list[tuple[int, int]] = []
    scored_key: list[tuple[int, int]] = []
    for col_idx, header in enumerate(headers):
        if not any(_parse_cell_quantity(r.cells[col_idx], header) is not None for r in data_rows):
            continue
        clean_hdr = _normalized(re.sub(r"[（(][^）)]*[)）]", "", header))
        score = 0
        if clean_hdr and clean_hdr in q_norm:
            score += len(clean_hdr) * 3
        elif _anchor_matches(question, header):
            score += 2
        if score > 0:
            if _is_key_column_header(header):
                scored_key.append((score, col_idx))
            else:
                scored_non_key.append((score, col_idx))
    scored = scored_non_key or scored_key
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def _count_cell_signature(cell: str, header: str) -> str:
    qty = _parse_cell_quantity(cell, header)
    if qty is not None:
        cval = _canonical_value(qty)
        if cval is not None:
            return f"num:{qty.dimension}:{cval.numerator}/{cval.denominator}"
    return f"txt:{_normalized(cell)}"


def _derive_table_calculation(
    question: str,
    sources: list[SourceEvidence],
    *,
    _agg: str | None = None,
    _table_rows: list[_TableRow] | None = None,
) -> Calculation | None:
    if _has_multi_question(question) or "分别" in question:
        return None
    agg = _table_agg_kind(question) if _agg is None else _agg
    if not agg:
        return None
    table_rows = _extract_markdown_tables(sources) if _table_rows is None else _table_rows
    if not table_rows:
        return None

    target_unit_req, invalid_target = _inspect_target_unit(question)
    if invalid_target:
        return None

    # Group rows by logical table so heading scoping applies uniformly (including count)
    grouped: dict[tuple[str, int], list[_TableRow]] = {}
    for row in table_rows:
        grouped.setdefault((row.source.evidence_id, row.table_idx), []).append(row)

    if agg == "count":
        count_tables = [
            (tbl_key, [r for r in tbl_rows if not _is_total_row(r)], 0)
            for tbl_key, tbl_rows in grouped.items()
            if any(not _is_total_row(r) for r in tbl_rows)
        ]
        count_tables = _filter_tables_by_heading_qualifier(question, count_tables)
        seen_records: list[tuple[dict[str, str], SourceEvidence]] = []
        for _, data_rows, _ in count_tables:
            for row in data_rows:
                header_match = any(_anchor_matches(question, h) for h in row.headers)
                heading_match = bool(row.heading) and _anchor_matches(question, row.heading)
                if not (heading_match or header_match):
                    continue
                kv = {
                    _normalized(re.sub(r"[（(][^）)]*[)）]", "", hdr)): _count_cell_signature(
                        cell, hdr
                    )
                    for hdr, cell in zip(row.headers, row.cells, strict=True)
                }
                merged = False
                for existing_kv, _ in seen_records:
                    shared = existing_kv.keys() & kv.keys()
                    if (
                        shared
                        and all(existing_kv[k] == kv[k] for k in shared)
                        and (
                            any(existing_kv[k].startswith("txt:") for k in shared)
                            or shared == existing_kv.keys() == kv.keys()
                        )
                    ):
                        existing_kv.update(kv)
                        merged = True
                        break
                if not merged:
                    seen_records.append((kv, row.source))
        if not seen_records:
            return None
        cited = _dedupe_sources([src for _, src in seen_records])
        unit = target_unit_req or "条"
        return Calculation(f"{len(seen_records)}{unit}", cited)

    candidate_tables: list[tuple[tuple[str, int], list[_TableRow], int]] = []
    for tbl_key, tbl_rows in grouped.items():
        data_rows = [r for r in tbl_rows if not _is_total_row(r)]
        if not data_rows:
            continue
        col_idx = _select_target_column_from_headers(question, data_rows[0].headers, data_rows)
        if col_idx is None:
            continue
        candidate_tables.append((tbl_key, data_rows, col_idx))

    candidate_tables = _filter_tables_by_heading_qualifier(question, candidate_tables)

    entries: dict[str, tuple[str, _ExactQuantity, SourceEvidence]] = {}
    entry_meta: dict[str, tuple[tuple[str, int], frozenset[str]]] = {}
    conflict_found = False
    entity_types: set[str] = set()
    each_match = _ASK_EACH_ENTITY_RE.search(question)
    ask_entity = each_match.group(1) if each_match else ""

    for tbl_key, data_rows, col_idx in candidate_tables:
        headers = data_rows[0].headers

        heading = data_rows[0].heading
        hdr_entity = _ENTITY_KIND_RE.search(heading)
        if hdr_entity:
            entity_types.add(hdr_entity.group(1))

        seen_in_table: set[str] = set()
        for row in data_rows:
            qty = _parse_cell_quantity(row.cells[col_idx], headers[col_idx])
            if qty is None:
                # Fail closed when any non-header/non-total row has an unparseable target cell
                if agg in {"sum", "avg", "max", "min"}:
                    return None
                continue

            key_cols = [
                cell.strip()
                for idx, cell in enumerate(row.cells)
                if idx != col_idx
                and cell.strip()
                and (
                    _is_key_column_header(headers[idx])
                    or _parse_cell_quantity(cell, headers[idx]) is None
                )
            ]
            if not key_cols:
                fallback_idx = 0 if col_idx != 0 else (1 if len(row.cells) > 1 else 0)
                fallback = row.cells[fallback_idx].strip()
                if fallback:
                    key_cols = [fallback]
            if not key_cols:
                continue

            if (
                ask_entity
                and ask_entity not in "".join(key_cols)
                and ask_entity not in heading
                and ask_entity not in "".join(headers)
            ):
                return None
            for kc in key_cols:
                m_ent = _ENTITY_KIND_RE.search(kc)
                if m_ent:
                    entity_types.add(m_ent.group(1))

            display_name = " / ".join(key_cols)
            row_key = _normalized("\x1f".join(key_cols))
            if not row_key:
                continue
            key_norm_set = frozenset(_normalized(kc) for kc in key_cols if _normalized(kc))
            # Duplicate key inside the same table -> refuse rather than silently drop/conflict
            if row_key in seen_in_table:
                return None
            seen_in_table.add(row_key)

            if row_key in entries:
                _, prev_qty, _ = entries[row_key]
                conv = _convert_exact(qty, prev_qty.unit)
                if conv is None or conv.value != prev_qty.value:
                    conflict_found = True
                    break
                continue
            if agg in {"sum", "avg", "max", "min"} and key_norm_set:
                for prev_tbl, prev_set in entry_meta.values():
                    if prev_tbl != tbl_key and prev_set and (
                        prev_set < key_norm_set or key_norm_set < prev_set
                    ):
                        return None
            entries[row_key] = (display_name, qty, row.source)
            entry_meta[row_key] = (tbl_key, key_norm_set)

        if conflict_found:
            break

    if conflict_found:
        return Calculation("", (), conflict=True)
    if not entries:
        return None
    if len(entity_types) > 1 and not all(et in question for et in entity_types):
        return None

    # Unify dimensions across all rows
    all_items = list(entries.values())
    common_unit = target_unit_req or all_items[0][1].unit
    converted_items: list[tuple[str, _ExactQuantity, SourceEvidence]] = []
    for name, qty, src in all_items:
        conv = _convert_exact(qty, common_unit)
        if conv is None:
            return None
        converted_items.append((name, conv, src))

    if agg == "diff":
        m = _TABLE_DIFF_RE.search(question)
        assert m is not None
        left_pat = _normalized(m.group("a") or m.group("x") or "")
        right_pat = _normalized(m.group("b") or m.group("y") or "")
        left_hits = [
            item for item in converted_items
            if _normalized(item[0]) in left_pat or left_pat in _normalized(item[0])
        ]
        right_hits = [
            item for item in converted_items
            if _normalized(item[0]) in right_pat or right_pat in _normalized(item[0])
        ]
        if len(left_hits) != 1 or len(right_hits) != 1 or left_hits[0][0] == right_hits[0][0]:
            return None
        _, a_qty, a_src = left_hits[0]
        _, b_qty, b_src = right_hits[0]
        direction = m.group("dir") or ""
        try:
            if direction in {"少", "低", "便宜"}:
                diff_val = b_qty.value - a_qty.value
                b_txt, b_rnd = _format_fraction(b_qty.value)
                a_txt, a_rnd = _format_fraction(a_qty.value)
                expr = f"{'约' if b_rnd else ''}{b_txt} − {'约' if a_rnd else ''}{a_txt}"
            else:
                diff_val = (
                    abs(a_qty.value - b_qty.value) if not direction else (a_qty.value - b_qty.value)
                )
                hi, lo = (
                    (a_qty.value, b_qty.value)
                    if (direction or a_qty.value >= b_qty.value)
                    else (b_qty.value, a_qty.value)
                )
                hi_txt, hi_rnd = _format_fraction(hi)
                lo_txt, lo_rnd = _format_fraction(lo)
                expr = f"{'约' if hi_rnd else ''}{hi_txt} − {'约' if lo_rnd else ''}{lo_txt}"
        except (ArithmeticError, ValueError):
            return None
        if not _check_fraction_bounds(diff_val):
            return None
        val_str, rounded = _format_fraction(diff_val)
        prefix = "约" if rounded else ""
        cited = _dedupe_sources([a_src, b_src])
        return Calculation(f"{prefix}{val_str}{common_unit}（{expr}）", cited)

    if len(converted_items) < 2 and agg in {"sum", "avg", "max", "min"}:
        return None

    cited = _dedupe_sources([src for _, _, src in converted_items])
    vals = [qty.value for _, qty, _ in converted_items]
    formatted_vals = [_format_fraction(v) for v in vals]
    operand_strs = [f"{'约' if rnd else ''}{vs}" for vs, rnd in formatted_vals]

    try:
        if agg == "sum":
            total = sum(vals, Fraction(0))
            if not _check_fraction_bounds(total):
                return None
            res_str, rounded = _format_fraction(total)
            prefix = "约" if rounded else ""
            return Calculation(
                f"{prefix}{res_str}{common_unit}（{' + '.join(operand_strs)}）", cited
            )

        if agg == "avg":
            total = sum(vals, Fraction(0))
            avg_val = total / len(vals)
            if not _check_fraction_bounds(avg_val):
                return None
            res_str, rounded = _format_fraction(avg_val)
            prefix = "约" if rounded else ""
            avg_expr = f"({' + '.join(operand_strs)}) ÷ {len(vals)}"
            return Calculation(f"{prefix}{res_str}{common_unit}（{avg_expr}）", cited)

        if agg in {"max", "min"}:
            target_val = max(vals) if agg == "max" else min(vals)
            winners = [item for item in converted_items if item[1].value == target_val]
            best_val, best_rounded = _format_fraction(target_val)
            best_prefix = "约" if best_rounded else ""
            winner_names = "、".join(w[0] for w in winners)
            comp = "、".join(f"{os}{common_unit}" for os in operand_strs)
            return Calculation(
                f"{winner_names}：{best_prefix}{best_val}{common_unit}（对比 {comp}）", cited
            )
    except (ArithmeticError, DecimalException, ValueError):
        return None

    return None


# ---------------------------------------------------------------------------
# Pure Unit Conversion (with explicit identity conversion support)
# ---------------------------------------------------------------------------
def _derive_unit_conversion(
    question: str,
    sources: list[SourceEvidence],
    *,
    _target_unit: str | None = None,
) -> Calculation | None:
    if _has_multi_question(question) or "分别" in question:
        return None
    if _target_unit is None:
        target_unit, invalid = _inspect_target_unit(question)
        if invalid:
            return None
    else:
        target_unit = _target_unit
    if not target_unit:
        return None
    target_spec = unit_info(target_unit)
    if target_spec is None or target_spec[0] in {"scalar", "workday"}:
        return None

    is_explicit = bool(_EXPLICIT_CONVERT.search(question))
    split_pat = r"换算|折合|转成|转换为|等于多少|是多少|有几|有多少|最多可存放多少|可存放多少"
    subject = re.split(split_pat, question, maxsplit=1)[0]
    base_rows = _extract_base_candidates(subject, sources)

    # Deduplicate by canonical target value & unit (so 80升 == 80000毫升)
    conversions: dict[
        tuple[Fraction, str], tuple[_ExactQuantity, _ExactQuantity, SourceEvidence]
    ] = {}
    for src, qty in base_rows:
        if not qty.unit:
            continue
        if qty.unit == target_unit and not is_explicit:
            continue
        conv = _convert_exact(qty, target_unit)
        if conv is None:
            continue
        conversions.setdefault((conv.value, conv.unit), (qty, conv, src))

    if len(conversions) > 1:
        return Calculation("", (), conflict=True)
    if len(conversions) != 1:
        return None

    src_qty, dst_qty, src = next(iter(conversions.values()))
    src_factor = _UNIT_SPEC[src_qty.unit][1]
    dst_factor = _UNIT_SPEC[dst_qty.unit][1]
    src_str, src_rnd = _format_fraction(src_qty.value)
    dst_str, dst_rnd = _format_fraction(dst_qty.value)
    src_pref = "约" if src_rnd else ""
    dst_pref = "约" if dst_rnd else ""
    try:
        if src_factor >= dst_factor:
            ratio_str, _ = _format_fraction(src_factor / dst_factor)
            expr = f"{src_pref}{src_str}{src_qty.unit} × {ratio_str}"
        else:
            ratio_str, _ = _format_fraction(dst_factor / src_factor)
            expr = f"{src_pref}{src_str}{src_qty.unit} ÷ {ratio_str}"
    except (ArithmeticError, ValueError):
        return None
    return Calculation(f"{dst_pref}{dst_str}{dst_qty.unit}（{expr}）", (src,))


# ---------------------------------------------------------------------------
# Multi-Step Chained Arithmetic Evaluator (exact Fraction math)
# ---------------------------------------------------------------------------
def _derive_chained_calculation(
    question: str,
    sources: list[SourceEvidence],
    *,
    _parsed: tuple[list[_ParsedOp], str] | None = None,
) -> Calculation | None:
    if _parsed is None:
        ops, prefix, suspicious = _parse_operations(question)
        if suspicious or not ops or len(ops) > MAX_CHAIN_STEPS:
            return None
    else:
        ops, prefix = _parsed

    has_octave = any(op.step_name == "八度" for op in ops)
    base_rows = _extract_base_candidates(prefix, sources, allow_octaves=has_octave)
    if not base_rows:
        return None

    step_lookup: dict[str, list[tuple[SourceEvidence, _ExactQuantity]]] = {}
    for op in ops:
        if op.kind in {"add_step", "sub_step"} and op.step_name not in step_lookup:
            step_rows = _extract_step_candidates(op.step_name, sources)
            if not step_rows:
                return None
            step_lookup[op.step_name] = step_rows

    target_unit_req = _target_unit_in_question(question)
    results: dict[tuple[Fraction, str], tuple[_ExactQuantity, str, tuple[SourceEvidence, ...]]] = {}
    conflict_found = False

    for base_src, base_qty in base_rows:
        bound_steps: dict[str, tuple[SourceEvidence, _ExactQuantity]] = {}
        ok = True
        for step_name, step_rows in step_lookup.items():
            compatible = [
                (s_src, s_qty)
                for s_src, s_qty in step_rows
                if _same_section(base_src, s_src) and s_qty.dimension == base_qty.dimension
            ]
            # Normalize dedup keys to canonical units so 1米 == 100厘米
            unique_vals: dict[
                tuple[Fraction, str], tuple[SourceEvidence, _ExactQuantity]
            ] = {}
            for s_src, s_qty in compatible:
                cval = _canonical_value(s_qty)
                if cval is not None:
                    unique_vals.setdefault((cval, s_qty.dimension), (s_src, s_qty))
            if len(unique_vals) > 1:
                conflict_found = True
                ok = False
                break
            if not unique_vals:
                ok = False
                break
            bound_steps[step_name] = next(iter(unique_vals.values()))
        if conflict_found:
            break
        if not ok:
            continue

        cur_qty = base_qty
        base_txt, base_rnd = _format_fraction(base_qty.value)
        expr = f"{'约' if base_rnd else ''}{base_txt}"
        last_was_add_sub = False
        cited_list: list[SourceEvidence] = [base_src]

        try:
            for op in ops:
                if op.kind in {"add_step", "sub_step"}:
                    s_src, s_qty = bound_steps[op.step_name]
                    conv_step = _convert_exact(s_qty, cur_qty.unit)
                    if conv_step is None:
                        ok = False
                        break
                    cited_list.append(s_src)
                    raw_delta = conv_step.value * op.number
                    effective_delta = raw_delta if op.kind == "add_step" else -raw_delta
                    sym = "+" if effective_delta >= 0 else "−"
                    step_txt, step_rnd = _format_fraction(abs(conv_step.value))
                    step_disp = f"{'约' if step_rnd else ''}{step_txt}"
                    if op.number == 1:
                        expr = f"{expr} {sym} {step_disp}"
                    else:
                        cnt_txt, cnt_rnd = _format_fraction(op.number)
                        expr = f"{expr} {sym} {'约' if cnt_rnd else ''}{cnt_txt} × {step_disp}"
                    next_val = cur_qty.value + effective_delta
                    if not _check_fraction_bounds(next_val):
                        ok = False
                        break
                    cur_qty = _ExactQuantity(next_val, cur_qty.unit, cur_qty.dimension)
                    last_was_add_sub = True

                elif op.kind in {"add_const", "sub_const"}:
                    op_unit = op.unit or cur_qty.unit
                    op_qty = _make_exact_quantity(op.number, op_unit)
                    if op_qty is None:
                        ok = False
                        break
                    conv_op = _convert_exact(op_qty, cur_qty.unit)
                    if conv_op is None:
                        ok = False
                        break
                    sym = "+" if op.kind == "add_const" else "−"
                    op_txt, op_rnd = _format_fraction(conv_op.value)
                    expr = f"{expr} {sym} {'约' if op_rnd else ''}{op_txt}"
                    next_val = (
                        cur_qty.value + conv_op.value
                        if op.kind == "add_const"
                        else cur_qty.value - conv_op.value
                    )
                    if not _check_fraction_bounds(next_val):
                        ok = False
                        break
                    cur_qty = _ExactQuantity(next_val, cur_qty.unit, cur_qty.dimension)
                    last_was_add_sub = True

                elif op.kind in {"pct_up", "pct_down", "pct_of"}:
                    pct_txt, pct_rnd = _format_fraction(op.number)
                    pct_disp = f"{'约' if pct_rnd else ''}{pct_txt}"
                    if last_was_add_sub:
                        expr = f"({expr})"
                    if op.kind == "pct_up":
                        factor = Fraction(1) + op.number / 100
                        expr = f"{expr} × (1 + {pct_disp}%)"
                    elif op.kind == "pct_down":
                        factor = Fraction(1) - op.number / 100
                        expr = f"{expr} × (1 − {pct_disp}%)"
                    else:
                        factor = op.number / 100
                        expr = f"{expr} × {pct_disp}%"
                    next_val = cur_qty.value * factor
                    if not _check_fraction_bounds(next_val):
                        ok = False
                        break
                    cur_qty = _ExactQuantity(next_val, cur_qty.unit, cur_qty.dimension)
                    last_was_add_sub = False

                elif op.kind == "mul":
                    if last_was_add_sub:
                        expr = f"({expr})"
                    num_txt, num_rnd = _format_fraction(op.number)
                    expr = f"{expr} × {'约' if num_rnd else ''}{num_txt}"
                    next_val = cur_qty.value * op.number
                    if not _check_fraction_bounds(next_val):
                        ok = False
                        break
                    cur_qty = _ExactQuantity(next_val, cur_qty.unit, cur_qty.dimension)
                    last_was_add_sub = False

                elif op.kind == "div":
                    if op.number == 0:
                        ok = False
                        break
                    if last_was_add_sub:
                        expr = f"({expr})"
                    num_txt, num_rnd = _format_fraction(op.number)
                    expr = f"{expr} ÷ {'约' if num_rnd else ''}{num_txt}"
                    next_val = cur_qty.value / op.number
                    if not _check_fraction_bounds(next_val):
                        ok = False
                        break
                    cur_qty = _ExactQuantity(next_val, cur_qty.unit, cur_qty.dimension)
                    last_was_add_sub = False

            if not ok:
                continue

            if target_unit_req and target_unit_req != cur_qty.unit:
                conv_final = _convert_exact(cur_qty, target_unit_req)
                if conv_final is None:
                    continue
                src_f = _UNIT_SPEC[cur_qty.unit][1]
                dst_f = _UNIT_SPEC[conv_final.unit][1]
                if last_was_add_sub:
                    expr = f"({expr})"
                if src_f >= dst_f:
                    expr = f"{expr} × {_format_fraction(src_f / dst_f)[0]}"
                else:
                    expr = f"{expr} ÷ {_format_fraction(dst_f / src_f)[0]}"
                cur_qty = conv_final
        except (ArithmeticError, DecimalException, ValueError):
            continue

        cval = _canonical_value(cur_qty)
        if cval is None:
            continue
        cited = _dedupe_sources(cited_list)
        results.setdefault((cval, cur_qty.dimension), (cur_qty, expr, cited))

    if conflict_found or len(results) > 1:
        return Calculation("", (), conflict=True)
    if not results:
        return None
    cur_qty, expr, cited = next(iter(results.values()))
    val_str, rounded = _format_fraction(cur_qty.value)
    prefix_txt = "约" if rounded else ""
    return Calculation(f"{prefix_txt}{val_str}{cur_qty.unit}（{expr}）", cited)


# ---------------------------------------------------------------------------
# Public Entrypoints (Drop-in compatible with answer_quality.py & service.py)
# ---------------------------------------------------------------------------
def resolve_calculation(
    question: str, sources: list[SourceEvidence]
) -> tuple[str, Calculation | None]:
    """Classify and compute once on the full source set to avoid redundant passes."""
    q = _nfkc_keep_sup(question)
    if _EXPLICIT_UNSUPPORTED.search(q):
        return "unsupported", None
    if "编号" in q and _CHANGE_AMOUNT.search(q):
        return "", None

    ops, prefix, suspicious = _parse_operations(q)
    if (
        ops
        and _PROCEDURAL_PRIORITY_RE.search(q)
        and not (
            _SIGNED_PCT_RE.search(q)
            or _OVERSIZED_OP_NUM_RE.search(q)
            or _MD_BAD_ARG_RE.search(q)
        )
    ):
        return "", None
    if suspicious:
        return "unsupported", None
    if ops:
        if len(ops) > MAX_CHAIN_STEPS:
            return "unsupported", None
        if any(op.kind == "div" and op.number == 0 for op in ops):
            return "unsupported", None
        if _INQUIRY_RE.search(q) is None:
            if _PROCEDURAL_RE.search(q):
                return "", None
            return "unsupported", None
        return "chain", _derive_chained_calculation(q, sources, _parsed=(ops, prefix))

    if _has_symbolic_arith(q) and _INQUIRY_RE.search(q):
        return "unsupported", None

    agg = _table_agg_kind(q)
    if agg:
        tables = _extract_markdown_tables(sources)
        if tables:
            calc = _derive_table_calculation(
                q, sources, _agg=agg, _table_rows=tables
            )
            if _TABLE_STRICT_RE.search(q) or calc is not None:
                return "table_agg", calc

    target_u, invalid_target = _inspect_target_unit(q)
    if invalid_target:
        return "unsupported", None

    if _EXPLICIT_CONVERT.search(q):
        return "convert", _derive_unit_conversion(q, sources, _target_unit=target_u)

    if target_u:
        calc = _derive_unit_conversion(q, sources, _target_unit=target_u)
        if calc is not None:
            return "convert", calc

    return "", None


def arithmetic_kind(question: str, sources: list[SourceEvidence] | None = None) -> str:
    """Classify whether the question requires server-side deterministic calculation.

    Returns:
        ""            - not a calculation question
        "unsupported" - explicit unsupported math / division by zero / ambiguous chain
        "chain"       - single-step or multi-step arithmetic / percentage chain
        "table_agg"   - single-table or cross-table numeric aggregation
        "convert"     - pure dimensional unit conversion
    """
    if sources is not None:
        return resolve_calculation(question, sources)[0]

    q = _nfkc_keep_sup(question)
    if _EXPLICIT_UNSUPPORTED.search(q):
        return "unsupported"
    if "编号" in q and _CHANGE_AMOUNT.search(q):
        return ""

    ops, _, suspicious = _parse_operations(q)
    if (
        ops
        and _PROCEDURAL_PRIORITY_RE.search(q)
        and not (
            _SIGNED_PCT_RE.search(q)
            or _OVERSIZED_OP_NUM_RE.search(q)
            or _MD_BAD_ARG_RE.search(q)
        )
    ):
        return ""
    if suspicious:
        return "unsupported"
    if ops:
        if len(ops) > MAX_CHAIN_STEPS:
            return "unsupported"
        if any(op.kind == "div" and op.number == 0 for op in ops):
            return "unsupported"
        if _INQUIRY_RE.search(q) is None:
            if _PROCEDURAL_RE.search(q):
                return ""
            return "unsupported"
        return "chain"

    if _has_symbolic_arith(q) and _INQUIRY_RE.search(q):
        return "unsupported"

    if _table_agg_kind(q):
        if _has_multi_question(q) or "分别" in q:
            return "unsupported"
        return "table_agg"

    _, invalid_target = _inspect_target_unit(q)
    if invalid_target:
        return "unsupported"

    if _EXPLICIT_CONVERT.search(q):
        return "convert"

    return ""


def derive_calculation(question: str, sources: list[SourceEvidence]) -> Calculation | None:
    """Deterministically compute a cited Calculation or return None to fail closed."""
    return resolve_calculation(question, sources)[1]
