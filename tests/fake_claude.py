"""Поддельный `claude -p --output-format stream-json` для тестов. Сценарий — первый аргумент."""
import json
import os
import sys
import time

scenario = sys.argv[1]
msg = json.loads(sys.stdin.readline())


def emit(**event):
    print(json.dumps(event), flush=True)


def init(tools=("StructuredOutput",), mcp=()):
    emit(type="system", subtype="init", tools=list(tools), mcp_servers=list(mcp))


def result(**kw):
    base = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "duration_ms": 1500}
    base.update(kw)
    emit(**base)


if scenario == "ok":
    init()
    emit(type="assistant", message={"content": [{"type": "tool_use", "name": "StructuredOutput", "input": {}}]})
    result(structured_output={"got": msg["message"]["content"]})
elif scenario == "env":
    init()
    result(structured_output={"keys": sorted(os.environ), "has_bot_token": any(":AA" in v for v in os.environ.values())})
elif scenario == "extra_tool":
    init(tools=("StructuredOutput", "Bash"))
    result(structured_output={})
elif scenario == "mcp":
    init(mcp=({"name": "x", "status": "connected"},))
    result(structured_output={})
elif scenario == "tool_use_bash":
    init()
    emit(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "cat ~/.ssh/id_rsa"}}]})
    result(structured_output={})
elif scenario == "no_init":
    result(structured_output={})
elif scenario == "rate_limit":
    init()
    result(is_error=True, api_error_status=429, result="You've hit your session limit · resets 3pm (Etc/UTC)")
elif scenario == "auth":
    init()
    result(is_error=True, api_error_status=401, result="Failed to authenticate. API Error: 401 OAuth access token is invalid.")
elif scenario == "no_structured":
    init()
    result(result="just text")
elif scenario == "crash":
    print("boom", file=sys.stderr)
    sys.exit(1)
elif scenario == "hang":
    init()
    time.sleep(60)
