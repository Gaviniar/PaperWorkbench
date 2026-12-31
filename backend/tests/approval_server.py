"""Isolated Playwright fixture. Replace only the external CLI, including its login probe."""
import json
import os
from pathlib import Path
import sys
import subprocess
import time

HERE = Path(__file__).resolve()


def run_cli():
    if sys.argv[1] != "acp":
        print("{}")
        return

    def send(**data):
        print(json.dumps({"jsonrpc": "2.0", **data}), flush=True)

    def update(**data):
        send(method="session/update", params={"sessionId": "test", "update": data})

    models = [{"modelId": f"gemini-4-{family.lower()}-{level.lower()}", "name": f"Gemini {family} ({level})"}
              for family in ("Neon", "Carbon", "Hydrogen", "Helium") for level in ("Low", "Medium", "High")]
    model = models[0]["modelId"]
    recovering = False
    for line in sys.stdin:
        msg = json.loads(line)
        method, rid = msg.get("method"), msg.get("id")
        result = {}
        if method == "initialize":
            result = {"protocolVersion": 1}
        elif method in ("session/new", "session/resume"):
            cwd = Path(msg["params"]["cwd"]).resolve()
            assert cwd.is_relative_to(Path(os.environ["HOME"]).resolve())
            result = {"sessionId": "test", "models": {"availableModels": models, "currentModelId": model},
                      "configOptions": [{"id": "model", "category": "model"},
                                        {"id": "thought_level", "options": ["low", "medium", "high"]}]}
        elif method == "session/set_model":
            model = msg["params"]["modelId"]
        elif method == "session/set_config_option":
            if msg["params"]["configId"] != "model":
                send(id=rid, error={"code": -32602, "message": "Redundant effort change"})
                continue
            model = msg["params"]["value"]
            result = {"configOptions": [{"id": "thought_level", "options": ["low", "medium", "high"]}]}
        elif method == "session/prompt":
            home = Path(os.environ["HOME"])
            scenario = home / "listing"
            command = "Get-ChildItem -Name"
            if recovering:
                hint = msg["params"]["prompt"][0]["text"]
                assert "相对路径" in hint and "不要重试" in hint
                assert (cwd / "main.tex").is_file()
                recovering = False
                update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Recovered in staging"})
                send(id=rid, result={"stopReason": "end_turn"})
                continue
            if scenario.exists():
                assert cwd.parent.name == "staging"
                paper = cwd.parents[2]
                wb = str(paper) + r"\\.paper-workbench"
                mode_tag = scenario.read_text().strip()
                if mode_tag == "deny":
                    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "接下来我将检索文献并更新原稿……"})
                    update(sessionUpdate="tool_call", toolCallId="web_1", kind="network", title="Search arXiv")
                    command = f'Set-Content "{paper / "main.tex"}" bad'
                    recovering = True
                elif mode_tag == "download_ref":
                    ref_dir = paper / ".paper-workbench" / "reference_papers"
                    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "正在检索并下载参考论文……"})
                    web_tool = {"toolCallId": "web_ref", "kind": "network", "title": "Search SNN papers on Web",
                                "rawInput": {"url": "https://arxiv.org/search/?query=SNN"}}
                    update(sessionUpdate="tool_call", **web_tool)
                    send(id=900, method="session/request_permission",
                         params={"sessionId": "test", "toolCall": web_tool, "options": [
                             {"kind": kind, "optionId": kind} for kind in ("allow_once", "reject_once", "allow_always")]})
                    w_reply = json.loads(next(sys.stdin))
                    assert w_reply["id"] == 900 and w_reply["result"]["outcome"]["optionId"] == "allow_once"
                    update(sessionUpdate="tool_call_update", toolCallId="web_ref", status="completed")
                    command = (
                        f'$dir = "{ref_dir}"; New-Item -ItemType Directory -Force -Path $dir | Out-Null; '
                        f'Set-Content -Path (Join-Path $dir "Ref2025.pdf") -Value "PDF-REF-OK"'
                    )
                else:
                    command = (f'Get-ChildItem -Force "{wb}"; Write-Output "--- STAGING ---"; '
                               f'Get-ChildItem -Force "{cwd}"; Write-Output "--- PARENT ---"; Get-ChildItem -Force "{paper}"')
            tool = {"toolCallId": "ls", "kind": "execute", "title": command,
                    "rawInput": {"CommandLine": command, "Cwd": str(cwd)}}
            update(sessionUpdate="tool_call", **tool)
            send(id=901, method="session/request_permission",
                 params={"sessionId": "test", "toolCall": tool, "options": [
                     {"kind": kind, "optionId": kind} for kind in ("allow_once", "reject_once", "allow_always")]})
            reply = json.loads(next(sys.stdin))
            assert reply["id"] == 901
            outcome = reply["result"]["outcome"]["optionId"]
            assert outcome in ("allow_once", "reject_once")
            allowed = outcome == "allow_once"
            update(sessionUpdate="tool_call_update", toolCallId="ls", status="completed" if allowed else "failed")
            if recovering:
                assert not allowed and "原稿" in reply["result"]["_meta"]["reason"]
                update(sessionUpdate="tool_call_update", toolCallId="web_1", status="failed")
                send(id=rid, result={"stopReason": "cancelled"})
                continue
            if allowed:
                # Only fixture-generated commands run in isolated temp dirs. Never execute the mutation above.
                listing = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                     "-Command", command],
                    cwd=cwd, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if scenario.exists() and scenario.read_text().strip() == "download_ref":
                    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "\nDownloaded Ref2025.pdf"})
                    send(id=rid, result={"stopReason": "end_turn"})
                    continue
                if scenario.exists():
                    first, rest = listing.split(b"--- STAGING ---")
                    stage, parent = rest.split(b"--- PARENT ---")
                    assert b"staging" in first and b"main.tex" in stage and b"main.tex" in parent
                    update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Listed three directories"})
                    send(id=rid, result={"stopReason": "end_turn"})
                    continue
                assert b"main.tex" in listing.splitlines()
                with (Path(os.environ["HOME"]) / "executed.txt").open("a") as log:
                    print(model, file=log)
                if (Path(os.environ["HOME"]) / "stream").exists():
                    for i in range(65):
                        update(sessionUpdate="agent_message_chunk",
                               content={"type": "text", "text": f"Streaming line {i} repeated text for reading.\n\n"})
                        time.sleep(0.07)
                update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": f"Granted {model}"})
            result = {"stopReason": "end_turn"}
        send(id=rid, result=result)


def serve():
    import uvicorn
    from fastapi.responses import HTMLResponse
    sys.path.insert(0, str(HERE.parents[1]))
    from app import main
    from app.services.agents import acp_adapter
    assert os.environ["PW_TEST_PROFILE"] == "1"
    acp_adapter.resolve_command = lambda binary, args: [sys.executable, "-u", str(HERE), *args]
    agy = main.provider_registry.get("agy")
    agy._binary_getter = lambda: sys.executable
    main.provider_registry._adapters = {"agy": agy}
    # Deliberately prefer Codex on cold boot, just like two authenticated CLIs.
    async def providers(force_refresh=False):
        info = await agy.probe(force_refresh)
        return [main.ProviderInfo(id="codex", name="Codex", protocol="test",
                                  status_message="Test CLI", available=True, authenticated=True), info]

    main.provider_registry.list_providers = providers
    main.orchestrator.permissions.approval_timeout_sec = 8

    @main.app.middleware("http")
    async def legacy_entry(request, call_next):
        if request.url.path == "/" and not request.url.query and Path("legacy").exists():
            return HTMLResponse("<p>Legacy cached desktop</p>", headers={"Cache-Control": "public, max-age=86400"})
        return await call_next(request)

    uvicorn.run(main.app, host="127.0.0.1", port=int(os.environ["PW_PORT"]))


if __name__ == "__main__":
    serve() if len(sys.argv) == 1 else run_cli()
