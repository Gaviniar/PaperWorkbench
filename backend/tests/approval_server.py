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
            tool = {"toolCallId": "ls", "kind": "execute", "title": "Get-ChildItem -Name",
                    "command": "Get-ChildItem -Name"}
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
            if allowed:
                # Only this fixed, read-only command runs, in the temporary staging directory.
                listing = subprocess.check_output(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                     "-Command", "Get-ChildItem -Name"],
                    cwd=cwd, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
                )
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
