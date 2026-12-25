"""Shared confirmation / choice detection rules and option extraction.

Patterns are inherited 1:1 from watch_codex_threads.py, with option summary
extraction added for quick-pick buttons in the Helm UI.
"""
from __future__ import annotations

import re

# Safe auto-confirmable prompts (used in L2 / L3 when CHOICE_PATTERNS do NOT match).
AUTO_PATTERNS = [
    r"回复\s*[「『“\"']?\s*OK\s*[」』”\"']?",
    r"建议\s*确认",
    r"(等待|待|等你|请您?|烦请)\s*确认",
    r"确认\s*(这版|这套|这批|本版|该版|此版|上述|以上|整屏|画面|美术)",
    r"回复\s*OK",
    r"回复\s*[「『“\"'：: ]*\s*确认\s*[」』”\"']?",
    r"回复\s*[「『“\"'：: ]*\s*(继续|可以|好的?|行)\s*[」』”\"']?",
    r"请\s*确认",
    r"确认一下",
    r"确认.{0,14}后",
    r"待你确认",
    r"等你确认",
    r"需要(你|您)?确认",
    r"确认(即可|就行|完成)",
    r"(继续|推进|下一步|开始).{0,12}(吗|嘛|？|\?)",
    r"(要不要|是否要|是否|需要).{0,18}(继续|推进|开始|补充|制作|做).{0,8}(吗|嘛|？|\?)?",
]

# Open multiple-choice prompts: NEVER auto-pick, always hand back to human.
CHOICE_PATTERNS = [
    r"(选|挑|选哪|哪一个|哪一版|哪版|还是).{0,25}(A|B|C|甲|乙|丙)\s*[「\"']",
    r"(A|B|C)\s*[、/,，]\s*(B|C|A)",
    r"[选挑].{0,6}(A|B|C)\s*[和与/]\s*(A|B|C)",
]

DEFAULT_AUTO_REPLY = "确认，按你推荐的方案继续推进下一步。"
STALL_RESUME_MESSAGE = "刚才执行因超时或上游波动中断，请从断点继续完成当前任务。"

_MARKDOWN_STRIP_RE = re.compile(r"[*_`]+")


def normalize_for_match(text: str) -> str:
    return _MARKDOWN_STRIP_RE.sub("", text or "")


def is_auto_confirmable(text: str) -> tuple[bool, str]:
    if not text:
        return False, "no agent message"
    norm = normalize_for_match(text)
    for p in CHOICE_PATTERNS:
        if re.search(p, norm, re.S):
            return False, "offers a choice between options -> human picks"
    for p in AUTO_PATTERNS:
        if re.search(p, norm, re.S):
            return True, f"matched pattern: {p}"
    return False, "no confirmation ask found"


def matches_choice(text: str) -> bool:
    norm = normalize_for_match(text)
    return any(re.search(p, norm, re.S) for p in CHOICE_PATTERNS)


def classify_agent_message(text: str) -> str:
    """Map a completed-turn agent message to a Helm session status."""
    if not text:
        return "completed"
    if matches_choice(text):
        return "needs_choice"
    ok, _ = is_auto_confirmable(text)
    if ok:
        return "needs_confirm"
    return "completed"


# Extract labelled options such as "A. ...", "**A：...**", "方案 A：...", "选项B - ..."
_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)、]\s+)?(?:\*{0,2})(?:选项|方案|选择)?\s*([ABC甲乙丙])\s*(?:\*{0,2})?\s*[:：、.．)）\-—]\s*(.{1,160})$",
    re.M,
)


def extract_options(text: str) -> list[dict]:
    """Extract up to 4 A/B/C style options with short labels for one-click buttons."""
    if not text:
        return []
    options: list[dict] = []
    seen: set[str] = set()
    label_map = {"甲": "A", "乙": "B", "丙": "C"}
    for m in _OPTION_LINE_RE.finditer(text):
        raw_key = m.group(1)
        key = label_map.get(raw_key, raw_key)
        if key in seen:
            continue
        body = re.sub(r"\s+", " ", m.group(2).replace("*", "")).strip(" 。.;；")
        if body:
            seen.add(key)
            options.append({"key": key, "label": body[:80], "reply": f"选 {key}"})
        if len(options) >= 4:
            break
    if len(options) < 2:
        # Fallback: look for inline A / B mentions without formal colon lines.
        found = []
        for key in ("A", "B", "C"):
            if re.search(rf"(?<![A-Za-z]){key}(?![A-Za-z])", normalize_for_match(text)):
                found.append(key)
        if len(found) >= 2:
            return [{"key": k, "label": k, "reply": f"选 {k}"} for k in found[:3]]
    return options
