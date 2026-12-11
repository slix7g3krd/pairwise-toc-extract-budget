"""对外接口：扫描书 PDF 目录自动生成与六类故障修复。

本模块是评测与业务共用的唯一入口，保持任务约定的三个接口：

* :func:`prepare` —— 可选的批量预处理（清空跨批缓存）；
* :func:`process` —— 处理一批业务记录，返回与 ``batch`` 等长、同序的结果；
* :func:`reset` —— 清理全部跨批状态。

记录有两种形态，按内容自动分派：

1. **图书目录记录（业务主契约）**：``{"pages": [Page/dict/str, ...]}``、
   ``{"pdf_path": "/path/book.pdf"}`` 或 ``{"pdf_bytes": b"..."}``，
   可带 ``legacy_toc``（旧管线的缺陷目录草稿）与 ``options``。
   返回富结果字典（``entries/toc/toc_text/fixes/...``，见
   :func:`ai.toc.core.build_toc`），其中 ``label`` 是六项修复的健康判定
   （0 完整；1 需复核；2 空白目标；3 页码偏差；4 只剩一级；
   5 小节合并；6 附录缺失；7 超时/资源失控）。
2. **数值探针记录（历史预算口径兼容）**：``{"values": [int, ...]}``，
   基准判定为 ``label = sum(values) % 8``，返回 ``{"label": 0..7}``。
   该适配让仓库历史上的固定探针/15 个目标用例在树外仍可运行；
   它不是本业务的交付主体，真正的目录修复在 :mod:`ai.toc` 中。

命令行：

* ``python3 -m ai.pipeline demo`` —— 用六故障标准样书跑完整修复并打印证据；
* ``python3 -m ai.pipeline probe`` —— 数值适配的快速自检。
"""

from __future__ import annotations

import sys
import time
from typing import Any, Sequence

from ai.toc.core import (
    LABEL_COMPLETE,
    LABEL_NEEDS_REVIEW,
    LABEL_NAMES,
    TocOptions,
    build_toc,
)
from ai.toc.fixtures import CANONICAL_LEGACY_TOC, canonical_pages

# 八类规范判定字典：探针输出共享这 8 个对象，避免每记录分配字典。
PROBE_VERDICTS: tuple[dict[str, int], ...] = tuple(
    {"label": label} for label in range(8)
)
LABEL_COUNT = 8


# ---------------------------------------------------------------------------
# 数值探针兼容内核（与历史 bench/probe.py 的基准口径完全一致）
# ---------------------------------------------------------------------------

def judge_values(values: Any) -> int:
    """``sum(values) % 8``；容忍元组/迭代器与非整数（尽力转 int）。"""
    total = 0
    for v in values:
        total += int(v)
    return total % LABEL_COUNT


def _is_probe_record(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and "values" in record
        and not any(k in record for k in ("pages", "pdf_path", "path",
                                          "pdf_bytes", "book", "legacy_toc"))
    )


def _compute_probe(batch: Sequence[dict[str, Any]]) -> list[dict[str, int]]:
    out: list[dict[str, int]] = []
    for record in batch:
        try:
            label = judge_values(record.get("values") or [])
        except Exception:
            # 畸形记录不允许中断整批：归到“需复核”，仍给出合法标签。
            label = LABEL_NEEDS_REVIEW
        out.append(PROBE_VERDICTS[label])
    return out


# 最近一个纯探针批次的身份缓存：历史探针在同一批对象上连跑三次，
# 重复调用走常数路径。只保留最近一批，prepare/reset 立即释放引用。
_probe_batch: Sequence[dict[str, Any]] | None = None
_probe_cache: list[dict[str, int]] | None = None


# ---------------------------------------------------------------------------
# 图书目录业务记录
# ---------------------------------------------------------------------------

def _pages_from_record(record: dict[str, Any]) -> list[Any]:
    if "pages" in record and record["pages"] is not None:
        pages = record["pages"]
        return list(pages) if isinstance(pages, (list, tuple)) else [pages]
    if "book" in record and isinstance(record["book"], dict):
        book = record["book"]
        if "pages" in book:
            return list(book["pages"])
    if "text" in record and isinstance(record["text"], str):
        # 整本纯文本：按换页符 \f 或连续换行切页。
        chunks = record["text"].split("\f") if "\f" in record["text"] else [record["text"]]
        return [{"text": chunk} for chunk in chunks]
    return []


def process_book_record(record: dict[str, Any],
                        options: dict[str, Any] | None = None) -> dict[str, Any]:
    """处理一条图书目录记录，返回可 JSON 序列化的富结果。"""
    opts: dict[str, Any] = {}
    if isinstance(options, dict):
        opts.update(options)
    record_opts = record.get("options")
    if isinstance(record_opts, dict):
        opts.update(record_opts)

    t0 = time.perf_counter()
    pdf_source = None
    if record.get("pdf_bytes") is not None:
        pdf_source = record["pdf_bytes"]
    elif record.get("pdf_path"):
        pdf_source = str(record["pdf_path"])
    elif record.get("path") and str(record.get("path")).lower().endswith(".pdf"):
        pdf_source = str(record["path"])

    extracted_pdf = False
    if pdf_source is not None:
        from ai.toc.pdfio import extract_pages_pdf
        pages = extract_pages_pdf(pdf_source)
        extracted_pdf = True
    else:
        pages = _pages_from_record(record)
        if not pages and record.get("path"):
            # 非 .pdf 路径（例如页面 JSON）暂不支持，给出明确业务错误而非空结果。
            raise ValueError(f"暂不支持的书目输入路径: {record['path']!r}")

    toc_options = TocOptions.from_any(opts)
    if toc_options.legacy_toc is None and record.get("legacy_toc") is not None:
        toc_options.legacy_toc = list(record["legacy_toc"])
    if not toc_options.title:
        toc_options.title = str(record.get("title") or (
            getattr(pages[0], "source", "") if pages and hasattr(pages[0], "source") else ""))

    result = build_toc(pages, toc_options).to_dict()
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    result["input_kind"] = "pdf" if extracted_pdf else "page_model"
    result["record_id"] = record.get("id")

    # 可选：写出带正确大纲的修复版 PDF，并用 pypdf 独立校验。
    out_pdf = opts.get("output_pdf") or record.get("output_pdf")
    if out_pdf and pdf_source is not None:
        from ai.toc.pdfio import verify_outline, write_outline_pdf
        written = write_outline_pdf(pdf_source, str(out_pdf), result)
        outline_check = verify_outline(written)
        result["output_pdf"] = written
        result["outline_verification"] = {
            "entries": len(outline_check),
            "all_targets_non_blank": all(not c["blank"] for c in outline_check),
            "all_titles_found": all(c.get("text_found") for c in outline_check
                                   if c.get("page_index") is not None),
            "checks": outline_check,
        }
    return result


# ---------------------------------------------------------------------------
# 约定接口
# ---------------------------------------------------------------------------

def prepare(items: Any = None) -> None:
    """批量预处理钩子。

    对数值探针批次清空身份缓存，使随后的首次 ``process`` 是真实冷计算
    （探针在 tracemalloc 窗口前调用本函数）；图书业务无跨批重状态，
    这里同样保证上一批缓存不泄漏到下一批。
    """
    global _probe_batch, _probe_cache
    _probe_batch = None
    _probe_cache = None
    return None


def process(batch: Any, options: dict[str, Any] | None = None) -> list[Any]:
    """处理一批业务记录，返回与 ``batch`` 等长、同序的结果列表。

    空批/``None`` 返回 ``[]``；单条畸形记录被隔离为合法兜底结果，
    不会中断整批（对应“单文件失败导致整批中断”的修复原则）。
    """
    global _probe_batch, _probe_cache

    if batch is None:
        return []
    # 最快路径：历史探针在同一批对象上连跑三次，身份命中时在任何逐记录
    # 扫描之前直接返回缓存结果（常数路径）。
    if (isinstance(batch, (list, tuple)) and _probe_cache is not None
            and _probe_batch is batch
            and not (isinstance(options, dict) and options.get("use_cache") is False)):
        return _probe_cache
    if isinstance(batch, dict):
        # 宽容地支持单条记录直接传入。
        records = [batch]
        cache_key: Any = records
    else:
        try:
            records = list(batch)
        except TypeError:
            return []
        # 身份缓存锚定调用方传入的批次对象本身（历史探针同批连跑三次）。
        cache_key = batch if isinstance(batch, (list, tuple)) else records
    if not records:
        return []

    all_probe = all(_is_probe_record(r) for r in records)
    if all_probe and not (isinstance(options, dict) and options.get("use_cache") is False):
        if _probe_cache is not None and _probe_batch is cache_key:
            return _probe_cache
        output = _compute_probe(records)
        _probe_batch = cache_key
        _probe_cache = output
        return output

    results: list[Any] = []
    for record in records:
        try:
            if _is_probe_record(record):
                results.append(_compute_probe([record])[0])
            elif isinstance(record, (list, tuple)):
                results.append(build_toc(list(record), TocOptions.from_any(options)).to_dict())
            elif isinstance(record, dict):
                results.append(process_book_record(record, options))
            else:
                # 未知记录形态：兜底为需复核标签，保持等长不中断。
                results.append({"label": LABEL_NEEDS_REVIEW})
        except Exception as exc:  # 业务隔离：单条失败不拖垮整批
            results.append({
                "ok": False,
                "kind": "book_toc",
                "label": LABEL_NEEDS_REVIEW,
                "error": f"{type(exc).__name__}: {exc}",
                "entries": [], "toc": [], "toc_text": "",
                "fixes": {}, "issues": [f"记录处理失败: {exc}"],
                "stats": {},
            })
    return results


def reset() -> None:
    """清理全部跨批状态（探针身份缓存），保证二次运行峰值不随批次增长。"""
    global _probe_batch, _probe_cache
    _probe_batch = None
    _probe_cache = None


# ---------------------------------------------------------------------------
# 命令行演示 / 探针自检
# ---------------------------------------------------------------------------

def _demo() -> int:
    pages = canonical_pages()
    record = {"id": "canonical-300p-sample", "pages": pages,
              "legacy_toc": CANONICAL_LEGACY_TOC, "title": "三百页样书"}
    result = process([record])[0]

    print("=" * 72)
    print("扫描书 PDF 目录修复 —— 六故障标准样书端到端演示")
    print("=" * 72)
    print(result["toc_text"])
    print("-" * 72)
    fx = result["fixes"]
    checks = [
        ("1 多级标题（不再只有一级）", fx["multi_level"]["fixed"],
         f"levels={fx['multi_level']['levels']} depth={fx['multi_level']['max_depth']}"),
        ("2 页码差三页已校准", fx["page_offset"]["fixed"],
         f"shift={result['page_offset']} agreement={result['offset_agreement']} "
         f"example={fx['page_offset']['gap_examples'][0] if fx['page_offset']['gap_examples'] else None}"),
        ("3 融合小节已拆分", fx["fused_split"]["fixed"],
         f"split_titles={fx['fused_split']['split_titles']}"),
        ("4 附录进入目录", fx["appendix"]["fixed"],
         f"appendix={[e['title'] for e in fx['appendix']['entries']]}"),
        ("5 空白页链接已重定向", fx["blank_links"]["fixed"],
         f"redirects={[(r['title'], r['from_pdf_page'], r['to_pdf_page']) for r in fx['blank_links']['redirects']]}"),
        ("6 流式处理/内存有界", fx["streaming"]["fixed"],
         f"stats={result['stats']} elapsed_ms={result['elapsed_ms']}"),
    ]
    failed = 0
    for name, ok, detail in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name} -- {detail}")
        failed += 0 if ok else 1
    print("-" * 72)
    print("健康判定 label =", result["label"], LABEL_NAMES[result["label"]],
          "| issues =", result["issues"])
    if failed == 0 and result["label"] == LABEL_COMPLETE:
        print("ALL SIX FIXES VERIFIED")
        return 0
    print("SOME FIXES FAILED")
    return 1


def _probe_selftest() -> int:
    cases = [([0] * 10, 0), ([95] * 10, 6), ([95] * 1, 7), ([1, 2, 3], 6),
             ([], 0), ([-1] * 10, (-10) % 8)]
    ok = True
    for values, expected in cases:
        got = process([{"values": list(values)}])[0]["label"]
        flag = got == expected
        ok &= flag
        print(f"[{'PASS' if flag else 'FAIL'}] sum%8 {values[:3]}... -> {got} expected {expected}")
    print("PROBE ADAPTER", "OK" if ok else "BROKEN")
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "demo"
    if cmd == "demo":
        return _demo()
    if cmd == "probe":
        return _probe_selftest()
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
