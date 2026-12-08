# How work gets done: goals, gates, receipts, review

This is the working agreement for anyone changing hollerback, human or agent.
The plan is [`plan.toml`](plan.toml). The tool that enforces it is
[`scripts/gate.py`](../../scripts/gate.py). The reasoning behind the current
plan is in [`README.md`](README.md).

The point: every claim that something is done is backed by a receipt that
another agent can re-check, tied to an exact commit.

## Terms

| Term | Meaning |
|---|---|
| **Goal** | One small, reviewable change with a single outcome. Fits in one sitting and one review. If a goal needs more than ~400 changed lines, split it. |
| **Check** | A measurable condition attached to a goal. `cmd` checks are shell commands that pass on an expected exit code. `manual` checks are things only a person or a live system can show (a message arriving on a phone) and need written evidence. |
| **Gate** | The condition for closing a goal: every check passed on a clean tree, every manual check attested, an independent review approved, and none of it stale. |
| **Receipt** | One JSON line in `receipts/<goal>.jsonl`, appended by `gate.py`. Types: `check`, `attest`, `review`, `close`. Never edit or delete receipts. |
| **Stale** | A receipt stops counting when the goal's `paths` change after it was recorded, when it was recorded on a dirty tree, when HEAD no longer descends from it, or (for check receipts) when that check's `run` or `expect_exit` has been changed in `plan.toml` since. |
| **Milestone** | A group of goals with an exit gate goal (`G<n>.GATE`) that re-runs everything. |

Goal state is derived from receipts and never typed by hand:

```
draft -> todo -> in-progress -> ready -> done
                      ^            |
                      +-- stale ---+        blocked = a dependency isn't done
                                            dropped = set in plan.toml with a reason
```

## Roles

- **Owner** (the maintainer): approves plan changes, does the manual checks that need
  the live gateway or a phone, and decides waivers.
- **Implementer**: the agent or person writing the code for a goal.
- **Reviewer**: a different agent or person with fresh context. Gets the diff
  and the goal's outcome and checks, not the implementer's explanation.
  `gate.py review` rejects a reviewer whose name matches anyone who ran that
  goal's checks, and `close` checks it again, so the order of review and
  checks doesn't matter. A review of an empty diff is rejected. Agents identify themselves with `--by` or `GATE_ACTOR`, e.g.
  `GATE_ACTOR=claude:implementer` and `--by claude:reviewer`.

## The loop for one goal

1. **Pick.** `python3 scripts/gate.py next` names the next actionable goal.
   `python3 scripts/gate.py show <goal>` prints its outcome, checks, paths and
   receipt history. Note the current commit as the review base:
   `BASE=$(git rev-parse HEAD)`.
2. **Read the checks first.** They are the spec. If a check names a test that
   does not exist yet (e.g. `-k contacts_from_pairing`), write that test first
   and watch it fail.
3. **Implement.** Commit in small steps. Start each commit subject with the
   goal id: `G1.2: read contacts from PairingStore`.
4. **Check.** On a clean tree:
   `GATE_ACTOR=<you> python3 scripts/gate.py check <goal>`. It runs every
   `cmd` check and appends a receipt with the commit, exit codes, the last 40
   lines of output and a hash of the full output. Fix and repeat until it
   passes. Failing receipts stay in the log; that is fine and expected.
5. **Attest manual checks** (or ask the owner to):
   `python3 scripts/gate.py attest <goal> <check> --evidence "what was observed"`.
   Evidence says what was seen, with timestamps or log lines, not "works".
   Redact phone numbers.
6. **Review.** Hand a fresh reviewer the goal id, `git diff $BASE..HEAD`, and
   nothing else. In Claude Code, `/code-review high` on the branch, or a
   subagent given only the diff and `gate.py show <goal>`. The reviewer writes
   findings to a JSON file and records them:

   ```
   python3 scripts/gate.py review <goal> --base $BASE --verdict changes \
       --findings findings.json --method "/code-review high" --by claude:reviewer
   ```

   The implementer fixes, re-runs step 4, and the reviewer re-reviews until
   the verdict is `approve`. Each round is its own receipt, so the history of
   what was found and how it was resolved is kept.
7. **Close.** `python3 scripts/gate.py close <goal>`. Refuses unless the gate
   holds at HEAD. Then commit the receipts:
   `git add docs/roadmap/receipts && git commit -m "G1.2: receipts"`.

Receipts in `docs/roadmap/receipts/` don't make the tree dirty for gate
purposes, so recording them never invalidates themselves.

## Findings format

`--findings` takes a JSON list:

```json
[
  {
    "id": "F1",
    "severity": "high",
    "file": "src/hollerback/mcp_server.py",
    "line": 162,
    "summary": "send_signal_message still checks the session map",
    "resolution": "fixed",
    "note": "now uses PairingStore.is_approved; test send_requires_pairing"
  }
]
```

| Field | Rule |
|---|---|
| `severity` | `critical`, `high`, `medium`, `low`, `nit` |
| `resolution` | `open`, `fixed`, `waived`, `deferred` |
| approve | not allowed while any finding is `open` |
| `critical` / `high` | must be `fixed`; cannot be waived or deferred |
| `waived` | needs `note` saying why it's acceptable; owner's call |
| `deferred` | needs `note` and `ref` (a goal id or issue URL) where it will be handled |

## Milestone exit

Each milestone ends with a `G<n>.GATE` goal. To pass it:

```
python3 scripts/gate.py check --milestone M1        # regression sweep, writes receipts
python3 scripts/gate.py verify --milestone M1 --exclude G1.GATE
```

`verify` fails if any goal isn't closed or if a closed goal's latest check
receipt now fails (a regression). It is also safe to run in CI.

## Rolling the plan

Only active milestones are fully specified. Later milestones hold `draft`
goals with an outcome but no checks; `gate.py` refuses to run a draft.

- Each milestone's first goal (`G<n>.0`) details that milestone: turn drafts
  into goals with concrete checks, using what the previous milestone and any
  spike taught. `gate.py lint --no-drafts-in M<n>` must pass.
- The previous milestone's exit gate includes a manual `roll` check: the next
  milestone has been detailed and marked `active`.
- New work found mid-goal goes into `[[backlog]]` in `plan.toml` or a new
  goal, not into the current goal. Scope creep makes reviews unreliable.
- Changing a check is a plan change: its own commit, reason in the message,
  owner approval. Never weaken a check to make code pass.
- Dropping a goal: set `dropped = "<reason>"` in `plan.toml`. Its receipts stay.

## Commands

```
python3 scripts/gate.py status [-v] [--milestone M1]
python3 scripts/gate.py next
python3 scripts/gate.py show <goal>
python3 scripts/gate.py check <goal> | --milestone M1   [--by NAME] [--allow-dirty]
python3 scripts/gate.py attest <goal> <check> --evidence TEXT [--by NAME]
python3 scripts/gate.py review <goal> --base SHA --verdict approve|changes [--findings F] [--method M] [--by NAME]
python3 scripts/gate.py close <goal>
python3 scripts/gate.py verify [--milestone M1] [--exclude G1.GATE]
python3 scripts/gate.py lint [--no-drafts-in M1]
```

`--allow-dirty` exists for quick iteration only; receipts recorded on a dirty
tree never count toward a gate.

The tool is stdlib-only Python 3.11+ so it works before `uv sync` and in any
agent sandbox. Its own tests: `python3 -m unittest discover -s tests -p 'test_gate.py'`.
