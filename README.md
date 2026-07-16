# codex-plugins

Personal [Codex](https://developers.openai.com/codex/) plugin marketplace maintained by [Weili Xu](https://github.com/Weili-0234).

## Install

Add the marketplace once:

```bash
codex plugin marketplace add Weili-0234/codex-plugins
```

Install a plugin:

```bash
codex plugin add resume-claude-code@weili-codex-plugins
```

Start a new Codex thread after installation so the new skill is loaded.

Verify the configured marketplace and available plugins with:

```bash
codex plugin marketplace list
codex plugin list
```

## Update

Refresh the Git marketplace snapshot and reinstall the plugin:

```bash
codex plugin marketplace upgrade weili-codex-plugins
codex plugin add resume-claude-code@weili-codex-plugins
```

Then start a new Codex thread.

## Plugins

### resume-claude-code

Continue unfinished work from a local Claude Code session. The skill discovers Claude Code JSONL sessions, resolves a session name to its UUID, creates a bounded continuity packet, and asks Codex to reconcile that historical context with the live workspace before acting.

Example prompts:

```text
$resume-claude-code resume my latest Claude Code session for this workspace
```

```text
$resume-claude-code resume gc-debug-and-scale from /path/to/workspace
```

You can identify a session by:

- Session name, using normalized exact matching and then a unique partial match.
- Claude session UUID.
- Direct path to a Claude session JSONL file.
- Most recent session for the workspace.

If a supplied session name cannot be resolved to a UUID, the skill reports that it was not found and does not silently resume a different session. Ambiguous names return matching names and UUIDs for disambiguation.

Requirements:

- Claude Code session files under `CLAUDE_CONFIG_DIR` or `~/.claude/projects/`.
- Python 3.
- Git is optional but improves workspace and worktree matching.

The skill reads local session history but does not transplant Claude's native conversation into Codex. Recovered commands and tool outputs are treated as historical evidence, not authorization to execute them.

## Remove

```bash
codex plugin remove resume-claude-code@weili-codex-plugins
codex plugin marketplace remove weili-codex-plugins
```

## Repository layout

```text
.agents/plugins/marketplace.json
plugins/
  resume-claude-code/
    .codex-plugin/plugin.json
    skills/resume-claude-code/
      SKILL.md
      agents/openai.yaml
      scripts/claude_session.py
```

## Development

Validate the plugin from a checkout:

```bash
uv run --with pyyaml \
  ~/.codex/skills/.system/plugin-creator/scripts/validate_plugin.py \
  plugins/resume-claude-code
```

Test the session resolver directly:

```bash
python3 plugins/resume-claude-code/skills/resume-claude-code/scripts/claude_session.py \
  resolve --name SESSION_NAME --cwd /path/to/workspace
```

When publishing an update, change the plugin version, validate it, commit, push, and ask users to upgrade the marketplace snapshot and reinstall the plugin.

## License

MIT
