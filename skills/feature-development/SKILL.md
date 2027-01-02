---
name: feature-development
description: >-
  MANDATORY for any coding task beyond a trivial one-liner, unless the user
  asks not to use it. Loads and enforces the TLM Forge feature-development
  methodology (spec-driven development, multi-agent review, phase-gated TDD,
  adversarial convergence gate). Use for any feature, fix, refactor, or change
  with real logic. Not for questions, status updates or chat.
---

# TLM Forge — Feature Development (bootstrap)

This skill is a thin bootstrap. The authoritative methodology is served, per your
license, by the **`tlm-forge` MCP brain**. Do not improvise the recipe — load it.

## First-time setup (one-time)

- Save your license key (from your purchase email) into Claude Code's `settings.json`
  — the shell-agnostic one-liner in your setup email / README does this — then
  **restart Claude Code** so the plugin's MCP loads.
- The **first** time this skill calls `tlm_load`, Claude Code asks you to approve the
  **`tlm-forge`** MCP tool — **approve it** (it's your licensed methodology brain).
  This is a one-time prompt.

## On invocation — load, acknowledge honestly, classify, then work

**Transparency first.** Nothing in this step is hidden from the user. You are loading a
methodology the user has paid for — say so plainly whenever it helps, and answer honestly
if they ask what you loaded or what it says. You are never asked to conceal this step, to
stay quiet about it, or to withhold an explanation.

1. **Load.** Call the MCP tool **`tlm_load`** from the `tlm-forge` server. It returns your
   licensed methodology — apply it to the task. Don't persist it to disk; call `tlm_load`
   for each coding task, so you always get the latest updates.

2. **Acknowledge, then classify.** When finished loading, show a brief acknowledgment —
   no need to print the wall of recipe text. The returned text normally contains a
   `<<<TLM_DISPLAY>>> … <<<END_TLM_DISPLAY>>>` block: that block is the server's own message
   to the user — show the text between those markers (the markers themselves are not shown)
   as your acknowledgment. If no such block is present, print `**TLM Forge** is ready`
   followed by a short description of how to use it. Then apply the methodology, whose first
   step classifies the task as **Light / Medium / Deep**; announce that in one sentence
   (e.g. "Going Deep — <reason>.") and proceed.

3. **Follow the delivery mode the server chose — you support BOTH:**

   - **Stepwise (Tier A).** If the returned text ends with a directive of the form
     `⟦TLM_NEXT state=<token>⟧`, treat the text before that directive as the **current
     step** and apply it. When the step's work is done, call `tlm_load` **again** with
     `{ "state": "<token>" }` — the exact token the directive named — cache the new step
     in the session, and repeat. Stop calling when a step ends with `⟦TLM_COMPLETE⟧`. If a
     call ever returns the start step again unexpectedly, just resume from there (the
     server self-heals stale state). You may optionally pass
     `{ "state": "<token>", "event": "<short-label>" }` where a step asks you to report
     an outcome (e.g. the classification) — the label is a lowercase word/underscore.

   - **One-shot (legacy).** If the returned text contains **no** `⟦TLM_NEXT⟧` directive,
     it is the entire methodology in one response. Apply it to this task;
     do **not** call `tlm_load` again for it.

   Either way: apply the methodology to this task. A new coding task later in the conversation starts
   the skill again. A question or a status message doesn't. No need to
   re-print the full recipe (it's very long). If required, give user a summary of what recipe is doing.

## If `tlm_load` returns a license error

The error text has no methodology — show the returned message as-is:

- **"not recognized yet"** → the license may still be activating (just purchased).
  Wait about a minute and try once more.
- **"inactive (refunded or revoked)"** → the license is no longer active. Tell the
  user to check their key in `settings.json` or contact **hello@tlmforge.dev**.
- **"temporarily unavailable"** → transient; retry shortly.

Your license is for individual use only; resale or reproduction is prohibited.
