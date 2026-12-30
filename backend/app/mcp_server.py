"""Lightweight stdio MCP Server exposing Paper Workbench selection, context, staging edit, and build tools.

Run with:
    python -m app.mcp_server

Connects to the live Paper Workbench HTTP backend (default: http://127.0.0.1:8765,
overridable via PAPER_WORKBENCH_URL) so external IDEs such as T3 Code share the exact
same browser selection, staging workspace, TeX build verification, and live Diff popup.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List

import httpx

from app.services.settings_store import read_runtime_info

DEFAULT_BACKEND_URL = "http://127.0.0.1:8765"


def resolve_backend_url() -> str:
    """Resolve live Paper Workbench HTTP backend URL.

    Priority:
      1. Explicit `PAPER_WORKBENCH_URL` environment variable
      2. Active `backend_url` recorded in `~/.paper-workbench/runtime.json` (respects `PAPER_WORKBENCH_HOME`)
      3. Default fallback `http://127.0.0.1:8765`
    """
    explicit = os.environ.get("PAPER_WORKBENCH_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    runtime = read_runtime_info()
    rt_url = str(runtime.get("backend_url") or "").strip()
    if rt_url.startswith(("http://", "https://")):
        return rt_url.rstrip("/")
    return DEFAULT_BACKEND_URL


BACKEND_URL = resolve_backend_url()
PROTOCOL_VERSION = "2024-11-05"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "paper_get_selection",
        "description": (
            "Read the latest highlighted or locked selection from the Paper Workbench browser UI "
            "(PDF or bilingual translation pane), including file, line range, raw LaTeX, surrounding context, "
            "and current doc_revision."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "paper_read_context",
        "description": (
            "Read numbered LaTeX source lines from the currently open Paper Workbench project "
            "(by file + line range, parsed block_id, or defaulting to the active selection) along with "
            "doc_revision and optional PAPER_SUMMARY.md conventions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "Relative path inside the LaTeX project (e.g. 'sections/intro.tex'). Optional if block_id or active selection is used.",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based start line number.",
                },
                "end_line": {
                    "type": "integer",
                    "description": "1-based inclusive end line number.",
                },
                "block_id": {
                    "type": "string",
                    "description": "Optional parsed block_id (e.g. 'sections/intro.tex#2').",
                },
                "include_summary": {
                    "type": "boolean",
                    "description": "Include PAPER_SUMMARY.md conventions (default true).",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "paper_propose_edit",
        "description": (
            "Propose LaTeX edits inside an isolated .paper-workbench/staging/ copy without touching real source files. "
            "Automatically runs latexmk compilation checks in staging and pushes a Diff review popup to the Paper Workbench "
            "browser UI for the user to inspect, tweak, and atomically Accept or Reject."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Short human-readable summary of the proposed revision.",
                },
                "expected_doc_revision": {
                    "type": "integer",
                    "description": "Optional doc_revision obtained from paper_get_selection or paper_read_context to prevent stale overwrites.",
                },
                "mark_ids": {
                    "type": "array",
                    "description": "Optional list of Mark IDs addressed by this proposal (binds them as in_review, auto-resolves on Accept, or reverts to open on Reject).",
                    "items": {"type": "integer"},
                },
                "edits": {
                    "type": "array",
                    "description": "List of file edits. Each item provides either full 'content' OR verbatim 'search' + 'replace'.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string", "description": "Relative file path in the project."},
                            "content": {"type": "string", "description": "Full updated file content (optional if search+replace is given)."},
                            "search": {"type": "string", "description": "Exact unique snippet to replace."},
                            "replace": {"type": "string", "description": "Replacement text."},
                        },
                        "required": ["file"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["edits"],
            "additionalProperties": False,
        },
    },
    {
        "name": "paper_get_build_diagnostics",
        "description": (
            "Retrieve concise, trimmed LaTeX compilation diagnostics (errors, undefined refs/cites, overfull hbox, "
            "page count) for the current project build or a specific staging turn_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "turn_id": {
                    "type": "string",
                    "description": "Optional staging turn_id returned by paper_propose_edit.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "paper_list_marks",
        "description": (
            "List batched revision Marks queued by the user in Paper Workbench (defaults to checked open marks), "
            "including file, line range, anchor LaTeX, surrounding context, doc_revision, and a ready-to-execute "
            "grouped Checklist."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "selected_only": {
                    "type": "boolean",
                    "description": "Return only checked marks in the queue (default true).",
                    "default": True,
                },
                "status": {
                    "type": "string",
                    "enum": ["open", "in_review", "resolved", "active", "all"],
                    "description": "Filter by mark status (default 'open').",
                    "default": "open",
                },
                "include_context": {
                    "type": "boolean",
                    "description": "Include numbered surrounding LaTeX lines for each mark (default true).",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
]


def _request_once(
    base_url: str,
    method: str,
    path: str,
    payload: Dict[str, Any] | None = None,
    params: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    url = f"{base_url}{path}"
    # Disable system proxy inheritance for localhost IPC to avoid 502 via local VPN/proxy tools.
    is_local = base_url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
    with httpx.Client(timeout=150.0, trust_env=not is_local) as client:
        if method == "GET":
            resp = client.get(url, params=params)
        else:
            resp = client.post(url, json=payload or {})
        if resp.status_code >= 400:
            return {"error": f"HTTP {resp.status_code}: {resp.text[:500]}"}
        return resp.json()


def _call_backend(method: str, path: str, payload: Dict[str, Any] | None = None, params: Dict[str, Any] | None = None) -> Dict[str, Any]:
    explicit = os.environ.get("PAPER_WORKBENCH_URL", "").strip()
    base_url = resolve_backend_url()
    try:
        return _request_once(base_url, method, path, payload=payload, params=params)
    except httpx.ConnectError:
        if not explicit and base_url != DEFAULT_BACKEND_URL:
            try:
                return _request_once(DEFAULT_BACKEND_URL, method, path, payload=payload, params=params)
            except httpx.ConnectError:
                pass
        return {
            "error": (
                f"Cannot connect to Paper Workbench backend at {base_url}. "
                "Start Paper Workbench desktop app or run: uv run --directory backend uvicorn app.main:app --port 8765"
            )
        }
    except Exception as exc:
        return {"error": f"Backend request failed: {exc}"}


def handle_tool_call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name == "paper_get_selection":
        data = _call_backend("GET", "/api/selection")
    elif name == "paper_read_context":
        data = _call_backend("POST", "/api/mcp/read-context", payload=arguments)
    elif name == "paper_propose_edit":
        data = _call_backend("POST", "/api/mcp/propose-edit", payload=arguments)
    elif name == "paper_get_build_diagnostics":
        params = {"turn_id": arguments["turn_id"]} if arguments.get("turn_id") else None
        data = _call_backend("GET", "/api/mcp/diagnostics", params=params)
    elif name == "paper_list_marks":
        params = {
            "selected_only": str(arguments.get("selected_only", True)).lower(),
            "status": str(arguments.get("status", "open")),
            "include_context": str(arguments.get("include_context", True)).lower(),
        }
        data = _call_backend("GET", "/api/mcp/marks", params=params)
    else:
        return {
            "content": [{"type": "text", "text": json.dumps({"error": f"Unknown tool: {name}"}, ensure_ascii=False)}],
            "isError": True,
        }

    is_err = bool(data.get("error"))
    return {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "isError": is_err,
    }


def _write_message(msg: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(msg: Dict[str, Any]) -> None:
    method = msg.get("method", "")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications require no response
    if req_id is None:
        return

    if method == "initialize":
        _write_message(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "paper-workbench-mcp", "version": "0.1.0"},
                },
            }
        )
        return

    if method == "ping":
        _write_message({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        _write_message({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        return

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            arguments = {}
        result = handle_tool_call(name, arguments)
        _write_message({"jsonrpc": "2.0", "id": req_id, "result": result})
        return

    _write_message(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def main() -> None:
    # Ensure UTF-8 stdio on Windows
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict):
            handle_request(msg)


if __name__ == "__main__":
    main()
