#!/usr/bin/env python3
"""Check watched GitHub repositories for new commits and notify through Bark."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


API_ROOT = "https://api.github.com"
WATCHED_REPOS = (
    ("Jassy930/HearthPilot", "优化模拟器"),
    ("AmazingAmbudance/HearthPilot", "上游模型"),
)
NOTIFICATION_GROUP = "github监控"
DEFAULT_STATE_PATH = ".github/github-watch-state.json"
DEFAULT_PUSH_URL = "https://api.day.app/push"
REQUEST_TIMEOUT = 20
MAX_COMMITS_PER_BRANCH = 5
MAX_BODY_CHARS = 1800


def api_get(path):
    url = path if path.startswith("https://") else API_ROOT + path
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "HearthPilot-github-watch",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        return json.load(response)


def fetch_branch_heads(repo):
    branches = api_get(f"/repos/{repo}/branches?per_page=100")
    heads = {}
    for branch in branches:
        name = branch.get("name")
        sha = (branch.get("commit") or {}).get("sha")
        if name and sha:
            heads[name] = sha
    return heads


def load_state(path):
    path = Path(path)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"repos": {}}
    repos = state.get("repos") if isinstance(state, dict) else None
    if not isinstance(repos, dict):
        return {"repos": {}}
    clean = {}
    for repo, heads in repos.items():
        if isinstance(repo, str) and isinstance(heads, dict):
            clean[repo] = {
                str(key): str(value)
                for key, value in heads.items()
                if isinstance(key, str) and isinstance(value, str)
            }
    return {"repos": clean}


def save_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def short_sha(sha):
    return sha[:7]


def commit_summary(commit):
    sha = commit.get("sha", "")
    message = ((commit.get("commit") or {}).get("message") or "").strip()
    title = message.splitlines()[0] if message else "（无提交说明）"
    return {"sha": sha, "title": title}


def describe_branch_change(repo, branch, old_sha, new_sha):
    change = {
        "repo": repo,
        "branch": branch,
        "old": old_sha,
        "new": new_sha,
        "new_branch": old_sha is None,
        "commits": [],
        "total": None,
        "url": f"https://github.com/{repo}/commits/{urllib.parse.quote(branch, safe='/')}",
    }
    if old_sha is None:
        try:
            commit = api_get(f"/repos/{repo}/commits/{urllib.parse.quote(new_sha, safe='')}")
            change["commits"] = [commit_summary(commit)]
            change["total"] = 1
            change["url"] = commit.get("html_url") or change["url"]
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
            pass
        return change

    try:
        compare = api_get(f"/repos/{repo}/compare/{old_sha}...{new_sha}")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError):
        return change
    commits = compare.get("commits") or []
    change["commits"] = [commit_summary(commit) for commit in commits]
    change["total"] = int(compare.get("total_commits") or len(commits))
    change["url"] = compare.get("html_url") or change["url"]
    return change


def collect_changes(state):
    previous = state.get("repos", {})
    current = {}
    changes = []
    failures = []
    for repo, label in WATCHED_REPOS:
        try:
            heads = fetch_branch_heads(repo)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError) as error:
            failures.append((repo, error))
            if repo in previous:
                current[repo] = dict(previous[repo])
            continue
        current[repo] = heads
        if repo not in previous:
            # First successful check only records the baseline; do not replay old commits.
            continue
        old_heads = previous[repo]
        for branch in sorted(heads):
            new_sha = heads[branch]
            old_sha = old_heads.get(branch)
            if old_sha == new_sha:
                continue
            change = describe_branch_change(repo, branch, old_sha, new_sha)
            change["label"] = label
            changes.append(change)
    return changes, current, failures


def build_payload(changes):
    lines = []
    for change in changes:
        prefix = f"{change['label']} {change['repo']} / {change['branch']}"
        if change["new_branch"]:
            head = change["commits"][0] if change["commits"] else None
            detail = f" {short_sha(head['sha'])} {head['title']}" if head else f" {short_sha(change['new'])}"
            lines.append(f"{prefix}（新分支）：{detail.strip()}")
            continue
        if change["total"] is None:
            lines.append(f"{prefix}：{short_sha(change['old'])} → {short_sha(change['new'])}")
            continue
        lines.append(f"{prefix}：{change['total']} 个新提交")
        if change["commits"]:
            shown = change["commits"][-MAX_COMMITS_PER_BRANCH:][::-1]
            for commit in shown:
                lines.append(f"- {short_sha(commit['sha'])} {commit['title']}")
            if change["total"] > len(shown):
                lines.append(f"- …另有 {change['total'] - len(shown)} 个提交")
    body = "\n".join(lines)
    if len(body) > MAX_BODY_CHARS:
        body = body[: MAX_BODY_CHARS - 1].rstrip() + "\n…"
    return {
        "title": "GitHub 仓库有更新",
        "body": body,
        "group": NOTIFICATION_GROUP,
        "level": "active",
        "isArchive": 1,
        "url": changes[0].get("url") if changes else "https://github.com/",
    }


def send_bark(payload):
    device_key = os.environ.get("BARK_DEVICE_KEY", "").strip()
    if not device_key:
        print("缺少 BARK_DEVICE_KEY，无法推送。", file=sys.stderr)
        return False
    push_url = os.environ.get("BARK_PUSH_URL", "").strip() or DEFAULT_PUSH_URL
    body = dict(payload)
    body["device_key"] = device_key
    request = urllib.request.Request(
        push_url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return 200 <= response.status < 300
    except Exception as error:
        detail = str(error).replace(device_key, "[redacted]")
        print(f"Bark 推送失败：{detail}", file=sys.stderr)
        return False


def send_test_notification():
    payload = {
        "title": "GitHub 监控已开启",
        "body": (
            "每天 10:00 和 16:00（北京时间）检查：\n"
            "- 优化模拟器 Jassy930/HearthPilot\n"
            "- 上游模型 AmazingAmbudance/HearthPilot\n"
            "有提交更新时推送到「github监控」分组。"
        ),
        "group": NOTIFICATION_GROUP,
        "level": "active",
        "isArchive": 1,
    }
    return send_bark(payload)


def run():
    if os.environ.get("TEST_NOTIFICATION", "").strip().lower() in ("true", "1", "yes"):
        return 0 if send_test_notification() else 1

    state_path = Path(os.environ.get("WATCH_STATE_PATH", "").strip() or DEFAULT_STATE_PATH)
    state = load_state(state_path)
    changes, current, failures = collect_changes(state)
    for repo, error in failures:
        print(f"检查 {repo} 失败：{error}", file=sys.stderr)
    if changes:
        payload = build_payload(changes)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if not send_bark(payload):
            print("Bark 推送失败，保留上次状态以便下次重试。", file=sys.stderr)
            return 1
    save_state(
        state_path,
        {
            "repos": current,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        },
    )
    print(f"检查完成：{len(changes)} 个分支更新")
    return 0


if __name__ == "__main__":
    sys.exit(run())
