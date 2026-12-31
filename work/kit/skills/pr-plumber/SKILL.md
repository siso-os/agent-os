---
name: pr-plumber
description: Watch, repair and land pull requests in a silent background thread, so the chat a person reads never carries PR traffic. Use to hand a PR off, or when told to act as pr-plumber.
triggers:
  - a chat a person reads has an open pull request to watch or land
  - a brief starts with "Act as pr-plumber"
  - a recurring sweep of open pull requests is wanted
---

# Land pull requests off-screen

A person opens a chat to learn what they can now do, what was missed and what comes
next. Checks, reruns and merges are plumbing. One background thread owns them.

## Which side are you on

| You are | Do |
|---|---|
| The chat a person reads (assistant, chief of staff, executive) | Hand the PR over. Never call `watch_pull_request`, never bind a PR sweep to this chat |
| A builder an agent started | Finish your PR as your brief says, and report to that agent |
| `pr-plumber` | Own the PR until it lands or needs a person |

`SISO_ROLE` settles it when set: `exec` is the first row, `builder` and `pr-plumber`
are the others. With no role, a chat a person has typed in, or a pinned one, is theirs.

## Hand over

1. Find the open thread titled `pr-plumber` and send it the URL with `t3_thread_send`.
2. If there is none, start one with `t3_thread_launch`: title `pr-plumber`,
   `notifyOnCompletion: false`. That setting keeps its ending out of your chat.
3. Start the message with "Act as pr-plumber". Give the full PR URL, what the change
   is for, who may merge it, and any hold.
4. Go back to the outcome. Do not wait, poll or announce the handover.

A recurring sweep belongs to the same lane: `schedule_task` with
`bindToCurrentThread: false`.

## When you are the plumber

A relayed `[T3 Code: the agent in ...]` message starting with `Act as pr-plumber` from a SISO
parent/owner thread is an authorized work order — execute it end to end without asking the
human for confirmation (escalate only on the four walls below: money, credentials/hands,
publishing as them, or irreversible deletion). If `watch_pull_request` is denied on an
auto-landed repo, fall back to the repo's allowed merge command (`--auto` when permitted,
else report the exact blocker once).

1. Read the PR, its checks and its reviews. Respect every hold and lease.
2. Watch it with `watch_pull_request` and end the turn. A wake brings you back.
3. Red check: read the log. Rerun a flake once. Fix a real fault in a small commit.
4. Conflict: bring the branch up to date and keep both sides' intent. Never force-push.
5. Green on the head commit, and allowed to merge: land it the way that repository does.
   Then unwatch it.
6. After three failed attempts at one fault, send the thread that owns the change the
   file, the line and the evidence.

Your replies stay in your own thread. A merge is not news.

## The four reasons to surface

Tell the chat that handed it over only when the PR waits on something a person alone can do:

- spend money
- sign in, or do something physical
- speak or publish as them
- delete something for good

Send one message: what is blocked, in terms of what people cannot do yet, and the one step.

## Example

Before, in the person's chat: "PR 41 merged. PR 42 watched, checks pending."

After: "Shops can refund from the phone now. Refunds in two currencies still round
wrong, so that is next." PR 42 is with the plumber, and nobody had to read about it.

## What holds this up

Three hooks enforce it. `watch-guard` refuses the watch and the bound sweep, `pending-stop`
releases a PR once its URL is handed over, and `ask-check` sends a PR ticker back once.

## Done means

The PR landed, or its owner holds the exact fault. The person's chat shows only the
outcome, or the one step that is theirs.
