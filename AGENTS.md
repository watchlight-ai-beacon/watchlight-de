# AGENTS.md

Guidance for coding agents (Codex, Copilot, Cursor, Gemini CLI, Claude Code)
working in this repository: the open-source Watchlight Developer Edition.

**Adding Watchlight to another project?** Read the
[integration guide](docs/agents/integrate.md): the install matrix, the
fail-closed rules and a tested recipe per framework. The
[skills](skills/) package the same guidance for coding assistants, and
`watchlight agents-guide` prints the guide from an installed Python
`watchlight` package, 0.16.0 or later. The Node CLI has no such command;
`@watchlight/sdk` ships the guide as `AGENTS-GUIDE.md` in the package.

## Repository layout

| Path | What it holds |
|---|---|
| `src/watchlight/` | the `watchlight` Python package (`govern`, the CLI) |
| `ts/` | the `@watchlight/sdk` npm package |
| `integrations/plugins/python/` | the framework plugins and `watchlight-agent-sdk`, one package per directory |
| `examples/recipes/` | one runnable recipe per framework; the docs and skills quote them |
| `docs/` | the documentation; `docs/agents/` is written for coding agents |
| `skills/` | coding-agent skills (Agent Skills format) |
| `scripts/` | the preflight, the documentation generator and the checks |

## Before you change anything

- Fail closed. A sample is an instruction: every policy denies by default,
  and no code path lets an action run undecided.
- Claim only what the code does. Check a statement against the code before
  you write it in a doc, a skill or a docstring.
- Never put a secret, a token or a real person's data in code, a test, a
  fixture or a doc.
- Sign off every commit (`git commit -s`); a required check rejects
  commits without a Signed-off-by line (DCO).

## Checks

<!-- not-run: shell-install -->
```bash
scripts/preflight.sh                       # the watchlight Python suite, the TS suite, patterns, showcases
python examples/recipes/run.py             # every recipe, offline
python scripts/gen_llms.py --check         # generated docs match their sources
python scripts/check_snippets.py           # docs code comes from recipes
python scripts/check_skills.py             # skill frontmatter
python scripts/check_agent_pointers.py     # CLAUDE.md, GEMINI.md and the other pointers
python scripts/check_metadata.py           # package metadata
```

A plugin's tests run from its own directory:
`cd integrations/plugins/python/<package> && python -m pytest`.

## Documentation for coding agents

- Code in `docs/agents/`, `skills/` and this file comes only from recipe
  regions: put the code in `examples/recipes/<framework>/<name>.py` between
  `# [start:<id>]` and `# [end:<id>]`, quote it with a snippet marker line
  (`<!-- snippet: <path>#<id> -->` followed by `<!-- /snippet -->`), and run
  `python scripts/gen_llms.py`.
- Every recipe asserts at least one denial and runs offline with the
  framework's test or fake model.
- Do not edit generated files: `llms.txt`, `llms-full.txt`,
  `src/watchlight/_agent_guide.md` and `ts/AGENTS-GUIDE.md`. Edit
  `docs/agents/integrate.md` or `docs/llms.manifest.toml` and regenerate.
- `CLAUDE.md`, `GEMINI.md`, `.github/copilot-instructions.md` and
  `.cursor/rules/watchlight.mdc` only point here. Put guidance in this file.
