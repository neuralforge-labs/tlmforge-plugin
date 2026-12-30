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

## Troubleshooting

- **"not recognized yet"** — the license may still be activating (just subscribed). Wait a minute.
- **"subscription has lapsed"** — renew or update your card at **tlmforge.dev**.
- **The `tlm-forge` tool never appears** — restart Claude Code after installing, and confirm
  `cat ~/.claude/settings.json` shows your key.

## License

Individual use only. Your key is watermarked and device-tracked. Support: **hello@tlmforge.dev**.
