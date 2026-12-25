"""L3 / manual package validation hook (Yoola validate-package.mjs etc.)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time

VALIDATOR_REL = ".codex/ks-yoola-devkit/scripts/validate-package.mjs"


def find_node() -> str | None:
    node = shutil.which("node")
    if node:
        return node
    for cand in (
        "/Users/simon/.nvm/versions/node/v22.22.1/bin/node",
        "/usr/local/bin/node",
        "/opt/homebrew/bin/node",
    ):
        if os.path.exists(cand):
            return cand
    return None


def find_validator_script(cwd: str, target_dir: str | None = None, custom_path: str | None = None) -> str | None:
    candidates = []
    if custom_path:
        candidates.append(custom_path)
    if target_dir:
        candidates.append(os.path.join(target_dir, VALIDATOR_REL))
    if cwd:
        candidates.append(os.path.join(cwd, VALIDATOR_REL))
        candidates.append(os.path.join(os.path.dirname(cwd.rstrip("/")), VALIDATOR_REL))
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def infer_subdir(cwd: str, hint_text: str) -> str | None:
    """If a known immediate subdirectory name of cwd is mentioned in prompt/title, pick it."""
    if not cwd or not os.path.isdir(cwd):
        return None
    try:
        subs = [n for n in os.listdir(cwd) if not n.startswith(".") and os.path.isdir(os.path.join(cwd, n))]
    except OSError:
        return None
    text = (hint_text or "").lower()
    best = None
    for name in sorted(subs, key=len, reverse=True):
        if len(name) < 3:
            continue
        if name.lower() in text:
            best = name
            break
    return best


def run_package_verify(cwd: str, subdir: str | None = None, hint_text: str = "", custom_script: str | None = None, timeout: int = 120, dry_run: bool = False) -> dict:
    sub = subdir or infer_subdir(cwd, hint_text)
    target_dir = cwd
    if sub:
        candidate = os.path.normpath(os.path.join(cwd, sub))
        if os.path.commonpath([os.path.abspath(cwd), os.path.abspath(candidate)]) == os.path.abspath(cwd):
            target_dir = candidate
    script = find_validator_script(cwd, target_dir, custom_path=custom_script)
    node = find_node()
    result = {
        "passed": False,
        "errors": 0,
        "warnings": 0,
        "ts": time.time(),
        "subdir": sub or "",
        "dir": target_dir,
        "script": script or "",
        "raw": "",
    }
    if not script:
        result["raw"] = "未找到 validate-package.mjs 校验脚本（已检查项目目录及上级 .codex 目录）。"
        return result
    if not node:
        result["raw"] = "未找到 node 可执行文件，无法运行包校验。"
        return result
    cmd = [node, script, "--dir", target_dir, "--mode", "package"]
    result["cmd"] = cmd
    if dry_run:
        result["passed"] = True
        result["raw"] = "dry-run: " + json.dumps(cmd, ensure_ascii=False)
        return result
    try:
        env = dict(os.environ)
        env["PATH"] = os.path.dirname(node) + os.pathsep + env.get("PATH", "")
        p = subprocess.run(cmd, cwd=target_dir if os.path.isdir(target_dir) else cwd, capture_output=True, text=True, timeout=timeout, env=env)
        raw = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        result["raw"] = raw[-8000:]
        result["returncode"] = p.returncode

        # Try JSON summary first
        errors, warnings, passed = None, None, None
        for m in re.finditer(r"\{[^{}]*(?:errors|warnings|passed)[^{}]*\}", raw):
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict):
                    if "errors" in obj and isinstance(obj["errors"], (int, float)):
                        errors = int(obj["errors"])
                    elif isinstance(obj.get("errors"), list):
                        errors = len(obj["errors"])
                    if "warnings" in obj and isinstance(obj["warnings"], (int, float)):
                        warnings = int(obj["warnings"])
                    elif isinstance(obj.get("warnings"), list):
                        warnings = len(obj["warnings"])
                    if isinstance(obj.get("passed"), bool):
                        passed = obj["passed"]
                    elif isinstance(obj.get("ok"), bool):
                        passed = obj["ok"]
                    if errors is not None or passed is not None:
                        break
            except Exception:
                continue

        if errors is None:
            em = re.search(r"(\d+)\s*(?:errors?|个错误|项错误)", raw, re.I)
            errors = int(em.group(1)) if em else (0 if p.returncode == 0 else 1)
        if warnings is None:
            wm = re.search(r"(\d+)\s*(?:warnings?|个警告|项警告)", raw, re.I)
            warnings = int(wm.group(1)) if wm else 0
        if passed is None:
            passed = (p.returncode == 0 and errors == 0)

        result["errors"] = errors
        result["warnings"] = warnings
        result["passed"] = bool(passed)
    except subprocess.TimeoutExpired:
        result["raw"] = f"包校验超时（>{timeout}s）"
    except Exception as e:
        result["raw"] = f"包校验执行异常: {e}"
    return result
