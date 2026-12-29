"""Lightweight pure-Python BibTeX parser for hover citation previews, @mentions, and static checking."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

from app.config import WORKBENCH_DIR_NAME

_ENTRY_HEADER_RE = re.compile(r"@([a-zA-Z]+)\s*\{\s*([^,\s]+)\s*,")


def _clean_bib_value(raw: str) -> str:
    val = raw.strip()
    # Strip outer quotes or braces repeatedly
    while len(val) >= 2 and ((val[0] == "{" and val[-1] == "}") or (val[0] == '"' and val[-1] == '"')):
        inner = val[1:-1].strip()
        # Only strip braces if balanced
        if val[0] == "{":
            depth = 0
            balanced = True
            for i, ch in enumerate(val):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0 and i < len(val) - 1:
                        balanced = False
                        break
            if not balanced:
                break
        val = inner
    # Remove protective braces and LaTeX emphasis commands
    val = re.sub(r"\\(?:emph|textbf|textit|textrm|texttt)\{([^{}]*)\}", r"\1", val)
    val = val.replace("{", "").replace("}", "")
    val = re.sub(r"\s+", " ", val).strip()
    return val


def _parse_fields(body: str) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        key_start = i
        while i < n and (body[i].isalnum() or body[i] in "_-"):
            i += 1
        key = body[key_start:i].strip().lower()
        while i < n and body[i] in " \t\r\n":
            i += 1
        if i >= n or body[i] != "=":
            # Skip to next comma
            while i < n and body[i] != ",":
                i += 1
            continue
        i += 1  # skip '='
        while i < n and body[i] in " \t\r\n":
            i += 1
        if i >= n:
            break

        val_start = i
        if body[i] == "{":
            depth = 0
            while i < n:
                if body[i] == "{" and (i == 0 or body[i - 1] != "\\"):
                    depth += 1
                elif body[i] == "}" and (i == 0 or body[i - 1] != "\\"):
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
            raw_val = body[val_start:i]
        elif body[i] == '"':
            i += 1
            while i < n:
                if body[i] == '"' and body[i - 1] != "\\":
                    i += 1
                    break
                i += 1
            raw_val = body[val_start:i]
        else:
            while i < n and body[i] not in ",\r\n}":
                i += 1
            raw_val = body[val_start:i]

        if key:
            fields[key] = _clean_bib_value(raw_val)
    return fields


def parse_bib_text(text: str, rel_file: str = "") -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    n = len(text)
    pos = 0
    while pos < n:
        m = _ENTRY_HEADER_RE.search(text, pos)
        if not m:
            break
        entry_type = m.group(1).lower()
        cite_key = m.group(2).strip()
        if entry_type in ("comment", "preamble", "string"):
            pos = m.end()
            continue

        line_no = text.count("\n", 0, m.start()) + 1
        brace_open = text.find("{", m.start())
        depth = 0
        i = brace_open
        while i < n:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        body = text[m.end() : i]
        raw = text[m.start() : min(n, i + 1)]
        fields = _parse_fields(body)
        venue = (
            fields.get("booktitle")
            or fields.get("journal")
            or fields.get("venue")
            or fields.get("publisher")
            or fields.get("howpublished")
            or ""
        )
        entries.append(
            {
                "key": cite_key,
                "entry_type": entry_type,
                "title": fields.get("title", ""),
                "author": fields.get("author", "") or fields.get("editor", ""),
                "year": fields.get("year", ""),
                "venue": venue,
                "doi": fields.get("doi", ""),
                "url": fields.get("url", ""),
                "file": rel_file,
                "line": line_no,
                "raw": raw[:1500],
            }
        )
        pos = i + 1
    return entries


def parse_project_bib_entries(root_dir: Path) -> List[Dict[str, Any]]:
    """Scan all .bib files under root_dir (excluding .paper-workbench and .git)."""
    all_entries: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    for p in sorted(root_dir.rglob("*.bib")):
        rel_parts = p.relative_to(root_dir).parts
        if WORKBENCH_DIR_NAME in rel_parts or ".git" in rel_parts:
            continue
        rel = p.relative_to(root_dir).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for entry in parse_bib_text(text, rel):
            if entry["key"] not in seen_keys:
                seen_keys.add(entry["key"])
                all_entries.append(entry)
    return all_entries
