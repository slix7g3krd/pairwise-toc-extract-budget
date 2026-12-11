"""可独立核算的样书夹具：把题面六个故障压缩进一本 24 页的“扫描书”。

页面行模型模拟 OCR/版面分析产物（带字号、加粗、坐标）。页码口径严格：

* 物理页索引 ``index`` 为 0 基（PDF 阅读器页码 = index + 1）；
* 前 3 页（封面/版权/前言）没有阿拉伯页码，第一章印刷页 1 位于
  物理索引 3（PDF 第 4 页），故前衬差 ``shift = 4 - 1 = 3``，
  即题面的“目录页码和正文页码差了三页”；
* 物理索引 10 是一张完全空白的扫描隔页（无文本、无图像），
  旧目录把 ``2.3 目录链接校验`` 指到 PDF 第 11 页（索引 10）→ 空白页；
  该标题实际在索引 11（PDF 第 12 页，页脚印刷 9）。

页脚印刷号在含页脚的页面上按 ``printed = index + 1 - 3`` 标注；
空白页没有页脚。
"""

from __future__ import annotations

from .core import Line, Page

CANONICAL_SHIFT = 3
BLANK_PAGE_INDEX = 10
CHAPTER1_INDEX = 3
SECTION_23_INDEX = 11
APPENDIX_INDEX = 13

# (index, [(text, size, bold, y, ...)], footer_printed or None)
# y 为 PDF 顶原点坐标（A4 高 842）；页脚 y≈800。
_SPEC: list[tuple[int, list[tuple[str, float, bool, float]], int | None]] = [
    # 0 封面：大书名，无编号（不应进入目录）
    (0, [("扫描书目录自动生成修复样书", 30.0, True, 300.0),
         ("一本三百页书的目录流水线", 14.0, False, 360.0)], None),
    # 1 版权页
    (1, [("版权所有 侵权必究", 10.5, False, 120.0),
         ("2026 年第一版", 10.5, False, 145.0),
         ("ISBN 000-0-0000-0000-0", 10.5, False, 170.0)], None),
    # 2 前言（前置部分，默认不进正文目录）
    (2, [("前言", 18.0, True, 110.0),
         ("本书介绍扫描书 PDF 的目录生成、页码校准、层级识别与链接校验。", 10.5, False, 160.0),
         ("所有样例均可由 tests 与 scripts/selfcheck.py 独立复核。", 10.5, False, 185.0)], None),
    # 3 第一章（印刷 1）
    (3, [("第一章 扫描与目录概述", 22.0, True, 110.0),
         ("本章说明扫描、OCR、版面分析到目录生成的完整链路。", 10.5, False, 170.0),
         ("目录的每个条目都应同时具备层级、显示页码与可跳转目标。", 10.5, False, 195.0)], 1),
    # 4 1.1（印刷 2）
    (4, [("1.1 扫描流程", 15.0, True, 110.0),
         ("扫描件按页生成图像，OCR 产出文本行与字号、坐标等版面信号。", 10.5, False, 160.0),
         ("逐页处理可以把内存占用限制在与目录条目同阶。", 10.5, False, 185.0)], 2),
    # 5 融合行：两个小节被 OCR 拼在同一行（印刷 3）
    (5, [("1.2 图像预处理  1.3 识别与分段", 14.0, True, 110.0),
         ("预处理包括纠偏、去噪与二值化；分段依据编号、字号与缩进。", 10.5, False, 160.0)], 3),
    # 6 1.4 + 三级 1.4.1（印刷 4）
    (6, [("1.4 页码校准", 15.0, True, 110.0),
         ("1.4.1 锚点匹配", 12.5, True, 150.0),
         ("用页脚印刷页码与 PDF 物理页建立锚点，估计前衬偏移。", 10.5, False, 190.0)], 4),
    # 7 第二章（印刷 5）
    (7, [("第二章 页码与跳转", 22.0, True, 110.0),
         ("目录显示的是书内印刷页码，PDF 书签跳转使用物理页。", 10.5, False, 170.0)], 5),
    # 8 2.1（印刷 6）
    (8, [("2.1 物理页与印刷页", 15.0, True, 110.0),
         ("封面、版权、前言占用若干 PDF 页但不编正文页码。", 10.5, False, 160.0)], 6),
    # 9 2.2（印刷 7）
    (9, [("2.2 空白页检测", 15.0, True, 110.0),
         ("没有文本行且没有图像的页面视为空白扫描隔页。", 10.5, False, 160.0)], 7),
    # 10 完全空白隔页（旧目录 2.3 误指向这里）
    (10, [], None),
    # 11 2.3 实际所在页（印刷 9；空白隔页不占正文 folio 序列时为 9，
    # 本夹具按“每张物理页差恒为 3”的计数口径标注为 9）
    (11, [("2.3 目录链接校验", 15.0, True, 110.0),
          ("写出目录后逐条解析目标页，确认非空白且包含标题文本。", 10.5, False, 160.0)], 9),
    # 12 2.4（印刷 10）
    (12, [("2.4 书签与目标页", 15.0, True, 110.0),
          ("PDF 大纲使用 1 基物理页作为目标，目录文本使用印刷页码。", 10.5, False, 160.0)], 10),
    # 13 附录 A（印刷 11）——旧管线完全漏掉附录
    (13, [("附录 A 术语表", 22.0, True, 110.0),
          ("附录与章同级，应作为一级条目进入目录和 PDF 大纲。", 10.5, False, 170.0)], 11),
    # 14 A.1（印刷 12）
    (14, [("A.1 扫描术语", 15.0, True, 110.0),
          ("OCR、版面分析、锚点、前衬差、目标解析等术语定义。", 10.5, False, 160.0)], 12),
    # 15 A.2（印刷 13）
    (15, [("A.2 页码约定", 15.0, True, 110.0),
          ("印刷页码显示在目录上，物理页用于内部跳转。", 10.5, False, 160.0)], 13),
]

# 16..23：无标题的正文填充页，页脚印刷 14..21，凑成二十四页。
for _i in range(16, 24):
    _printed = _i + 1 - CANONICAL_SHIFT  # 16->14 ... 23->20
    _SPEC.append((_i, [
        (f"这是第 {_i + 1} 张物理页的正文内容，用于模拟三百页书中的普通页面。", 10.5, False, 120.0),
        ("流式处理时本页的行模型在消费后即释放，不会累积进内存。", 10.5, False, 145.0),
    ], _printed))


def canonical_pages() -> list[Page]:
    """构建六故障齐全的标准样书页面模型（每次调用返回新对象）。"""
    pages: list[Page] = []
    for index, rows, footer in _SPEC:
        lines = [Line(text=text, size=size, bold=bold, y=y, x=60.0)
                 for text, size, bold, y in rows]
        if footer is not None:
            lines.append(Line(text=str(footer), size=9.0, bold=False,
                             x=300.0, y=800.0, font="footer"))
        pages.append(Page(index=index, lines=lines, width=595.0, height=842.0,
                          source="canonical-sample-book"))
    return pages


# 旧管线实际产出的有缺陷目录草稿——逐条对应用户报告的六个现象。
CANONICAL_LEGACY_TOC: list[dict] = [
    # 只有一级标题；且把 PDF 1 基物理页（4）当成目录页码，
    # 正文第一章页脚是 1，差 3 页。
    {"title": "第一章 扫描与目录概述", "page": 4, "level": 1},
    # 第二章同样页码差 3（PDF 第 8 页 vs 印刷 5）。
    {"title": "第二章 页码与跳转", "page": 8, "level": 1},
    # 同一章的 1.2 与 1.3 两个小节被 OCR 融合成一条。
    {"title": "1.2 图像预处理  1.3 识别与分段", "page": 6, "level": 2},
    # 2.3 指向 PDF 第 11 页 = 物理索引 10 = 空白隔页。
    {"title": "2.3 目录链接校验", "page": 11, "level": 2},
    # 注意：旧草稿里没有任何 1.1 / 1.4 / 1.4.1 / 2.1 / 2.2 / 2.4，
    # 也完全没有“附录 A / A.1 / A.2”。
]

# 修复后应当出现的关键条目（标题 -> 期望 0 基物理页）。
CANONICAL_EXPECTED_ENTRIES: dict[str, int] = {
    "第一章 扫描与目录概述": 3,
    "1.1 扫描流程": 4,
    "1.2 图像预处理": 5,
    "1.3 识别与分段": 5,
    "1.4 页码校准": 6,
    "1.4.1 锚点匹配": 6,
    "第二章 页码与跳转": 7,
    "2.1 物理页与印刷页": 8,
    "2.2 空白页检测": 9,
    "2.3 目录链接校验": 11,
    "2.4 书签与目标页": 12,
    "附录 A 术语表": 13,
    "A.1 扫描术语": 14,
    "A.2 页码约定": 15,
}


def scale_pages(n_pages: int = 300, seed: int = 7):
    """生成 ``n_pages`` 页的惰性样书（生成器），用于性能/内存规模验证。

    每 10 页一个章 + 两个小节 + 一个三级小节，其余为正文行；
    页面由生成器逐页产出，引擎消费后即可释放。
    """
    import random
    rnd = random.Random(seed)

    def gen():
        yield Page(index=0, lines=[Line(text="规模样书封面", size=28, bold=True, y=300)])
        for i in range(1, n_pages):
            lines: list[Line] = []
            if i % 10 == 0 and i + 5 < n_pages:
                ch = i // 10
                lines.append(Line(text=f"第{ch}章 规模章节", size=22, bold=True, y=110))
                lines.append(Line(text=f"{ch}.1 功能概述", size=15, bold=True, y=150))
                lines.append(Line(text=f"{ch}.1.1 关键要点", size=12.5, bold=True, y=185))
                lines.append(Line(text=f"{ch}.2 实现细节", size=15, bold=True, y=220))
            for k in range(4):
                lines.append(Line(
                    text=f"第 {i + 1} 页正文段落 {k}：" + ("内容" * rnd.randint(8, 20)),
                    size=10.5, y=300 + k * 24))
            lines.append(Line(text=str(max(1, i - 2)), size=9, y=800))
            yield Page(index=i, lines=lines, height=842)

    return gen()
