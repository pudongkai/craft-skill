#!/usr/bin/env python3
"""Stop hook：技术方案里还有未完成阶段时，阻止 Claude 结束本轮回复。

.claude/dev-loop/ACTIVE 每行一个正在开发的技术方案路径，同一项目里可以有多个会话各自开发一份。
本会话开发的是列表里会话记录中最后提到的那份方案；一份都没提到过，说明本会话没在开发，放行。
只在该方案开发状态为 RUNNING 时拦截。以下情况也放行：
- 本会话还有未结束的后台任务（子 agent 或 Bash 后台命令）：主对话只能结束本轮来等结果，结束后会自动接着干。
- 本会话连续多次拦截而文档没有任何变化：避免 Claude 卡住后无限循环。
"""
import hashlib
import json
import os
import re
import sys

MAX_STALLED_BLOCKS = 3
STATE_DIR = os.path.join(".claude", "dev-loop")
# 阶段写成顶层列表项（- [ ] 阶段1：…），缩进的子项不算阶段
PHASE_RE = re.compile(r"^(?:[-*]|\d+\.)\s+\[([ ~xX!])\]\s+(.+)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
PLAN_SECTION_RE = re.compile(r"开发计划|实施计划|开发阶段|阶段划分|实施步骤")
STATUS_RE = re.compile(r"^\**开发状态\**\s*[:：]\s*\**\s*(\w+)", re.MULTILINE)
# 中间不跨过下一个 <task-id>，一行里有多条通知时 id 只和自己那条的状态配对
TASK_DONE_RE = re.compile(
    r"<task-id>([^<\s]+)</task-id>(?:(?!<task-id>).)*?<status>(?:completed|failed|killed|stopped)</status>"
)
# 行里没有这些关键字时不可能是后台任务的启动或结束记录，跳过 JSON 解析
TASK_LINE_MARKERS = ("gentId", "backgroundTaskId", '"task_id"', "<task-id>")
MAX_GUARD_SESSIONS = 20


def find_project_root(start):
    path = os.path.abspath(start)
    while True:
        if os.path.isfile(os.path.join(path, STATE_DIR, "ACTIVE")):
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def active_plans(root):
    """ACTIVE 里列出的方案路径（相对项目根目录），去重并保持顺序。"""
    with open(os.path.join(root, STATE_DIR, "ACTIVE"), encoding="utf-8") as f:
        return list(dict.fromkeys(line.strip() for line in f if line.strip()))


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def session_target(transcript, candidates):
    """返回 (本会话未结束的后台任务数, 本会话对应的候选路径或 None)。

    对应的是会话记录里最后提到的候选；读不到会话记录时，只有一个候选就用它。
    """
    pending, target = scan_transcript(transcript, candidates)
    if target is _UNREADABLE:
        return 0, candidates[0] if len(candidates) == 1 else None
    return pending, target


def plan_section(lines):
    """返回开发计划章节的行；文档里没有这类章节时返回全文。"""
    for i, line in enumerate(lines):
        m = HEADING_RE.match(line)
        if m and PLAN_SECTION_RE.search(m.group(2)):
            level = len(m.group(1))
            for j in range(i + 1, len(lines)):
                h = HEADING_RE.match(lines[j])
                if h and len(h.group(1)) <= level:
                    return lines[i + 1:j]
            return lines[i + 1:]
    return lines


def parse_phases(text):
    phases = {" ": [], "~": [], "x": [], "!": []}
    for line in plan_section(text.splitlines()):
        m = PHASE_RE.match(line)
        if m:
            phases[m.group(1).lower()].append(m.group(2).strip())
    return phases


def _nonempty_str(value):
    return value if isinstance(value, str) and value else None


def _launched_agent(row):
    """这一行是派出（或恢复）后台子 agent 的工具结果时返回 agent id。"""
    r = row.get("toolUseResult")
    if not isinstance(r, dict):
        return None
    if r.get("status") == "async_launched":
        return _nonempty_str(r.get("agentId"))
    return _nonempty_str(r.get("resumedAgentId"))


def _launched_bash(row):
    """这一行是后台 Bash 命令（主动后台、超时或手动转后台）的工具结果时返回任务 id。"""
    r = row.get("toolUseResult")
    return _nonempty_str(r.get("backgroundTaskId")) if isinstance(r, dict) else None


def _stopped_task(row):
    """这一行是 TaskStop 成功停掉任务的结果时返回任务 id。"""
    r = row.get("toolUseResult")
    if not isinstance(r, dict):
        return None
    message = r.get("message")
    if isinstance(message, str) and message.startswith("Successfully stopped task"):
        return _nonempty_str(r.get("task_id"))
    return None


def _finished_tasks(row):
    """Claude Code 排进队列的完成通知里已结束的任务 id（子 agent 和 Bash 命令）。"""
    if row.get("type") == "queue-operation":
        text = row.get("content")
    elif row.get("type") == "attachment":
        attachment = row.get("attachment")
        text = attachment.get("prompt") if isinstance(attachment, dict) else None
    else:
        return []
    return TASK_DONE_RE.findall(" ".join(text.split())) if isinstance(text, str) else []


_UNREADABLE = object()


def _last_mentioned(line, needles):
    hits = [(line.rfind(n), n) for n in needles if n in line]
    return max(hits)[1] if hits else None


def scan_transcript(transcript, needles):
    """返回 (未结束的后台任务数, 会话记录里最后提到的 needle)。读不到记录时第二项为 _UNREADABLE。

    后台任务包括子 agent 和 Bash 后台命令。子 agent 会被恢复，按记录先后加入、移除；
    Bash 命令的完成通知可能写在启动记录前面，按“启动过的 id − 结束过的 id”整份记录计数。
    """
    agents, bash_started, ended, last = set(), set(), set(), None
    try:
        with open(transcript, encoding="utf-8") as f:
            for line in f:
                last = _last_mentioned(line, needles) or last
                if not any(m in line for m in TASK_LINE_MARKERS):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                aid, bid = _launched_agent(row), _launched_bash(row)
                if aid:
                    agents.add(aid)
                if bid:
                    bash_started.add(bid)
                finished = set(_finished_tasks(row))
                stopped = _stopped_task(row)
                if stopped:
                    finished.add(stopped)
                ended |= finished
                agents -= finished
    except (OSError, TypeError):
        return 0, _UNREADABLE
    return len(agents) + len(bash_started - ended), last


def stalled_count(root, state_dir, session_id, text):
    """返回本会话里文档内容连续未变化的拦截次数（含本次）。各会话分开计数。"""
    guard_path = os.path.join(root, state_dir, ".stop-guard.json")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    try:
        with open(guard_path, encoding="utf-8") as f:
            guards = json.load(f)
    except (OSError, ValueError):
        guards = {}
    if not isinstance(guards.get("sessions"), dict):
        guards = {"sessions": {}}
    sessions = guards["sessions"]
    prev = sessions.pop(session_id, {})
    count = prev.get("count", 0) + 1 if prev.get("hash") == digest else 1
    sessions[session_id] = {"hash": digest, "count": count}
    for stale in list(sessions)[:-MAX_GUARD_SESSIONS]:
        del sessions[stale]
    with open(guard_path, "w", encoding="utf-8") as f:
        json.dump(guards, f)
    return count


def build_reason(rel, phases):
    if phases["~"] or phases[" "]:
        current = (phases["~"] or phases[" "])[0]
        remaining = len(phases["~"]) + len(phases[" "])
        return (
            f"[phased-dev-loop] 还有 {remaining} 个阶段未完成，不要停下，也不要询问用户是否继续。\n"
            f"下一步：{current}\n"
            f"1. 如果刚完成的阶段还没在技术方案 {rel} 里标成 [x] 并写验证记录，先补上。\n"
            f"2. 重新读 {rel} 的开发计划，按 phased-dev-loop 的单轮流程继续下一个阶段。\n"
            "3. 只有遇到必须由用户决定的问题时，才把开发状态改成 BLOCKED 并写清阻塞原因后停下。"
        )
    if phases["!"]:
        return (
            f"[phased-dev-loop] 阶段 {phases['!'][0]} 标记为卡住，但开发状态仍是 RUNNING。\n"
            f"要么继续解决它；要么在 {rel} 把开发状态改成 BLOCKED，在该阶段的子项里写清需要用户决定什么，然后再停下。"
        )
    return (
        f"[phased-dev-loop] 所有阶段都已勾选，但开发状态仍是 RUNNING。\n"
        f"执行收尾：跑相关测试和构建（不跑全量），对照技术方案检查是否有遗漏，"
        f"通过后把 {rel} 的开发状态改成 DONE，再向用户汇报。"
    )


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    root = find_project_root(payload.get("cwd") or os.getcwd())
    if root is None:
        return
    pending, rel = session_target(payload.get("transcript_path"), active_plans(root))
    if pending or rel is None:
        return
    text = read_text(os.path.join(root, rel))
    if text is None:
        return
    status_match = STATUS_RE.search(text)
    if not status_match or status_match.group(1).upper() != "RUNNING":
        return

    if stalled_count(root, STATE_DIR, payload.get("session_id", ""), text) > MAX_STALLED_BLOCKS:
        print(json.dumps({
            "systemMessage": (
                f"[phased-dev-loop] 连续 {MAX_STALLED_BLOCKS} 次拦截后技术方案文档没有任何变化，"
                f"已放行停止。请检查 {rel}。"
            )
        }, ensure_ascii=False))
        return

    reason = build_reason(rel, parse_phases(text))
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))


if __name__ == "__main__":
    main()
