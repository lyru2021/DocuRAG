"""批量导入脚本的离线部分：文件筛选与去重计划。

脚本真正写库那段依赖 PostgreSQL，不在单测覆盖范围；但「哪些文件该导入、
哪些是重复」的判断是纯函数，也最容易出错（重复上传会产生同名空文档），
所以单独钉住。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ingest_pdf_folder import (
    plan_batch,
    select_pdf_files,
    sha256_bytes,
)


def _make_pdf(folder: Path, name: str, payload: bytes) -> Path:
    """写一个以 %PDF- 开头的最小假 PDF，内容由 payload 决定哈希。"""

    path = folder / name
    path.write_bytes(b"%PDF-1.4\n" + payload)
    return path


def test_select_pdf_files_filters_and_sorts(tmp_path: Path):
    _make_pdf(tmp_path, "b_paper.pdf", b"b")
    _make_pdf(tmp_path, "A_paper.PDF", b"a")
    (tmp_path / "notes.txt").write_text("not a pdf", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    _make_pdf(tmp_path / "sub", "nested.pdf", b"n")

    files = select_pdf_files(tmp_path)

    # 只认 PDF（后缀大小写不敏感），不递归时忽略子目录，顺序按文件名小写排序。
    assert [path.name for path in files] == ["A_paper.PDF", "b_paper.pdf"]


def test_select_pdf_files_recursive_includes_subdir(tmp_path: Path):
    _make_pdf(tmp_path, "top.pdf", b"t")
    (tmp_path / "sub").mkdir()
    _make_pdf(tmp_path / "sub", "nested.pdf", b"n")

    names = [path.name for path in select_pdf_files(tmp_path, recursive=True)]

    assert names == ["nested.pdf", "top.pdf"]


def test_select_pdf_files_rejects_missing_folder(tmp_path: Path):
    with pytest.raises(NotADirectoryError):
        select_pdf_files(tmp_path / "does-not-exist")


def test_plan_batch_skips_hash_already_in_db(tmp_path: Path):
    already = _make_pdf(tmp_path, "already.pdf", b"same-bytes")
    fresh = _make_pdf(tmp_path, "fresh.pdf", b"other-bytes")

    plan = plan_batch(
        [already, fresh],
        existing_hashes={sha256_bytes(already.read_bytes())},
    )

    assert plan.to_ingest == [fresh]
    assert plan.duplicates == [already]


def test_plan_batch_dedupes_identical_copies_in_one_batch(tmp_path: Path):
    """同一批里出现两份字节相同的文件（改了名再拷一份），只导第一份。"""

    first = _make_pdf(tmp_path, "a.pdf", b"identical")
    copy = _make_pdf(tmp_path, "a_copy.pdf", b"identical")

    plan = plan_batch([first, copy], existing_hashes=set())

    assert plan.to_ingest == [first]
    assert plan.duplicates == [copy]


def test_plan_batch_respects_limit(tmp_path: Path):
    files = [
        _make_pdf(tmp_path, f"p{i}.pdf", f"payload-{i}".encode())
        for i in range(5)
    ]

    plan = plan_batch(files, existing_hashes=set(), limit=2)

    assert len(plan.to_ingest) == 2
    # 未进入本批的文件既不算导入也不算重复，等下一次运行再处理。
    assert plan.duplicates == []


def test_plan_batch_reports_oversized_without_reading_as_candidate(tmp_path: Path):
    small = _make_pdf(tmp_path, "small.pdf", b"x" * 8)
    big = _make_pdf(tmp_path, "big.pdf", b"x" * 2048)

    plan = plan_batch(
        [small, big],
        existing_hashes=set(),
        max_size_bytes=1024,
    )

    assert plan.to_ingest == [small]
    assert plan.oversized == [big]
