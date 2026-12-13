"""Static check for stored tool-call rendering (no jsdom here).

Asserts that renderMessage's assistant branch and the live assistant
handler both route tool calls through the shared toolCallBlock helper
(details/pre nodes, call CSS class, JSON pretty-print, string-shape
defensive handling), that the harness assistant event emits {name,
arguments}, and that the duplicated comment in harness._wire_messages is
gone.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
app_js = (ROOT / "miniagent" / "web" / "app.js").read_text()
harness_py = (ROOT / "miniagent" / "harness.py").read_text()

failures = []

# 1. renderMessage assistant branch handles tool_calls.
start = app_js.index("function renderMessage(message)")
branch = app_js[start:start + 4000]
if "message.tool_calls" not in branch:
    failures.append("renderMessage does not reference message.tool_calls")
# The details/pre/JSON block-building now lives in the shared toolCallBlock
# helper (used by renderMessage and the live handler); assert it there.
tcb = app_js[app_js.index("function toolCallBlock(name, argumentsRaw)"):]
tcb = tcb[:tcb.index("function renderMessage(message)")]
if "details" not in tcb or '"pre"' not in tcb:
    failures.append("toolCallBlock does not build details/pre")
if '"call"' not in tcb:
    failures.append("toolCallBlock does not reuse the call class")
if "JSON.parse" not in tcb or "JSON.stringify" not in tcb:
    failures.append("toolCallBlock does not pretty-print arguments via JSON")
if "toolCallBlock(name, raw)" not in branch:
    failures.append("renderMessage does not route through toolCallBlock")
# Tool-call blocks go into a `.tools` container, appended to the box before
# the stamp — matching the live turn's grouping.
if 'el("div", "tools")' not in branch:
    failures.append("renderMessage does not create a .tools container for tool calls")
if not re.search(r"tools\.append\(toolCallBlock\(name, raw\)\)", branch):
    failures.append("renderMessage does not append call blocks into the .tools container")
pos_tools = branch.find('const tools = el("div", "tools")')
pos_boxappend = branch.find("box.append(tools)")
# `stamp` also appears in the user branch above; take the first one after the
# tools append so the check is about the assistant branch's tail.
pos_stamp = branch.find("stamp(box, message.time)", pos_boxappend)
if not (0 <= pos_tools < pos_boxappend < pos_stamp):
    failures.append("tools container creation/append/stamp order is wrong in renderMessage")
# Skip rule still requires all three to be missing.
if not re.search(r"if \(!message\.content && !message\.reasoning && !message\.tool_calls\) return null;",
                 branch):
    failures.append("empty-message skip rule changed or missing")

# 2. No innerHTML introduced anywhere.
if "innerHTML" in app_js:
    failures.append("app.js contains innerHTML")

# 3. The duplicated comment sentence in _wire_messages is gone.
sentence = "the model must never see"
count = len(re.findall(re.escape(sentence), harness_py))
dup = re.search(r"does not define\.\s*\n\s*# `time` is for the transcript", harness_py)
if dup:
    failures.append("duplicate `time` comment still present in _wire_messages")
if count < 1:
    failures.append("the `time` comment was removed entirely")

# 4. Both render paths route through the shared grouping helper, so a
#    transcript reload and scroll-back history group tool results the same
#    way the live view does.
if "function groupToolResults(messages)" not in app_js:
    failures.append("shared groupToolResults helper is missing")
if not re.search(r"for \(const group of groupToolResults\(messages\)\)", app_js):
    failures.append("renderTranscript does not iterate groupToolResults(messages)")
if not re.search(r"for \(const group of groupToolResults\(segment\.messages \|\| \[\]\)\)", app_js):
    failures.append("renderSegment does not iterate groupToolResults(segment.messages)")
group_fn = app_js[app_js.index("function groupToolResults(messages)"):]
group_fn = group_fn[:group_fn.index("function renderTranscript")]
if "last.tools.push(message)" not in group_fn:
    failures.append("groupToolResults does not consume tool messages into the assistant group")
if 'message.role === "tool"' not in group_fn or 'role === "assistant"' not in group_fn:
    failures.append("groupToolResults does not match tool messages against an assistant group")

# 5. Grouped tool results are appended into the assistant box's .tools
#    container (creating one before the stamp if the message had no
#    tool_calls), not as separate top-level nodes.
render_group = app_js[app_js.index("function renderGroup(group)"):]
render_group = render_group[:render_group.index("function renderTranscript")]
if 'tools.append(toolBlock((tool.name || "tool") + " · result", tool.content))' not in render_group:
    failures.append("renderGroup does not append tool results into the .tools container")
container_fn = app_js[app_js.index("function toolsContainer(box)"):]
container_fn = container_fn[:container_fn.index("function renderGroup")]
if "box.insertBefore(tools, stampEl)" not in container_fn:
    failures.append("toolsContainer does not keep the stamp as the last child")
# renderMessage's tool branch remains as the standalone fallback.
if re.search(r'if \(message\.role === "tool"\) \{\s*return toolBlock', app_js) is None:
    failures.append("renderMessage's standalone tool branch (fallback) was removed")

# 6. The harness assistant event carries arguments, not just names, so the
#    live view can draw the same collapsible argument blocks as a reload.
if not re.search(r'tool_calls=\[\{"name": tc\.name, "arguments": tc\.arguments\}',
                 harness_py):
    failures.append("harness assistant event does not emit {name, arguments} tool_calls")

# 7. app.js has a shared toolCallBlock helper used by BOTH render paths,
#    and the live handler tolerates the old plain-string tool_calls shape.
if "function toolCallBlock(name, argumentsRaw)" not in app_js:
    failures.append("shared toolCallBlock helper is missing")
if not re.search(r"details\.append\(el\(\"summary\", \"call\", \"→ \" \+ name\)\)", app_js):
    failures.append("toolCallBlock does not build the `→ name` summary")
if not re.search(r"if \(args\) details\.append\(el\(\"pre\", null, args\)\)", app_js):
    failures.append("toolCallBlock does not guard the <pre> on non-empty arguments")
rm_start = app_js.index("function renderMessage(message)")
rm_branch = app_js[rm_start:rm_start + 4000]
if "tools.append(toolCallBlock(name, raw))" not in rm_branch:
    failures.append("renderMessage does not use toolCallBlock")
if "el(\"details\", \"tool\")" in rm_branch:
    failures.append("renderMessage still builds its own details block inline")
live_handler = app_js[app_js.index("assistant(ev)"):]
live_handler = live_handler[:live_handler.index("tool_result(ev)")]
if "turn.tools.append(toolCallBlock(name, args))" not in live_handler:
    failures.append("live assistant handler does not use toolCallBlock")
if "el(\"div\", \"call\", \"→ \" + name)" in live_handler:
    failures.append("live assistant handler still draws plain → name lines")
if 'const name = (typeof tc === "string") ? tc : (tc.name || "tool");' not in live_handler:
    failures.append("live handler lacks the string-shape defensive name handling")
if 'const args = (typeof tc === "string") ? "" : (tc.arguments || "");' not in live_handler:
    failures.append("live handler lacks the string-shape defensive argument handling")

if failures:
    print("FAIL")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("OK: tool-call rendering shared between live and reload; arguments emitted")