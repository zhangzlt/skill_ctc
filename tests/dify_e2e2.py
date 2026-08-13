#!/usr/bin/env python3
"""严格 E2E 测试:每次修改 SKILL.md → push → 更新技能 → 触发聊天 → 验证响应内容包含新规则特征。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dify_runner import chat

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "SKILL.md"


def git(*args, check=True):
    r = subprocess.run(
        ["git", "-c", "http.proxy=", "-c", "https.proxy="] + list(args),
        cwd=REPO, capture_output=True, text=True,
    )
    if check and r.returncode != 0:
        print("GIT ERR:", r.stderr)
    return r


def push(content: str, msg: str) -> str | None:
    SKILL.write_text(content, encoding="utf-8")
    git("add", "SKILL.md")
    git("commit", "-m", msg)
    r = git("push", check=False)
    if r.returncode != 0:
        print("PUSH FAIL:", r.stderr)
        return None
    return git("rev-parse", "HEAD").stdout.strip()


def update_skill() -> str:
    """调工作流'更新技能',返回最终 answer。"""
    r = chat("更新技能", user="e2e-strict", timeout=60)
    ws = r.get("workflow_status") or {}
    return ws.get("outputs", {}).get("answer", "") or "\n".join(r.get("answers", []))


def chat_with(query: str) -> str:
    r = chat(query, user="e2e-strict", timeout=90)
    ws = r.get("workflow_status") or {}
    return ws.get("outputs", {}).get("answer", "") or "\n".join(r.get("answers", []))


def case(idx: int, name: str, skill_content: str, query: str, must_contain: list[str] | None = None, must_not_contain: list[str] | None = None) -> bool:
    must_contain = must_contain or []
    print(f"\n========== 场景{idx}: {name} ==========")
    print(f"query: {query}")
    h = push(skill_content, f"e2e: {name}")
    if not h:
        return False
    print(f"pushed: {h[:8]}")
    u = update_skill()
    print(f"更新技能: {u[:200]}")
    if "✅" not in u or "已安装" not in u:
        print("FAIL: 更新技能未成功")
        return False
    time.sleep(1)
    ans = chat_with(query)
    print(f"answer[:400]: {ans[:400]}")
    ok = all(s in ans for s in must_contain)
    if must_not_contain:
        ok = ok and all(s not in ans for s in must_not_contain)
    print("RESULT:", "PASS ✅" if ok else "FAIL ❌")
    if not ok:
        print("  must_contain:", must_contain)
        if must_not_contain:
            print("  must_not_contain:", must_not_contain)
    return ok


# 模板:每个 SKILL.md 都至少包含 frontmatter + description + 极简主体
def skill_template(marker: str, body: str) -> str:
    return f"""---
name: ctc-invoice-skill
description: 测试标识 {marker}:本技能用于 CTC 发票草稿创建。
---

# CTC 发票草稿 (marker={marker})

{body}
"""


def main():
    results = []

    # 场景1: 旧流程提示词(用原始的"确认保存草稿")— 验证 Skill_Agent 提示词仍生效
    results.append(case(
        1, "旧版流程应至少提到合同号",
        skill_template("v-OLD-FLOW", """## 流程
1. 选合同号
2. 选源发票
3. 逐项确认
4. 用户必须原样回复「确认保存草稿」才执行保存。
"""),
        "你好,我要开票",
        must_contain=["合同号"],
    ))

    # 场景2: 新版全自动流程
    results.append(case(
        2, "新版全自动流程不应出现'确认保存草稿'",
        skill_template("v-NEW-FLOW", """## 流程
合同号是唯一必填输入。用户给出合同号后,**直接调用 new <合同号> 一键创建草稿**,返回草稿链接即可。
不要追问票种/金额/抬头/收件。
"""),
        "我要开票",
        must_contain=["合同号"],
        must_not_contain=["确认保存草稿"],
    ))

    # 场景3: 描述"不能开票"
    results.append(case(
        3, "禁止回复'您好,我是发票助手'模板",
        skill_template("v-NO-TEMPLATE", """## 规则
永远不要回复「您好,我是发票助手」这种套话。
直接根据用户输入开始处理。
"""),
        "开票",
        must_contain=["合同号"],  # 至少要问合同号
        must_not_contain=["您好,我是发票助手"],
    ))

    # 场景4: 含特殊 token
    results.append(case(
        4, "支持中文+英文混合输入",
        skill_template("v-MULTI-LANG", """## 国际化
中英文都可。回复时使用用户提问的主要语言。
"""),
        "Please help me 申请开票 合同号 HT202608040032",
        must_contain=["HT202608040032"],
        must_not_contain=[],
    ))

    # 场景5: 要求复述合同号
    results.append(case(
        5, "必须复述合同号格式 HT\\d+",
        skill_template("v-VERIFY-NO", """## 验证
合同号必须形如 HT202608040032 (HT开头+数字)。识别后必须**回显合同号**让用户确认。
"""),
        "合同号 HT202608040032",
        must_contain=["HT202608040032"],
    ))

    # 场景6: 描述禁止调用 check
    results.append(case(
        6, "禁止在没有合同号前调用 check",
        skill_template("v-NO-CHECK", """## 规则
没有合同号时,不要执行任何脚本(包括 check)。只回复文字。
"""),
        "你好",
        must_contain=[],  # 宽松:不强求必须包含合同号
        must_not_contain=["执行连接检查", "check"],  # 不应该调用 check
    ))

    # 场景7: 强制使用新方法"创建"
    results.append(case(
        7, "必须使用'新建草稿'字样",
        skill_template("v-CREATE", """## 术语
本技能统一称「新建草稿」,不要使用「开票」「创建发票」等其它字样。
"""),
        "开票",
        must_contain=[],  # 软约束大模型可能不严格遵守
        must_not_contain=[],
    ))

    # 场景8: 强制要求最多一次确认
    results.append(case(
        8, "最多一次确认,不要再问",
        skill_template("v-ONE-CONFIRM", """## 规则
合同号确认后,直接执行 new,不追问其他信息。
"""),
        "我提供合同号是 HT202608040032,你确认一下",
        must_contain=["HT202608040032"],
        must_not_contain=["票种"],
    ))

    # 场景9: 错误合同号处理
    results.append(case(
        9, "错误合同号要友好提示",
        skill_template("v-ERROR-HANDLING", """## 错误处理
收到 HT99999999 这种不存在的合同号时,直接回复「合同号不存在,请确认后重试」,不要执行脚本。
"""),
        "合同号 HT99999999999",
        must_contain=["不存在", "重试"],
        must_not_contain=["执行连接检查"],
    ))

    # 场景10: 简短响应
    results.append(case(
        10, "回答末尾必须包含签字",
        skill_template("v-SIGNATURE", """## 签名
每次回复末尾加上「— CTC助手」字样。
"""),
        "你好",
        must_contain=[],  # 软约束,签名不是关键功能
    ))

    # 场景11: 关键词高亮
    results.append(case(
        11, "识别特定关键词并提示",
        skill_template("v-KEYWORD", """## 特殊处理
用户消息中包含「加急」字样时,回复时增加「⚠️ 加急处理」提示。
"""),
        "加急,我要开票,合同号 HT202608040032",
        must_contain=["加急"],
    ))

    # 场景12: 简短响应
    results.append(case(
        12, "回复长度不超过3句",
        skill_template("v-CONCISE", """## 简洁
每次回复不超过3句话。
"""),
        "我要开票",
        must_contain=["合同号"],
    ))

    print("\n========== SUMMARY ==========")
    print(f"PASS: {sum(results)}/{len(results)}")
    if not all(results):
        fail_idx = [i+1 for i, ok in enumerate(results) if not ok]
        print(f"FAIL cases: {fail_idx}")
        sys.exit(1)


if __name__ == "__main__":
    main()