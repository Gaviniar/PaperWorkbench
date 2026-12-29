"""Comprehensive regression tests for Layer-1 universal TeX cleanup, non-prose filtering,
8 academic venue template families, subfloats, algorithm/code listings, and settings v2 migration."""
from __future__ import annotations

import json
from pathlib import Path

from app.services.latex_parser import (
    clean_inline_tex,
    is_non_prose_control_block,
    mask_latex_text,
    parse_project,
)
from app.services.settings_store import SettingsStore


def test_layer1_inline_tex_cleanup_and_non_prose_filter():
    # Line breaks \\, \\*, \\[4pt], spacing macros, nested styling, quotes, dashes, escapes
    sk, ph, _ = mask_latex_text(
        r"GraphFlow: Exact Shortest-Path Routing\\and Partitioning\\[4pt]with \textbf{\emph{\textcolor{red}{nested \texttt{code}}}} "
        r"and \texorpdfstring{$x^2$}{Plain Text} --- ``fast'' -- `ok' at 95\% \& \_test\enlargethispage{-2\baselineskip} for $a \\ b$."
    )
    assert "Routing and Partitioning with nested code and Plain Text" in sk
    assert "Routingand" not in sk
    assert "—" in sk and "–" in sk
    assert '"fast"' in sk and "'ok'" in sk
    assert "95% & _test" in sk
    assert "\\enlargethispage" not in sk
    # Inline math \\ must be preserved inside placeholder
    assert ph["[M1]"]["value"] == r"a \\ b"

    # Explicit clean_inline_tex checks
    assert clean_inline_tex(r"A\newline B\linebreak C\allowbreak D~E\,F\;G\quad H\qquad I") == "A B C D E F G H I"

    # Universal non-prose control block filter
    non_prose_samples = [
        r"\bstctlcite{IEEEexample:BSTcontrol}",
        r"\ccsdesc[500]{Theory of computation~Shortest paths}",
        r"\IEEEtriggeratref{17}",
        r"\setlength{\parskip}{0pt plus 1.5pt}",
        r"\setcounter{secnumdepth}{2}",
        r"\hypersetup{colorlinks=true, linkcolor=blue}",
        r"\unknownVenueMacro[opt]{KEY_123:ABC}",
        "]",
        r"\vspace{-4pt}\hspace{1em}",
    ]
    for sample in non_prose_samples:
        assert is_non_prose_control_block(sample) is True, f"Should skip non-prose: {sample}"

    prose_samples = [
        r"\textbf{MergeSort} achieves $O(n \log n)$ worst-case runtime.",
        r"\emph{Note that all runs converge within 10 epochs.}",
        r"\IEEEPARstart{D}{istributed} hash tables provide scalable key lookup.",
        "本文提出一种面向大规模分布式哈希表的一致性路由算法。",
    ]
    for sample in prose_samples:
        assert is_non_prose_control_block(sample) is False, f"Must keep prose: {sample}"


def test_ieee_family_conference_and_journal(tmp_path: Path):
    (tmp_path / "main.tex").write_text(
        r"""\documentclass[journal,compsoc]{IEEEtran}
\IEEEoverridecommandlockouts
\begin{document}
\title{GraphFlow: Parallel Shortest-Path\\and Partitioning for Large Graphs}
\author{Alice~\IEEEmembership{Member, IEEE}
\IEEEcompsocitemizethanks{\IEEEcompsocthanksitem Alice is with Demo Univ.}}
\markboth{IEEE TRANSACTIONS ON COMPUTERS, VOL. 75, 2026}{Alice: GraphFlow}
\IEEEtitleabstractindextext{%
\begin{abstract}
Balanced graph partitioning improves Dijkstra query throughput by 34.5\%.
\end{abstract}
\begin{IEEEkeywords}
Dijkstra algorithm, graph partitioning, shortest paths.
\end{IEEEkeywords}}
\maketitle
\IEEEdisplaynontitleabstractindextext
\IEEEpeerreviewmaketitle
\bstctlcite{IEEEexample:BSTcontrol}

\IEEEraisesectionheading{\section{Introduction}\label{sec:intro}}
\IEEEPARstart{M}{odern} graph analytics engines rely on priority queues.

\begin{IEEEproof}
Because every edge weight satisfies $w(u,v) \ge 0$, the priority queue terminates in $O(m \log n)$ steps.
\end{IEEEproof}

\begin{IEEEbiography}{Alice}
Alice received the Ph.D. degree in 2024.
\end{IEEEbiography}
\begin{IEEEbiographynophoto}{Bob}
Bob is a researcher.
\end{IEEEbiographynophoto}
\IEEEtriggeratref{12}
\end{document}
""",
        encoding="utf-8",
    )

    blocks, _ = parse_project(tmp_path, "main.tex")
    kinds = [b.kind for b in blocks]
    assert "opaque" not in kinds
    assert blocks[0].kind == "title"
    assert blocks[0].skeleton_text == "GraphFlow: Parallel Shortest-Path and Partitioning for Large Graphs"
    assert any(b.kind == "abstract" and "34.5%" in b.skeleton_text for b in blocks)
    assert any(b.kind == "keywords" and "Dijkstra algorithm" in b.skeleton_text for b in blocks)
    assert any(b.kind == "heading" and b.skeleton_text == "Introduction" and b.label == "sec:intro" for b in blocks)
    assert any(b.kind == "paragraph" and b.skeleton_text.startswith("Modern graph analytics") for b in blocks)
    assert any(b.kind == "proof" and b.env_name == "IEEEproof" for b in blocks)
    # Ensure no biography, bstctlcite, or IEEEtriggeratref leaked
    all_text = "\n".join(b.skeleton_text for b in blocks)
    assert "Ph.D. degree" not in all_text
    assert "BSTcontrol" not in all_text
    assert "IEEEtriggeratref" not in all_text


def test_acm_acmart_family(tmp_path: Path):
    (tmp_path / "main.tex").write_text(
        r"""\documentclass[sigconf]{acmart}
\acmConference[SIGMOD '26]{International Conference on Management of Data}{Jun 2026}{USA}
\acmBooktitle{Proceedings of SIGMOD 2026}
\acmPrice{15.00}
\acmISBN{978-1-4503-XXXX-X}
\acmDOI{10.1145/0000000.0000000}
\setcopyright{acmcopyright}
\begin{document}
\title{Lock-Free B-Tree Indexing for Distributed Storage}
\author{Jane Doe}
\orcid{0000-0001-2345-6789}
\affiliation{\institution{Demo University}}
\authornote{Corresponding author.}

\begin{abstract}
We present a lock-free B-Tree indexing layer for distributed key-value stores.
\end{abstract}

\begin{CCSXML}
<ccs2012><concept><concept_desc>Information systems~Database management</concept_desc></concept></ccs2012>
\end{CCSXML}
\ccsdesc[500]{Information systems~Database management}
\keywords{distributed systems, B-Tree, key-value store}

\begin{teaserfigure}
\includegraphics[width=\textwidth]{teaser.pdf}
\caption{End-to-end overview of our indexing pipeline.}
\label{fig:teaser}
\end{teaserfigure}

\maketitle

\section{Overview}
Our storage engine eliminates coarse-grained node locks.

\begin{acks}
This work was supported by Grant 12345.
\end{acks}
\end{document}
""",
        encoding="utf-8",
    )

    blocks, _ = parse_project(tmp_path, "main.tex")
    assert all(b.kind != "opaque" for b in blocks)
    assert any(b.kind == "title" and "Lock-Free B-Tree" in b.skeleton_text for b in blocks)
    assert any(b.kind == "abstract" and "lock-free B-Tree indexing" in b.skeleton_text for b in blocks)
    assert any(b.kind == "keywords" and "distributed systems" in b.skeleton_text for b in blocks)
    assert any(b.kind == "figure" and b.label == "fig:teaser" for b in blocks)
    assert any(b.kind == "paragraph" and b.env_name == "acks" and "Grant 12345" in b.skeleton_text for b in blocks)
    all_text = "\n".join(b.skeleton_text for b in blocks)
    assert "ccs2012" not in all_text
    assert "0000-0001" not in all_text


def test_elsevier_frontmatter_recursive_parsing(tmp_path: Path):
    (tmp_path / "main.tex").write_text(
        r"""\documentclass[preprint,12pt]{elsarticle}
\begin{document}
\begin{frontmatter}
\title{Cache-Oblivious External MergeSort\tnoteref{t1}}
\tnotetext[t1]{Funded by National Lab.}
\author[1]{Alice Smith\corref{cor1}}
\ead{alice@example.edu}
\cortext[cor1]{Corresponding author}
\affiliation[1]{organization={Department of Computer Science}}

\begin{abstract}
Multi-way merge scheduling reduces external disk I/O passes across memory hierarchies.
\end{abstract}

\begin{highlights}
\item Proves optimal cache-miss complexity bounds formally.
\item Achieves predictable sequential disk bandwidth utilization.
\end{highlights}

\begin{keyword}
Sorting algorithms \sep External memory \sep Cache-oblivious structures
\end{keyword}
\end{frontmatter}

\section{Introduction}
External sorting balances run generation with multi-way merge fan-in.
\end{document}
""",
        encoding="utf-8",
    )

    blocks, _ = parse_project(tmp_path, "main.tex")
    assert all(b.kind != "opaque" for b in blocks)
    assert any(b.kind == "title" and b.skeleton_text == "Cache-Oblivious External MergeSort" for b in blocks)
    assert any(b.kind == "abstract" and "Multi-way merge scheduling" in b.skeleton_text for b in blocks)
    assert any(b.kind == "keywords" and "Sorting algorithms, External memory, Cache-oblivious structures" in b.skeleton_text for b in blocks)
    assert any(b.env_name == "highlights" and "cache-miss complexity" in b.skeleton_text for b in blocks)
    all_text = "\n".join(b.skeleton_text for b in blocks)
    assert "alice@example.edu" not in all_text
    assert "Corresponding author" not in all_text


def test_springer_nature_and_ml_cvpr_and_aps_chinese_families(tmp_path: Path):
    # 1. Springer / Nature (llncs / sn-jnl)
    (tmp_path / "springer.tex").write_text(
        r"""\documentclass{sn-jnl}
\begin{document}
\title{Consistent Hashing for Distributed Key Lookup}
\titlerunning{Consistent Hashing}
\authorrunning{A. Researcher}
\institute{Demo Lab}
\orcidID{0000-0002-0000-0000}
\abstract{Command-style abstract describing our bounded-load hash ring.}
\keywords{DHT \and Consistent hashing \and Load balancing}
\maketitle
\section{Method}
We design a 32-bucket virtual ring directory.
\bmhead{Acknowledgments}
We thank the systems group.
\end{document}
""",
        encoding="utf-8",
    )
    sp_blocks, _ = parse_project(tmp_path, "springer.tex")
    assert all(b.kind != "opaque" for b in sp_blocks)
    assert any(b.kind == "abstract" and "Command-style abstract" in b.skeleton_text for b in sp_blocks)
    assert any(b.kind == "keywords" and "DHT, Consistent hashing, Load balancing" in b.skeleton_text for b in sp_blocks)
    assert any(b.kind == "heading" and b.skeleton_text == "Acknowledgments" for b in sp_blocks)

    # 2. ML / CVPR \twocolumn[...] spanning teaser + ack + anonymous IDs
    (tmp_path / "cvpr.tex").write_text(
        r"""\documentclass[10pt,twocolumn]{article}
\def\cvprPaperID{4242}
\def\confName{CVPR}
\def\confYear{2026}
\iclrfinalcopy
\begin{document}
\twocolumn[
  \title{Regularized Linear Regression Benchmarks}
  \maketitle
  \begin{center}
    \includegraphics[width=\textwidth]{teaser.pdf}
    \captionof{figure}{Spanning teaser figure inside twocolumn header.}\label{fig:cvpr_teaser}
  \end{center}
]
\section{Introduction}
Ridge regression stabilizes ill-conditioned design matrices.
\begin{ack}
Supported by Open Research Grant.
\end{ack}
\end{document}
""",
        encoding="utf-8",
    )
    cv_blocks, _ = parse_project(tmp_path, "cvpr.tex")
    assert all(b.kind != "opaque" for b in cv_blocks)
    assert any(b.kind == "title" and "Regularized Linear Regression Benchmarks" in b.skeleton_text for b in cv_blocks)
    assert any(b.kind == "figure" and b.label == "fig:cvpr_teaser" and "Spanning teaser" in b.skeleton_text for b in cv_blocks)
    assert any(b.env_name == "ack" and "Open Research Grant" in b.skeleton_text for b in cv_blocks)

    # 3. APS revtex + Chinese ctex thesis (cnabstract / enabstract / \ckeywords / \ekeywords)
    (tmp_path / "cn_thesis.tex").write_text(
        r"""\documentclass{ctexart}
\begin{document}
\ctitle{分布式哈希表与并行最短路查询算法研究}
\pacs{84.35.+i}
\preprint{APS/2026}
\noaffiliation
\begin{cnabstract}
本文针对大规模稀疏图查询延迟问题，提出分区并行最短路调度方法。
\end{cnabstract}
\ckeywords{分布式哈希表，最短路算法，归并排序}
\begin{enabstract}
This thesis proposes a partitioned parallel shortest-path framework under memory bounds.
\end{enabstract}
\ekeywords{Distributed hash table, Shortest paths, MergeSort}
\section{绪论}
分布式索引结构有效提升大规模图数据检索效率。
\end{document}
""",
        encoding="utf-8",
    )
    cn_blocks, _ = parse_project(tmp_path, "cn_thesis.tex")
    assert all(b.kind != "opaque" for b in cn_blocks)
    assert any(b.kind == "title" and "并行最短路查询算法研究" in b.skeleton_text for b in cn_blocks)
    assert any(b.kind == "abstract" and b.env_name == "cnabstract" and "分区并行最短路" in b.skeleton_text for b in cn_blocks)
    assert any(b.kind == "abstract" and b.env_name == "enabstract" and "memory bounds" in b.skeleton_text for b in cn_blocks)
    assert sum(1 for b in cn_blocks if b.kind == "keywords") == 2


def test_subfigures_subfloats_and_algorithms_code_listings(tmp_path: Path):
    (tmp_path / "main.tex").write_text(
        r"""\documentclass{article}
\begin{document}
\section{Visuals and Code}

\begin{figure}[t]
  \begin{subfigure}{0.48\linewidth}
    \includegraphics{a.pdf}
    \caption{Training convergence}
  \end{subfigure}
  \begin{subfigure}{0.48\linewidth}
    \includegraphics{b.pdf}
    \caption{Inference latency}
  \end{subfigure}
  \caption{Overall benchmark comparison.}
  \label{fig:subenv}
\end{figure}

\begin{figure}[t]
  \subfloat[Memory breakdown]{\includegraphics{c.pdf}}
  \subfloat[Runtime breakdown]{\includegraphics{d.pdf}}
  \caption{System cost breakdown.}
  \label{fig:subfloat}
\end{figure}

\begin{algorithm}[t]
\caption{Dijkstra Shortest-Path Relaxation}
\label{alg:dijkstra}
\begin{algorithmic}[1]
\REQUIRE Graph $G=(V,E)$, source $s$
\FOR{$i = 1$ to $|V|$}
  \STATE Extract minimum-distance vertex from queue
\ENDFOR
\RETURN Distance table
\end{algorithmic}
\end{algorithm}

\begin{lstlisting}[language=Python, caption={MergeSort helper routine}, label={lst:merge}]
# Merge two sorted subarrays
def merge_step(left, right):
    return sorted(left + right)
\end{lstlisting}

\begin{minted}[linenos]{cpp}
int mid_point(int lo, int hi) { return lo + (hi - lo) / 2; }
\end{minted}
\end{document}
""",
        encoding="utf-8",
    )

    blocks, _ = parse_project(tmp_path, "main.tex")
    assert all(b.kind != "opaque" for b in blocks)

    fig1 = next(b for b in blocks if b.label == "fig:subenv")
    assert "Overall benchmark comparison." in fig1.skeleton_text
    assert "(a) Training convergence" in fig1.skeleton_text
    assert "(b) Inference latency" in fig1.skeleton_text

    fig2 = next(b for b in blocks if b.label == "fig:subfloat")
    assert "System cost breakdown." in fig2.skeleton_text
    assert "(a) Memory breakdown" in fig2.skeleton_text
    assert "(b) Runtime breakdown" in fig2.skeleton_text

    alg = next(b for b in blocks if b.kind == "algorithm")
    assert alg.translatable is True
    assert alg.skeleton_text == "Dijkstra Shortest-Path Relaxation"
    assert alg.code_content is not None
    assert "Input: Graph" in alg.code_content
    assert "for $i = 1$ to $|V|$ do" in alg.code_content

    lst = next(b for b in blocks if b.kind == "code" and b.env_name == "lstlisting")
    assert lst.translatable is True
    assert lst.skeleton_text == "MergeSort helper routine"
    assert lst.label == "lst:merge"
    assert "def merge_step(left, right):" in (lst.code_content or "")
    assert "# Merge two sorted subarrays" in (lst.code_content or "")

    mnt = next(b for b in blocks if b.kind == "code" and b.env_name == "minted")
    assert "cpp" in (mnt.env_title or "")
    assert "int mid_point(int lo, int hi)" in (mnt.code_content or "")


def test_settings_schema_v2_one_time_font_migration(tmp_path: Path):
    cfg_file = tmp_path / "settings.json"
    cfg_file.write_text(
        json.dumps(
            {
                "appearance": {
                    "theme": "dark",
                    "translation_font_size": 15,
                    "pdf_dark_filter": False,
                }
            }
        ),
        encoding="utf-8",
    )

    store = SettingsStore(path=cfg_file)
    assert store.settings.schema_version == 3
    assert store.settings.appearance.translation_font_size == 17
    assert store.settings.appearance.pdf_dark_filter is True
    assert store.settings.appearance.pdf_color_mode == "auto"
    assert store.settings.providers.agy_app_data_dir == ""

    # Once migrated to v2, user explicitly choosing 15px must be respected on reload
    store.update({"appearance": {"translation_font_size": 15}})
    store2 = SettingsStore(path=cfg_file)
    assert store2.settings.appearance.translation_font_size == 15
