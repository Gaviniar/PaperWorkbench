"""Forward location of a translated paragraph, independent of Mark annotations."""
import gzip
import shutil
import subprocess

import pytest

from app.services import synctex


def test_synctex_cli_column_rectangles_are_not_painted_over_each_other():
    def hit(y):
        return f"Page:1\nx:107\ny:{y}\nh:72\nv:672.75\nW:228.64\nH:547.95\n"

    boxes = synctex._parse_synctex_view_boxes(hit(264) + hit(252) + hit(252) + hit(288) + hit(276))
    assert len(boxes) == 4
    for b, y in zip(boxes, (252, 264, 276, 288)):
        assert b.page == 1 and b.left == 72 and b.width == 228.64
        assert b.top <= y <= b.top + b.height and b.height <= 12


async def test_range_spans_columns_pages_and_long_paragraphs(tmp_path, monkeypatch):
    path = tmp_path / "paper.synctex.gz"
    pdf = tmp_path / "paper.pdf"
    pdf.touch()
    rows = ["SyncTeX Version:1", "Input:1:./main.tex", "Input:2:./other.tex",
            "Output:pdf", "Magnification:1000", "Unit:1", "X Offset:0", "Y Offset:0", "Content:"]
    for page in (1, 2):
        rows.append("{" + str(page))
        for tag, x in [(1, 4800000), (1, 20500000), (2, 4800000)]:
            rows.append(f"({tag},20:{x},45000000:15000000,36000000,0")
            for i in range(10):
                y = 10000000 + 800000 * i
                rows.extend([f"({tag},13:{x},{y}:15000000,450000,120000",
                             f"k{tag},{10+i//4}:{x+1000},{y}:8000", ")"])
            rows.append(")")
        rows.append("}" + str(page))
    with gzip.open(path, "wt") as fp:
        fp.write("\n".join(rows))
    index = synctex.SynctexIndex(tmp_path)
    index.load(path)
    async def unexpected(*args, **kwargs):
        pytest.fail("a cached paragraph lookup should not spawn synctex")
    monkeypatch.setattr(synctex, "_run_synctex", unexpected)
    result = await synctex.forward_sync(root_dir=tmp_path, build_dir=tmp_path, pdf_path=pdf,
        synctex_index=index, rel_file="main.tex", line=10, end_line=12)
    assert result.found and len(result.boxes) == 40
    assert [b.page for b in result.boxes] == [1] * 20 + [2] * 20
    assert all(7 <= b.height <= 12 for b in result.boxes)
    assert result.boxes[9].left < result.boxes[10].left
    index.load(tmp_path / "missing")
    assert not index.paragraph_boxes("main.tex", 10, 12)


@pytest.mark.parametrize("compiler", ["pdflatex", "xelatex"])
async def test_real_two_column_sync_boundaries(tmp_path, compiler):
    if not shutil.which(compiler):
        pytest.skip("requires local TeX installation")
    lines = [r"\documentclass[twocolumn]{article}", r"\begin{document}", r"\section{Introduction}",
             "First target sentence. " * 7, "Second part sentence. " * 6,
             "Third part sentence. " * 4, "", "Another paragraph here. " * 8, r"\end{document}"]
    (tmp_path / "main.tex").write_text("\n".join(lines))
    subprocess.run([compiler, "-no-shell-escape", "-synctex=1", "-interaction=nonstopmode", "main.tex"],
                   cwd=tmp_path, check=True, capture_output=True, timeout=60)
    index = synctex.SynctexIndex(tmp_path)
    index.load(tmp_path / "main.synctex.gz")
    first = index.paragraph_boxes("main.tex", 4, 6)
    following = index.paragraph_boxes("main.tex", 8, 8)
    assert len(first) >= 7 and len(following) == 4
    assert all(b.height < 14 and 70 < b.left < 73 for b in first + following)
    assert first[-1].top + first[-1].height < following[0].top
    assert 241 < following[0].top < 249


def test_input_boundary_uses_text_file_not_next_section(tmp_path):
    data = """SyncTeX Version:1
Input:1:./intro.tex
Input:2:./method.tex
{1
(2,1:4025872,39340098:15775666,498346,139537
x2,1:5530881,39340098
k1,8:5630086,39340098:228775
x1,8:6666648,39340098
)
(2,1:4025872,44583793:15775666,655359,183500
x2,1:8643425,44583793
)
}1
"""
    path = tmp_path / "main.synctex"
    path.write_text(data, encoding="ascii")
    idx = synctex.SynctexIndex(tmp_path)
    idx.load(path)
    first, = idx.paragraph_boxes("intro.tex", 8, 8)
    second, = idx.paragraph_boxes("method.tex", 1, 1)
    assert first.top < second.top
    path.write_text(data + "Magnification:1200\n", encoding="ascii")
    idx.load(path)
    assert not idx.paragraph_boxes("intro.tex", 8, 8)
