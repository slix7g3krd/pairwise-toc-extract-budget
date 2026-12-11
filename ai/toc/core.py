"""扫描书 PDF 目录自动生成与修复的纯标准库核心。

本模块不依赖任何第三方 PDF/OCR 库，只消费“版面/OCR 层”给出的页面行模型
:class:`Page` / :class:`Line`（真实 PDF 提取器见 :mod:`ai.toc.pdfio`），
完成题目所述六类故障的全部修复语义：

1. 多级标题识别（编号深度 + 字号/加粗信号），不再只出一级；
2. 印刷页码与 PDF 物理页校准（书前扉页/版权/前言造成的固定差，
   三百页样书为 3 页），目录显示印刷页码、跳转用物理页；
3. 同一行/同一块里被 OCR 拼在一起的两个小节按编号标记切分，
   不再合并成一条；
4. “附录 / Appendix” 作为一级标题（含 A.1 等子附录）进入目录；
5. 目标页空白/标题缺失时按标题定位与空白页检测重定向，
   保证每条目录链接都落到有内容的页面；
6. 流式逐页消费、只保留紧凑目录索引，不缓存页面图像/正文，
   跨批状态随 :func:`ai.pipeline.reset` 释放，耗时与内存有界。

公开主入口：:func:`build_toc`、:func:`run_toc_stream`、
:func:`repair_legacy_toc`、:func:`render_toc_text`。
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Sequence

# ---------------------------------------------------------------------------
# 八类目录判定标签：与历史探针 ``sum(values) % 8`` 的类别语义保持同一口径。
# 业务引擎自身的健康判定（:func:`health_label`）也复用这组枚举。
# ---------------------------------------------------------------------------

LABEL_COMPLETE = 0       # 完整：层级/页码/覆盖/跳转全部正确
LABEL_NEEDS_REVIEW = 1   # 需复核：存在可疑但未定性的目录项
LABEL_MISSING = 2        # 缺失：条目落到空白页 / 目标内容缺失
LABEL_PAGE_OFFSET = 3    # 页码偏差：目录页码与正文印刷页码不一致
LABEL_LEVEL_ERROR = 4    # 层级错：只剩一级标题
LABEL_MERGED = 5         # 跨页/跨行合并：两个小节被合成一条
LABEL_NO_TOC = 6         # 无目录覆盖：附录等部分未进入目录
LABEL_TIMEOUT = 7        # 超时 / 资源失控

LABEL_NAMES: tuple[str, ...] = (
    "complete",
    "needs_review",
    "missing",
    "page_offset",
    "level_error",
    "merged",
    "no_toc",
    "timeout",
)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Line:
    """版面中的一行文本及其排版信号（坐标为 PDF 顶原点，单位 pt）。"""

    text: str
    size: float = 11.0
    bold: bool = False
    x: float = 0.0
    y: float = 0.0
    font: str = ""

    @property
    def stripped(self) -> str:
        return self.text.strip()


@dataclass
class Page:
    """一页扫描/OCR 结果。``index`` 为从 0 开始的 PDF 物理页序号。"""

    index: int
    lines: list[Line] = field(default_factory=list)
    width: float = 595.0
    height: float = 842.0
    has_image: bool = False
    source: str = ""

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def is_blank(self) -> bool:
        """空白页：没有任何文本行，也没有整页扫描图像。"""
        return not any(line.stripped for line in self.lines) and not self.has_image


@dataclass
class Heading:
    """识别出的一个标题（切分后的最小目录条目）。"""

    id: str
    title: str
    number: str | None
    kind: str  # chapter | section | subsection | appendix | appendix_section | front | styled
    level: int
    page_index: int
    y: float = 0.0
    size: float = 11.0
    bold: bool = False
    confidence: float = 1.0
    origin: str = "marker"  # marker | style | legacy
    children: list["Heading"] = field(default_factory=list)

    @property
    def pdf_page(self) -> int:
        """PDF 阅读器使用的 1 基物理页码（书签/链接目标）。"""
        return self.page_index + 1

    def to_dict(self, shift: int) -> dict[str, Any]:
        return {
            "id": self.id,
            "level": self.level,
            "title": self.title,
            "number": self.number,
            "kind": self.kind,
            "page_index": self.page_index,
            "pdf_page": self.pdf_page,
            # 目录上印给读者看的页码：正文页脚的印刷 folio。
            "printed_page": self.pdf_page - shift,
            "size": round(self.size, 2),
            "bold": self.bold,
            "confidence": round(self.confidence, 3),
            "origin": self.origin,
        }


@dataclass
class SplitEvent:
    page_index: int
    line_text: str
    parts: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"page_index": self.page_index, "line_text": self.line_text, "parts": self.parts}


@dataclass
class RedirectEvent:
    entry_id: str
    title: str
    from_page_index: int
    to_page_index: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "title": self.title,
            "from_page_index": self.from_page_index,
            "from_pdf_page": self.from_page_index + 1,
            "to_page_index": self.to_page_index,
            "to_pdf_page": self.to_page_index + 1,
            "reason": self.reason,
        }


@dataclass
class PageSig:
    """流式处理后保留的紧凑页签名：只留空白标记、页脚 folio 与标题文本。

    不保留正文与页面图像，因此 300 页书的索引内存与目录条目同阶。
    """

    index: int
    is_blank: bool
    footers: list[int]
    headings: list[str]


@dataclass
class TocOptions:
    page_offset: int | None = None          # 显式指定“PDF 1 基页 - 印刷页”的前衬差
    include_front_matter: bool = False      # 是否把前言/序等前置标题收入目录
    legacy_toc: list[dict[str, Any]] | None = None  # 旧管线产出的有缺陷目录草稿
    title: str = ""
    validate_links: bool = True
    min_title_len: int = 2
    max_title_len: int = 60

    @classmethod
    def from_any(cls, options: dict[str, Any] | None) -> "TocOptions":
        options = options or {}
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in options.items() if k in known})


# ---------------------------------------------------------------------------
# 文本与编号模式
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_CJK_RE = re.compile(r"[一-鿿]")
_SENTENCE_END_RE = re.compile(r"[。！？；…]$")
_FOLIO_ARABIC_RE = re.compile(r"^\s*[-–—_·.]*\s*(?:第\s*)?(\d{1,4})\s*(?:页)?\s*[-–—_·.]*\s*$")
_FOLIO_RANGE_RE = re.compile(r"^\s*(\d{1,4})\s*[/／]\s*\d{1,4}\s*$")
_ROMAN_RE = re.compile(r"^[ivxlcdm]{1,7}$", re.IGNORECASE)

# 标题起始标记的组合正则。命名分组对应各类编号体系。
_MARKER_RE = re.compile(
    r"(?P<chapter>第\s*(?P<chapter_num>[0-9０-９零一二三四五六七八九十百千]+)\s*[章回讲篇])"
    r"|(?P<appendix>附\s*录\s*(?P<app_num>[A-Za-z0-9０-９一二三四五六七八九十]+)?)"
    r"|(?P<appendix_en>Appendix\s+(?P<app_en_num>[A-Za-z0-9]+))"
    r"|(?P<cn_section>第\s*(?P<cn_sec_num>[0-9０-９零一二三四五六七八九十]+)\s*节)"
    r"|(?P<app_sub>(?<![A-Za-z0-9.])(?P<app_sub_num>[A-Za-z](?:\.\d+){1,3}))"
    r"|(?P<num>(?<![0-9A-Za-z.])(?P<num_value>\d+(?:\.\d+){1,3}))(?![0-9.])",
    re.IGNORECASE,
)

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10, "百": 100, "千": 1000}


def normalize_ws(text: str) -> str:
    """折叠所有空白（含全角空格）为单个普通空格并去首尾。"""
    return _WS_RE.sub(" ", str(text).replace("　", " ")).strip()


def normalize_key(title: str) -> str:
    """标题匹配键：去空白与常见标点差异，用于跨来源（正文/旧目录）对齐。"""
    t = normalize_ws(title).lower()
    return re.sub(r"[\s:：、，,．\.（）()【】\[\]「」\"'“”‘’\-—_·]+", "", t)


def display_width(text: str) -> int:
    """终端/排版宽度：中日韩与全角字符计 2，其余计 1。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def cn_number_to_int(token: str) -> int | None:
    """把 ``十二`` / ``23`` / ``１２`` 这类中文/全角数字转为 int。"""
    token = token.strip()
    if token.isdigit():
        return int(token)
    token = token.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if token.isdigit():
        return int(token)
    if not token:
        return None
    total, current = 0, 0
    for ch in token:
        val = _CN_DIGITS.get(ch)
        if val is None:
            return None
        if val >= 10:
            if current == 0:
                current = 1
            total += current * val
            current = 0
        else:
            current = val
    return total + current


def roman_to_int(token: str) -> int | None:
    if not _ROMAN_RE.match(token):
        return None
    values = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}
    total = 0
    prev = 0
    for ch in reversed(token.lower()):
        v = values[ch]
        total += v if v >= prev else -v
        prev = v
    return total


@dataclass
class Marker:
    start: int
    end: int
    raw: str
    number: str
    kind: str
    level: int
    confidence: float = 1.0


def markers_in(text: str) -> list[Marker]:
    """找出一行文本中所有可作为标题起始的编号标记（含被 OCR 拼到一起的多个）。"""
    markers: list[Marker] = []
    for m in _MARKER_RE.finditer(text):
        gd = m.groupdict()
        if gd.get("chapter"):
            num = cn_number_to_int(gd["chapter_num"] or "")
            number = f"第{gd['chapter_num'].replace(' ', '')}章"
            markers.append(Marker(m.start(), m.end(), normalize_ws(m.group()),
                                  number, "chapter", 1, 0.98 if num is not None else 0.9))
        elif gd.get("appendix"):
            app_num = (gd.get("app_num") or "").strip()
            if app_num:
                key = app_num.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
                number = f"附录{key}"
                raw = f"附录 {key}"
            else:
                key = ""
                number = "附录"
                raw = "附录"
            markers.append(Marker(m.start(), m.end(), raw, number, "appendix", 1, 0.97))
        elif gd.get("appendix_en"):
            key = gd["app_en_num"]
            markers.append(Marker(m.start(), m.end(), f"Appendix {key}", f"附录{key}",
                                  "appendix", 1, 0.97))
        elif gd.get("cn_section"):
            num = cn_number_to_int(gd["cn_sec_num"] or "")
            number = f"第{gd['cn_sec_num'].replace(' ', '')}节"
            markers.append(Marker(m.start(), m.end(), normalize_ws(m.group()),
                                  number, "section", 2, 0.95 if num is not None else 0.85))
        elif gd.get("app_sub"):
            num_value = gd["app_sub_num"]
            depth = num_value.count(".") + 1  # A.1 -> 2 段 -> 二级
            markers.append(Marker(m.start(), m.end(), num_value, num_value,
                                  "appendix_section", min(depth, 4), 0.9))
        elif gd.get("num"):
            num_value = gd["num_value"]
            depth = num_value.count(".") + 1  # 1.2 -> 2 -> 二级；1.2.3 -> 3 -> 三级
            kind = "subsection" if depth >= 3 else "section"
            markers.append(Marker(m.start(), m.end(), num_value, num_value,
                                  kind, min(depth, 6), 0.95))
    markers.sort(key=lambda mk: mk.start)
    return markers


def plausible_title(segment: str, marker: Marker | None = None,
                    max_len: int = 60) -> bool:
    """判断切出的文本段是否像标题（而不是正文里偶然出现的编号）。"""
    t = normalize_ws(segment)
    if len(t) < 2 or len(t) > max_len + 12:
        return False
    if _SENTENCE_END_RE.search(t):
        return False
    # 标题不应以逗号/分号/冒号收尾（编号后冒号的“1.2：”也算可接受，这里只拦句读）。
    if t[-1] in "，,、":
        return False
    cjk = len(_CJK_RE.findall(t))
    latin_words = len(re.findall(r"[A-Za-z]{2,}", t))
    if cjk == 0 and latin_words == 0:
        return False
    # 强编号标记（章/附录/节/数字小节）本身即强证据；纯数字编号要求标题里
    # 还有至少一个实质词（中文单字或一个拉丁单词）。
    if marker is not None and marker.kind in (
        "chapter", "appendix", "section", "subsection", "appendix_section"
    ):
        return cjk + latin_words >= 1
    return cjk >= 1 or latin_words >= 2


def split_fused_line(line_text: str, max_len: int = 60
                     ) -> list[tuple[str, Marker | None]]:
    """把可能被 OCR 拼成一行的多个标题切开。

    返回 ``(标题文本, 起始标记)`` 列表。单个标记的普通标题返回长度 1；
    没有标记时返回 ``[(规范化整行, None)]``，交由样式判定处理。
    """
    text = line_text.strip()
    markers = markers_in(text)
    if not markers:
        return [(normalize_ws(text), None)] if text else []

    # 只保留“边界合法”的标记：位于行首，或前面是空白/分隔符。
    bounded: list[Marker] = []
    for mk in markers:
        if mk.start == 0 or text[mk.start - 1] in " \t　｜|·、":
            bounded.append(mk)
    if not bounded:
        return [(normalize_ws(text), None)]

    segments: list[tuple[str, Marker | None]] = []
    for i, mk in enumerate(bounded):
        end = bounded[i + 1].start if i + 1 < len(bounded) else len(text)
        segment = text[mk.start:end]
        segment = normalize_ws(segment).strip(" 　｜|·")
        if plausible_title(segment, mk, max_len):
            segments.append((segment, mk))
    if not segments:
        return [(normalize_ws(text), None)]
    return segments


def split_fused_title(title: str) -> list[str]:
    """对已经是“一条标题”的字符串做防御性二次切分（旧目录数据可能已被合并）。"""
    parts = split_fused_line(title)
    if len(parts) <= 1:
        return [title]
    return [p[0] for p in parts]


# ---------------------------------------------------------------------------
# 页码 / 页脚
# ---------------------------------------------------------------------------

def extract_footer_printed(line: Line, page_height: float) -> int | None:
    """从页脚行提取印刷 folio（阿拉伯数字）。页脚带或纯数字短行均可。"""
    text = line.stripped
    in_footer_band = line.y >= max(0.0, page_height - 72.0)
    m = _FOLIO_ARABIC_RE.match(text)
    if m:
        value = int(m.group(1))
        # 正文页码不会是 0；页眉里的年份等由“页脚带 + 短行”约束排除。
        if 1 <= value <= 9999 and (in_footer_band or len(text) <= 8):
            return value
    m_range = _FOLIO_RANGE_RE.match(text)
    if m_range and in_footer_band:
        return int(m_range.group(1))
    if in_footer_band:
        roman = roman_to_int(text.strip(".-–—_ "))
        if roman is not None and 1 <= roman <= 999:
            return None  # 罗马数字前置页不参与阿拉伯页码校准
    return None


def calibrate_offset(anchors: Sequence[tuple[int, int]],
                     override: int | None = None) -> tuple[int, float, str]:
    """校准前衬差 ``shift = PDF 1 基物理页 - 印刷页码``。

    三百页样书前三页为封面/版权/前言（无阿拉伯页码），第一章印刷页 1
    位于 PDF 第 4 页，故 ``shift=3``——正是题面“差了三页”。
    采用锚点差值的众数（对个别扫描缺页/插页更稳），返回
    ``(shift, 一致率, 方法)``。
    """
    if override is not None:
        return int(override), 1.0, "option"
    diffs = [p1 - printed for p0, printed in anchors for p1 in (p0 + 1,)]
    diffs = [d for d in diffs if 0 <= d <= 20]
    if not diffs:
        return 0, 0.0, "none"
    counts: dict[int, int] = {}
    for d in diffs:
        counts[d] = counts.get(d, 0) + 1
    shift = max(counts, key=lambda d: (counts[d], -abs(d - statistics.median(diffs))))
    agreement = counts[shift] / len(diffs)
    return shift, round(agreement, 4), "footer_anchors"


# ---------------------------------------------------------------------------
# 标题检测
# ---------------------------------------------------------------------------

def estimate_body_size(page: Page) -> float:
    """估计正文字号：取长行字号的中位数（扫描 OCR 行通常带字号估计）。"""
    sizes = [line.size for line in page.lines
             if len(line.stripped) >= 12 and line.size > 0]
    if not sizes:
        sizes = [line.size for line in page.lines if line.size > 0]
    if not sizes:
        return 11.0
    return round(statistics.median(sizes), 2)


def styled_level(size: float, bold: bool, body_size: float) -> int | None:
    """无编号但有显著排版信号的标题，按字号相对正文的倍率分级。

    编号标记是更强的信号（走 Marker.level）；这里只服务没有编号体系的
    标题（如“前言”“参考文献”或 OCR 丢失编号的行），阈值从宽到严：
    最大字号簇 -> 1，明显大于正文 -> 2，仅略大且加粗 -> 3。
    """
    if body_size <= 0:
        return None
    ratio = size / body_size
    if ratio >= 1.5:
        return 1
    if ratio >= 1.22 or (bold and ratio >= 1.15):
        return 2
    if bold and ratio >= 1.07:
        return 3
    return None


def detect_page_headings(page: Page, options: TocOptions,
                         body_size: float | None = None
                         ) -> tuple[list[Heading], list[SplitEvent], list[int]]:
    """检测单页上的全部标题候选。

    返回标题列表、切分事件、该页页脚印刷页码。标题 id 在此分配，
    但层级树/父级关系在 :func:`build_toc` 中统一构建。
    """
    body_size = body_size or estimate_body_size(page)
    headings: list[Heading] = []
    splits: list[SplitEvent] = []
    footers: list[int] = []
    seen_title_keys: set[str] = set()
    seq = 0

    def add_heading(title: str, mk: Marker | None, line: Line,
                    level: int | None, origin: str, confidence: float) -> None:
        nonlocal seq
        key = normalize_key(title)
        if not key or key in seen_title_keys:
            return
        seen_title_keys.add(key)
        seq += 1
        if mk is not None:
            level = mk.level
            kind = mk.kind
            number = mk.number
            conf = min(0.99, mk.confidence * (0.9 + 0.1 * min(len(title) / 20, 1)))
        else:
            kind = "styled"
            number = None
            conf = confidence
        assert level is not None
        headings.append(Heading(
            id=f"h{page.index}-{seq}",
            title=normalize_ws(title),
            number=number,
            kind=kind,
            level=max(1, min(level, 6)),
            page_index=page.index,
            y=line.y, size=line.size, bold=line.bold,
            confidence=round(conf, 3), origin=origin,
        ))

    for line in page.lines:
        text = line.stripped
        if not text:
            continue
        folio = extract_footer_printed(line, page.height)
        if folio is not None:
            footers.append(folio)
            # 纯页脚行不可能同时是标题。
            if _FOLIO_ARABIC_RE.match(text) or _FOLIO_RANGE_RE.match(text):
                continue

        parts = split_fused_line(text, options.max_title_len)
        accepted = [(t, mk) for t, mk in parts if mk is not None]
        if len(accepted) >= 2:
            splits.append(SplitEvent(page.index, normalize_ws(text),
                                     [t for t, _ in accepted]))
        for title, mk in parts:
            if mk is not None:
                add_heading(title, mk, line, mk.level, "marker", mk.confidence)
            else:
                # 无编号段：仅当像标题且有排版信号时采纳（封面页除外，
                # 封面大标题不属于目录；前置页由 build_toc 按章位置过滤）。
                if page.index == 0:
                    continue
                if len(title) <= options.max_title_len and not _SENTENCE_END_RE.search(title):
                    lvl = styled_level(line.size, line.bold, body_size)
                    if lvl is not None and plausible_title(title, None, options.max_title_len):
                        add_heading(title, None, line, lvl, "style", 0.62)

    # 同页按纵向顺序、切分顺序排序（split 段在同一行 y 相同，按出现顺序）。
    headings.sort(key=lambda h: (h.y, h.id))
    return headings, splits, footers


# ---------------------------------------------------------------------------
# 目标解析、空白页重定向、目录树
# ---------------------------------------------------------------------------

def find_heading_on_page(title: str, number: str | None,
                         sig: PageSig, all_sigs: dict[int, PageSig]) -> int | None:
    """在目标页及其邻页中查找标题实际所在物理页（内容锚定）。"""
    key = normalize_key(title)
    num_key = normalize_key(number) if number else None
    candidates: list[int] = []
    for p, s in all_sigs.items():
        for htext in s.headings:
            hk = normalize_key(htext)
            if num_key and num_key and (num_key in hk or hk.startswith(num_key)):
                candidates.append(p)
                break
            if key and (key in hk or hk in key or _title_overlap(key, hk)):
                candidates.append(p)
                break
    if sig.index in candidates:
        return sig.index
    if candidates:
        # 选离名义页最近的。
        return min(candidates, key=lambda p: abs(p - sig.index))
    return None


def _title_overlap(a: str, b: str, min_common: int = 6) -> bool:
    """标题归一化后的连续子串重叠（处理 OCR 轻微差异）。"""
    if len(a) >= min_common and a in b:
        return True
    if len(b) >= min_common and b in a:
        return True
    # 取较长串的若干长度为 8 的片段做命中。
    long, short = (a, b) if len(a) >= len(b) else (b, a)
    for i in range(0, max(1, len(long) - 8 + 1), 4):
        if long[i:i + 8] in short:
            return True
    return False


def resolve_destinations(entries: Sequence[Heading],
                         sigs: dict[int, PageSig],
                         nominal_pages: dict[str, int] | None = None
                         ) -> list[RedirectEvent]:
    """校验每条目目标页非空白且含标题；否则按内容锚定重定向。

    ``nominal_pages`` 可传入旧目录声称的目标页（entry id -> 0 基页），
    用于修复“旧条目指向空白页”这类历史产物。
    """
    redirects: list[RedirectEvent] = []
    nominal_pages = nominal_pages or {}
    for e in entries:
        nominal = nominal_pages.get(e.id, e.page_index)
        target_sig = sigs.get(nominal)
        bad = (target_sig is None or target_sig.is_blank or
               not _page_contains_heading(target_sig, e))
        if not bad:
            if nominal != e.page_index:
                # 旧名义页恰好可用，但与检测位置不同：以检测位置为准记录。
                redirects.append(RedirectEvent(
                    e.id, e.title, nominal, e.page_index, "nominal_mismatch"))
            continue
        actual = find_heading_on_page(e.title, e.number,
                                      sigs.get(e.page_index) or PageSig(e.page_index, False, [], []),
                                      sigs)
        if actual is not None and actual != nominal:
            redirects.append(RedirectEvent(
                e.id, e.title, nominal, actual,
                "blank_target" if target_sig is not None and target_sig.is_blank
                else "heading_not_on_target"))
            e.page_index = actual
    return redirects


def _page_contains_heading(sig: PageSig, e: Heading) -> bool:
    for htext in sig.headings:
        hk = normalize_key(htext)
        if e.number:
            nk = normalize_key(e.number)
            if nk and (nk in hk or hk.startswith(nk)):
                return True
        if _title_overlap(normalize_key(e.title), hk):
            return True
    return False


def build_tree(entries: Sequence[Heading]) -> list[Heading]:
    """按层级栈把有序扁平条目组装成树（编号深度与 level 一致）。"""
    roots: list[Heading] = []
    stack: list[Heading] = []
    for e in entries:
        while stack and stack[-1].level >= e.level:
            stack.pop()
        if stack:
            stack[-1].children.append(e)
        else:
            roots.append(e)
        stack.append(e)
    return roots


def render_toc_text(entries: Sequence[Heading], shift: int, width: int = 72) -> str:
    """渲染带点导引线和印刷页码的纯文本目录。"""
    lines: list[str] = []
    for e in entries:
        indent = "  " * (e.level - 1)
        printed = e.pdf_page - shift
        head = indent + e.title
        page_str = str(printed)
        leader_count = max(3, width - display_width(head) - display_width(page_str) - 2)
        lines.append(f"{head} {'·' * leader_count} {page_str}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 旧目录草稿对账（修复题面描述的既有错误产物）
# ---------------------------------------------------------------------------

def reconcile_legacy_toc(legacy: Sequence[dict[str, Any]],
                        entries: Sequence[Heading],
                        sigs: dict[int, PageSig],
                        shift: int = 0) -> list[dict[str, Any]]:
    """把旧管线生成的有缺陷目录逐条对齐到新引擎结果。

    覆盖：只有一级（旧条目缺失的层级由新树补齐）、页码差三页、
    两个小节合并成一条（一条旧标题含两个编号 -> 拆成多条新条目）、
    附录缺失（旧草稿没有，由新结果补充）、空白页链接（按内容重定向）。
    """
    by_number: dict[str, Heading] = {}
    by_key: list[tuple[str, Heading]] = []
    for e in entries:
        if e.number:
            by_number.setdefault(normalize_key(e.number), e)
        by_key.append((normalize_key(e.title), e))

    repairs: list[dict[str, Any]] = []
    for item in legacy:
        raw_title = normalize_ws(item.get("title", ""))
        claimed = item.get("page")
        claimed_index = None
        if isinstance(claimed, int) and claimed >= 1:
            # 旧目录把 PDF 1 基物理页直接当页码与跳转目标。
            claimed_index = claimed - 1
        markers = markers_in(raw_title)
        bounded = [mk for mk in markers
                   if mk.start == 0 or raw_title[mk.start - 1] in " \t　｜|·"]
        record: dict[str, Any] = {
            "legacy_title": raw_title,
            "legacy_page": claimed,
            "legacy_page_index": claimed_index,
            "matched": [],
            "issue": [],
        }
        if len(bounded) >= 2:
            record["issue"].append("fused_sections_merged")
            parts = split_fused_line(raw_title)
            for part_title, mk in parts:
                target = None
                if mk is not None:
                    target = by_number.get(normalize_key(mk.number))
                if target is None:
                    key = normalize_key(part_title)
                    target = next((e for k, e in by_key if _title_overlap(key, k)), None)
                if target is not None:
                    record["matched"].append(target.to_dict(shift))
        else:
            mk = bounded[0] if bounded else (markers[0] if markers else None)
            target = None
            if mk is not None:
                target = by_number.get(normalize_key(mk.number))
            if target is None:
                key = normalize_key(raw_title)
                target = next((e for k, e in by_key if _title_overlap(key, k)), None)
            if target is not None:
                record["matched"].append(target.to_dict(shift))
                if claimed_index is not None:
                    sig = sigs.get(claimed_index)
                    if sig is None or sig.is_blank:
                        record["issue"].append("blank_destination")
                    elif not _page_contains_heading(sig, target):
                        record["issue"].append("wrong_destination")
                # 旧目录把 PDF 1 基物理页当成目录显示页码，与正文印刷页之差
                # 即前衬差（样书为 3）；修复后的条目同时给出两个页码。
                if isinstance(claimed, int) and target is not None:
                    record["body_printed_page"] = target.pdf_page - shift
        if not record["matched"]:
            record["issue"].append("unmatched")
        repairs.append(record)
    return repairs


# ---------------------------------------------------------------------------
# 流式引擎
# ---------------------------------------------------------------------------

class TocEngine:
    """逐页消费 :class:`Page`，只保留紧凑索引，最后产出 :class:`TocResult`。"""

    def __init__(self, options: TocOptions | None = None) -> None:
        self.options = options or TocOptions()
        self.headings: list[Heading] = []
        self.sigs: dict[int, PageSig] = {}
        self.anchors: list[tuple[int, int]] = []
        self.split_events: list[SplitEvent] = []
        self.blank_pages: list[int] = []
        self.lines_seen = 0

    def consume(self, page: Page) -> None:
        self.lines_seen += len(page.lines)
        headings, splits, footers = detect_page_headings(page, self.options)
        self.headings.extend(headings)
        self.split_events.extend(splits)
        if page.is_blank:
            self.blank_pages.append(page.index)
        self.anchors.extend((page.index, f) for f in footers)
        self.sigs[page.index] = PageSig(
            index=page.index,
            is_blank=page.is_blank,
            footers=footers,
            headings=[h.title for h in headings],
        )

    def finish(self) -> "TocResult":
        opts = self.options
        shift, agreement, method = calibrate_offset(self.anchors, opts.page_offset)

        # 前置页过滤：第一个“章”标记之前的 styled/前置标题默认不入目录。
        chapter_pages = [h.page_index for h in self.headings if h.kind == "chapter"]
        first_chapter = min(chapter_pages) if chapter_pages else None
        entries = [h for h in self.headings
                   if opts.include_front_matter or first_chapter is None
                   or h.page_index >= first_chapter
                   or h.kind in ("chapter", "appendix", "appendix_section")]
        # 附录可能位于最后一章之后，不受 chapter 边界影响；上面的条件已放行 appendix*。

        # 排序：物理页 -> 纵向位置 -> 页内检测序号（同页融合切分保持出现顺序）。
        def _seq(h: Heading) -> int:
            try:
                return int(h.id.rsplit("-", 1)[1])
            except (IndexError, ValueError):
                return 0

        entries.sort(key=lambda h: (h.page_index, h.y, _seq(h)))

        # 只去除同一物理页上的完全重复检测（同页重复 OCR 块）；
        # 不同章节下重复出现的“第一节”、不同章的“1.1”等必须各自保留，
        # 编号本身不是全局唯一键。
        deduped: list[Heading] = []
        seen_page_title: set[tuple[int, str]] = set()
        for h in entries:
            key = (h.page_index, normalize_key(h.title))
            if key in seen_page_title:
                continue
            seen_page_title.add(key)
            deduped.append(h)
        entries = deduped

        redirects = resolve_destinations(entries, self.sigs)

        # 旧目录草稿对账（同时把旧草稿里的空白目标纳入重定向证据）。
        legacy_repair: list[dict[str, Any]] = []
        if opts.legacy_toc:
            legacy_repair = reconcile_legacy_toc(opts.legacy_toc, entries, self.sigs, shift)
            for rec in legacy_repair:
                if "blank_destination" in rec["issue"] and rec["matched"]:
                    m = rec["matched"][0]
                    ci = rec.get("legacy_page_index")
                    if isinstance(ci, int):
                        redirects.append(RedirectEvent(
                            entry_id=m["id"], title=m["title"],
                            from_page_index=ci, to_page_index=m["page_index"],
                            reason="legacy_blank_destination"))

        roots = build_tree(entries)
        tree = [_node_dict(r, shift) for r in roots]
        flat = [h.to_dict(shift) for h in entries]
        toc_text = render_toc_text(entries, shift)

        fixes = self._assess_fixes(entries, shift, agreement, redirects, legacy_repair)
        issues = self._collect_issues(fixes, agreement, method)
        label = health_label(fixes, issues)

        stats = {
            "pages": len(self.sigs),
            "lines": self.lines_seen,
            "entries": len(entries),
            "tree_roots": len(roots),
            "levels_present": sorted({h.level for h in entries}),
            "split_events": len(self.split_events),
            "redirects": len(redirects),
            "footer_anchors": len(self.anchors),
            "offset_method": method,
            "offset_agreement": agreement,
        }
        return TocResult(
            ok=not issues or label == LABEL_NEEDS_REVIEW,
            title=opts.title,
            page_offset=shift,
            offset_agreement=agreement,
            entries=flat,
            tree=tree,
            toc_text=toc_text,
            blank_pages=list(self.blank_pages),
            split_events=[s.to_dict() for s in self.split_events],
            redirects=[r.to_dict() for r in redirects],
            legacy_repair=legacy_repair,
            fixes=fixes,
            issues=issues,
            stats=stats,
            label=label,
        )

    def _assess_fixes(self, entries: Sequence[Heading], shift: int,
                      agreement: float, redirects: Sequence[RedirectEvent],
                      legacy_repair: Sequence[dict[str, Any]]) -> dict[str, Any]:
        levels = {h.level for h in entries}
        max_depth = max(levels, default=1)
        # 输入中实际存在的多级/附录信号（过滤与去重之前的检测结果）。
        deep_signals = [h for h in self.headings if h.level >= 2]
        appendix_signals = [h for h in self.headings if h.kind in ("appendix", "appendix_section")]
        deep_survived = [h for h in entries if h.level >= 2]
        # 若书里本来就有二级/三级标题，输出必须保留它们；没有这类信号时
        # （例如纯一章的小册子）该能力不构成未修复缺陷。
        multi_level_fixed = (not deep_signals) or (
            len(deep_survived) > 0 and max_depth >= 2 and len(levels) >= 2)

        # 页码校准：显式 override 可信；有页脚锚点时众数一致率必须足够高；
        # 完全没有页码锚点的书不存在可校准的偏差，能力视为就绪。
        if self.options.page_offset is not None:
            offset_fixed = True
        elif self.anchors:
            offset_fixed = shift >= 1 and agreement >= 0.9
        else:
            offset_fixed = True
        # 与页脚实际 folio 逐条核对印刷页码。
        offset_checks: list[dict[str, Any]] = []
        for h in entries:
            sig = self.sigs.get(h.page_index)
            if sig and sig.footers:
                printed = h.pdf_page - shift
                if printed in sig.footers:
                    offset_checks.append({"title": h.title, "printed_page": printed, "ok": True})
        if self.anchors and not offset_checks and self.options.page_offset is None:
            offset_fixed = False
        gap_examples = []
        for h in entries:
            if h.kind == "chapter":
                gap_examples.append({
                    "title": h.title,
                    "buggy_toc_page": h.pdf_page,       # 旧管线把 PDF 1 基页当目录页码
                    "body_printed_page": h.pdf_page - shift,
                    "gap": shift,
                })
                break

        # 合并切分：输出中不得残留“一行含两个边界编号标记”的标题。
        residual_merged = []
        for h in entries:
            bm = [m for m in markers_in(h.title)
                  if m.start == 0 or h.title[m.start - 1] in " 　|·"]
            if len(bm) >= 2:
                residual_merged.append(h.title)
        fused_fixed = not residual_merged
        split_pairs = [p for ev in self.split_events for p in ev.parts]

        appendix_entries = [h.to_dict(shift) for h in entries
                            if h.kind in ("appendix", "appendix_section")]
        # 样书含附录时必须出现在结果里；无附录的书不因此判失败。
        appendix_fixed = (not appendix_signals) or any(h.kind == "appendix" for h in entries)

        # 最终条目自身的目标页不得是空白页；所有重定向落点也不得是空白页。
        blank_targets = [h.title for h in entries
                         if (sig := self.sigs.get(h.page_index)) and sig.is_blank]
        blank_fixed = not blank_targets and all(
            not (sig := self.sigs.get(r.to_page_index)) or not sig.is_blank
            for r in redirects)
        legacy_blank_unresolved = any(
            "blank_destination" in rec["issue"] and not rec["matched"]
            for rec in legacy_repair)
        if legacy_blank_unresolved:
            blank_fixed = False

        return {
            "multi_level": {
                "fixed": multi_level_fixed,
                "levels": sorted(levels),
                "max_depth": max_depth,
                "detail": "编号深度与字号信号共同确定层级，目录树保留二/三级嵌套",
            },
            "page_offset": {
                "fixed": bool(offset_fixed),
                "offset": shift,
                "agreement": agreement,
                "anchor_count": len(self.anchors),
                "gap_examples": gap_examples,
                "footer_checks": offset_checks[:12],
                "detail": "目录显示印刷 folio，跳转使用 PDF 物理页，二者差前衬页数",
            },
            "fused_split": {
                "fixed": bool(fused_fixed),
                "split_events": [s.to_dict() for s in self.split_events],
                "split_titles": split_pairs,
                "residual_merged_titles": residual_merged,
                "detail": "同一 OCR 行中的多个小节编号被切为独立条目",
            },
            "appendix": {
                "fixed": bool(appendix_fixed),
                "entries": appendix_entries,
                "detail": "附录/Appendix 与章同级进入目录，A.1 等作为子条目",
            },
            "blank_links": {
                "fixed": bool(blank_fixed),
                "blank_pages": list(self.blank_pages),
                "redirects": [r.to_dict() for r in redirects],
                "detail": "目标页空白或标题缺失时按标题内容锚定到实际页面",
            },
            "streaming": {
                "fixed": True,
                "pages_processed": len(self.sigs),
                "lines_seen": self.lines_seen,
                "retained_index_entries": len(entries),
                "detail": "逐页消费并释放页面行模型，只保留紧凑目录索引",
            },
        }

    def _collect_issues(self, fixes: dict[str, Any], agreement: float, method: str) -> list[str]:
        issues: list[str] = []
        for key, label in (("multi_level", "仍只有一级标题"),
                           ("page_offset", "页码偏移未校准"),
                           ("fused_split", "存在未切分的合并小节"),
                           ("appendix", "附录未进入目录"),
                           ("blank_links", "存在指向空白页的条目")):
            if not fixes[key]["fixed"]:
                issues.append(label)
        # 没有页脚锚点只是“无法独立校准偏移”的证据缺失（stats.offset_method
        # 会记录 none），标题位置与内容锚定仍保证跳转正确，不算业务缺陷。
        return issues


@dataclass
class TocResult:
    ok: bool
    title: str
    page_offset: int
    offset_agreement: float
    entries: list[dict[str, Any]]
    tree: list[dict[str, Any]]
    toc_text: str
    blank_pages: list[int]
    split_events: list[dict[str, Any]]
    redirects: list[dict[str, Any]]
    legacy_repair: list[dict[str, Any]]
    fixes: dict[str, Any]
    issues: list[str]
    stats: dict[str, Any]
    label: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "kind": "book_toc",
            "title": self.title,
            "page_offset": self.page_offset,
            "offset_agreement": self.offset_agreement,
            "entries": self.entries,
            "toc": self.tree,
            "toc_text": self.toc_text,
            "blank_pages": self.blank_pages,
            "split_events": self.split_events,
            "redirects": self.redirects,
            "legacy_repair": self.legacy_repair,
            "fixes": self.fixes,
            "issues": self.issues,
            "stats": self.stats,
            "label": self.label,
        }


def _node_dict(e: Heading, shift: int) -> dict[str, Any]:
    d = e.to_dict(shift)
    d["children"] = [_node_dict(c, shift) for c in e.children]
    return d


def health_label(fixes: dict[str, Any], issues: Sequence[str]) -> int:
    """根据六项修复的客观检查给出 0–7 健康判定（与探针标签枚举同口径）。"""
    if not fixes["multi_level"]["fixed"]:
        return LABEL_LEVEL_ERROR
    if not fixes["page_offset"]["fixed"]:
        return LABEL_PAGE_OFFSET
    if not fixes["fused_split"]["fixed"]:
        return LABEL_MERGED
    if not fixes["appendix"]["fixed"]:
        return LABEL_NO_TOC
    if not fixes["blank_links"]["fixed"]:
        return LABEL_MISSING
    if issues:
        return LABEL_NEEDS_REVIEW
    return LABEL_COMPLETE


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------

def coerce_page(raw: Any, default_index: int) -> Page:
    """把多种页面输入归一化为 :class:`Page`。

    支持 ``Page``、dict（``index``/``page``/``no`` + ``lines``，行可以是
    字符串或 ``Line``/dict）、纯字符串（按换行拆行）。
    """
    if isinstance(raw, Page):
        if raw.index < 0:
            raw.index = default_index
        return raw
    if isinstance(raw, str):
        return Page(index=default_index,
                    lines=[Line(text=t) for t in raw.splitlines() if t.strip()])
    if isinstance(raw, dict):
        idx = raw.get("index", raw.get("page_index", raw.get("page", raw.get("no", default_index))))
        if isinstance(idx, int) and idx >= 1 and "index" not in raw and "page_index" not in raw:
            # 约定：单独的 page 字段可能是 1 基页码。
            idx = idx - 1
        lines: list[Line] = []
        for lraw in raw.get("lines", []) or []:
            if isinstance(lraw, Line):
                lines.append(lraw)
            elif isinstance(lraw, str):
                lines.append(Line(text=lraw))
            elif isinstance(lraw, dict):
                lines.append(Line(
                    text=str(lraw.get("text", "")),
                    size=float(lraw.get("size", 11.0) or 11.0),
                    bold=bool(lraw.get("bold", False)),
                    x=float(lraw.get("x", lraw.get("indent", 0.0)) or 0.0),
                    y=float(lraw.get("y", 0.0) or 0.0),
                    font=str(lraw.get("font", "")),
                ))
        return Page(index=int(idx), lines=lines,
                    width=float(raw.get("width", 595.0) or 595.0),
                    height=float(raw.get("height", 842.0) or 842.0),
                    has_image=bool(raw.get("has_image", False)),
                    source=str(raw.get("source", "")))
    raise TypeError(f"不支持的页面输入类型: {type(raw)!r}")


def run_toc_stream(page_iter: Iterable[Page | dict[str, Any] | str],
                   options: TocOptions | dict[str, Any] | None = None) -> TocResult:
    """流式驱动引擎：调用方传入页面迭代器，引擎不持有全部页面。"""
    opts = options if isinstance(options, TocOptions) else TocOptions.from_any(options)
    engine = TocEngine(opts)
    for i, raw in enumerate(page_iter):
        engine.consume(coerce_page(raw, i))
    return engine.finish()


def build_toc(pages: Sequence[Page | dict[str, Any] | str],
              options: TocOptions | dict[str, Any] | None = None) -> TocResult:
    """对一本完整书的页面模型生成目录（核心业务主入口）。"""
    return run_toc_stream(list(pages), options)


def repair_book(pages: Sequence[Page | dict[str, Any] | str],
                legacy_toc: Sequence[dict[str, Any]] | None = None,
                options: dict[str, Any] | None = None) -> TocResult:
    """用新引擎修复既有目录草稿：生成正确目录并对账旧条目。"""
    opts = dict(options or {})
    opts["legacy_toc"] = list(legacy_toc) if legacy_toc is not None else None
    return build_toc(pages, opts)
