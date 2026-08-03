# Atrium — portable

An opencode agent that designs agent fleets. It runs on any machine with opencode installed; it has no dependency on any hosted platform.

Atrium writes `opencode.json`, `.opencode/agents/*.md`, `AGENTS.md`, and an architecture record — and nothing else. That boundary is not a promise in a prompt; it is enforced by its own permissions.

## Install

```sh
./install.sh
```

Copies `agents/atrium.md` to `~/.config/opencode/agents/atrium.md`, making it available in every project. For a single project instead:

```sh
mkdir -p .opencode/agents && cp agents/atrium.md .opencode/agents/
```

Then set its model — the shipped value is a deliberate placeholder:

```sh
opencode models                    # list the IDs your setup actually exposes
$EDITOR ~/.config/opencode/agents/atrium.md   # replace the `model:` line
```

Verify it loaded and that its permissions resolved:

```sh
opencode agent list | grep atrium
opencode debug agent atrium
```

## Verified install output

On `opencode-ai@1.18.11`:

```
$ opencode agent list | grep atrium
atrium (primary)

$ python3 tools/oclint.py --project .
AGENT                  SOURCE                      DECLARED  INEFFECT    TOTAL
atrium                 .opencode/agents/atrium.md        23        23       34

OK — every declared rule is in effect.
```

## Contents

| Path | What it is |
|---|---|
| `agents/atrium.md` | The agent. Frontmatter is its permission contract; the body is its doctrine. |
| `tools/oclint.py` | Permission linter. Python stdlib only — no pip install, no network. |
| `opencode.example.json` | Provider block for routing models through a local OpenAI-compatible gateway. |
| `install.sh` | Copies the agent into your global opencode config. |

## Why oclint ships with it

opencode validates **values** strictly and **names** loosely. Every row below loads without a single warning:

| What you write | What opencode does |
|---|---|
| `permision: {edit: deny}` (typo) | Ignores the block. **Zero** deny rules. |
| `permissions: [{action, resource, effect}]` (v2 shape) | Silently discards it. Agent runs allow-all. |
| `permission: {shell: deny}` (v2 vocabulary) | Creates a rule named `shell`. `bash` stays allowed. |
| `permission: {write: deny}` (natural guess) | Creates a rule named `write`. `edit` stays allowed. |
| `permission: {edit: "nope"}` | **Rejects the whole config** — the one case that is loud. |

The silent rows produce an agent that looks sandboxed and is not. Atrium is required to run `oclint` until clean before handing you a fleet, and to include the output.

```sh
python3 tools/oclint.py --project . --fingerprint .oclint-fp.json
python3 tools/oclint.py --project . --json      # for CI
python3 tools/oclint.py --project . --static-only   # no binary needed
```

Exit `0` clean · `1` findings · `2` could not run.

## Rule ordering matters

**Later rules win.** Write the broad `deny` first and the narrow `allow` after:

```yaml
permission:
  edit:
    "*": deny          # broad, first
    "**": deny
    "src/ui/**": allow # narrow, after
```

Reversing this locks the agent out of everything. This is inferred from opencode's own defaults, which open with `* → allow` and then narrow — an ordering that would be dead code under first-match-wins. `atrium.md` demonstrates the pattern, including an `allow` that successfully overrides opencode's built-in `question: deny`.

Both `*` and `**` are denied because path-glob semantics for `edit` are not documented; denying both closes the ambiguity at no cost.

## Verified against

`opencode-ai@1.18.11`. The enforced permission actions were harvested from the resolved output of opencode's own built-ins (`build`, `plan`, `general`, `explore`) rather than from documentation:

```
*  bash  doom_loop  edit  external_directory  glob  grep  list
plan_enter  plan_exit  question  read  task  todowrite  webfetch  websearch
```

`write`, `shell`, `subagent`, and `patch` are **not** in that list. Also note: **`scout` does not exist** despite the agents documentation listing it, and `compaction` / `summary` / `title` are real internal primaries the docs omit.

If a newer version adds fields or actions, extend with `--allow-key` / `--allow-action`, or re-harvest:

```sh
opencode debug agent build | python3 -c "import json,sys; print(sorted({r['permission'] for r in json.load(sys.stdin)['permission']}))"
```

## Using it

Open opencode, switch to the `atrium` agent, and describe the project. It will run intake before naming any role: what is being built, what domain it is, what a mistake costs and what cannot be undone, what already exists in the repo, which models are available, and what your review capacity is.

It then emits the fleet and verifies it. Expect it to push back when a design is flawed — two roles that would fight over a path, a wave that cannot actually run in parallel, a cheap model pointed at something irreversible.
