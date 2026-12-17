# Agents

One folder per agent. Each folder holds that agent's profile, its policy and the
record of what it did:

    agents/<agent>/
      agent.json         what the agent is: prompt, step budget, tool list, knowledge flag
      system_prompt.md   what the agent is told (its policy)
      worklog/           one JSONL file per run (gitignored)

| Folder | Agent | Prompt committed? |
| --- | --- | --- |
| `franky/` | the main chat agent | no: `system_prompt.md` is machine-local; `sample.system_prompt.md` is the template |
| `browser/` | the browsing sub-agent (`browser`) | yes |
| `coding_agent/` | the coding sub-agent (`coding_agent`) | yes |
| `cron/` | the scheduled-jobs agent | yes |
| `email_triager/` | the email triage sub-agent | yes |
| `knowledge_qa/` | the scheduled knowledge QA agent (daily catch-up, weekly verify) | yes |

## Profiles

`miniagent/agent/agents.py` loads `agent.json`. Every field is optional and strict:

```json
{
  "prompt": "system_prompt.md",
  "max_steps": 100,
  "tools": ["read_file", "run_terminal_command"],
  "inject_knowledge": false
}
```

- `prompt` is a file in the same folder. It may not point outside it.
- `max_steps` is 1 to 1000, or null for no announced budget. The harness still
  stops at its own default.
- `tools` is `"*"` (or null, or absent) for everything the harness has, a list
  of tool names, or null for "the engine owns its tools" (the browser agents).
- `inject_knowledge` is `true` or `false` (default `false`). When true, that
  user's saved knowledge is added to this agent's live context. The main chat,
  cron and email triager enable it; the coding and browser sub-agents do not.

The same file is the source of the live-context line the harness appends to the
end of every request:

    [live context — generated for this request, not part of the conversation]
    Current date and time: 2026-12-13 14:30 (Sunday, local time).
    Active user id: alice.
    Be mindful of your resources: you have at most 100 tool-call steps for this task.

The date and time always appear. The user id appears whenever the run belongs
to a user (the CLI has none). The step line appears only when `max_steps` is set, and
the word after "for" is `this turn` for the main and cron agents and `this task`
for the sub-agents. Nothing in that message is stored in the transcript:
`miniagent/agent/context.py` builds it and `miniagent/agent/harness.py` appends it in
`_wire_messages()`.

## Worklogs

A sub-agent's file reads, test output and page snapshots must not enter the
main chat. Only its summary comes back. The full transcript goes to
`agents/<agent>/worklog/`, one file per run:

    <UTC time>-<suffix>.jsonl

The first line is a header (agent, task, outcome, step count, error). Every
following line is one message exactly as the sub-agent held it. The file path
is returned with the summary, so the chat knows where to look without carrying
the contents.

`cron` runs one scheduled instruction and sends only its reply to the chat.
Each run's own context goes to `agents/cron/worklog/`, the same as the other
sub-agents.

`franky` is the main chat itself. Its record is the session transcript store
(`users/<user>/memory/` and the live transcript), not a worklog, so `franky/worklog/` is not
written automatically; it is there for handoff notes.

Worklogs are local: they can contain page text, source code and test output.
