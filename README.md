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

Just run **`/tlmforge:build`** on any real coding task (feature, fix, refactor). It classifies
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
