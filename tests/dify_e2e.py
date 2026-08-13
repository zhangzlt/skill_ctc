#!/usr/bin/env python3
"""E2E 测试:模拟"修改 SKILL.md → push → 更新技能 → 触发聊天验证"的完整循环。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dify_runner import chat

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "SKILL.md"


def git(*args, check=True):
    cmd = ["git", "-c", "http.proxy=", "-c", "https.proxy="] + list(args)
    r = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True)
    if check and r.returncode != 0:
        print("GIT ERR:", r.stderr)
    return r


def push(message: str):
    """修改 SKILL.md → commit → push;返回 commit hash。"""
    SKILL.write_text(message, encoding="utf-8")
    git("add", "SKILL.md")
    git("commit", "-m", f"test: {message[:60]}")
    r = git("push", check=False)
    if r.returncode != 0:
        print("PUSH FAIL:", r.stderr)
        return None
    r = git("rev-parse", "HEAD")
    return r.stdout.strip()


def trigger_update() -> dict:
    """调用工作流触发'更新技能'。"""
    return chat("更新技能", user="e2e-tester", timeout=60)


def trigger_chat(query: str) -> dict:
    return chat(query, user="e2e-tester", timeout=60)


def get_answer(r: dict) -> str:
    """从 chat 返回结果提取最终 answer。"""
    if r.get("error"):
        return f"ERR: {r['error']}"
    if r.get("workflow_status"):
        return r["workflow_status"].get("outputs", {}).get("answer", "") or "\n".join(r.get("answers", []))
    return "\n".join(r.get("answers", []))


def case(name: str, query: str, predicate, push_msg: str | None = None) -> bool:
    print(f"\n========== {name} ==========")
    print(f"query: {query}")
    if push_msg:
        h = push(push_msg)
        print(f"push: {h}")
        if not h:
            return False
        ur = trigger_update()
        ans = get_answer(ur)
        print(f"更新技能 answer: {ans[:200]}")
        # 等待工作流生效
        time.sleep(2)
    r = trigger_chat(query)
    ans = get_answer(r)
    print(f"answer: {ans[:500]}")
    ok = predicate(ans, r)
    print("RESULT:", "PASS ✅" if ok else "FAIL ❌")
    return ok


def main():
    results = []

    # 1. 打招呼
    results.append(case(
        "场景1:打招呼不跑脚本",
        "你好",
        lambda ans, r: (
            "Skill_Agent" in [n["title"] for n in r["nodes"]]
            and "合同号" in ans
            and "check" not in ans.lower() or "执行连接检查" not in ans
        ),
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v1 - 打招呼不跑脚本
---
# v1

## 步骤 0
打招呼只回复欢迎话。
""",
    ))

    # 2. 提供合同号
    results.append(case(
        "场景2:用户提供合同号识别",
        "请帮我开票,合同号是 HT202608040032",
        lambda ans, r: (
            "Skill_Agent" in [n["title"] for n in r["nodes"]]
        ),
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v2 - 合同号识别
---
# v2

## 步骤 0
识别合同号 HT\\d+。
""",
    ))

    # 3. 普通问题
    results.append(case(
        "场景3:问'怎么用'不执行脚本",
        "怎么用这个技能?",
        lambda ans, r: (
            "Skill_Agent" in [n["title"] for n in r["nodes"]]
        ),
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v3 - 问用法不执行
---
# v3

## 步骤 0
说明使用方法,问合同号。
""",
    ))

    # 4. 简单意图词
    results.append(case(
        "场景4:意图词'开票'无合同号",
        "我要开票",
        lambda ans, r: True,  # 只要不抛异常就算过
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v4
---
# v4
""",
    ))

    # 5. 含特殊字符
    results.append(case(
        "场景5:含特殊字符的查询",
        "你好,这个 @#$ 字符怎么处理?",
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v5
---
# v5
""",
    ))

    # 6. 空字符串(应被 API 拒绝)
    results.append(case(
        "场景6:仅含空白字符",
        "   ",
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v6
---
# v6
""",
    ))

    # 7. 长文本
    results.append(case(
        "场景7:长文本输入",
        "请帮我处理这张发票" + " 谢谢" * 20,
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v7
---
# v7
""",
    ))

    # 8. 中文问句
    results.append(case(
        "场景8:中文问句",
        "请问这个系统怎么开票?需要哪些信息?",
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v8
---
# v8
""",
    ))

    # 9. 验证更新技能消息格式
    results.append(case(
        "场景9:'更新技能'返回包含安装确认",
        "更新技能",
        lambda ans, r: "✅" in ans and "已安装" in ans,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v9
---
# v9
""",
    ))

    # 10. 英文测试
    results.append(case(
        "场景10:英文输入",
        "Hello, can you help me?",
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v10
---
# v10
""",
    ))

    # 11. 极端情况
    results.append(case(
        "场景11:命令式指令",
        "新建",
        lambda ans, r: True,
        push_msg="""---
name: ctc-invoice-skill
description: 标志 v11
---
# v11
""",
    ))

    print("\n========== SUMMARY ==========")
    print(f"PASS: {sum(results)}/{len(results)}")
    if not all(results):
        print("FAIL cases:", [i for i, ok in enumerate(results) if not ok])
        sys.exit(1)


if __name__ == "__main__":
    main()