#!/usr/bin/env python3
"""Dify workflow 调用封装:只返回最终 answer 和 node_finished 摘要。"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

API_KEY = os.environ.get("DIFY_API_KEY", "")
APP_ID = os.environ.get("DIFY_APP_ID", "")
BASE = os.environ.get("DIFY_BASE_URL", "http://10.0.44.30/v1")


def chat(query: str, user: str = "tester", timeout: int = 60) -> dict:
    if not API_KEY:
        return {"error": "缺少环境变量 DIFY_API_KEY"}
    body = json.dumps({"inputs": {}, "query": query, "user": user, "response_mode": "streaming"}).encode()
    req = urllib.request.Request(f"{BASE}/chat-messages", data=body, headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode()
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode()[:300]}"}
    return parse_stream(text)


def parse_stream(text: str) -> dict:
    """解析 SSE 流:汇总 node_started/finished 和最终 answer。"""
    nodes = []
    answers = []
    workflow_status = None
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            d = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        ev = d.get("event")
        if ev == "node_finished":
            data = d.get("data", {})
            nodes.append({
                "id": data.get("id"),
                "node_id": data.get("node_id"),
                "type": data.get("node_type"),
                "title": data.get("title"),
                "status": data.get("status"),
                "error": data.get("error"),
                "elapsed_time": data.get("elapsed_time"),
                "inputs": (data.get("inputs") or {}),
                "outputs": (data.get("outputs") or {}),
            })
        elif ev == "message":
            ans = d.get("answer")
            if ans and ans.strip():
                answers.append(ans)
        elif ev == "workflow_finished":
            data = d.get("data", {})
            workflow_status = {
                "status": data.get("status"),
                "total_steps": data.get("total_steps"),
                "exceptions_count": data.get("exceptions_count"),
                "outputs": data.get("outputs"),
            }
    return {
        "workflow_status": workflow_status,
        "nodes": nodes,
        "answers": answers,
    }


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "你好"
    r = chat(q)
    print(f"=== query: {q} ===")
    if "error" in r:
        print("ERROR:", r["error"])
        sys.exit(1)
    print("workflow status:", r["workflow_status"])
    for n in r["nodes"]:
        print(f"  [{n['type']}] {n['title']} status={n['status']} elapsed={n['elapsed_time']:.3f}s")
        if n.get("error"):
            print(f"    ERROR: {n['error']}")
    print()
    print("=== ANSWERS ===")
    for a in r["answers"]:
        print(a)
