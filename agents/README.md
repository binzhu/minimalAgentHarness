# Agents

One folder per agent. Each folder holds that agent's policy and the record of
what it did:

    agents/<agent>/
      system_prompt.md   what the agent is told (its policy)
      worklog/           one JSONL file per run (gitignored)

| Folder | Agent | Prompt committed? |
| --- | --- | --- |
| `franky/` | the main chat agent | no: `system_prompt.md` is machine-local; `sample.system_prompt.md` is the template |
| `browser/` | the browsing sub-agent (`browser_use`) | yes |
| `coding_agent/` | the coding sub-agent (`coding_agent`) | yes |
| `cron/` | the scheduled-jobs agent | yes |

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
(`memory/` and the live transcript), not a worklog, so `franky/worklog/` is not
written automatically; it is there for handoff notes.

Worklogs are local: they can contain page text, source code and test output.
