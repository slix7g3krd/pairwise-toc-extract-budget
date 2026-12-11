#!/usr/bin/env python3
"""六类目录故障修复的端到端行为自检（不依赖 pytest）。

运行（仓库根目录）：
    python3 scripts/selfcheck.py

它用手工构造、可独立核算的标准样书（ai/toc/fixtures.py，以及用
reportlab 现场生成的真实中文 PDF）逐条验证：
  1. 多级标题层级（1/2/3 级与树嵌套）
  2. 目录页码与正文印刷页码的 3 页偏移校准
  3. 同一章两个被 OCR 融合的小节被拆成两条
  4. 附录（含 A.1 子条）进入目录
  5. 指向空白页的条目被内容锚定重定向到实际页面，PDF 书签全部非空白
  6. 300 页流式处理耗时与 tracemalloc 峰值有界、跨批不增长；
     200 页真实 PDF 全链路秒级完成

退出码 0 表示全部通过。
"""

from __future__ import annotations

import gc
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ai import pipeline  # noqa: E402
from ai.toc.core import LABEL_COMPLETE, TocOptions, build_toc, run_toc_stream  # noqa: E402
from ai.toc.fixtures import (  # noqa: E402
    BLANK_PAGE_INDEX,
    CANONICAL_LEGACY_TOC,
    CANONICAL_EXPECTED_ENTRIES,
    CANONICAL_SHIFT,
    canonical_pages,
    scale_pages,
)

failures: list[str] = []
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(f"{name} {detail}")


def main() -> int:
    pipeline.reset()
    result = build_toc(
        canonical_pages(), TocOptions(legacy_toc=CANONICAL_LEGACY_TOC)
    ).to_dict()
    by = {e["title"]: e for e in result["entries"]}
    fx = result["fixes"]

    print("== A. 标准样书六项修复 ==")
    check("A1 多级标题(1/2/3级)",
          fx["multi_level"]["fixed"] and result["stats"]["levels_present"] == [1, 2, 3],
          str(result["stats"]["levels_present"]))
    ch1 = by.get("第一章 扫描与目录概述", {})
    check("A1 三级嵌套 1.4.1 under 1.4 under 第一章",
          _nested(result, "第一章 扫描与目录概述", "1.4 页码校准", "1.4.1 锚点匹配"),
          "tree nesting broken")

    check("A2 页码偏移恰为 3",
          result["page_offset"] == CANONICAL_SHIFT and result["offset_agreement"] == 1.0,
          f"shift={result['page_offset']} agree={result['offset_agreement']}")
    check("A2 第一章目录显示印刷页 1 / PDF 物理页 4",
          ch1.get("printed_page") == 1 and ch1.get("pdf_page") == 4
          and ch1.get("page_index") == 3, str(ch1))
    gap = fx["page_offset"]["gap_examples"][0]
    check("A2 旧目录页码 4 与正文 1 差 3",
          gap["buggy_toc_page"] - gap["body_printed_page"] == 3, str(gap))
    check("A2 全部页脚锚点核对一致",
          all(c["ok"] for c in fx["page_offset"]["footer_checks"])
          and len(fx["page_offset"]["footer_checks"]) >= 10,
          f"checks={len(fx['page_offset']['footer_checks'])}")

    check("A3 融合行拆成 1.2 与 1.3 两条",
          "1.2 图像预处理" in by and "1.3 识别与分段" in by
          and by["1.2 图像预处理"]["page_index"] == 5
          and by["1.3 识别与分段"]["page_index"] == 5
          and fx["fused_split"]["residual_merged_titles"] == [],
          str(fx["fused_split"]))
    fused_rec = next(r for r in result["legacy_repair"]
                     if "fused_sections_merged" in r["issue"])
    check("A3 旧合并条目对账为两条", len(fused_rec["matched"]) == 2, str(fused_rec))

    check("A4 附录 A 为一级根条目",
          result["toc"][-1]["title"] == "附录 A 术语表"
          and result["toc"][-1]["level"] == 1,
          str([n["title"] for n in result["toc"]]))
    app_children = [c["title"] for c in result["toc"][-1]["children"]]
    check("A4 附录子条 A.1/A.2", app_children == ["A.1 扫描术语", "A.2 页码约定"],
          str(app_children))

    check("A5 空白页 10 被识别", BLANK_PAGE_INDEX in result["blank_pages"])
    check("A5 最终条目无空白目标",
          all(e["page_index"] != BLANK_PAGE_INDEX for e in result["entries"]))
    c23 = by.get("2.3 目录链接校验", {})
    check("A5 2.3 落到实际页索引 11(PDF 12)",
          c23.get("page_index") == 11 and c23.get("pdf_page") == 12, str(c23))
    redir = [r for r in fx["blank_links"]["redirects"] if r["title"] == "2.3 目录链接校验"]
    check("A5 旧空白链接产生 11->12 重定向证据",
          bool(redir) and redir[0]["from_pdf_page"] == 11 and redir[0]["to_pdf_page"] == 12,
          str(redir))

    check("A6 期望 14 条目及物理页全部一致",
          set(by) == set(CANONICAL_EXPECTED_ENTRIES)
          and all(by[t]["page_index"] == p for t, p in CANONICAL_EXPECTED_ENTRIES.items()),
          f"got={sorted(by)}")
    check("A 健康标签 label=0", result["label"] == LABEL_COMPLETE and result["issues"] == [],
          f"label={result['label']} issues={result['issues']}")

    print("\n== B. 对外接口与探针兼容 ==")
    outs = pipeline.process([{"values": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]}])
    check("B1 values->sum%8 适配", outs == [{"label": 7}], str(outs))
    check("B2 空批/None", pipeline.process([]) == [] and pipeline.process(None) == [])
    mixed = pipeline.process([{"values": [0] * 10}, {"pages": canonical_pages()}])
    check("B3 探针与图书记录混批等长分派",
          mixed[0] == {"label": 0} and mixed[1]["kind"] == "book_toc"
          and mixed[1]["label"] == 0)
    weird = pipeline.process([None, {}, {"values": [1, "x"]}, object()])
    check("B4 畸形记录隔离不中断", len(weird) == 4
          and all(isinstance(o, dict) and 0 <= o.get("label", -1) <= 7 for o in weird),
          str(weird))

    print("\n== C. 300 页流式性能与内存 ==")
    tracemalloc.start()
    t0 = time.perf_counter()
    big = run_toc_stream(scale_pages(300), TocOptions())
    dt = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    check("C1 300 页流式 < 5s", dt < 5.0, f"{dt*1000:.1f} ms")
    check("C2 tracemalloc 峰值 < 64MB", peak < 64 * 1024 * 1024, f"{peak/1024/1024:.2f} MB")
    check("C3 规模书 116 条目且 label=0", len(big.entries) == 116 and big.label == 0,
          f"entries={len(big.entries)} label={big.label}")
    pipeline.reset()
    gc.collect()
    tracemalloc.start()
    big2 = run_toc_stream(scale_pages(300, seed=2026), TocOptions())
    _, peak2 = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    check("C4 二次种子峰值比 <= 1.2", peak2 <= peak * 1.2 + 1024 * 1024,
          f"peak1={peak/1024/1024:.2f} peak2={peak2/1024/1024:.2f} ratio={peak2/peak:.2f}")

    print("\n== D. 真实 PDF 端到端（PyMuPDF + pypdf 交叉验证）==")
    try:
        import pymupdf  # noqa: F401
        import pypdf  # noqa: F401
        import reportlab  # noqa: F401
        from ai.toc.pdfio import (verify_outline, write_demo_book_pdf,
                                  write_outline_pdf)
        with tempfile.TemporaryDirectory(prefix="toc-selfcheck-") as td:
            td_path = Path(td)
            pdf = td_path / "sample.pdf"
            fixed = td_path / "sample.fixed.pdf"
            write_demo_book_pdf(pdf)
            rec = pipeline.process([{"pdf_path": str(pdf), "output_pdf": str(fixed)}])[0]
            check("D1 24 页真实 PDF 处理成功", rec["ok"] and rec["label"] == 0,
                  rec.get("error", ""))
            ov = rec.get("outline_verification", {})
            check("D2 14 条书签全部解析且非空白",
                  ov.get("entries") == 14 and ov.get("all_targets_non_blank") is True,
                  str({k: ov.get(k) for k in ("entries", "all_targets_non_blank")}))
            check("D3 书签标题全部在目标页文本中找到",
                  ov.get("all_titles_found") is True,
                  str([c for c in ov.get("checks", []) if not c.get("text_found")])[:300])
            checks = verify_outline(fixed)
            c23pdf = next(c for c in checks if c["title"] == "2.3 目录链接校验")
            check("D4 2.3 书签目标为 PDF 第 12 页（避开第 11 页空白）",
                  c23pdf["pdf_page"] == 12 and c23pdf["blank"] is False, str(c23pdf))

            scale_pdf = td_path / "scale200.pdf"
            scale_fixed = td_path / "scale200.fixed.pdf"
            write_demo_book_pdf(scale_pdf, scale_pages=200)
            t0 = time.perf_counter()
            srec = pipeline.process([{"pdf_path": str(scale_pdf),
                                      "output_pdf": str(scale_fixed)}])[0]
            sdt = time.perf_counter() - t0
            sov = srec.get("outline_verification", {})
            check("D5 200 页真实 PDF 全链路 < 30s（旧实现约 6 分钟）", sdt < 30.0,
                  f"{sdt:.2f}s")
            check("D6 200 页书签 >=60 且全部有效",
                  srec["ok"] and sov.get("entries", 0) >= 60
                  and sov.get("all_targets_non_blank") and sov.get("all_titles_found"),
                  f"entries={sov.get('entries')} err={srec.get('error')}")
    except ImportError as exc:
        print(f"[SKIP] D 真实 PDF 段：缺少可选依赖 {exc}（核心检查不受影响）")

    print("\n" + "=" * 72)
    print(f"自检 {checks_run} 项，失败 {len(failures)} 项")
    if failures:
        for f in failures:
            print("FAIL:", f)
        print("SELFCHECK FAILED")
        return 1
    print("ALL SIX FIXES VERIFIED (selfcheck OK)")
    return 0


def _nested(result: dict, root_title: str, parent_title: str, child_title: str) -> bool:
    root = next((n for n in result["toc"] if n["title"] == root_title), None)
    if root is None:
        return False
    parent = next((c for c in root.get("children", []) if c["title"] == parent_title), None)
    if parent is None:
        return False
    return any(c["title"] == child_title for c in parent.get("children", []))


if __name__ == "__main__":
    raise SystemExit(main())
