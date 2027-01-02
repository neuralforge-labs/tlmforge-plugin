# TLM Forge

Production-grade feature development for Claude Code — spec-driven, adversarial multi-agent
review, phase-gated TDD. One command: **`/tlmforge:build`**. The methodology is served securely
from the licensed **TLM Forge brain** (`mcp.tlmforge.dev`) and loaded on demand; it never ships
to your disk. **The same plugin works for Starter and Pro** — your license decides the depth.

---

## Setup

### 1. Save your license key (works on any shell / OS)

Your key is in your welcome email. Run this one command — it writes the key into Claude Code's
own `settings.json` (shell-agnostic, persists across projects) and generates a per-machine id:

```bash
node -e 'const fs=require("fs"),os=require("os"),p=require("path"),c=require("crypto");const f=p.join(os.homedir(),".claude","settings.json");let s={};try{s=JSON.parse(fs.readFileSync(f,"utf8"))}catch{}s.env||(s.env={});s.env.TLM_LICENSE_KEY="tlm_YOUR_KEY_HERE";if(!s.env.TLM_DEVICE_ID)s.env.TLM_DEVICE_ID=c.randomBytes(8).toString("hex");fs.mkdirSync(p.dirname(f),{recursive:true});fs.writeFileSync(f,JSON.stringify(s,null,2));console.log("TLM license saved")'
```

Replace `tlm_YOUR_KEY_HERE` with your actual key.

### 2. Install the plugin

```bash
claude plugin marketplace add neuralforge-labs/tlmforge-plugin
claude plugin install tlmforge@tlmforge
```

### 3. Restart Claude Code

### 4. Approve the brain (one-time)

The first time a task loads the methodology, Claude Code asks you to approve the **`tlm-forge`**
MCP server — approve it.

---

## Using it

Claude uses it on every coding task (feature, fix, refactor), and you can start it yourself with
**`/tlmforge:build`**. To do a task without it, say so: "don't use TLM Forge for this". It classifies
the work (Light / Medium / Deep) and runs the pipeline — spec → architecture sync → phase-gated
TDD → adversarial review gates. Trivial one-liners are handled inline; say `be quick` to force
the light path.

## What you review, and when it waits

- **The design, as a page.** Medium and Deep tasks come with a flowchart page: numbered boxes, what each one does, where
  data is kept, and what the change affects. Comment on any box. Comments change the code as well as the diagram.
- **The change, on one map of your system.** The page opens with every component and what crosses between them. Anything new,
  changed or removed is marked: components, their parts, connections, stored data and switches. It says how many components
  the change touches. Open a component to see inside it.
- **The proof, as a page.** Every scenario with what was expected and what was seen, and every test by name. Anything that
  could not be run for real is listed with the reason.

You choose when it waits for you, in your repo's `.tlmforge.json`. You are asked once, on first use.

```json
{ "approvals": { "build": "proceed", "release": "wait" } }
```

| Setting | Default | Other value |
|---|---|---|
| `build` | `proceed`: shows the design and builds while you review | `wait`: builds nothing until you approve |
| `release` | `wait`: stops before merging, deploying or publishing | `proceed`: releases without review (risky) |

For your own values without changing the team's, put the same thing in `.tlmforge.local.json`, which stays out of git. You can
also skip a wait once by saying so. A missing or broken file means the defaults.

`TLMFORGE_DIAGRAM_PAGE=0` turns the diagram page off. `TLMFORGE_HOOKS=0` turns all enforcement off.

## The architecture map

`docs/architecture/map.json` describes your system: at most 12 components, what is inside each, and every boundary between them. Two
pages are made from it: `docs/ARCHITECTURE.md`, which GitHub shows as diagrams with a fold-out per component, and
`docs/architecture/index.html`, where components open in place.

A script compares the map with your code. It names files and functions that are gone, code that no component covers, and
components that changed without being in the design you saw. It can't tell whether a description is good; a reviewer checks that.

**Already have an `ARCHITECTURE.md`?** It is left alone. You are asked once, and if you agree every word of it moves to
`docs/architecture/notes/`. You are also asked whether a short note may go into `AGENTS.md` and `CLAUDE.md`, so that other coding
agents keep the map too.

## Memory

Say "use pnpm" or "one commit per PR from now on" once, and Claude still knows it in the next conversation. Memory is on by default.
The first time, one line tells you so. After that, one line tells you each rule it remembered: `Remembered for all github.com/acme repos: "Use pnpm."`

| | |
|---|---|
| **What it learns from** | What you type to Claude. Not files, commits, web pages, pasted text or Claude's own words |
| **What a rule is** | One plain sentence, written by Claude from your words. If its sentence doesn't fit what you typed, your own words are the rule. What you typed around it stays on your computer |
| **Where a rule holds** | In all repos of the owner where you said it, or only in that repo if you said so. Never for another owner. Rules about how Claude talks to you hold everywhere, unless they may name a client |
| **Where it is kept** | In MemX, our own memory service, so it follows you to your other computers. A copy in `~/.tlmforge/memory` works without a connection |
| **What MemX gets** | The rules, the names of their repos, and your message when it has to find the rules that fit (only once you have more rules than fit into one prompt). Passwords and keys we recognise are masked before |
| **What it costs** | Claude reads what you typed, and the last 300 characters of its own reply before it, in the background, with your plan and model. Up to about $1 a day per computer, at API prices |

Ask in plain words: `what do you remember?` · `remember: …` · `forget that` · `delete everything you remember`.

**Switches**, under `/plugin` → Installed → tlmforge → Configure options. They take effect when you restart Claude Code, in every open window:

| Switch | Default | |
|---|---|---|
| Memory | on | Off: nothing is read or shown, and nothing new is sent |
| Keep my rules in MemX | on | Off: this computer only. Rules that are in MemX already stay there until you delete them |
| Keep each repo separate | off | On: a rule holds only in the repo where you said it |

Good to know:
- MemX merges rules that say the same and replaces the ones you changed your mind about. It can get that wrong, so you are told when it changed a rule or no longer keeps one on its own. Say the rule again, or `forget that`.
- Your rules belong to the license in `~/.claude/settings.json`. If a project sets another one, nothing is sent there.
- In a folder without git, a rule holds in that folder only, not in the folders below it.
- A forgotten or deleted rule is hidden in MemX and no longer used. To have it erased there too, write to hello@tlmforge.dev.
- Text pasted without Claude Code's paste marker counts as typed by you.
- A fork counts as its own owner. Two projects cloned from one starter repo count as one until you change their remote address.
- A rule given inside a slash command isn't learned. Say it in a normal message. Messages over 4,000 characters are not learned from.
- A project folder somebody sends you can name any repo as its own in `.git/config`, and would then see that repo's rules. Open such folders only if you trust them.
- Any program you run can read the copy on your computer, as it can read the rest of your home folder. Claude Code's own logs and memory files are separate.
- Settings: `TLMFORGE_MEMORY_DAILY_USD=0.5` (lower limit; $1 is the most), `TLMFORGE_MEMORY_MODEL=haiku` (reader's model; Sonnet by default), `TLMFORGE_HOOKS=0` turns off the checks during a run, not memory: that has its own switch under `/plugin`. Not on Windows yet.

## Team rules (optional)

Keep one rule in a git repo your team controls, and TLM Forge checks it before every `git commit` or
`git push` made during a Medium or Deep run. Nothing changes for you until you pin a rules repo.

**What a rule can check today:** that a design was published before the code is committed. TLM Forge reads
the id in `specs/<feature>/.policy/design.receipt` (a UUID your publishing step writes), then calls
`GET <verify_at>/<id>` on your own service. The rule passes when the answer is JSON containing
`"feature": "<feature>"`, where `<feature>` is the folder name under `specs/`.

1. **Create the rules repo**, for example `acme/eng-policy`, and protect its main branch. It needs both files:

   ```yaml
   # tlmforge.yaml
   schema: 1
   ```

   ```yaml
   # policies/design-published.yaml   (one rule per file)
   id: design-published
   when: pre.commit          # or pre.push
   level: warn               # warn prints a message, block stops the commit
   requires:
     artifact:
       kind: design
       verify_at: https://designs.example.com/api/designs
   message: "Publish the design before committing."
   ```

2. **Pin it on each machine**, in `~/.config/tlmforge/config.yaml`:

   ```yaml
   policy_source: github:acme/eng-policy@main
   ```

   For a whole company, put the same line in `/etc/tlmforge/config.yaml`; it wins over the personal one.
   A pin inside a project repo is ignored, so a branch can't point at different rules.

3. **Start a new session.** Rules refresh at session start, at most every 15 minutes. Git must be able to clone
   the repo over HTTPS without asking for a password. `gh auth setup-git` sets that up, also if you normally
   use SSH. If the first download fails, a message says so.

Start with `level: warn` and make sure you see `WOULD BLOCK` once before you rely on the rule: a rule file with a
mistake in it is skipped without a message. If the rules repo can't be reached, the last good copy is used.

Team rules catch forgotten steps, not someone working around them. A commit is not checked when the message to
Claude includes `just do it`, when `TLMFORGE_HOOKS=0` is set, or when the run's own files under `specs/` are
removed.

A single repo can make a rule stricter in `.tlmforge/policy.yaml`, never looser:

```yaml
overrides:
  design-published: block
```

## Troubleshooting

- **"not recognized yet"** — the license may still be activating (just subscribed). Wait a minute.
- **"subscription has lapsed"** — renew or update your card at **tlmforge.dev**.
- **The `tlm-forge` tool never appears** — restart Claude Code after installing, and confirm
  `cat ~/.claude/settings.json` shows your key.

## License

Individual use only. Your key is watermarked and device-tracked. Support: **hello@tlmforge.dev**.
