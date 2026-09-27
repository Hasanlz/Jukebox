# AGENTS.md

## Working rules

### Commit your changes

Always commit the changes you make, before reporting the work as done. A
finished task that is still uncommitted is not finished: the next agent (or
the user, after a reboot) finds the work only in a chat transcript.

- Commit each piece of finished work on its own — don't batch unrelated
  changes into one commit.
- Write the message for the next reader: what was broken, what the cause
  turned out to be, and what now guards it. When a diagnosis skill was used,
  the hypothesis that turned out correct goes in the message so the next
  debugger inherits the answer.
- Run the tests before committing, not after.
- Never commit credentials. Tokens, `.env` files and `credentials.sh` stay
  untracked and out of the diff.

## Agent skills

### Issue tracker

Issues are tracked as local markdown files under `.scratch/<feature>/` — one spec plus one file per ticket. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `CONTEXT.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
