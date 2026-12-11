"""PDF 扫描书目录生成与修复领域包。

* :mod:`ai.toc.core`：纯标准库的标题识别、页码校准、切分、空白重定向、
  层级树与流式引擎；
* :mod:`ai.toc.pdfio`：基于 PyMuPDF/pypdf/reportlab 的真实 PDF
  提取、大纲写出与独立校验（第三方库按需导入）；
* :mod:`ai.toc.fixtures`：六故障标准样书与规模样书。
"""

from .core import (
    LABEL_COMPLETE,
    LABEL_MERGED,
    LABEL_MISSING,
    LABEL_NAMES,
    LABEL_NO_TOC,
    LABEL_PAGE_OFFSET,
    LABEL_LEVEL_ERROR,
    LABEL_NEEDS_REVIEW,
    LABEL_TIMEOUT,
    Heading,
    Line,
    Page,
    TocEngine,
    TocOptions,
    TocResult,
    build_toc,
    build_tree,
    calibrate_offset,
    coerce_page,
    detect_page_headings,
    health_label,
    markers_in,
    reconcile_legacy_toc,
    render_toc_text,
    repair_book,
    resolve_destinations,
    run_toc_stream,
    split_fused_line,
    split_fused_title,
)

__all__ = [
    "LABEL_COMPLETE", "LABEL_NEEDS_REVIEW", "LABEL_MISSING",
    "LABEL_PAGE_OFFSET", "LABEL_LEVEL_ERROR", "LABEL_MERGED",
    "LABEL_NO_TOC", "LABEL_TIMEOUT", "LABEL_NAMES",
    "Line", "Page", "Heading", "TocOptions", "TocResult", "TocEngine",
    "build_toc", "run_toc_stream", "repair_book", "build_tree",
    "calibrate_offset", "coerce_page", "detect_page_headings",
    "resolve_destinations", "reconcile_legacy_toc",
    "render_toc_text", "markers_in", "split_fused_line", "split_fused_title",
    "health_label",
]
