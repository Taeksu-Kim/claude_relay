"""Fake local services for E2E: an OpenAI-compatible chat endpoint (local LLM) and an A2A agent.

The A2A side speaks only what A2AHandler uses (JSON-RPC SendMessage / GetTask) and answers at once.
Run: python fake_services.py <port>
"""
import sys
import uuid

import uvicorn
from fastapi import FastAPI

app = FastAPI()
TASKS: dict = {}


@app.post("/v1/chat/completions")
def chat(body: dict) -> dict:
    msgs = body["messages"]
    return {"choices": [{"message": {"role": "assistant",
                                     "content": f"LLM답({len(msgs)}개 메시지): {msgs[-1]['content']}"}}]}


@app.post("/a2a")
def a2a(body: dict) -> dict:
    method, params = body.get("method"), body.get("params") or {}
    if method == "SendMessage":
        m = params["message"]
        tid, text = uuid.uuid4().hex[:8], m["parts"][0]["text"]
        if "토큰 질문" in text:     # its question quotes a token it found: must not reach the sender either
            TASKS[tid] = {"id": tid, "contextId": m.get("contextId") or tid, "status": {
                "state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "어느 쪽? 설정에 token=ghp_" + "b" * 36}]}}}
        elif "입력 필요" in text:     # an agent that stops to ask its own user something
            TASKS[tid] = {"id": tid, "contextId": m.get("contextId") or tid, "status": {
                "state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "어느 문서인가요?"}]}}}
        else:
            TASKS[tid] = {"id": tid, "contextId": m.get("contextId") or tid, "status": {"state": "TASK_STATE_COMPLETED"},
                          "artifacts": [{"artifactId": "a1", "parts": [{"text": f"에이전트답: {text}"}]}]}
        result = {"task": TASKS[tid]}
    elif method in ("GetTask", "CancelTask") and params.get("id") in TASKS:
        result = TASKS[params["id"]]
    else:
        return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": f"unsupported: {method}"}}
    return {"jsonrpc": "2.0", "id": body.get("id"), "result": result}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
