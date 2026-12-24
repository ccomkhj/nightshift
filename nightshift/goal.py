"""What a shift works on: `nightshift run WHAT...`, where every WHAT is a text, a file, an issue or a document.

One rule tells them apart: a text has a space in it. Anything else must be a file that exists, or an issue or
document that can be read. What is neither is an error, because a mistyped file name must not become the goal
of a whole night.

Issues and documents are read on the user's computer with a login they already have, and only their text
travels with the shift: the sandbox gets no access to the tracker. GitHub is read with `gh`. Linear has no
command line, but Claude Code can be connected to it: we have it make one read call and take the text from the
answer of Linear's tool, not from what the model writes.
"""
import json
import re
from pathlib import Path

from . import core
from .core import NightshiftError

GITHUB_URL = re.compile(r"https://[^/]+/[^/]+/[^/]+/issues/\d+(?:[?#].*)?")
GITHUB_REF = re.compile(r"(?:(?:([\w.-]+/[\w.-]+))?#)?(\d+)")
LINEAR_ISSUE = re.compile(r"(?:https://linear\.app/[^/]+/issue/)?([A-Za-z][A-Za-z0-9]*-\d+)(?:[/?#].*)?")
LINEAR_DOCUMENT = re.compile(r"(https://linear\.app/[^/]+/document/(?:[^/?#]*-)?([0-9a-f]{12}))(?:[/?#].*)?")

# the read tool of Linear's MCP server, under each name the server gets: plugin, `claude mcp add linear`, claude.ai connector
LINEAR_TOOLS = ["mcp__%s__RetrieveEntities" % server for server in ("plugin_linear_linear", "linear", "claude_ai_Linear")]


def build(what, texts=(), files=(), repo_dir=".", say=lambda line, warning=None: None):
    """The goal of a shift from the arguments of `run`, or "" if there are none. `texts` and `files` say what they
    are and are not guessed. `say` hears how every argument was understood."""
    sources, instructions = [], []
    for item in what:
        if not item.strip():
            raise NightshiftError("One of the arguments is empty.")
        if re.search(r"\s", item.strip()) and not Path(item).is_file():
            instructions.append(item)
        else:
            sources.append(from_file(item) if Path(item).exists() else fetch(item, repo_dir))
    sources += [from_file(path) for path in files]
    instructions = [text.strip() for text in instructions + list(texts) if text.strip()]
    for source in sources:
        say("Read %s" % source["origin"], "Its comments are not sent (%d). Add what matters in your own words." % source["comments"]
            if source["comments"] else None)
    for text in instructions:
        say("Text: %s" % text.splitlines()[0][:80])
    if not sources:
        return "\n\n".join(instructions)
    if len(sources) == 1 and not instructions:
        return sources[0]["text"]
    parts = [("%s:\n\n%s" % (s["heading"], s["text"])) if s["heading"] else s["text"] for s in sources]
    if instructions:
        parts.append("Instructions for this shift. Where they differ from the above, they win:\n\n" + "\n\n".join(instructions))
    return "\n\n---\n\n".join(parts)


def from_file(path):
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except IsADirectoryError:
        raise NightshiftError("%s is a folder. Name the files in it." % path)
    except UnicodeDecodeError:
        raise NightshiftError("%s is not a text file. Save it as Markdown or plain text." % path)
    except OSError as exc:
        raise NightshiftError("Cannot read %s: %s" % (path, exc.strerror))
    if not text:
        raise NightshiftError("%s is empty." % path)
    return {"origin": "file %s" % path, "heading": "File %s" % path, "text": text, "comments": 0}


def fetch(ref, repo_dir="."):
    """Read an issue or a document as a source: {"origin", "heading", "text", "comments"}."""
    ref = ref.strip()
    linear = LINEAR_ISSUE.fullmatch(ref)
    if linear:
        key = linear.group(1).upper()
        return from_linear("Issue", key, key, repo_dir)
    document = LINEAR_DOCUMENT.fullmatch(ref)
    if document:
        return from_linear("Document", document.group(1), document.group(2), repo_dir)
    if GITHUB_URL.fullmatch(ref):
        return from_github([ref], repo_dir)
    github = GITHUB_REF.fullmatch(ref)
    if github:
        repo, number = github.groups()
        return from_github([number] + (["-R", repo] if repo else []), repo_dir)
    raise NightshiftError(
        "'%s' is not a file here, and not an issue. Say what to do with any mix of:\n"
        "  text in quotes    \"Fix the failing tests\"\n"
        "  a file            spec.md\n"
        "  a GitHub issue    12, owner/repo#12 or its URL\n"
        "  from Linear       ENG-123, or the URL of an issue or a document" % ref)


def published(name, title, body, url, comments):
    return {"origin": url, "heading": None, "comments": comments, "text": "%s: %s\n\n%s\n\nSource: %s (you cannot open it from here)" % (
        name, title, (body or "").replace("\r\n", "\n").strip() or "(it has no text)", url)}


def from_github(args, repo_dir):
    rc, out, err = core.run_argv(["gh", "issue", "view"] + args + ["--json", "number,title,body,url,comments"],
                                 timeout=60, where="GitHub", cwd=repo_dir)
    if rc != 0:
        raise NightshiftError("Cannot read GitHub issue %s: %s" % (args[0], err.strip()[-500:]))
    data = json.loads(out)
    if "/pull/" in data["url"]:  # GitHub numbers both alike, and gh does not mind
        raise NightshiftError("%s is a pull request, not an issue." % data["url"])
    return published("Issue #%d" % data["number"], data["title"], data["body"], data["url"], len(data["comments"]))


def from_linear(kind, ref, key, repo_dir):
    """Read the issue or document `ref`. `key` is what its answer must carry: the number, or the end of the URL."""
    body = {"Issue": "description", "Document": "body"}[kind]
    fields = {"title": True, body: True, "url": True, "comments": {"select": {"id": True}}}
    if kind == "Issue":
        fields["identifier"] = True
    query = {"entities": [{"type": kind, "id": ref}], "selectByType": {kind: fields}}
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
            for entity in data["entities"]:
                if key == entity.get("identifier") or kind == "Document" and (entity.get("url") or "").endswith(key):
                    return published(key if kind == "Issue" else "Document", entity["title"], entity.get(body), entity["url"],
                                     len(entity.get("comments") or []))
    if answered:
        raise NightshiftError("Linear has no %s %s that you can see. If it moved, use its new number or URL." % (kind.lower(), ref))
    raise NightshiftError("Cannot read %s from Linear: %s\nIt is read through Claude Code on this computer. `claude mcp list` "
                          "must show Linear as connected. Or save the text as a file and pass that." % (ref, (tool_said or said)[:500] or "no answer"))


def tool_answers(event):
    """The texts that tools returned in one event of Claude Code's stream-json."""
    if event.get("type") != "user":
        return
    full = event.get("tool_use_result")   # of a long answer (~50 KB) the message has only the beginning
    if isinstance(full, dict) and isinstance(full.get("content"), str):
        yield full["content"]
    content = (event.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if block.get("type") != "tool_result":
            continue
        parts = block.get("content")
        for text in [parts] if isinstance(parts, str) else [p.get("text") or "" for p in parts or []]:
            yield text
