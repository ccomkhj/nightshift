"""`nightshift run --issue REF`: the goal of a shift from a GitHub or Linear issue.

The issue is read on the user's computer with a login they already have, and only its text travels with
the shift: the sandbox gets no access to the tracker. GitHub is read with `gh`. Linear has no command line,
but Claude Code can be connected to it: we have it make one read call and take the issue from the answer of
Linear's tool, not from what the model writes.
"""
import json
import re

from . import core
from .core import NightshiftError

GITHUB_URL = re.compile(r"https://[^/]+/[^/]+/[^/]+/issues/\d+(?:[?#].*)?")
GITHUB_REF = re.compile(r"(?:([\w.-]+/[\w.-]+))?#?(\d+)")
LINEAR_REF = re.compile(r"(?:https://linear\.app/[^/]+/issue/)?([A-Za-z][A-Za-z0-9]*-\d+)(?:[/?#].*)?")

# the read tool of Linear's MCP server, under each name the server gets: plugin, `claude mcp add linear`, claude.ai connector
LINEAR_TOOLS = ["mcp__%s__RetrieveEntities" % server for server in ("plugin_linear_linear", "linear", "claude_ai_Linear")]


def fetch(ref, repo_dir="."):
    """Read an issue. Returns {"name", "title", "body", "url", "comments"}; `comments` is how many there are."""
    ref = ref.strip()
    linear = LINEAR_REF.fullmatch(ref)
    if linear:
        return from_linear(linear.group(1).upper(), repo_dir)
    if GITHUB_URL.fullmatch(ref):
        return from_github([ref], repo_dir)
    github = GITHUB_REF.fullmatch(ref)
    if github and (not github.group(1) or "#" in ref):
        repo, number = github.groups()
        return from_github([number] + (["-R", repo] if repo else []), repo_dir)
    raise NightshiftError("'%s' is not an issue. Use a GitHub issue (12, owner/repo#12 or its URL) or a Linear issue "
                          "(ENG-123 or its URL)." % ref)


def from_github(args, repo_dir):
    rc, out, err = core.run_argv(["gh", "issue", "view"] + args + ["--json", "number,title,body,url,comments"],
                                 timeout=60, where="GitHub", cwd=repo_dir)
    if rc != 0:
        raise NightshiftError("Cannot read the GitHub issue: %s" % err.strip()[-500:])
    data = json.loads(out)
    if "/pull/" in data["url"]:  # GitHub numbers both alike, and gh does not mind
        raise NightshiftError("%s is a pull request, not an issue." % data["url"])
    return {"name": "Issue #%d" % data["number"], "title": data["title"], "body": data["body"], "url": data["url"],
            "comments": len(data["comments"])}


def from_linear(key, repo_dir):
    query = {"entities": [{"type": "Issue", "id": key}], "selectByType": {"Issue": {
        "identifier": True, "title": True, "description": True, "url": True, "comments": {"select": {"id": True}}}}}
    prompt = ("Call the tool RetrieveEntities of the Linear MCP server once, with exactly this input:\n%s\n"
              "Then reply only: ok. If you do not have that tool, reply only: no Linear tool" % json.dumps(query))
    rc, out, err = core.run_argv(
        ["claude", "-p", "--model", "haiku", "--output-format", "stream-json", "--verbose", "--permission-mode", "default",
         "--tools", "ToolSearch", "--allowedTools", "ToolSearch"] + LINEAR_TOOLS,
        stdin=prompt.encode(), timeout=120, where="Linear through Claude Code", cwd=repo_dir)
    said = err.strip()   # why it failed: the last words of the tool, or else of Claude
    tool_said, answered = None, False
    for line in out.splitlines():
        event = json.loads(line) if line.startswith("{") else {}
        if event.get("type") == "result":
            said = event.get("result") or said
        for text in tool_answers(event):
            tool_said = text.strip() or tool_said
            try:
                data = json.loads(text)
            except ValueError:
                continue
            if not isinstance(data, dict) or "entities" not in data:
                continue
            answered = True
            for issue in data["entities"]:
                if issue.get("identifier") == key:
                    return {"name": key, "title": issue["title"], "body": issue.get("description") or "", "url": issue["url"],
                            "comments": len(issue.get("comments") or [])}
    if answered:
        raise NightshiftError("Linear has no issue %s that you can see. If it moved to another team, use its new number." % key)
    raise NightshiftError("Cannot read %s from Linear: %s\nIt is read through Claude Code on this computer. `claude mcp list` "
                          "must show Linear as connected." % (key, (tool_said or said)[:500] or "no answer"))


def tool_answers(event):
    """The texts that tools returned in one event of Claude Code's stream-json."""
    content = (event.get("message") or {}).get("content") if event.get("type") == "user" else None
    for block in content if isinstance(content, list) else []:
        if block.get("type") != "tool_result":
            continue
        parts = block.get("content")
        for text in [parts] if isinstance(parts, str) else [p.get("text") or "" for p in parts or []]:
            yield text


def goal(issue, extra=None):
    """The goal of a shift that works on `issue`. `extra` are the user's own words, which come last and win."""
    text = "%s: %s\n\n%s\n\nSource: %s (you cannot open it from here)" % (
        issue["name"], issue["title"], issue["body"].replace("\r\n", "\n").strip() or "(the issue has no description)", issue["url"])
    if extra and extra.strip():
        text += "\n\nInstructions for this shift. Where they differ from the issue, they win:\n" + extra.strip()
    return text
