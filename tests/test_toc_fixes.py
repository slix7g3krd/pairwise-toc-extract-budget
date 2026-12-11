"""六类业务故障的行为测试：用可独立核算的标准样书验证修复语义。

运行（仓库根目录）：python3 -m pytest -q
"""

from __future__ import annotations

import gc
import time
import tracemalloc
from pathlib import Path

import pytest

from ai import pipeline
from ai.toc.core import (
    LABEL_COMPLETE,
    LABEL_MERGED,
    LABEL_NO_TOC,
    LABEL_PAGE_OFFSET,
    LABEL_LEVEL_ERROR,
    LABEL_MISSING,
    Page,
    Line,
    TocOptions,
    build_toc,
    calibrate_offset,
    detect_page_headings,
    health_label,
    markers_in,
    resolve_destinations,
    run_toc_stream,
    split_fused_line,
    split_fused_title,
)
from ai.toc.fixtures import (
    APPENDIX_INDEX,
    BLANK_PAGE_INDEX,
    CANONICAL_EXPECTED_ENTRIES,
    CANONICAL_LEGACY_TOC,
    CANONICAL_SHIFT,
    CHAPTER1_INDEX,
    SECTION_23_INDEX,
    canonical_pages,
    scale_pages,
)

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(autouse=True)
def _reset_pipeline():
    pipeline.reset()
    yield
    pipeline.reset()


def _canonical_result(**opts):
    options = {"legacy_toc": CANONICAL_LEGACY_TOC}
    options.update(opts)
    return build_toc(canonical_pages(), TocOptions.from_any(options)).to_dict()


def _by_title(result):
    return {e["title"]: e for e in result["entries"]}


# ---------------------------------------------------------------------------
# 接口约定
# ---------------------------------------------------------------------------

def test_api_surface():
    for name in ("prepare", "process", "reset"):
        assert callable(getattr(pipeline, name))
    pipeline.reset()
    pipeline.prepare(None)
    assert pipeline.process([]) == []
    assert pipeline.process(None) == []


def test_process_returns_equal_length_for_book_batch():
    batch = [{"id": "b1", "pages": canonical_pages(), "legacy_toc": CANONICAL_LEGACY_TOC},
             {"id": "b2", "pages": canonical_pages()}]
    outs = pipeline.process(batch)
    assert len(outs) == 2
    assert outs[0]["kind"] == "book_toc"
    assert outs[0]["ok"] is True
    assert len(outs[0]["entries"]) == len(CANONICAL_EXPECTED_ENTRIES)
    assert outs[1]["label"] == LABEL_COMPLETE


def test_input_pages_not_mutated():
    pages = canonical_pages()
    snapshot = [(p.index, [l.text for l in p.lines]) for p in pages]
    build_toc(pages)
    after = [(p.index, [l.text for l in p.lines]) for p in pages]
    assert after == snapshot


# ---------------------------------------------------------------------------
# 修复 1：多级标题（不再只有一级）
# ---------------------------------------------------------------------------

def test_multi_level_hierarchy_preserved():
    r = _canonical_result()
    assert r["fixes"]["multi_level"]["fixed"] is True
    assert r["stats"]["levels_present"] == [1, 2, 3]

    by = _by_title(r)
    assert by["第一章 扫描与目录概述"]["level"] == 1
    assert by["1.1 扫描流程"]["level"] == 2
    assert by["1.4.1 锚点匹配"]["level"] == 3

    # 树结构：1.4.1 嵌套在 1.4 下，1.4 嵌套在第一章下。
    root_ch1 = next(n for n in r["toc"] if n["title"] == "第一章 扫描与目录概述")
    sec_14 = next(c for c in root_ch1["children"] if c["title"] == "1.4 页码校准")
    assert [c["title"] for c in sec_14["children"]] == ["1.4.1 锚点匹配"]
    sec_titles = [c["title"] for c in root_ch1["children"]]
    assert "1.1 扫描流程" in sec_titles and "1.4 页码校准" in sec_titles


def test_style_based_levels_without_numbering():
    page = Page(index=3, height=842, lines=[
        Line(text="大标题", size=20, bold=True, y=100),
        Line(text="这是一段足够长的正文内容，用来估计正文字号。", size=10.5, y=200),
        Line(text="次级标题", size=14, bold=True, y=260),
        Line(text="三级小标题", size=11.5, bold=True, y=300),
    ])
    headings, _, _ = detect_page_headings(page, TocOptions())
    levels = {h.title: h.level for h in headings}
    assert levels["大标题"] == 1
    assert levels["次级标题"] == 2
    assert levels["三级小标题"] == 3


# ---------------------------------------------------------------------------
# 修复 2：目录页码与正文页码差三页
# ---------------------------------------------------------------------------

def test_page_offset_calibrated_to_three():
    r = _canonical_result()
    assert r["page_offset"] == CANONICAL_SHIFT == 3
    assert r["offset_agreement"] == 1.0
    assert r["fixes"]["page_offset"]["fixed"] is True

    by = _by_title(r)
    ch1 = by["第一章 扫描与目录概述"]
    # 正文页脚印刷号是 1；旧目录错误地把 PDF 1 基物理页 4 当页码 -> 差 3。
    assert ch1["printed_page"] == 1
    assert ch1["pdf_page"] == 4
    assert ch1["page_index"] == CHAPTER1_INDEX
    example = r["fixes"]["page_offset"]["gap_examples"][0]
    assert example["buggy_toc_page"] == 4
    assert example["body_printed_page"] == 1
    assert example["gap"] == 3

    # 每条带页脚的标题，印刷页码都与该页页脚一致。
    for check in r["fixes"]["page_offset"]["footer_checks"]:
        assert check["ok"] is True
    printed_map = {e["title"]: e["printed_page"] for e in r["entries"]}
    assert printed_map["第二章 页码与跳转"] == 5
    assert printed_map["附录 A 术语表"] == 11


def test_offset_override_and_calibration_math():
    shift, agree, method = calibrate_offset([(3, 1), (4, 2), (13, 11)])
    assert (shift, agree, method) == (3, 1.0, "footer_anchors")
    shift2, _, method2 = calibrate_offset([], override=5)
    assert shift2 == 5 and method2 == "option"
    r = _canonical_result(page_offset=7)
    assert r["page_offset"] == 7
    assert _by_title(r)["第一章 扫描与目录概述"]["printed_page"] == 4 - 7 == -3
    # 显式覆盖时校准检查仍视为通过（调用方对偏移负责）。
    assert r["fixes"]["page_offset"]["fixed"] is True


# ---------------------------------------------------------------------------
# 修复 3：同一章两个小节被合成一条
# ---------------------------------------------------------------------------

def test_fused_subsections_split_into_two_entries():
    parts = split_fused_line("1.2 图像预处理  1.3 识别与分段")
    titles = [t for t, _ in parts]
    assert titles == ["1.2 图像预处理", "1.3 识别与分段"]
    assert len(markers_in("1.2 图像预处理  1.3 识别与分段")) == 2
    assert split_fused_title("1.2 图像预处理 1.3 识别与分段") == [
        "1.2 图像预处理", "1.3 识别与分段"]

    r = _canonical_result()
    by = _by_title(r)
    assert "1.2 图像预处理" in by and "1.3 识别与分段" in by
    assert by["1.2 图像预处理"]["level"] == 2
    assert by["1.3 识别与分段"]["level"] == 2
    assert by["1.2 图像预处理"]["page_index"] == 5
    assert by["1.3 识别与分段"]["page_index"] == 5
    # 输出中不存在仍含两个编号的合并标题。
    assert r["fixes"]["fused_split"]["residual_merged_titles"] == []
    assert r["fixes"]["fused_split"]["fixed"] is True
    split_titles = r["fixes"]["fused_split"]["split_titles"]
    assert "1.2 图像预处理" in split_titles and "1.3 识别与分段" in split_titles

    # 旧草稿里的合并条在对账时被拆成两条匹配。
    fused_repair = next(rec for rec in r["legacy_repair"]
                        if "fused_sections_merged" in rec["issue"])
    assert len(fused_repair["matched"]) == 2
    assert {m["number"] for m in fused_repair["matched"]} == {"1.2", "1.3"}


def test_chinese_section_markers_recognized_per_chapter():
    # 不同章下重复的“第一节”是不同条目，不能按编号全局去重。
    pages = [
        Page(index=0, lines=[Line(text="第一章 甲章", size=22, bold=True, y=100),
                             Line(text="第一节 背景", size=15, bold=True, y=150),
                             Line(text="正文内容足够长用于估计字号。", size=10.5, y=200)],
             height=842),
        Page(index=1, lines=[Line(text="第二章 乙章", size=22, bold=True, y=100),
                             Line(text="第一节 现状", size=15, bold=True, y=150),
                             Line(text="正文内容足够长用于估计字号。", size=10.5, y=200)],
             height=842),
    ]
    r = build_toc(pages).to_dict()
    titles = [e["title"] for e in r["entries"]]
    assert titles.count("第一节 背景") == 1
    assert titles.count("第一节 现状") == 1
    assert {e["level"] for e in r["entries"]} >= {1, 2}


# ---------------------------------------------------------------------------
# 修复 4：附录进入目录
# ---------------------------------------------------------------------------

def test_appendix_included_as_top_level():
    r = _canonical_result()
    app = r["fixes"]["appendix"]
    assert app["fixed"] is True
    titles = [e["title"] for e in r["entries"]]
    assert "附录 A 术语表" in titles
    assert "A.1 扫描术语" in titles and "A.2 页码约定" in titles
    by = _by_title(r)
    assert by["附录 A 术语表"]["level"] == 1
    assert by["附录 A 术语表"]["kind"] == "appendix"
    assert by["附录 A 术语表"]["page_index"] == APPENDIX_INDEX
    assert by["A.1 扫描术语"]["level"] == 2
    # 附录在树根中与章同级，且位于第二章之后。
    root_titles = [n["title"] for n in r["toc"]]
    assert root_titles == ["第一章 扫描与目录概述", "第二章 页码与跳转", "附录 A 术语表"]
    app_node = r["toc"][2]
    assert [c["title"] for c in app_node["children"]] == ["A.1 扫描术语", "A.2 页码约定"]


def test_english_appendix_recognized():
    pages = [Page(index=0, lines=[
        Line(text="Appendix B Reference", size=22, bold=True, y=110),
        Line(text="B.1 Notation", size=15, bold=True, y=160),
        Line(text="some body text long enough", size=10.5, y=200),
    ])]
    r = build_toc(pages).to_dict()
    by_title = {e["title"]: e for e in r["entries"]}
    assert by_title["Appendix B Reference"]["kind"] == "appendix"
    assert by_title["Appendix B Reference"]["level"] == 1
    assert "B.1 Notation" in by_title


# ---------------------------------------------------------------------------
# 修复 5：条目点进去是空白页
# ---------------------------------------------------------------------------

def test_blank_page_detected():
    pages = canonical_pages()
    blank = pages[BLANK_PAGE_INDEX]
    assert blank.is_blank is True
    r = _canonical_result()
    assert BLANK_PAGE_INDEX in r["blank_pages"]
    # 最终目录没有任何条目落在空白页。
    assert all(e["page_index"] != BLANK_PAGE_INDEX for e in r["entries"])
    by = _by_title(r)
    assert by["2.3 目录链接校验"]["page_index"] == SECTION_23_INDEX == 11
    assert by["2.3 目录链接校验"]["pdf_page"] == 12


def test_legacy_blank_destination_redirected_by_content():
    r = _canonical_result()
    redirects = r["fixes"]["blank_links"]["redirects"]
    assert any(
        x["title"] == "2.3 目录链接校验"
        and x["from_page_index"] == BLANK_PAGE_INDEX
        and x["to_page_index"] == SECTION_23_INDEX
        and x["from_pdf_page"] == 11 and x["to_pdf_page"] == 12
        for x in redirects
    )
    rec = next(rec for rec in r["legacy_repair"]
               if rec["legacy_title"] == "2.3 目录链接校验")
    assert "blank_destination" in rec["issue"]
    assert rec["matched"][0]["page_index"] == 11


def test_resolve_destinations_redirects_synthetic_blank():
    from ai.toc.core import Heading, PageSig
    sigs = {
        10: PageSig(10, is_blank=True, footers=[], headings=[]),
        11: PageSig(11, is_blank=False, footers=[9],
                    headings=["2.3 目录链接校验"]),
    }
    e = Heading(id="x1", title="2.3 目录链接校验", number="2.3", kind="section",
                level=2, page_index=10)
    events = resolve_destinations([e], sigs)
    assert len(events) == 1
    assert events[0].from_page_index == 10 and events[0].to_page_index == 11
    assert e.page_index == 11


# ---------------------------------------------------------------------------
# 端到端：六项同时成立 + 健康标签
# ---------------------------------------------------------------------------

def test_canonical_run_all_six_fixes_and_label():
    r = _canonical_result()
    assert set(r["fixes"]) == {
        "multi_level", "page_offset", "fused_split", "appendix",
        "blank_links", "streaming",
    }
    assert all(v["fixed"] for v in r["fixes"].values())
    assert r["label"] == LABEL_COMPLETE
    assert r["issues"] == []
    # 期望的 14 个条目及其物理页全部与独立核算一致。
    by = _by_title(r)
    assert set(by) == set(CANONICAL_EXPECTED_ENTRIES)
    for title, page in CANONICAL_EXPECTED_ENTRIES.items():
        assert by[title]["page_index"] == page, title


def test_facade_book_record_via_process():
    out = pipeline.process([{"pages": canonical_pages(),
                             "legacy_toc": CANONICAL_LEGACY_TOC}])
    assert len(out) == 1
    r = out[0]
    assert r["label"] == LABEL_COMPLETE
    assert all(v["fixed"] for v in r["fixes"].values())
    assert "ALL" not in r  # 结果是数据字典，不是演示文案


def test_facade_demo_main_prints_verified(capsys):
    rc = pipeline.main(["demo"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "ALL SIX FIXES VERIFIED" in captured.out


def test_footerless_string_pages_remain_complete():
    # 没有页脚 folio 的纯文本页面：标题位置与内容锚定仍应给出完整结果，
    # 不能因为缺少页码锚点就把整本书判成需复核。
    record = {"pages": [
        "第一章 测试章\n1.1 小节甲",
        "1.2 小节乙\n附录 C 补遗",
    ]}
    r = pipeline.process([record])[0]
    assert r["ok"] is True and r["label"] == LABEL_COMPLETE, r.get("issues")
    titles = {e["title"] for e in r["entries"]}
    assert {"第一章 测试章", "1.1 小节甲", "1.2 小节乙", "附录 C 补遗"} <= titles
    assert r["stats"]["offset_method"] == "none"


# ---------------------------------------------------------------------------
# 修复 6：200/300 页性能与内存不随批次增长
# ---------------------------------------------------------------------------

def test_streaming_300_pages_fast_and_bounded():
    tracemalloc.start()
    t0 = time.perf_counter()
    result = run_toc_stream(scale_pages(300), TocOptions())
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result.label == LABEL_COMPLETE
    assert result.stats["pages"] == 300
    assert len(result.entries) == 116  # 29 章 × (章+2 节+1 三级)
    assert elapsed < 10.0
    assert peak < 64 * 1024 * 1024


def test_memory_peak_stable_across_batches_and_reset():
    tracemalloc.start()
    r1 = run_toc_stream(scale_pages(300, seed=1), TocOptions())
    _, peak1 = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    pipeline.reset()
    gc.collect()
    tracemalloc.start()
    r2 = run_toc_stream(scale_pages(300, seed=2), TocOptions())
    _, peak2 = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert r1.label == r2.label == LABEL_COMPLETE
    assert peak2 <= peak1 * 1.2 + 1024 * 1024


def test_reset_clears_probe_cache_only_not_engine():
    pipeline.reset()
    batch = [{"values": [1, 2, 3]}]
    a = pipeline.process(batch)
    assert a == [{"label": 6}]
    pipeline.reset()
    b = pipeline.process(batch)
    assert b == [{"label": 6}]


# ---------------------------------------------------------------------------
# 数值探针兼容契约（历史 bench/probe 口径 sum(values) % 8）
# ---------------------------------------------------------------------------

def test_probe_adapter_exact_oracle():
    cases = [
        ([0] * 10, 0), ([95] * 10, 6), ([95], 7), ([1, 2, 3], 6),
        ([], 0), ([-1] * 10, 6), ([10**18] * 10, (10**19) % 8),
    ]
    pipeline.reset()
    for values, expected in cases:
        out = pipeline.process([{"values": values}])
        assert out == [{"label": expected}], (values, out, expected)


def test_probe_batch_schema_count_and_shared_verdicts():
    batch = [{"values": [i % 96 for _ in range(10)]} for i in range(200)]
    pipeline.reset()
    outs = pipeline.process(batch)
    assert len(outs) == 200
    assert all(set(o) == {"label"} for o in outs)
    assert all(isinstance(o["label"], int) and 0 <= o["label"] <= 7 for o in outs)
    # 规范共享字典：同标签项是同一对象引用，压低分配与内存。
    assert outs[0] is pipeline.PROBE_VERDICTS[outs[0]["label"]]


def test_probe_identity_cache_and_options():
    batch = [{"values": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]}]
    pipeline.reset()
    a = pipeline.process(batch)
    b = pipeline.process(batch)
    assert a == b and a is b
    c = pipeline.process(batch, {"use_cache": False})
    assert c == a and c is not a
    pipeline.prepare(batch)
    d = pipeline.process(batch)
    assert d == a


def test_malformed_records_isolated():
    weird = [None, 42, "x", {}, {"values": None}, {"values": []},
             {"values": [1, "bad"]}, {"values": (1, 2, 3)}, object()]
    pipeline.reset()
    out = pipeline.process(weird)
    assert len(out) == len(weird)
    assert all(isinstance(o, dict) and isinstance(o.get("label"), int)
               and 0 <= o["label"] <= 7 for o in out)


def test_mixed_probe_and_book_batch():
    batch = [{"values": [1, 2, 3]},
             {"pages": canonical_pages()}]
    out = pipeline.process(batch)
    assert len(out) == 2
    assert out[0] == {"label": 6}
    assert out[1]["kind"] == "book_toc"
    assert out[1]["label"] == LABEL_COMPLETE


# ---------------------------------------------------------------------------
# 真实 PDF 端到端（缺库时跳过；本机环境装有 pymupdf/pypdf/reportlab）
# ---------------------------------------------------------------------------

pymupdf = pytest.importorskip("pymupdf")  # noqa: F841
pypdf = pytest.importorskip("pypdf")      # noqa: F841
reportlab = pytest.importorskip("reportlab")  # noqa: F841

from ai.toc.pdfio import (  # noqa: E402
    extract_pages_pdf,
    verify_outline,
    write_demo_book_pdf,
    write_outline_pdf,
)


def test_real_pdf_canonical_roundtrip(tmp_path: Path):
    pdf = tmp_path / "book.pdf"
    fixed = tmp_path / "book.fixed.pdf"
    write_demo_book_pdf(pdf)
    pages = extract_pages_pdf(pdf)
    assert len(pages) == 24
    assert pages[BLANK_PAGE_INDEX].is_blank is True

    result = build_toc(pages, TocOptions(legacy_toc=CANONICAL_LEGACY_TOC)).to_dict()
    assert result["label"] == LABEL_COMPLETE
    assert all(v["fixed"] for v in result["fixes"].values())

    write_outline_pdf(pdf, fixed, result)
    checks = verify_outline(fixed)
    assert len(checks) == len(result["entries"]) == 14
    assert all(c["blank"] is False for c in checks)
    assert all(c["text_found"] for c in checks)
    # 旧缺陷条目 2.3 的书签必须落在第 12 页（空白隔页是第 11 页）。
    c23 = next(c for c in checks if c["title"] == "2.3 目录链接校验")
    assert c23["pdf_page"] == 12
    assert c23["page_index"] == 11


def test_facade_pdf_record_with_outline_verification(tmp_path: Path):
    pdf = tmp_path / "scale.pdf"
    out = tmp_path / "scale.fixed.pdf"
    write_demo_book_pdf(pdf, scale_pages=200)
    res = pipeline.process([{"pdf_path": str(pdf), "output_pdf": str(out)}])[0]
    assert res["ok"] is True, res.get("error")
    assert res["label"] == LABEL_COMPLETE
    ov = res["outline_verification"]
    assert ov["entries"] >= 60
    assert ov["all_targets_non_blank"] is True
    assert ov["all_titles_found"] is True
    assert out.exists() and out.stat().st_size > 0
