"""LaTeX multi-file parser: universal TeX syntax reduction, 8 academic template families, theorem/algorithm/code/subfloat extraction, and placeholder engine."""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from app.models.schemas import RenderedSegment

_INPUT_CMD_RE = re.compile(r"^\s*\\(?:input|include|subfile)\{([^}]+)\}")
_SECTION_RE = re.compile(
    r"^\s*\\(part|chapter|section|subsection|subsubsection|paragraph|bmhead)\*?(?:\[[^\]]*\])?\{"
)
_TITLE_CMD_RE = re.compile(
    r"^\s*\\(?:title|icmltitle|iclrtitle|neuripstitle|acmtitle|ctitle|etitle)\*?(?:\[[^\]]*\])?\{"
)
_KEYWORDS_CMD_RE = re.compile(
    r"^\s*\\(?:icmlkeywords|keywords|ckeywords|cnkeywords|ekeywords|enkeywords)\*?(?:\[[^\]]*\])?\{"
)
_ABSTRACT_CMD_RE = re.compile(r"^\s*\\abstract\*?(?:\[[^\]]*\])?\{")
_CAPTIONOF_CMD_RE = re.compile(r"^\s*\\captionof\*?\{(figure|table)\}(?:\[[^\]]*\])?\{")
_WRAPPER_MACRO_RE = re.compile(
    r"^\s*\\(IEEEtitleabstractindextext|IEEEraisesectionheading)\{"
)
_BEGIN_ENV_RE = re.compile(r"^\s*\\begin\{([a-zA-Z0-9_*]+)\}")
_END_ENV_RE = re.compile(r"^\s*\\end\{([a-zA-Z0-9_*]+)\}")
_LABEL_RE = re.compile(r"\\label\{([^}]+)\}")

_MATH_ENVS = {
    "equation",
    "equation*",
    "align",
    "align*",
    "gather",
    "gather*",
    "multline",
    "multline*",
    "flalign",
    "flalign*",
    "eqnarray",
    "eqnarray*",
    "subequations",
}
_FLOAT_ENVS = {
    "figure",
    "figure*",
    "teaserfigure",
    "wrapfigure",
    "SCfigure",
    "table",
    "table*",
    "wraptable",
    "sidewaystable",
    "sidewaysfigure",
    "longtable",
}
_ALGORITHM_ENVS = {
    "algorithm",
    "algorithm*",
    "algorithm2e",
    "algorithm2e*",
    "procedure",
    "algorithmic",
    "algpseudocode",
}
_CODE_ENVS = {
    "lstlisting",
    "minted",
    "verbatim",
}
_LIST_ENVS = {"itemize", "enumerate", "description", "compactitem", "compactenum"}

_KEYWORD_ENVS = {"keywords", "keyword", "IEEEkeywords", "cnkeywords", "enkeywords"}
_ABSTRACT_ENVS = {
    "abstract": None,
    "cnabstract": "中文摘要",
    "enabstract": "Abstract",
}
_PROSE_SECTION_ENVS = {
    "acks": "致谢 (Acknowledgments)",
    "ack": "致谢 (Acknowledgments)",
    "acknowledgments": "致谢 (Acknowledgments)",
    "acknowledgements": "致谢 (Acknowledgments)",
    "highlights": "研究亮点 (Highlights)",
}

# Transparent container environments: enter and recursively parse children (never emit opaque bars)
# NOTE: Elsevier `frontmatter` is intentionally transparent here so \title, abstract, keyword, highlights are extracted!
_TRANSPARENT_ENVS = {
    "frontmatter",
    "center",
    "flushleft",
    "flushright",
    "quote",
    "quotation",
    "minipage",
    "strip",
    "sloppypar",
    "small",
    "footnotesize",
    "scriptsize",
    "normalsize",
    "large",
    "adjustwidth",
    "onecolumn",
    "multicols",
    "appendices",
}

# Non-body metadata / author environments to skip silently without emitting gray opaque bars
_SILENT_SKIP_ENVS = {
    "icmlauthorlist",
    "authblk",
    "affiliations",
    "authorlist",
    "authors",
    "IEEEbiography",
    "IEEEbiographynophoto",
    "CCSXML",
    "titlepage",
    "graphicalabstract",
    "filecontents",
    "filecontents*",
    "comment",
}

# Commands whose invocation is pure prose styling (NEVER treat as non-prose control commands)
_PROSE_WRAPPER_CMDS = {
    "textbf",
    "textit",
    "emph",
    "textsc",
    "textsf",
    "textrm",
    "texttt",
    "textmd",
    "textup",
    "textsl",
    "textnormal",
    "underline",
    "uline",
    "sout",
    "textcolor",
    "colorbox",
    "fcolorbox",
    "href",
    "url",
    "enquote",
    "IEEEPARstart",
    "texorpdfstring",
    "footnote",
    "mbox",
    "text",
    "textsuperscript",
    "textsubscript",
}

# Commands whose entire invocation (including balanced args) should be silently skipped
_SILENT_SKIP_CMD_NAMES = {
    # Core document / bibliography / pagination / layout
    "documentclass",
    "usepackage",
    "RequirePackage",
    "maketitle",
    "tableofcontents",
    "listoffigures",
    "listoftables",
    "bibliographystyle",
    "bibliography",
    "addbibresource",
    "printbibliography",
    "nocite",
    "newpage",
    "clearpage",
    "cleardoublepage",
    "pagebreak",
    "nopagebreak",
    "enlargethispage",
    "centering",
    "raggedright",
    "raggedleft",
    "vspace",
    "hspace",
    "vskip",
    "hskip",
    "kern",
    "bigskip",
    "medskip",
    "smallskip",
    "vfill",
    "hfill",
    "noindent",
    "onecolumn",
    "twocolumn",
    "appendix",
    "mainmatter",
    "backmatter",
    "frontmatter",
    "makeatletter",
    "makeatother",
    "setlength",
    "addtolength",
    "setcounter",
    "addtocounter",
    "stepcounter",
    "refstepcounter",
    "theoremstyle",
    "pagestyle",
    "thispagestyle",
    "suppressfloats",
    "balance",
    "flushend",
    "newcommand",
    "renewcommand",
    "providecommand",
    "DeclareMathOperator",
    "newtheorem",
    "def",
    "edef",
    "gdef",
    "xdef",
    "let",
    "newif",
    "newlength",
    "newcounter",
    "newsavebox",
    "DeclareGraphicsExtensions",
    "graphicspath",
    "pdfinfo",
    "hypersetup",
    "captionsetup",
    "subcaptionsetup",
    "sisetup",
    "lstset",
    "lstdefinestyle",
    "tikzset",
    "pgfplotsset",
    "setlist",
    "geometry",
    "includegraphics",
    # Generic author / date / notes
    "author",
    "affil",
    "affiliation",
    "additionalaffiliation",
    "address",
    "email",
    "thanks",
    "date",
    "orcid",
    "orcidID",
    "homepage",
    "And",
    "AND",
    # IEEE family
    "bstctlcite",
    "IEEEoverridecommandlockouts",
    "IEEEpeerreviewmaketitle",
    "IEEEdisplaynontitleabstractindextext",
    "IEEEauthorblockN",
    "IEEEauthorblockA",
    "IEEEcompsocitemizethanks",
    "IEEEcompsocthanksitem",
    "IEEEauthorrefmark",
    "IEEEpubid",
    "IEEEpubidadjcol",
    "IEEEtriggeratref",
    "IEEEtriggercmd",
    "IEEEmembership",
    "markboth",
    "markright",
    # ACM family (acmart)
    "ccsdesc",
    "acmConference",
    "acmBooktitle",
    "acmPrice",
    "acmISBN",
    "acmDOI",
    "acmYear",
    "acmVolume",
    "acmNumber",
    "acmArticle",
    "acmMonth",
    "copyrightyear",
    "setcopyright",
    "settopmatter",
    "authornote",
    "authornotemark",
    "shortauthors",
    "shorttitle",
    "received",
    "nocopyright",
    "copyrighttext",
    # Elsevier family (elsarticle / cas-dc / cas-sc)
    "ead",
    "cortext",
    "fntext",
    "tnotetext",
    "nonumnote",
    "credit",
    "corref",
    "fnref",
    "tnoteref",
    "cormark",
    "fnmark",
    "journal",
    # Springer / Nature family (llncs / svjour3 / sn-jnl)
    "titlerunning",
    "authorrunning",
    "institute",
    "toctitle",
    "tocauthor",
    "subclass",
    "CRclass",
    "orgdiv",
    "orgname",
    "orgaddress",
    "fnm",
    "sur",
    # ML / AI top venues (ICML / NeurIPS / ICLR / CVPR / ICCV / ECCV / AAAI / ACL)
    "icmlauthor",
    "icmlaffiliation",
    "icmlcorrespondingauthor",
    "icmltitlerunning",
    "icmlsetsymbol",
    "icmlequal",
    "icmlEqualContribution",
    "icmlauthorinfo",
    "printAffiliationsAndNotice",
    "paperID",
    "confName",
    "confYear",
    "iclrfinalcopy",
    "aclfinalcopy",
    "cvprfinalcopy",
    "iccvfinalcopy",
    "eccvfinalcopy",
    "affiliations",
    # APS revtex4-2
    "pacs",
    "preprint",
    "noaffiliation",
    "altaffiliation",
    "collaboration",
}

_DEFAULT_THEOREM_LABELS: Dict[str, str] = {
    "theorem": "Theorem",
    "theorem*": "Theorem",
    "apptheorem": "Theorem",
    "lemma": "Lemma",
    "lemma*": "Lemma",
    "applemma": "Lemma",
    "proposition": "Proposition",
    "proposition*": "Proposition",
    "appprop": "Proposition",
    "corollary": "Corollary",
    "corollary*": "Corollary",
    "appcorollary": "Corollary",
    "definition": "Definition",
    "definition*": "Definition",
    "appdefinition": "Definition",
    "assumption": "Assumption",
    "assumption*": "Assumption",
    "remark": "Remark",
    "remark*": "Remark",
    "example": "Example",
    "claim": "Claim",
    "conjecture": "Conjecture",
    "fact": "Fact",
    "property": "Property",
    "proof": "Proof",
    "IEEEproof": "Proof",
}

_THEOREM_ZH_PREFIX: Dict[str, str] = {
    "theorem": "定理",
    "lemma": "引理",
    "proposition": "命题",
    "corollary": "推论",
    "definition": "定义",
    "assumption": "假设",
    "remark": "注记",
    "example": "示例",
    "claim": "论断",
    "conjecture": "猜想",
    "fact": "事实",
    "property": "性质",
    "proof": "证明",
}

# Tolerant placeholder matcher: supports half-width [], full-width ［］, Chinese 【】, spaces, lowercase
_TOLERANT_PLACEHOLDER_RE = re.compile(r"[\[\［\【]\s*([MCRKmcrk])\s*(\d+)\s*[\]\］\】]")
_INLINE_CITE_RE = re.compile(r"~?\\(?:cite[a-zA-Z*]*|parencite|textcite)(?:\[[^\]]*\]){0,2}\{[^}]+\}")
_INLINE_REF_RE = re.compile(r"~?\\(?:eq|auto|c|C|page|name|v)?ref\{[^}]+\}")

_ONE_ARG_STYLING_CMDS = (
    "textbf",
    "textit",
    "emph",
    "textsc",
    "textsf",
    "textrm",
    "texttt",
    "textmd",
    "textup",
    "textsl",
    "textnormal",
    "underline",
    "uline",
    "sout",
    "text",
    "mbox",
    "hbox",
    "rlap",
    "llap",
    "clap",
    "smash",
    "url",
    "path",
    "nolinkurl",
    "enquote",
    "mathrm",
    "mathsf",
    "mathbf",
    "mathit",
    "textsuperscript",
    "textsubscript",
)

_INLINE_STRIP_1ARG_CMDS = (
    "enlargethispage",
    "vspace",
    "hspace",
    "phantom",
    "vphantom",
    "hphantom",
    "color",
    "tnoteref",
    "fnref",
    "corref",
    "thanks",
    "authornote",
    "IEEEauthorrefmark",
    "orcid",
    "orcidID",
    "index",
    "label",
    "bstctlcite",
    "IEEEtriggeratref",
    "IEEEtriggercmd",
)

_TEX_GLUE_RE = re.compile(
    r"\\(?:vskip|hskip|kern|mkern)\s*[-+]?[\d.]+\s*(?:pt|bp|pc|dd|cc|sp|in|cm|mm|em|ex|mu|\\[a-zA-Z]+)"
    r"(?:\s*(?:plus|minus)\s*[-+]?[\d.]+\s*(?:pt|bp|pc|dd|cc|sp|in|cm|mm|em|ex|mu|\\[a-zA-Z]+))*"
)
_INLINE_ZERO_ARG_STRIP_RE = re.compile(
    r"\\(?:noindent|qedhere|centering|raggedright|raggedleft|protect|relax|strut|ignorespaces|xspace|"
    r"footnotesize|scriptsize|tiny|small|normalsize|large|Large|LARGE|huge|Huge|"
    r"bfseries|itshape|rmfamily|sffamily|ttfamily|mdseries|upshape|slshape|scshape|normalfont|"
    r"bf|it|em|rm|sf|tt|sc|sl|cormark|fnmark|authornotemark)\b(?:\[[^\]]*\])?"
)
_INLINE_SPACE_CMD_RE = re.compile(
    r"\\\\\*?(?:\s*\[[^\]]*\])?"
    r"|\\(?:newline|linebreak(?:\[\d+\])?|nolinebreak(?:\[\d+\])?|allowbreak|quad|qquad|enspace|thinspace|negthinspace|hfill|vfill|smallskip|medskip|bigskip)\b"
    r"|\\(?:,|;|:|!|[ \t\n])"
)


@dataclass
class ParsedBlock:
    block_id: str
    file: str
    kind: str
    start_line: int
    end_line: int
    raw_tex: str
    translatable: bool
    skeleton_text: str = ""
    skeleton_hash: str = ""
    placeholders: Dict[str, Dict[str, str]] = field(default_factory=dict)
    label: Optional[str] = None
    level: int = 0
    env_name: Optional[str] = None
    env_title: Optional[str] = None
    math_content: Optional[str] = None
    caption_raw: Optional[str] = None
    code_content: Optional[str] = None


@dataclass
class RestoreResult:
    normalized_skeleton: str
    restored_text: str
    segments: List[RenderedSegment]
    integrity_ok: bool
    missing: List[str] = field(default_factory=list)
    unexpected: List[str] = field(default_factory=list)
    duplicated: List[str] = field(default_factory=list)


def _is_escaped(text: str, idx: int) -> bool:
    """Return True if text[idx] is preceded by an odd number of backslashes."""
    bs = 0
    j = idx - 1
    while j >= 0 and text[j] == "\\":
        bs += 1
        j -= 1
    return (bs % 2) == 1


def strip_latex_comments(text: str) -> str:
    """Strip unescaped % comments line-by-line while preserving \\%."""
    out_lines: List[str] = []
    for line in text.splitlines():
        out_chars: List[str] = []
        escaped = False
        for ch in line:
            if ch == "%" and not escaped:
                break
            out_chars.append(ch)
            escaped = (ch == "\\") and not escaped
        out_lines.append("".join(out_chars))
    return "\n".join(out_lines)


def _read_balanced_group(text: str, pos: int, open_ch: str = "{", close_ch: str = "}") -> Tuple[Optional[str], int]:
    """Read a balanced {...} or [...] group starting at or after whitespace from pos."""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] != open_ch:
        return None, pos
    depth = 0
    start = pos + 1
    i = pos
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None, pos


def unwrap_texorpdfstring(text: str) -> str:
    """Unwrap \\texorpdfstring{A}{B} into readable text B (handling nested braces in A)."""
    if "\\texorpdfstring" not in text:
        return text
    out: List[str] = []
    pos = 0
    token = "\\texorpdfstring"
    while True:
        idx = text.find(token, pos)
        if idx == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:idx])
        cur = idx + len(token)
        arg_a, cur_a = _read_balanced_group(text, cur, "{", "}")
        if arg_a is None:
            out.append(token)
            pos = cur
            continue
        arg_b, cur_b = _read_balanced_group(text, cur_a, "{", "}")
        if arg_b is None:
            out.append(arg_a)
            pos = cur_a
            continue
        out.append(arg_b)
        pos = cur_b
    return "".join(out)


def unwrap_ieeeparstart(text: str) -> str:
    """Unwrap IEEE drop-cap \\IEEEPARstart{A}{bc} into Abc."""
    if "\\IEEEPARstart" not in text:
        return text
    out: List[str] = []
    pos = 0
    token = "\\IEEEPARstart"
    while True:
        idx = text.find(token, pos)
        if idx == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:idx])
        cur = idx + len(token)
        arg_a, cur_a = _read_balanced_group(text, cur, "{", "}")
        if arg_a is None:
            out.append(token)
            pos = cur
            continue
        arg_b, cur_b = _read_balanced_group(text, cur_a, "{", "}")
        if arg_b is None:
            out.append(arg_a)
            pos = cur_a
            continue
        out.append(arg_a + arg_b)
        pos = cur_b
    return "".join(out)


def _unwrap_multi_arg_macro(text: str, cmd_name: str, skip_req_args: int = 1, allow_opt: bool = True) -> str:
    """Unwrap macros like \\textcolor[model]{color}{X} or \\href{url}{X} into X."""
    token = f"\\{cmd_name}"
    if token not in text:
        return text
    pat = re.compile(re.escape(token) + r"\*?(?![a-zA-Z@])")
    out: List[str] = []
    pos = 0
    while True:
        m = pat.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cur = m.end()
        if allow_opt:
            opt, next_cur = _read_balanced_group(text, cur, "[", "]")
            if opt is not None:
                cur = next_cur
        ok = True
        for _ in range(skip_req_args):
            skipped, next_cur = _read_balanced_group(text, cur, "{", "}")
            if skipped is None:
                ok = False
                break
            cur = next_cur
        if not ok:
            out.append(m.group(0))
            pos = m.end()
            continue
        keep, next_cur = _read_balanced_group(text, cur, "{", "}")
        if keep is None:
            out.append(m.group(0))
            pos = m.end()
            continue
        out.append(keep)
        pos = next_cur
    return "".join(out)


def _strip_inline_1arg_cmds(text: str) -> str:
    """Strip inline non-prose commands with optional [...] and 1 braced arg, e.g. \\enlargethispage{-9\\baselineskip}."""
    if "\\" not in text:
        return text
    pat = re.compile(r"\\(?:" + "|".join(_INLINE_STRIP_1ARG_CMDS) + r")\*?(?![a-zA-Z@])")
    out: List[str] = []
    pos = 0
    while True:
        m = pat.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        cur = m.end()
        opt, next_cur = _read_balanced_group(text, cur, "[", "]")
        if opt is not None:
            cur = next_cur
        arg, next_cur = _read_balanced_group(text, cur, "{", "}")
        pos = next_cur if arg is not None else cur
    return "".join(out)


def _unwrap_one_arg_styling(text: str) -> str:
    """Recursively unwrap balanced-brace inline text styling macros (\\textbf, \\emph, \\textcolor, etc.)."""
    if "\\" not in text:
        return text
    pat = re.compile(r"\\(?:" + "|".join(_ONE_ARG_STYLING_CMDS) + r")\*?(?![a-zA-Z@])")
    for _ in range(6):
        prev = text
        text = _unwrap_multi_arg_macro(text, "textcolor", skip_req_args=1, allow_opt=True)
        text = _unwrap_multi_arg_macro(text, "colorbox", skip_req_args=1, allow_opt=True)
        text = _unwrap_multi_arg_macro(text, "fcolorbox", skip_req_args=2, allow_opt=True)
        text = _unwrap_multi_arg_macro(text, "href", skip_req_args=1, allow_opt=False)

        out: List[str] = []
        pos = 0
        while True:
            m = pat.search(text, pos)
            if not m:
                out.append(text[pos:])
                break
            out.append(text[pos : m.start()])
            cur = m.end()
            # Some macros like \makebox[width]{text} or \enquote*{text} may have optional [...]
            opt, next_cur = _read_balanced_group(text, cur, "[", "]")
            if opt is not None:
                cur = next_cur
            inner, next_cur = _read_balanced_group(text, cur, "{", "}")
            if inner is None:
                out.append(m.group(0))
                pos = m.end()
            else:
                out.append(inner)
                pos = next_cur
        text = "".join(out)
        if text == prev:
            break
    return text


def clean_inline_tex(text: str) -> str:
    """Universal Layer-1 inline TeX cleanup (run AFTER math/cite/ref/macro masking)."""
    if not text:
        return ""
    # 1. Strip inline layout/metadata commands with braced args and TeX glue
    text = _strip_inline_1arg_cmds(text)
    text = _TEX_GLUE_RE.sub(" ", text)

    # 2. Unwrap nested styling macros (\textbf, \emph, \textcolor, \href, ...)
    text = _unwrap_one_arg_styling(text)

    # 3. Strip inline zero-arg layout/font switches
    text = _INLINE_ZERO_ARG_STRIP_RE.sub(" ", text)

    # 4. Normalize forced line breaks (\\, \\*, \\[4pt]), \newline, \linebreak, \allowbreak, \quad, \,, \;, ~ -> space
    text = _INLINE_SPACE_CMD_RE.sub(" ", text)
    text = text.replace("~", " ")

    # 5. Clean harmless punctuation braces before unwrapping bare grouping braces
    text = text.replace("{,}", ",").replace("{-}", "-").replace("\\/", "")

    # 6. Unwrap bare non-command grouping braces like {Hello} (preserves escaped \{ \} and \cmd{arg})
    for _ in range(3):
        nxt = re.sub(r"(?<![a-zA-Z@\\])\{([^{}]*)\}", r"\1", text)
        if nxt == text:
            break
        text = nxt

    # 7. Restore standard dashes, quotes, and escaped TeX characters
    text = text.replace("---", "—").replace("--", "–")
    text = text.replace("``", '"').replace("''", '"')
    text = re.sub(r"`(?=\S)", "'", text)
    text = (
        text.replace("\\%", "%")
        .replace("\\&", "&")
        .replace("\\_", "_")
        .replace("\\#", "#")
        .replace("\\$", "$")
        .replace("\\{", "{")
        .replace("\\}", "}")
    )

    return re.sub(r"\s+", " ", text).strip()


def _looks_like_prose_arg(arg: str) -> bool:
    """Return True only if a braced argument looks like natural language prose rather than a key/config/dimension."""
    s = arg.strip()
    if not s:
        return False
    # Key-value config options (e.g. colorlinks=true, printacmref=false)
    if "=" in s:
        return False
    # Taxonomy paths / BibTeX keys / identifiers (e.g. IEEEexample:BSTcontrol, Hardware~Memory)
    if "~" in s or ":" in s and " " not in s:
        return False
    # File paths or pure dimensions/numbers
    if re.fullmatch(r"[\w./\\:+*,-]+", s) and " " not in s:
        return False
    # CJK sentence (>= 4 CJK chars)
    if len(re.findall(r"[\u4e00-\u9fff]", s)) >= 4:
        return True
    # Natural English phrase: at least 3 alphabetic words (no backslashes/underscores inside)
    words = re.findall(r"\b[A-Za-z]{2,}\b", s)
    if len(words) >= 3 and "\\" not in s and "_" not in s:
        return True
    return False


def is_non_prose_control_block(raw_tex: str) -> bool:
    """Universal Layer-1 filter: return True if candidate block consists solely of LaTeX control commands with no prose."""
    cleaned = strip_latex_comments(raw_tex).strip()
    if not cleaned:
        return True
    # Pure punctuation / stray brackets (e.g. closing `]` of \twocolumn[...])
    if re.fullmatch(r"[\s\]\[{}().,;:~]+", cleaned):
        return True

    # Fast path: if text starts without backslash and doesn't begin with stray bracket before command, it has bare prose
    n = len(cleaned)
    i = 0
    saw_command = False
    while i < n:
        ch = cleaned[i]
        if ch.isspace() or ch in "][;,:~":
            i += 1
            continue
        if ch != "\\":
            # Found bare top-level text outside any command -> real prose!
            return False

        # Parse \cmdname or TeX escape
        saw_command = True
        m_cmd = re.match(r"\\([a-zA-Z@]+)\*?", cleaned[i:])
        if not m_cmd:
            # Special 2-char control sequence like \\ or \, or \;
            i += 2
            continue

        cmd = m_cmd.group(1)
        if cmd in _PROSE_WRAPPER_CMDS:
            return False

        cur = i + m_cmd.end()
        # Handle \def\foo{...} or \let\foo=\bar
        if cmd in ("def", "edef", "gdef", "xdef", "let"):
            m_tok = re.match(r"\s*\\[a-zA-Z@]+\s*=?\s*", cleaned[cur:])
            if m_tok:
                cur += m_tok.end()

        # Consume TeX glue after \vskip / \hskip / \kern
        if cmd in ("vskip", "hskip", "kern", "mkern"):
            m_glue = re.match(
                r"\s*[-+]?[\d.]+\s*(?:pt|bp|pc|dd|cc|sp|in|cm|mm|em|ex|mu|\\[a-zA-Z]+)"
                r"(?:\s*(?:plus|minus)\s*[-+]?[\d.]+\s*(?:pt|bp|pc|dd|cc|sp|in|cm|mm|em|ex|mu|\\[a-zA-Z]+))*",
                cleaned[cur:],
            )
            if m_glue:
                cur += m_glue.end()
            i = cur
            continue

        # Consume all optional [...] and required {...} arguments
        known_skip = cmd in _SILENT_SKIP_CMD_NAMES
        while cur < n:
            while cur < n and cleaned[cur].isspace():
                cur += 1
            if cur < n and cleaned[cur] == "[":
                opt, next_cur = _read_balanced_group(cleaned, cur, "[", "]")
                if opt is None:
                    break
                cur = next_cur
            elif cur < n and cleaned[cur] == "{":
                arg, next_cur = _read_balanced_group(cleaned, cur, "{", "}")
                if arg is None:
                    break
                if not known_skip and _looks_like_prose_arg(arg):
                    return False
                cur = next_cur
            else:
                break
        i = cur

    return saw_command


def _resolve_tex_include(root_dir: Path, current_file: Path, target: str) -> Optional[Path]:
    target = target.strip()
    if not target:
        return None
    candidates = [target] if target.endswith(".tex") else [f"{target}.tex", target]
    for cand in candidates:
        p1 = (root_dir / cand).resolve()
        if p1.exists() and p1.is_file():
            return p1
        p2 = (current_file.parent / cand).resolve()
        if p2.exists() and p2.is_file():
            return p2
    return None


def _collect_preamble_text(root_dir: Path, main_tex_path: Path, visited: Optional[Set[Path]] = None) -> str:
    if visited is None:
        visited = set()
    resolved = main_tex_path.resolve()
    if resolved in visited or not resolved.exists():
        return ""
    visited.add(resolved)

    text = strip_latex_comments(resolved.read_text(encoding="utf-8", errors="ignore"))
    doc_idx = text.find("\\begin{document}")
    preamble = text[:doc_idx] if doc_idx != -1 else text

    expanded_parts: List[str] = []
    for line in preamble.splitlines():
        m = _INPUT_CMD_RE.match(line)
        if m:
            inc = _resolve_tex_include(root_dir, resolved, m.group(1))
            if inc:
                expanded_parts.append(_collect_preamble_text(root_dir, inc, visited))
                continue
        expanded_parts.append(line)
    return "\n".join(expanded_parts)


def extract_theorem_envs_from_preamble(preamble: str) -> Dict[str, str]:
    """Scan \\newtheorem{env}{Label} declarations in preamble and merge with standard theorem defaults."""
    envs = dict(_DEFAULT_THEOREM_LABELS)
    th_re = re.compile(r"\\newtheorem\*?")
    pos = 0
    while True:
        m = th_re.search(preamble, pos)
        if not m:
            break
        cur = m.end()
        env_name, cur = _read_balanced_group(preamble, cur, "{", "}")
        if not env_name:
            pos = m.end()
            continue
        opt_counter, next_cur = _read_balanced_group(preamble, cur, "[", "]")
        if opt_counter is not None:
            cur = next_cur
        label, cur = _read_balanced_group(preamble, cur, "{", "}")
        if label:
            clean_env = env_name.strip()
            clean_label = unwrap_texorpdfstring(label).strip()
            if clean_env and clean_label:
                envs[clean_env] = clean_label
                envs[f"{clean_env}*"] = clean_label
        pos = max(m.end(), cur)
    return envs


def _format_theorem_badge(env_name: str, label: str, opt_title: str = "") -> str:
    base_key = label.strip().lower()
    zh = _THEOREM_ZH_PREFIX.get(base_key) or _THEOREM_ZH_PREFIX.get(env_name.rstrip("*").lower())
    if not zh and env_name == "IEEEproof":
        zh = "证明"
    prefix = f"{zh} ({label})" if zh and zh.lower() != label.lower() else (zh or label)
    clean_opt = unwrap_texorpdfstring(opt_title).strip()
    if clean_opt:
        clean_opt = _INLINE_REF_RE.sub(
            lambda m: "§" + (re.search(r"\{([^}]+)\}", m.group(0)).group(1) if re.search(r"\{([^}]+)\}", m.group(0)) else ""),
            clean_opt,
        )
        clean_opt = clean_inline_tex(clean_opt).replace("$", "").strip()
        return f"{prefix} · {clean_opt}"
    return prefix


def extract_preamble_macros(root_dir: Path, main_tex: str) -> Dict[str, str]:
    """Extract \\newcommand / \\renewcommand / \\providecommand / \\DeclareMathOperator for KaTeX."""
    preamble = _collect_preamble_text(root_dir, root_dir / main_tex)
    macros: Dict[str, str] = {}

    cmd_re = re.compile(r"\\(?:re|provide)?newcommand\*?")
    pos = 0
    while True:
        m = cmd_re.search(preamble, pos)
        if not m:
            break
        cur = m.end()
        while cur < len(preamble) and preamble[cur].isspace():
            cur += 1
        if cur < len(preamble) and preamble[cur] == "{":
            name, cur = _read_balanced_group(preamble, cur, "{", "}")
        elif cur < len(preamble) and preamble[cur] == "\\":
            nm = re.match(r"\\[a-zA-Z@]+", preamble[cur:])
            if nm:
                name = nm.group(0)
                cur += len(name)
            else:
                name = None
        else:
            name = None

        if not name or not name.strip().startswith("\\"):
            pos = m.end()
            continue
        name = name.strip()

        nargs_str, next_cur = _read_balanced_group(preamble, cur, "[", "]")
        if nargs_str is not None:
            cur = next_cur
            default_opt, next_cur2 = _read_balanced_group(preamble, cur, "[", "]")
            if default_opt is not None:
                pos = next_cur2
                continue

        body, next_cur = _read_balanced_group(preamble, cur, "{", "}")
        if body is not None:
            macros[name] = body.strip()
            pos = next_cur
        else:
            pos = m.end()

    op_re = re.compile(r"\\DeclareMathOperator(\*)?")
    pos = 0
    while True:
        m = op_re.search(preamble, pos)
        if not m:
            break
        starred = bool(m.group(1))
        cur = m.end()
        name, cur = _read_balanced_group(preamble, cur, "{", "}")
        if not name:
            pos = m.end()
            continue
        body, cur = _read_balanced_group(preamble, cur, "{", "}")
        if body is not None:
            op_cmd = "\\operatorname*" if starred else "\\operatorname"
            macros[name.strip()] = f"{op_cmd}{{{body.strip()}}}"
            pos = cur
        else:
            pos = m.end()

    return macros


def _extract_caption_with_subfloats(env_text: str) -> Optional[str]:
    """Extract main float caption AND merge subfigure/subtable/\\subfloat/\\subcaption descriptions."""
    cleaned = strip_latex_comments(env_text)
    sub_spans: List[Tuple[int, int]] = []
    sub_captions: List[str] = []

    # 1. Extract captions inside \begin{subfigure} / \begin{subtable}
    sub_env_re = re.compile(r"\\begin\{(subfigure|subtable)\}([\s\S]*?)\\end\{\1\}")
    for m in sub_env_re.finditer(cleaned):
        sub_spans.append((m.start(), m.end()))
        body = m.group(2)
        cm = re.search(r"\\(?:sub)?caption\*?(?:\[[^\]]*\])?", body)
        if cm:
            val, _ = _read_balanced_group(body, cm.end(), "{", "}")
            if val and val.strip():
                sub_captions.append(val.strip())

    def _in_sub_span(idx: int) -> bool:
        return any(s <= idx < e for s, e in sub_spans)

    # 2. Extract \subfloat[sub-cap]{...} and \subfigure[sub-cap]{...}
    sf_re = re.compile(r"\\(?:subfloat|subfigure)\*?(?![a-zA-Z@])")
    for m in sf_re.finditer(cleaned):
        if _in_sub_span(m.start()):
            continue
        cur = m.end()
        opt1, cur1 = _read_balanced_group(cleaned, cur, "[", "]")
        if opt1 is not None:
            opt2, _ = _read_balanced_group(cleaned, cur1, "[", "]")
            chosen = (opt2 if opt2 is not None and opt2.strip() else opt1).strip()
            if chosen:
                sub_captions.append(chosen)

    # 3. Extract \subcaption{...} outside subfigure envs (e.g. inside minipage)
    sc_re = re.compile(r"\\subcaption\*?(?:\[[^\]]*\])?(?![a-zA-Z@])")
    for m in sc_re.finditer(cleaned):
        if _in_sub_span(m.start()):
            continue
        val, _ = _read_balanced_group(cleaned, m.end(), "{", "}")
        if val and val.strip():
            sub_captions.append(val.strip())

    # 4. Extract main \caption{...} or \TitleOfAlgo{...} outside sub-envs
    main_cap: Optional[str] = None
    cap_re = re.compile(r"\\(?:caption|TitleOfAlgo)\*?(?:\[[^\]]*\])?(?![a-zA-Z@])")
    for m in cap_re.finditer(cleaned):
        if _in_sub_span(m.start()):
            continue
        val, _ = _read_balanced_group(cleaned, m.end(), "{", "}")
        if val and val.strip():
            main_cap = val.strip()
            break

    # 5. Merge sub-captions cleanly into main caption without duplicating existing ones
    if not sub_captions:
        return main_cap

    formatted_subs: List[str] = []
    main_norm = re.sub(r"\s+", " ", main_cap or "").lower()
    for idx, sc in enumerate(sub_captions):
        sc_clean = re.sub(r"\s+", " ", sc).strip()
        if not sc_clean:
            continue
        if main_norm and sc_clean.lower() in main_norm:
            continue
        if re.match(r"^\(?[a-zA-Z0-9]\)", sc_clean):
            formatted_subs.append(sc_clean)
        else:
            letter = chr(ord("a") + (idx % 26))
            formatted_subs.append(f"({letter}) {sc_clean}")

    if main_cap and formatted_subs:
        return f"{main_cap} " + "; ".join(formatted_subs)
    if main_cap:
        return main_cap
    if formatted_subs:
        return "; ".join(formatted_subs)
    return None


def _format_algorithm_pseudocode(raw_blk: str, env_name: str) -> str:
    """Extract and pretty-format readable monospace pseudocode from algorithm/algorithm2e/algorithmic/algpseudocode."""
    text = strip_latex_comments(raw_blk).strip()
    # Strip outer \begin{env_name}[opt] and \end{env_name}
    text = re.sub(rf"^\\begin\{{{re.escape(env_name)}\}}(?:\[[^\]]*\])?", "", text)
    text = re.sub(rf"\\end\{{{re.escape(env_name)}\}}\s*$", "", text)

    # Remove caption/title/label directives (caption is rendered separately as translatable header)
    for cmd in ("caption", "TitleOfAlgo", "label"):
        pat = re.compile(rf"\\{cmd}\*?(?:\[[^\]]*\])?")
        while True:
            m = pat.search(text)
            if not m:
                break
            val, end_pos = _read_balanced_group(text, m.end(), "{", "}")
            if val is None:
                break
            text = text[: m.start()] + text[end_pos:]

    # Strip nested algorithmic / algpseudocode wrapper tags & layout switches
    text = re.sub(r"\\begin\{(?:algorithmic|algpseudocode)\}(?:\[[^\]]*\])?", "", text)
    text = re.sub(r"\\end\{(?:algorithmic|algpseudocode)\}", "", text)
    text = re.sub(
        r"\\(?:scriptsize|footnotesize|small|normalsize|centering|SetAlgoLined|DontPrintSemicolon|"
        r"SetKwInput|SetKwInOut|SetKwFunction|LinesNumbered|KwSty)\b(?:\{[^}]*\})*",
        "",
        text,
    )

    out_lines: List[str] = []
    indent = 0

    def _clean_algo_expr(expr: str) -> str:
        s = expr.replace("\\;", "").replace("\\,", " ").replace("~", " ")
        s = re.sub(r"\\(?:Comment|COMMENT|tcp|tcc)\*?\{([^{}]+)\}", r"  // \1", s)
        s = re.sub(r"\\(?:texttt|textbf|textit|emph|textsf|textsc|mathrm)\{([^{}]+)\}", r"\1", s)
        s = re.sub(r"\{\\(?:bfseries|itshape|rmfamily|sffamily|ttfamily|bf|it|em|sc)\s+([^{}]+)\}", r"\1", s)
        return re.sub(r"\s+", " ", s).strip()

    for raw_line in text.splitlines():
        s = raw_line.strip()
        if not s:
            continue

        # Close-block keywords reduce indent before printing
        if re.match(r"^\\(?:ENDFOR|EndFor)\b", s):
            indent = max(0, indent - 1)
            out_lines.append("  " * indent + "end for")
            continue
        if re.match(r"^\\(?:ENDWHILE|EndWhile)\b", s):
            indent = max(0, indent - 1)
            out_lines.append("  " * indent + "end while")
            continue
        if re.match(r"^\\(?:ENDIF|EndIf)\b", s):
            indent = max(0, indent - 1)
            out_lines.append("  " * indent + "end if")
            continue
        if re.match(r"^\\(?:ENDFUNCTION|EndFunction|ENDPROCEDURE|EndProcedure)\b", s):
            indent = max(0, indent - 1)
            out_lines.append("  " * indent + "end")
            continue
        if re.match(r"^\\(?:ELSIF|ElsIf|ELSEIF)\b", s):
            cur_ind = max(0, indent - 1)
            cond, _ = _read_balanced_group(s, re.match(r"^\\[a-zA-Z]+", s).end(), "{", "}")  # type: ignore[union-attr]
            out_lines.append("  " * cur_ind + f"else if {_clean_algo_expr(cond or '')} then")
            continue
        if re.match(r"^\\(?:ELSE|Else)\b", s):
            cur_ind = max(0, indent - 1)
            out_lines.append("  " * cur_ind + "else")
            continue

        # Open-block keywords
        m_for = re.match(r"^\\(?:FORALL|ForAll|FOR|For|ForEach)\b", s)
        if m_for:
            cond, _ = _read_balanced_group(s, m_for.end(), "{", "}")
            kw = "for all" if "all" in m_for.group(0).lower() else "for"
            out_lines.append("  " * indent + f"{kw} {_clean_algo_expr(cond or s[m_for.end():])} do")
            indent += 1
            continue

        m_while = re.match(r"^\\(?:WHILE|While)\b", s)
        if m_while:
            cond, _ = _read_balanced_group(s, m_while.end(), "{", "}")
            out_lines.append("  " * indent + f"while {_clean_algo_expr(cond or s[m_while.end():])} do")
            indent += 1
            continue

        m_if = re.match(r"^\\(?:IF|If)\b", s)
        if m_if:
            cond, end_c = _read_balanced_group(s, m_if.end(), "{", "}")
            body_arg, _ = _read_balanced_group(s, end_c, "{", "}")
            if body_arg is not None:
                # algorithm2e inline \If{cond}{body}
                out_lines.append("  " * indent + f"if {_clean_algo_expr(cond or '')} then")
                out_lines.append("  " * (indent + 1) + _clean_algo_expr(body_arg))
                out_lines.append("  " * indent + "end if")
            else:
                out_lines.append("  " * indent + f"if {_clean_algo_expr(cond or s[m_if.end():])} then")
                indent += 1
            continue

        m_req = re.match(r"^\\(?:REQUIRE|Require|KwIn|KwData)\b", s)
        if m_req:
            arg, _ = _read_balanced_group(s, m_req.end(), "{", "}")
            body = arg if arg is not None else s[m_req.end() :]
            out_lines.append("  " * indent + f"Input: {_clean_algo_expr(body)}")
            continue

        m_ens = re.match(r"^\\(?:ENSURE|Ensure|KwOut|KwResult)\b", s)
        if m_ens:
            arg, _ = _read_balanced_group(s, m_ens.end(), "{", "}")
            body = arg if arg is not None else s[m_ens.end() :]
            out_lines.append("  " * indent + f"Output: {_clean_algo_expr(body)}")
            continue

        m_ret = re.match(r"^\\(?:RETURN|Return|KwRet)\b", s)
        if m_ret:
            arg, _ = _read_balanced_group(s, m_ret.end(), "{", "}")
            body = arg if arg is not None else s[m_ret.end() :]
            out_lines.append("  " * indent + f"return {_clean_algo_expr(body)}")
            continue

        m_st = re.match(r"^\\(?:STATE|State)\b", s)
        if m_st:
            out_lines.append("  " * indent + _clean_algo_expr(s[m_st.end() :]))
            continue

        m_fn = re.match(r"^\\(?:FUNCTION|Function|PROCEDURE|Procedure)\b", s)
        if m_fn:
            fn_name, end_n = _read_balanced_group(s, m_fn.end(), "{", "}")
            fn_args, _ = _read_balanced_group(s, end_n, "{", "}")
            out_lines.append(
                "  " * indent + f"function {_clean_algo_expr(fn_name or '')}({_clean_algo_expr(fn_args or '')})"
            )
            indent += 1
            continue

        cleaned_line = _clean_algo_expr(s)
        if cleaned_line:
            out_lines.append("  " * indent + cleaned_line)

    return "\n".join(out_lines).strip()


def _extract_code_listing(raw_blk: str, env_name: str) -> Tuple[Optional[str], Optional[str], str, str]:
    """Extract (caption, label, raw_code_body, language) from lstlisting / minted / verbatim."""
    m_begin = re.match(rf"^\s*\\begin\{{{re.escape(env_name)}\}}", raw_blk)
    cur = m_begin.end() if m_begin else 0
    caption: Optional[str] = None
    label: Optional[str] = None
    language = ""

    opt_str, next_cur = _read_balanced_group(raw_blk, cur, "[", "]")
    if opt_str is not None:
        cur = next_cur
        # Parse key=val pairs inside [...] options (supports caption={...} or caption=...)
        cm = re.search(r"\bcaption\s*=\s*", opt_str)
        if cm:
            val, _ = _read_balanced_group(opt_str, cm.end(), "{", "}")
            if val is not None:
                caption = val.strip()
            else:
                caption = opt_str[cm.end() :].split(",", 1)[0].strip()
        lm = re.search(r"\blabel\s*=\s*", opt_str)
        if lm:
            val, _ = _read_balanced_group(opt_str, lm.end(), "{", "}")
            if val is not None:
                label = val.strip()
            else:
                label = opt_str[lm.end() :].split(",", 1)[0].strip()
        lang_m = re.search(r"\blanguage\s*=\s*\{?([A-Za-z0-9+#_-]+)\}?", opt_str)
        if lang_m:
            language = lang_m.group(1).strip()

    if env_name == "minted":
        lang_arg, next_cur2 = _read_balanced_group(raw_blk, cur, "{", "}")
        if lang_arg is not None:
            language = lang_arg.strip()
            cur = next_cur2

    body = raw_blk[cur:]
    body = re.sub(rf"\\end\{{{re.escape(env_name)}\}}\s*$", "", body)
    return caption, label, body.strip("\n"), language


def _mask_inline_math(text: str, placeholders: Dict[str, Dict[str, str]], counters: Dict[str, int]) -> str:
    """Replace inline math ($...$, $$...$$, and \\(...\\)) with [M1], [M2], ... deterministically."""
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and not _is_escaped(text, i) and i + 1 < n and text[i + 1] == "(":
            end = text.find("\\)", i + 2)
            if end != -1:
                inner = text[i + 2 : end].strip()
                counters["M"] += 1
                pid = f"[M{counters['M']}]"
                placeholders[pid] = {"kind": "math", "raw": text[i : end + 2], "value": inner}
                out.append(pid)
                i = end + 2
                continue
        if ch == "$" and not _is_escaped(text, i):
            if i + 1 < n and text[i + 1] == "$":
                end = text.find("$$", i + 2)
                if end != -1:
                    inner = text[i + 2 : end].strip()
                    counters["M"] += 1
                    pid = f"[M{counters['M']}]"
                    placeholders[pid] = {"kind": "math", "raw": text[i : end + 2], "value": inner}
                    out.append(pid)
                    i = end + 2
                    continue
            else:
                j = i + 1
                while j < n:
                    if text[j] == "$" and not _is_escaped(text, j):
                        break
                    j += 1
                if j < n and text[j] == "$":
                    inner = text[i + 1 : j].strip()
                    counters["M"] += 1
                    pid = f"[M{counters['M']}]"
                    placeholders[pid] = {"kind": "math", "raw": text[i : j + 1], "value": inner}
                    out.append(pid)
                    i = j + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _expand_zero_arg_text_macro(body: str) -> str:
    """Extract readable text from simple text macros like \\textsc{PaperFlow}."""
    m = re.match(r"^\\(?:textsc|textbf|textit|texttt|text|mathrm)\{(.+)\}$", body.strip())
    return m.group(1) if m else body.strip()


def mask_latex_text(
    raw_text: str,
    macros: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, Dict[str, str]], str]:
    """Strip comments/labels/layout hints, mask math/cites/refs/macros, and apply Layer-1 universal inline TeX cleanup."""
    cleaned = strip_latex_comments(raw_text)
    cleaned = unwrap_texorpdfstring(cleaned)
    cleaned = unwrap_ieeeparstart(cleaned)
    cleaned = _LABEL_RE.sub("", cleaned)

    placeholders: Dict[str, Dict[str, str]] = {}
    counters = {"M": 0, "C": 0, "R": 0, "K": 0}

    # 1. Inline math (protects math-mode \\, \,, \_, etc.)
    text = _mask_inline_math(cleaned, placeholders, counters)

    # 2. Citations
    def _repl_cite(m: re.Match[str]) -> str:
        raw = m.group(0)
        keys = re.search(r"\{([^}]+)\}", raw)
        val = keys.group(1).strip() if keys else raw
        counters["C"] += 1
        pid = f"[C{counters['C']}]"
        placeholders[pid] = {"kind": "cite", "raw": raw, "value": val}
        return pid

    text = _INLINE_CITE_RE.sub(_repl_cite, text)

    # 3. Cross references
    def _repl_ref(m: re.Match[str]) -> str:
        raw = m.group(0)
        keys = re.search(r"\{([^}]+)\}", raw)
        val = keys.group(1).strip() if keys else raw
        counters["R"] += 1
        pid = f"[R{counters['R']}]"
        placeholders[pid] = {"kind": "ref", "raw": raw, "value": val}
        return pid

    text = _INLINE_REF_RE.sub(_repl_ref, text)

    # 4. Known zero-arg custom macros (e.g. \sysname or \sysname{})
    if macros:
        zero_arg_names = [
            name for name, body in macros.items()
            if "#1" not in body
            and name.startswith("\\")
            and len(name) > 2
            and name[1:] not in _SILENT_SKIP_CMD_NAMES
            and name[1:] not in _PROSE_WRAPPER_CMDS
            and name not in ("\\and", "\\sep", "\\top", "\\bot", "\\qed")
        ]
        zero_arg_names.sort(key=len, reverse=True)
        for name in zero_arg_names:
            pattern = re.compile(re.escape(name) + r"(?:\{\})?(?![a-zA-Z@])")
            readable = _expand_zero_arg_text_macro(macros[name])

            def _repl_macro(m: re.Match[str], _readable: str = readable) -> str:
                counters["K"] += 1
                pid = f"[K{counters['K']}]"
                placeholders[pid] = {"kind": "macro", "raw": m.group(0), "value": _readable}
                return pid

            text = pattern.sub(_repl_macro, text)

    # 5. Layer-1 universal inline TeX reduction (\\, \\[4pt], \newline, ~, \textbf, \textcolor, quotes, dashes, escapes)
    skeleton = clean_inline_tex(text)
    skeleton_hash = hashlib.sha256(skeleton.encode("utf-8")).hexdigest()
    return skeleton, placeholders, skeleton_hash


def restore_placeholders(
    translated_skeleton: str,
    placeholders: Dict[str, Dict[str, str]],
) -> RestoreResult:
    """Restore placeholders with full-width/space tolerance and verify placeholder integrity."""
    found_counter: Counter[str] = Counter()

    def _canonicalize_match(m: re.Match[str]) -> str:
        pid = f"[{m.group(1).upper()}{int(m.group(2))}]"
        found_counter[pid] += 1
        return pid

    normalized = _TOLERANT_PLACEHOLDER_RE.sub(_canonicalize_match, translated_skeleton)

    expected_keys = list(placeholders.keys())
    missing = [k for k in expected_keys if found_counter[k] == 0]
    unexpected = [k for k in found_counter if k not in placeholders]
    duplicated = [k for k, cnt in found_counter.items() if k in placeholders and cnt > 1]
    integrity_ok = (len(missing) == 0) and (len(unexpected) == 0)

    segments: List[RenderedSegment] = []
    restored_parts: List[str] = []
    last_idx = 0

    for m in _TOLERANT_PLACEHOLDER_RE.finditer(normalized):
        if m.start() > last_idx:
            chunk = normalized[last_idx : m.start()]
            segments.append(RenderedSegment(kind="text", value=chunk, raw=chunk))
            restored_parts.append(chunk)
        pid = f"[{m.group(1).upper()}{int(m.group(2))}]"
        if pid in placeholders:
            meta = placeholders[pid]
            segments.append(
                RenderedSegment(
                    kind=meta["kind"],  # type: ignore[arg-type]
                    value=meta["value"],
                    raw=meta["raw"],
                    placeholder_id=pid,
                )
            )
            restored_parts.append(meta["raw"])
        else:
            segments.append(RenderedSegment(kind="text", value=pid, raw=pid))
            restored_parts.append(pid)
        last_idx = m.end()

    if last_idx < len(normalized):
        tail = normalized[last_idx:]
        segments.append(RenderedSegment(kind="text", value=tail, raw=tail))
        restored_parts.append(tail)

    if missing:
        segments.append(RenderedSegment(kind="text", value=" ", raw=" "))
        for pid in missing:
            meta = placeholders[pid]
            segments.append(
                RenderedSegment(
                    kind=meta["kind"],  # type: ignore[arg-type]
                    value=meta["value"],
                    raw=meta["raw"],
                    placeholder_id=pid,
                )
            )
            restored_parts.append(" " + meta["raw"])

    return RestoreResult(
        normalized_skeleton=normalized,
        restored_text="".join(restored_parts),
        segments=segments,
        integrity_ok=integrity_ok,
        missing=missing,
        unexpected=unexpected,
        duplicated=duplicated,
    )


def _heading_level(cmd: str) -> int:
    return {
        "part": 0,
        "chapter": 1,
        "section": 1,
        "subsection": 2,
        "bmhead": 2,
        "subsubsection": 3,
        "paragraph": 4,
    }.get(cmd, 2)


def _collect_multiline_brace_cmd(
    raw_lines: List[str],
    start_idx: int,
    max_lines: int = 24,
    skip_req_args: int = 0,
) -> Tuple[Optional[str], int, str, str]:
    """Read a braced command argument across multiple lines, returning (inner, end_idx, raw_blk, tail_after_brace)."""
    n = len(raw_lines)
    acc: List[str] = []
    i = start_idx
    while i < n:
        acc.append(raw_lines[i])
        joined = "\n".join(acc)
        cleaned = strip_latex_comments(joined)
        m_cmd = re.match(r"^\s*\\[a-zA-Z@]+\*?", cleaned)
        cur = m_cmd.end() if m_cmd else 0
        # Skip optional [...]
        while True:
            opt, next_cur = _read_balanced_group(cleaned, cur, "[", "]")
            if opt is None:
                break
            cur = next_cur
        # Skip required leading args (e.g. \captionof{figure}{caption})
        ok = True
        for _ in range(skip_req_args):
            skipped, next_cur = _read_balanced_group(cleaned, cur, "{", "}")
            if skipped is None:
                ok = False
                break
            cur = next_cur
            # Skip any optional [...] between required args (e.g. \captionof{figure}[short]{caption})
            opt2, next_cur2 = _read_balanced_group(cleaned, cur, "[", "]")
            if opt2 is not None:
                cur = next_cur2
        if ok:
            inner, end_pos = _read_balanced_group(cleaned, cur, "{", "}")
            if inner is not None:
                tail = cleaned[end_pos:].strip()
                return inner, i, joined, tail
        i += 1
        if i - start_idx > max_lines:
            break
    return None, start_idx, raw_lines[start_idx], ""


def _clean_keywords_text(inner: str) -> str:
    """Normalize keyword list separators (\\sep in Elsevier, \\and in Springer LLNCS) into commas."""
    text = re.sub(r"\s*\\(?:sep|and)\b\s*", ", ", inner)
    text = re.sub(r"\s*,\s*,+", ", ", text)
    return text.strip(" ,;")


def _is_silent_skip_line(stripped: str) -> bool:
    """Return True if line is a standalone layout/author/metadata command to ignore silently."""
    if not stripped:
        return False
    if stripped == "]":
        return True
    if re.match(r"^\\twocolumn(?:\s*\[)?\s*$", stripped):
        return True
    m = re.match(r"^\\([a-zA-Z@]+)\*?", stripped)
    if not m:
        return False
    cmd = m.group(1)
    if cmd in _SILENT_SKIP_CMD_NAMES:
        if cmd == "noindent":
            rest = stripped[len("\\noindent") :].strip()
            return not bool(rest)
        return True
    return False


def _consume_silent_command(raw_lines: List[str], start_idx: int) -> int:
    """Advance past a skipped command even if its {...} argument spans multiple lines."""
    line = strip_latex_comments(raw_lines[start_idx])
    depth = line.count("{") - line.count("}")
    i = start_idx
    while depth > 0 and i + 1 < len(raw_lines) and (i - start_idx) < 40:
        i += 1
        nxt = strip_latex_comments(raw_lines[i])
        depth += nxt.count("{") - nxt.count("}")
    return i


def _capture_env_block(raw_lines: List[str], start_idx: int, env_name: str) -> Tuple[int, str]:
    """Capture lines from \\begin{env_name} through its matching \\end{env_name} (nesting-aware)."""
    n = len(raw_lines)
    begin_tok = f"\\begin{{{env_name}}}"
    end_tok = f"\\end{{{env_name}}}"
    env_lines = [raw_lines[start_idx]]
    first_clean = strip_latex_comments(raw_lines[start_idx])
    depth = first_clean.count(begin_tok) - first_clean.count(end_tok)
    i = start_idx
    while depth > 0 and i + 1 < n:
        i += 1
        env_lines.append(raw_lines[i])
        clean = strip_latex_comments(raw_lines[i])
        depth += clean.count(begin_tok) - clean.count(end_tok)
    return i, "\n".join(env_lines)


def _parse_lines(
    *,
    root_dir: Path,
    resolved_file: Path,
    rel_file: str,
    raw_lines: List[str],
    base_line_no: int,
    macros: Dict[str, str],
    theorem_envs: Dict[str, str],
    blocks: List[ParsedBlock],
    visited: Set[Path],
    in_document: bool,
    next_id_fn: Any,
) -> None:
    i = 0
    n = len(raw_lines)
    doc_active = in_document
    para_buf: List[Tuple[int, str]] = []
    para_kind = "paragraph"
    env_ctx: Optional[Dict[str, Any]] = None

    def _emit_paragraph(buf_lines: List[Tuple[int, str]], kind: str = "paragraph") -> None:
        nonlocal env_ctx
        if not buf_lines:
            return
        start_l = buf_lines[0][0]
        end_l = buf_lines[-1][0]
        raw_tex = "\n".join(text for _, text in buf_lines).strip()
        if not raw_tex:
            return
        # Layer-1 universal non-prose control block filter
        if is_non_prose_control_block(raw_tex):
            return
        no_comment = strip_latex_comments(raw_tex).strip()
        lbl_m = _LABEL_RE.search(no_comment)
        label = lbl_m.group(1) if lbl_m else None
        if _LABEL_RE.sub("", no_comment).strip() == "":
            return
        skeleton, placeholders, sk_hash = mask_latex_text(raw_tex, macros)
        if not skeleton:
            return

        effective_kind = kind
        eff_env_name: Optional[str] = None
        eff_env_title: Optional[str] = None
        if env_ctx is not None:
            eff_env_name = env_ctx["env_name"]
            if effective_kind == "paragraph":
                effective_kind = env_ctx["kind"]
            if not env_ctx["header_emitted"]:
                eff_env_title = env_ctx["title"]
                env_ctx["header_emitted"] = True
                if not label and env_ctx.get("pending_label"):
                    label = env_ctx["pending_label"]
                    env_ctx["pending_label"] = None

        blocks.append(
            ParsedBlock(
                block_id=next_id_fn(),
                file=rel_file,
                kind=effective_kind,
                start_line=start_l,
                end_line=end_l,
                raw_tex=raw_tex,
                translatable=True,
                skeleton_text=skeleton,
                skeleton_hash=sk_hash,
                placeholders=placeholders,
                label=label,
                env_name=eff_env_name,
                env_title=eff_env_title,
            )
        )

    def _emit_title_cmd(idx: int) -> int:
        line_no = base_line_no + idx
        inner, end_i, raw_blk, tail = _collect_multiline_brace_cmd(raw_lines, idx, max_lines=20)
        if inner is not None:
            sk, ph, sk_hash = mask_latex_text(inner.strip(), macros)
            if sk:
                lbl_m = _LABEL_RE.search(tail) or _LABEL_RE.search(inner)
                blocks.append(
                    ParsedBlock(
                        block_id=next_id_fn(),
                        file=rel_file,
                        kind="title",
                        start_line=line_no,
                        end_line=base_line_no + end_i,
                        raw_tex=raw_blk,
                        translatable=True,
                        skeleton_text=sk,
                        skeleton_hash=sk_hash,
                        placeholders=ph,
                        label=lbl_m.group(1) if lbl_m else None,
                        level=0,
                    )
                )
            return end_i + 1
        return idx + 1

    def _emit_keywords_cmd(idx: int) -> int:
        line_no = base_line_no + idx
        inner, end_i, raw_blk, _ = _collect_multiline_brace_cmd(raw_lines, idx, max_lines=20)
        if inner is not None:
            cleaned_kw = _clean_keywords_text(inner)
            sk, ph, sk_hash = mask_latex_text(cleaned_kw, macros)
            if sk:
                blocks.append(
                    ParsedBlock(
                        block_id=next_id_fn(),
                        file=rel_file,
                        kind="keywords",
                        start_line=line_no,
                        end_line=base_line_no + end_i,
                        raw_tex=raw_blk,
                        translatable=False,
                        skeleton_text=sk,
                        skeleton_hash=sk_hash,
                        placeholders=ph,
                    )
                )
            return end_i + 1
        return idx + 1

    def _emit_abstract_cmd(idx: int) -> int:
        line_no = base_line_no + idx
        inner, end_i, raw_blk, _ = _collect_multiline_brace_cmd(raw_lines, idx, max_lines=160)
        if inner is not None:
            sk, ph, sk_hash = mask_latex_text(inner.strip(), macros)
            if sk:
                blocks.append(
                    ParsedBlock(
                        block_id=next_id_fn(),
                        file=rel_file,
                        kind="abstract",
                        start_line=line_no,
                        end_line=base_line_no + end_i,
                        raw_tex=raw_blk,
                        translatable=True,
                        skeleton_text=sk,
                        skeleton_hash=sk_hash,
                        placeholders=ph,
                    )
                )
            return end_i + 1
        return idx + 1

    def _recurse_wrapper_macro(idx: int) -> int:
        """Recursively parse inner lines of \\IEEEtitleabstractindextext{...} or \\IEEEraisesectionheading{...}."""
        inner, end_i, _, _ = _collect_multiline_brace_cmd(raw_lines, idx, max_lines=200)
        if inner is not None:
            inner_lines = inner.splitlines()
            _parse_lines(
                root_dir=root_dir,
                resolved_file=resolved_file,
                rel_file=rel_file,
                raw_lines=inner_lines,
                base_line_no=base_line_no + idx,
                macros=macros,
                theorem_envs=theorem_envs,
                blocks=blocks,
                visited=visited,
                in_document=True,
                next_id_fn=next_id_fn,
            )
            return end_i + 1
        return idx + 1

    while i < n:
        line_no = base_line_no + i
        line = raw_lines[i]
        stripped = strip_latex_comments(line).strip()

        # Preamble scan (before \begin{document})
        if not doc_active:
            if _TITLE_CMD_RE.match(stripped):
                i = _emit_title_cmd(i)
                continue
            if _WRAPPER_MACRO_RE.match(stripped):
                i = _recurse_wrapper_macro(i)
                continue
            if _ABSTRACT_CMD_RE.match(stripped):
                i = _emit_abstract_cmd(i)
                continue
            if _KEYWORDS_CMD_RE.match(stripped):
                i = _emit_keywords_cmd(i)
                continue
            if "\\begin{document}" in stripped:
                doc_active = True
            i += 1
            continue

        if "\\end{document}" in stripped:
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            break

        # Blank line flushes current paragraph
        if not stripped:
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            if para_kind == "list_item":
                para_kind = "paragraph"
            i += 1
            continue

        # Handle inline \twocolumn[ followed by content on same line
        if re.match(r"^\\twocolumn\s*\[", stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            rest = re.sub(r"^\\twocolumn\s*\[", "", stripped).strip()
            if not rest:
                i += 1
                continue
            stripped = rest
            line = rest

        # \input / \include / \subfile
        m_inc = _INPUT_CMD_RE.match(stripped)
        if m_inc:
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            inc_path = _resolve_tex_include(root_dir, resolved_file, m_inc.group(1))
            if inc_path:
                _parse_single_file(
                    root_dir=root_dir,
                    file_path=inc_path,
                    macros=macros,
                    theorem_envs=theorem_envs,
                    blocks=blocks,
                    visited=visited,
                    in_document=True,
                )
            i += 1
            continue

        # IEEE wrapper macros (\IEEEtitleabstractindextext, \IEEEraisesectionheading)
        if _WRAPPER_MACRO_RE.match(stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            i = _recurse_wrapper_macro(i)
            continue

        # Top-venue titles inside document body (\icmltitle, \title, \iclrtitle, \ctitle, etc.)
        if _TITLE_CMD_RE.match(stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            i = _emit_title_cmd(i)
            continue

        # Command-style abstract (\abstract{...} in Springer / Nature)
        if _ABSTRACT_CMD_RE.match(stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            i = _emit_abstract_cmd(i)
            continue

        # Keywords command (\icmlkeywords, \keywords, \ckeywords, \ekeywords)
        if _KEYWORDS_CMD_RE.match(stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            i = _emit_keywords_cmd(i)
            continue

        # Standalone \captionof{figure|table}{...} (e.g. CVPR/ICCV \twocolumn[...] teaser figures)
        m_capof = _CAPTIONOF_CMD_RE.match(stripped)
        if m_capof:
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            cap_kind = m_capof.group(1)
            inner, end_i, raw_blk, tail = _collect_multiline_brace_cmd(
                raw_lines, i, max_lines=24, skip_req_args=1
            )
            if inner is not None:
                lbl_m = _LABEL_RE.search(tail) or _LABEL_RE.search(inner)
                sk, ph, sk_hash = mask_latex_text(inner.strip(), macros)
                if sk:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind=cap_kind,
                            start_line=line_no,
                            end_line=base_line_no + end_i,
                            raw_tex=raw_blk,
                            translatable=True,
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            label=lbl_m.group(1) if lbl_m else None,
                            caption_raw=inner.strip(),
                        )
                    )
                i = end_i + 1
                continue

        # Silently skip non-body layout & author control lines
        if _is_silent_skip_line(stripped):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            i = _consume_silent_command(raw_lines, i) + 1
            continue

        # Standalone \label line attaches to active theorem context or previous block
        if re.match(r"^\\label\{([^}]+)\}\s*$", stripped):
            lbl_val = _LABEL_RE.search(stripped).group(1)  # type: ignore[union-attr]
            if env_ctx is not None and not env_ctx["header_emitted"]:
                env_ctx["pending_label"] = lbl_val
            elif blocks and not blocks[-1].label:
                blocks[-1].label = lbl_val
            i += 1
            continue

        # Section heading (supports balanced braces, \texorpdfstring, and inline \label{...})
        m_sec = _SECTION_RE.match(stripped)
        if m_sec:
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            cmd = m_sec.group(1)
            inner, end_i, raw_blk, tail = _collect_multiline_brace_cmd(raw_lines, i, max_lines=16)
            if inner is not None:
                lbl_m = _LABEL_RE.search(tail) or _LABEL_RE.search(inner)
                sk, ph, sk_hash = mask_latex_text(inner.strip(), macros)
                if sk:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="heading",
                            start_line=line_no,
                            end_line=base_line_no + end_i,
                            raw_tex=raw_blk,
                            translatable=True,
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            label=lbl_m.group(1) if lbl_m else None,
                            level=_heading_level(cmd),
                        )
                    )
                i = end_i + 1
                continue

        # Display math \[ ... \]
        if stripped.startswith("\\["):
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            start_l = line_no
            math_lines = [line]
            while i < n and "\\]" not in raw_lines[i]:
                i += 1
                if i < n:
                    math_lines.append(raw_lines[i])
            end_l = base_line_no + min(i, n - 1)
            raw_blk = "\n".join(math_lines)
            inner = raw_blk.strip()
            if inner.startswith("\\["):
                inner = inner[2:]
            if inner.endswith("\\]"):
                inner = inner[:-2]
            blocks.append(
                ParsedBlock(
                    block_id=next_id_fn(),
                    file=rel_file,
                    kind="equation",
                    start_line=start_l,
                    end_line=end_l,
                    raw_tex=raw_blk,
                    translatable=False,
                    env_name=env_ctx["env_name"] if env_ctx else None,
                    math_content=inner.strip(),
                )
            )
            i += 1
            continue

        # \begin{env}
        m_env = _BEGIN_ENV_RE.match(stripped)
        if m_env:
            env_name = m_env.group(1)
            _emit_paragraph(para_buf, para_kind)
            para_buf = []

            # Silently skip author / metadata / CCSXML environments
            if env_name in _SILENT_SKIP_ENVS:
                end_i, _ = _capture_env_block(raw_lines, i, env_name)
                i = end_i + 1
                continue

            # Transparent structural containers (including Elsevier frontmatter!)
            if env_name in _TRANSPARENT_ENVS or env_name in _LIST_ENVS:
                i += 1
                continue

            # Abstract environments (abstract, cnabstract, enabstract)
            if env_name in _ABSTRACT_ENVS:
                para_kind = "abstract"
                abs_title = _ABSTRACT_ENVS[env_name]
                if abs_title:
                    env_ctx = {
                        "kind": "abstract",
                        "env_name": env_name,
                        "title": abs_title,
                        "header_emitted": False,
                        "pending_label": None,
                    }
                # Handle single-line \begin{abstract}...\end{abstract}
                after_b = stripped[m_env.end() :].strip()
                end_tok = f"\\end{{{env_name}}}"
                if after_b:
                    if end_tok in after_b:
                        body_inline = after_b.replace(end_tok, "").strip()
                        if body_inline:
                            _emit_paragraph([(line_no, body_inline)], "abstract")
                        para_kind = "paragraph"
                        if env_ctx and env_ctx["env_name"] == env_name:
                            env_ctx = None
                    else:
                        para_buf.append((line_no, after_b))
                i += 1
                continue

            # Keywords environments (keywords, keyword, IEEEkeywords, cnkeywords, enkeywords)
            if env_name in _KEYWORD_ENVS:
                start_l = line_no
                end_i, raw_blk = _capture_env_block(raw_lines, i, env_name)
                end_l = base_line_no + end_i
                inner = re.sub(rf"^\\begin\{{{re.escape(env_name)}\}}", "", raw_blk.strip())
                inner = re.sub(rf"\\end\{{{re.escape(env_name)}\}}$", "", inner).strip()
                cleaned_kw = _clean_keywords_text(inner)
                sk, ph, sk_hash = mask_latex_text(cleaned_kw, macros)
                if sk:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="keywords",
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=False,
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            env_name=env_name,
                        )
                    )
                i = end_i + 1
                continue

            # Structured prose environments (acks, ack, highlights)
            if env_name in _PROSE_SECTION_ENVS:
                env_ctx = {
                    "kind": "paragraph",
                    "env_name": env_name,
                    "title": _PROSE_SECTION_ENVS[env_name],
                    "header_emitted": False,
                    "pending_label": None,
                }
                after_b = stripped[m_env.end() :].strip()
                end_tok = f"\\end{{{env_name}}}"
                if after_b:
                    if end_tok in after_b:
                        body_inline = after_b.replace(end_tok, "").strip()
                        if body_inline:
                            _emit_paragraph([(line_no, body_inline)], "paragraph")
                        env_ctx = None
                    else:
                        para_buf.append((line_no, after_b))
                i += 1
                continue

            # Academic Theorem / Lemma / Proposition / Definition / Proof / IEEEproof environments
            if env_name in theorem_envs:
                display_label = theorem_envs[env_name]
                after_begin = stripped[m_env.end() :]
                opt_title, opt_end = _read_balanced_group(after_begin, 0, "[", "]")
                rest_same_line = after_begin[opt_end:].strip() if opt_title is not None else after_begin.strip()

                is_proof = env_name.rstrip("*") in ("proof", "IEEEproof")
                env_ctx = {
                    "kind": "proof" if is_proof else "theorem",
                    "env_name": env_name,
                    "title": _format_theorem_badge(env_name, display_label, opt_title or ""),
                    "header_emitted": False,
                    "pending_label": None,
                }
                if rest_same_line:
                    end_token = f"\\end{{{env_name}}}"
                    if end_token in rest_same_line:
                        body_inline = rest_same_line.replace(end_token, "").strip()
                        if body_inline:
                            _emit_paragraph([(line_no, body_inline)], env_ctx["kind"])
                        env_ctx = None
                    else:
                        para_buf.append((line_no, rest_same_line))
                i += 1
                continue

            # Capture full environment until matching \end{env_name}
            start_l = line_no
            end_i, raw_blk = _capture_env_block(raw_lines, i, env_name)
            end_l = base_line_no + end_i
            lbl_m = _LABEL_RE.search(raw_blk)
            label = lbl_m.group(1) if lbl_m else None

            if env_name in _MATH_ENVS:
                inner = re.sub(rf"^\\begin\{{{re.escape(env_name)}\}}", "", raw_blk.strip())
                inner = re.sub(rf"\\end\{{{re.escape(env_name)}\}}$", "", inner).strip()
                inner = _LABEL_RE.sub("", inner).strip()
                if env_name.startswith("align"):
                    math_render = f"\\begin{{aligned}}\n{inner}\n\\end{{aligned}}"
                else:
                    math_render = inner
                blocks.append(
                    ParsedBlock(
                        block_id=next_id_fn(),
                        file=rel_file,
                        kind="equation",
                        start_line=start_l,
                        end_line=end_l,
                        raw_tex=raw_blk,
                        translatable=False,
                        label=label,
                        env_name=env_ctx["env_name"] if env_ctx else None,
                        math_content=math_render,
                    )
                )
            elif env_name in _ALGORITHM_ENVS:
                cap = _extract_caption_with_subfloats(raw_blk)
                code_preview = _format_algorithm_pseudocode(raw_blk, env_name)
                if cap:
                    sk, ph, sk_hash = mask_latex_text(cap, macros)
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="algorithm",
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=bool(sk),
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            label=label,
                            env_name=env_name,
                            env_title="算法 (Algorithm)",
                            caption_raw=cap,
                            code_content=code_preview or None,
                        )
                    )
                else:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="algorithm",
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=False,
                            label=label,
                            env_name=env_name,
                            env_title="算法伪代码 (Algorithm)",
                            code_content=code_preview or None,
                        )
                    )
            elif env_name in _CODE_ENVS:
                cap, opt_lbl, code_body, lang = _extract_code_listing(raw_blk, env_name)
                eff_label = label or opt_lbl
                title_badge = f"代码 ({lang})" if lang else "代码 (Listing)"
                if cap:
                    sk, ph, sk_hash = mask_latex_text(cap, macros)
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="code",
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=bool(sk),
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            label=eff_label,
                            env_name=env_name,
                            env_title=title_badge,
                            caption_raw=cap,
                            code_content=code_body or None,
                        )
                    )
                else:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind="code",
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=False,
                            label=eff_label,
                            env_name=env_name,
                            env_title=title_badge,
                            code_content=code_body or None,
                        )
                    )
            elif env_name in _FLOAT_ENVS:
                cap = _extract_caption_with_subfloats(raw_blk)
                kind = "table" if "table" in env_name.lower() else "figure"
                if cap:
                    sk, ph, sk_hash = mask_latex_text(cap, macros)
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind=kind,
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=bool(sk),
                            skeleton_text=sk,
                            skeleton_hash=sk_hash,
                            placeholders=ph,
                            label=label,
                            env_name=env_name,
                            caption_raw=cap,
                        )
                    )
                else:
                    blocks.append(
                        ParsedBlock(
                            block_id=next_id_fn(),
                            file=rel_file,
                            kind=kind,
                            start_line=start_l,
                            end_line=end_l,
                            raw_tex=raw_blk,
                            translatable=False,
                            label=label,
                            env_name=env_name,
                        )
                    )
            else:
                blocks.append(
                    ParsedBlock(
                        block_id=next_id_fn(),
                        file=rel_file,
                        kind="opaque",
                        start_line=start_l,
                        end_line=end_l,
                        raw_tex=raw_blk,
                        translatable=False,
                        label=label,
                        env_name=env_name,
                    )
                )
            i = end_i + 1
            continue

        # \end{env} handlers for abstract, lists, transparent containers, and theorem/proof/acks environments
        m_end = _END_ENV_RE.match(stripped)
        if m_end:
            end_name = m_end.group(1)
            if end_name in _ABSTRACT_ENVS:
                _emit_paragraph(para_buf, para_kind)
                para_buf = []
                para_kind = "paragraph"
                if env_ctx is not None and env_ctx["env_name"] == end_name:
                    env_ctx = None
                i += 1
                continue
            if end_name in _LIST_ENVS or end_name in _TRANSPARENT_ENVS:
                _emit_paragraph(para_buf, para_kind)
                para_buf = []
                if end_name in _LIST_ENVS:
                    para_kind = "paragraph"
                i += 1
                continue
            if env_ctx is not None and end_name == env_ctx["env_name"]:
                _emit_paragraph(para_buf, para_kind)
                para_buf = []
                para_kind = "paragraph"
                env_ctx = None
                i += 1
                continue

        # Strip inline trailing \end{proof}/\end{lemma}/\end{acks} on same line as prose
        if env_ctx is not None and f"\\end{{{env_ctx['env_name']}}}" in stripped:
            end_tok = f"\\end{{{env_ctx['env_name']}}}"
            before_end = stripped.split(end_tok, 1)[0].strip()
            if before_end:
                para_buf.append((line_no, before_end))
            _emit_paragraph(para_buf, para_kind)
            para_buf = []
            para_kind = "paragraph"
            env_ctx = None
            i += 1
            continue

        if stripped.startswith("\\item"):
            _emit_paragraph(para_buf, para_kind)
            para_buf = [(line_no, re.sub(r"^\\item(?:\[[^\]]*\])?\s*", "", stripped))]
            para_kind = "list_item"
            i += 1
            continue

        # Strip leading \noindent on prose lines
        clean_line = re.sub(r"^\s*\\noindent\s+", "", line)
        para_buf.append((line_no, clean_line))
        i += 1

    _emit_paragraph(para_buf, para_kind)


def _parse_single_file(
    *,
    root_dir: Path,
    file_path: Path,
    macros: Dict[str, str],
    theorem_envs: Dict[str, str],
    blocks: List[ParsedBlock],
    visited: Set[Path],
    in_document: bool,
) -> None:
    resolved = file_path.resolve()
    if resolved in visited or not resolved.exists():
        return
    visited.add(resolved)

    try:
        rel_file = resolved.relative_to(root_dir).as_posix()
    except ValueError:
        rel_file = resolved.name

    raw_lines = resolved.read_text(encoding="utf-8", errors="ignore").splitlines()
    block_counter = 0

    def _next_id() -> str:
        nonlocal block_counter
        block_counter += 1
        return f"{rel_file}#{block_counter}"

    _parse_lines(
        root_dir=root_dir,
        resolved_file=resolved,
        rel_file=rel_file,
        raw_lines=raw_lines,
        base_line_no=1,
        macros=macros,
        theorem_envs=theorem_envs,
        blocks=blocks,
        visited=visited,
        in_document=in_document,
        next_id_fn=_next_id,
    )


def parse_project(root_dir: Path, main_tex: str) -> Tuple[List[ParsedBlock], Dict[str, str]]:
    """Parse main_tex and all included files into ordered blocks plus KaTeX preamble macros."""
    root_dir = root_dir.resolve()
    main_path = root_dir / main_tex
    preamble_text = _collect_preamble_text(root_dir, main_path)
    macros = extract_preamble_macros(root_dir, main_tex)
    theorem_envs = extract_theorem_envs_from_preamble(preamble_text)
    blocks: List[ParsedBlock] = []
    if main_path.exists():
        _parse_single_file(
            root_dir=root_dir,
            file_path=main_path,
            macros=macros,
            theorem_envs=theorem_envs,
            blocks=blocks,
            visited=set(),
            in_document=False,
        )
    return blocks, macros
