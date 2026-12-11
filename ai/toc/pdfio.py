"""真实 PDF 适配层：页面提取、 corrected PDF 大纲写出、独立校验与样书生成。

核心目录逻辑在 :mod:`ai.toc.core`（纯标准库）；本模块只在调用时才导入
PyMuPDF / pypdf / reportlab，因此没有这些库时核心与测试仍可运行。

约定：
- 提取出的 :class:`~ai.toc.core.Page` 携带文本行及字号/加粗/坐标信号，
  扫描件若只有整页图像而无 OCR 文本层，应在上游 OCR 后再进入核心；
- 写出的修复版 PDF 保留全部原页面，只写入 PDF 大纲（书签），
  书签目标使用引擎确认过的 1 基物理页，杜绝空白页跳转；
- :func:`verify_outline` 用 pypdf 独立解析大纲目标并检查目标页内容，
  与生成逻辑使用不同库，形成交叉验证。
"""

from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence

from .core import Line, Page, TocResult


# ---------------------------------------------------------------------------
# PDF -> 页面模型
# ---------------------------------------------------------------------------

def extract_pages_pdf(source: str | os.PathLike[str] | bytes) -> list[Page]:
    """用 PyMuPDF 提取 PDF 每页的文本行与排版信号（不渲染图像，内存有界）。"""
    try:
        import pymupdf  # type: ignore
    except ImportError:  # pragma: no cover
        import fitz as pymupdf  # type: ignore

    if isinstance(source, (bytes, bytearray)):
        doc = pymupdf.open(stream=bytes(source), filetype="pdf")
        origin = "<bytes>"
    else:
        path = os.fspath(source)
        doc = pymupdf.open(path)
        origin = path
    pages: list[Page] = []
    try:
        for i in range(len(doc)):
            page = doc[i]
            lines: list[Line] = []
            data = page.get_text("dict") or {}
            for block in data.get("blocks", []):
                if block.get("type") != 0:  # 0 = 文本块；图像块跳过
                    continue
                for line in block.get("lines", []):
                    spans = line.get("spans", []) or []
                    text = "".join(str(s.get("text", "")) for s in spans)
                    if not text.strip():
                        continue
                    size = max((float(s.get("size", 0.0) or 0.0) for s in spans), default=11.0)
                    bold = any(
                        "Bold" in str(s.get("font", "")) or (int(s.get("flags", 0)) & 16)
                        for s in spans
                    )
                    xs = [float(s["bbox"][0]) for s in spans if "bbox" in s]
                    ys = [float(s["bbox"][1]) for s in spans if "bbox" in s]
                    fonts = {str(s.get("font", "")) for s in spans}
                    lines.append(Line(
                        text=text,
                        size=round(size, 2),
                        bold=bold,
                        x=min(xs, default=0.0),
                        y=min(ys, default=0.0),
                        font="|".join(sorted(f for f in fonts if f)),
                    ))
            has_image = bool(page.get_images(full=True))
            pages.append(Page(
                index=i, lines=lines,
                width=float(page.rect.width), height=float(page.rect.height),
                has_image=has_image, source=origin,
            ))
    finally:
        doc.close()
    return pages


# ---------------------------------------------------------------------------
# 写出带正确大纲的修复版 PDF
# ---------------------------------------------------------------------------

def write_outline_pdf(source: str | os.PathLike[str] | bytes,
                      out_path: str | os.PathLike[str],
                      result: TocResult | dict[str, Any]) -> str:
    """把引擎目录写成 PDF 大纲（书签），目标页全部来自引擎的物理页结论。

    返回输出路径。书签层级直接使用条目 level（1..3），页码使用
    ``pdf_page``（1 基物理页，已通过空白页/标题存在性校验）。
    """
    try:
        import pymupdf  # type: ignore
    except ImportError:  # pragma: no cover
        import fitz as pymupdf  # type: ignore

    entries = result["entries"] if isinstance(result, dict) else result.entries
    if isinstance(source, (bytes, bytearray)):
        doc = pymupdf.open(stream=bytes(source), filetype="pdf")
    else:
        doc = pymupdf.open(os.fspath(source))
    try:
        toc: list[list[Any]] = []
        prev_level = 0
        for e in entries:
            level = max(1, int(e["level"]))
            pdf_page = int(e["pdf_page"])
            if not (1 <= pdf_page <= len(doc)):
                continue
            # PyMuPDF 要求大纲层级不能逐行跳深超过 1；对异常输入做收敛，
            # 正常引擎产出的层级序列本身合法，不会触发该收敛。
            if prev_level > 0 and level > prev_level + 1:
                level = prev_level + 1
            toc.append([level, str(e["title"]), pdf_page])
            prev_level = level
        if toc and toc[0][0] != 1:
            toc[0][0] = 1
        doc.set_toc(toc)
        out = os.fspath(out_path)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        doc.save(out, garbage=3, deflate=True)
    finally:
        doc.close()
    return str(out_path)


# ---------------------------------------------------------------------------
# 用 pypdf 独立校验大纲目标（与生成库不同，交叉验证“点进去不是空白页”）
# ---------------------------------------------------------------------------

def verify_outline(pdf_path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """返回每条大纲的解析结果：目标页、是否空白、是否能在该页找到标题。"""
    from pypdf import PdfReader

    reader = PdfReader(os.fspath(pdf_path))
    total = len(reader.pages)
    checked: list[dict[str, Any]] = []

    def walk(items: Sequence[Any], level: int = 1) -> None:
        for item in items:
            if isinstance(item, list):
                walk(item, level + 1)
                continue
            title = str(getattr(item, "title", item))
            try:
                page_index = int(reader.get_destination_page_number(item))
            except Exception as exc:  # 命名目标等解析失败
                checked.append({"title": title, "page_index": None,
                                "blank": None, "text_found": False, "error": str(exc)})
                continue
            page = reader.pages[page_index]
            text = (page.extract_text() or "")
            compact = "".join(text.split())
            # 标题中的编号与前若干汉字足以在目标页文本中定位。
            probe = "".join(title.split())
            text_found = bool(probe) and (probe[:12] in compact or probe[-12:] in compact)
            try:
                image_count = len(page.images)
            except Exception:
                image_count = 0
            blank = not compact and image_count == 0
            checked.append({
                "title": title,
                "level": level,
                "page_index": page_index,
                "pdf_page": page_index + 1,
                "total_pages": total,
                "blank": blank,
                "text_found": text_found,
            })

    walk(reader.outline or [])
    return checked


# ---------------------------------------------------------------------------
# 用 reportlab 生成六故障标准样书 PDF（含真实空白页与可提取中文文本层）
# ---------------------------------------------------------------------------

def write_demo_book_pdf(out_path: str | os.PathLike[str],
                        *, scale_pages: int = 0) -> str:
    """生成自测用样书 PDF。

    ``scale_pages=0`` 时生成与 :mod:`ai.toc.fixtures` 同构的 24 页六故障
    样书；``scale_pages=N`` 时生成 N 页规模性能样书。需要 reportlab。
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    font_name = "STSong-Light"
    try:
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))
    except Exception:
        font_name = "Helvetica"

    out = os.fspath(out_path)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(out, pagesize=A4)
    width, height = A4

    def draw_line(text: str, y_from_top: float, size: float, bold: bool = False,
                  x: float = 60.0) -> None:
        # reportlab 坐标自底向上；y_from_top 是核心模型使用的顶原点坐标。
        c.setFont(font_name, size)
        c.drawString(x, height - y_from_top - size * 0.8, text)

    def footer(printed: int) -> None:
        c.setFont(font_name, 9)
        c.drawCentredString(width / 2.0, 40.0, str(printed))

    def end_page(last: bool = False) -> None:
        if not last:
            c.showPage()

    if scale_pages > 0:
        n = scale_pages
        # p0 封面
        draw_line("规模样书", 300, 28)
        end_page()
        for i in range(1, n):
            if i % 10 == 0 and i + 5 < n:
                ch = i // 10
                draw_line(f"第{ch}章 规模章节", 110, 22)
                draw_line(f"{ch}.1 功能概述", 150, 15)
                draw_line(f"{ch}.1.1 关键要点", 185, 12.5)
                draw_line(f"{ch}.2 实现细节", 220, 15)
            for k in range(4):
                draw_line(f"第 {i + 1} 页正文段落 {k}，用于规模与内存验证。",
                          300 + k * 24, 10.5)
            footer(max(1, i - 2))
            end_page(last=(i == n - 1))
        c.save()
        return out

    # ---- 24 页六故障标准样书（与 fixtures._SPEC 对齐）----
    # p0 封面
    draw_line("扫描书目录自动生成修复样书", 300, 30)
    draw_line("一本三百页书的目录流水线", 360, 14)
    end_page()
    # p1 版权
    draw_line("版权所有 侵权必究", 120, 10.5)
    draw_line("2026 年第一版", 145, 10.5)
    draw_line("ISBN 000-0-0000-0000-0", 170, 10.5)
    end_page()
    # p2 前言
    draw_line("前言", 110, 18)
    draw_line("本书介绍扫描书 PDF 的目录生成、页码校准、层级识别与链接校验。", 160, 10.5)
    draw_line("所有样例均可由 tests 与 scripts/selfcheck.py 独立复核。", 185, 10.5)
    end_page()
    # p3 第一章 / 印刷 1
    draw_line("第一章 扫描与目录概述", 110, 22)
    draw_line("本章说明扫描、OCR、版面分析到目录生成的完整链路。", 170, 10.5)
    draw_line("目录的每个条目都应同时具备层级、显示页码与可跳转目标。", 195, 10.5)
    footer(1)
    end_page()
    # p4 1.1 / 2
    draw_line("1.1 扫描流程", 110, 15)
    draw_line("扫描件按页生成图像，OCR 产出文本行与字号、坐标等版面信号。", 160, 10.5)
    draw_line("逐页处理可以把内存占用限制在与目录条目同阶。", 185, 10.5)
    footer(2)
    end_page()
    # p5 融合行 / 3
    draw_line("1.2 图像预处理  1.3 识别与分段", 110, 14)
    draw_line("预处理包括纠偏、去噪与二值化；分段依据编号、字号与缩进。", 160, 10.5)
    footer(3)
    end_page()
    # p6 1.4 + 1.4.1 / 4
    draw_line("1.4 页码校准", 110, 15)
    draw_line("1.4.1 锚点匹配", 150, 12.5)
    draw_line("用页脚印刷页码与 PDF 物理页建立锚点，估计前衬偏移。", 190, 10.5)
    footer(4)
    end_page()
    # p7 第二章 / 5
    draw_line("第二章 页码与跳转", 110, 22)
    draw_line("目录显示的是书内印刷页码，PDF 书签跳转使用物理页。", 170, 10.5)
    footer(5)
    end_page()
    # p8 2.1 / 6
    draw_line("2.1 物理页与印刷页", 110, 15)
    draw_line("封面、版权、前言占用若干 PDF 页但不编正文页码。", 160, 10.5)
    footer(6)
    end_page()
    # p9 2.2 / 7
    draw_line("2.2 空白页检测", 110, 15)
    draw_line("没有文本行且没有图像的页面视为空白扫描隔页。", 160, 10.5)
    footer(7)
    end_page()
    # p10 完全空白隔页：不画任何内容，直接翻页
    end_page()
    # p11 2.3 / 9
    draw_line("2.3 目录链接校验", 110, 15)
    draw_line("写出目录后逐条解析目标页，确认非空白且包含标题文本。", 160, 10.5)
    footer(9)
    end_page()
    # p12 2.4 / 10
    draw_line("2.4 书签与目标页", 110, 15)
    draw_line("PDF 大纲使用 1 基物理页作为目标，目录文本使用印刷页码。", 160, 10.5)
    footer(10)
    end_page()
    # p13 附录 A / 11
    draw_line("附录 A 术语表", 110, 22)
    draw_line("附录与章同级，应作为一级条目进入目录和 PDF 大纲。", 170, 10.5)
    footer(11)
    end_page()
    # p14 A.1 / 12
    draw_line("A.1 扫描术语", 110, 15)
    draw_line("OCR、版面分析、锚点、前衬差、目标解析等术语定义。", 160, 10.5)
    footer(12)
    end_page()
    # p15 A.2 / 13
    draw_line("A.2 页码约定", 110, 15)
    draw_line("印刷页码显示在目录上，物理页用于内部跳转。", 160, 10.5)
    footer(13)
    end_page()
    # p16..23 填充页 / 14..21
    for i in range(16, 24):
        printed = i + 1 - 3
        draw_line(f"这是第 {i + 1} 张物理页的正文内容，用于模拟三百页书中的普通页面。",
                  120, 10.5)
        draw_line("流式处理时本页的行模型在消费后即释放，不会累积进内存。", 145, 10.5)
        footer(printed)
        end_page(last=(i == 23))
    c.save()
    return out


def pdf_available() -> bool:
    for mod in ("pymupdf", "pypdf", "reportlab"):
        try:
            __import__(mod)
        except ImportError:
            try:
                __import__("fitz")
            except ImportError:
                return False
    return True
