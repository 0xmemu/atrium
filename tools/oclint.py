#!/usr/bin/env python3
"""
oclint — verifies that the permissions you WROTE in an opencode fleet are the
permissions opencode actually ENFORCES.

Why this exists: opencode silently discards unrecognized keys inside an agent
block. A misspelled `permision`, or a v2-style `permissions` array pasted into a
v1 install, produces an agent that loads cleanly, runs its prompt correctly, and
has none of your deny rules. Nothing warns you. The agent you believed was
read-only can rewrite the repo.

This tool closes that gap: it reads every declared agent, asks the binary what
it actually resolved, and matches each rule by name.

Usage
  python3 oclint.py                          # lint ./opencode.json + ./.opencode/agents
  python3 oclint.py --project ../myapp
  python3 oclint.py --config opencode.jsonc --bin /path/to/opencode
  python3 oclint.py --json                   # machine-readable, for CI
  python3 oclint.py --fingerprint fp.json    # write/compare rule-count fingerprints

Exit codes
  0  everything declared is in effect
  1  at least one declared rule is NOT in effect, or a fatal shape was found
  2  could not run (binary missing, config unreadable)
"""

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys

# ---------------------------------------------------------------- known fields

# Agent-level keys accepted by the v1 schema (opencode-ai 1.x). Anything outside
# this set is silently ignored by opencode, which is exactly the failure mode
# this linter exists to surface. Extend with --allow-key if your version adds one.
KNOWN_AGENT_KEYS = {
    "description", "mode", "model", "prompt", "system", "temperature",
    "top_p", "topP", "permission", "tools", "disable", "disabled",
    "hidden", "color", "steps", "variant", "reasoningEffort",
}

# Keys that are real elsewhere but are INERT inside an agent block.
MISPLACED_AGENT_KEYS = {
    "subagent_depth": "global-only — one value for the whole fleet; ignored here",
    "provider": "top-level only",
    "agent": "top-level only",
    "agents": "not valid in this schema generation at all",
}

VALID_EFFECTS = {"allow", "deny", "ask"}

# Action names opencode actually enforces, harvested from the resolved output of
# its own built-in agents (build/plan/general/explore) on 1.18.11.
KNOWN_ACTIONS = {
    "*", "bash", "doom_loop", "edit", "external_directory", "glob", "grep",
    "list", "plan_enter", "plan_exit", "question", "read", "task",
    "todowrite", "webfetch", "websearch",
}

# An unrecognized action name is NOT rejected — it resolves into a real-looking
# rule that guards nothing. These are the plausible wrong names: v2 vocabulary
# and natural-language guesses. Writing one buys you a false sense of safety.
ACTION_ALIASES = {
    "shell": "bash",        # v2 name
    "subagent": "task",     # v2 name
    "write": "edit",        # natural guess; `edit` covers write/patch
    "patch": "edit",
    "fetch": "webfetch",
    "search": "websearch",
    "web_search": "websearch",
    "web_fetch": "webfetch",
}


# ------------------------------------------------------------------- utilities

class Finding:
    FATAL, FAIL, WARN, INFO = "FATAL", "FAIL", "WARN", "INFO"

    def __init__(self, level, agent, message, detail=None):
        self.level = level
        self.agent = agent
        self.message = message
        self.detail = detail

    def as_dict(self):
        d = {"level": self.level, "agent": self.agent, "message": self.message}
        if self.detail:
            d["detail"] = self.detail
        return d


def strip_jsonc(text):
    """Remove // and /* */ comments and trailing commas. Good enough for config."""
    out, i, n = [], 0, len(text)
    in_str = esc = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(c)
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def parse_frontmatter(path):
    """Minimal YAML frontmatter reader for agent .md files.

    Handles the subset agent files actually use: scalars, and one level of
    nesting (permission:/task:). Deliberately not a general YAML parser — it
    reports what it cannot understand rather than guessing.
    """
    try:
        raw = open(path, encoding="utf-8").read()
    except OSError as e:
        return None, str(e)
    if not raw.startswith("---"):
        return {}, None
    end = raw.find("\n---", 3)
    if end == -1:
        return None, "frontmatter is not terminated"
    block = raw[3:end].strip("\n")

    data, stack = {}, []  # stack of (indent, container)
    for line in block.split("\n"):
        if not line.strip() or line.strip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if ":" not in line:
            continue
        key, _, val = line.strip().partition(":")
        key, val = key.strip().strip('"\''), val.strip().strip('"\'')
        while stack and indent <= stack[-1][0]:
            stack.pop()
        container = stack[-1][1] if stack else data
        if val == "":
            container[key] = {}
            stack.append((indent, container[key]))
        else:
            container[key] = val
    return data, None


def expected_rules(permission, extra_actions=()):
    """Declared permission -> set of (name, pattern, effect) triples.

    Scalar   `edit: deny`              -> ("edit", "*", "deny")
    Nested   `task: {"code-*": allow}` -> ("task", "code-*", "allow")
    Verified against opencode-ai 1.18.11 resolved output.
    """
    rules, problems = set(), []
    if permission is None:
        return rules, problems
    if not isinstance(permission, dict):
        problems.append("`permission` must be an object in this schema generation, got %s"
                        % type(permission).__name__)
        return rules, problems
    allowed_actions = KNOWN_ACTIONS | set(extra_actions)
    for name, val in permission.items():
        if name not in allowed_actions:
            alias = ACTION_ALIASES.get(name)
            near = difflib.get_close_matches(name, sorted(allowed_actions), n=1, cutoff=0.75)
            target = alias or (near[0] if near else None)
            problems.append(
                "action `%s` is not one opencode enforces — it resolves into a "
                "rule that guards nothing%s"
                % (name, (" (use `%s`)" % target) if target else ""))
        if isinstance(val, str):
            if val not in VALID_EFFECTS:
                problems.append("`permission.%s` = %r is not one of %s"
                                % (name, val, sorted(VALID_EFFECTS)))
                continue
            rules.add((name, "*", val))
        elif isinstance(val, dict):
            for pattern, eff in val.items():
                if not isinstance(eff, str) or eff not in VALID_EFFECTS:
                    problems.append("`permission.%s[%s]` = %r is not one of %s"
                                    % (name, pattern, eff, sorted(VALID_EFFECTS)))
                    continue
                rules.add((name, pattern, eff))
        else:
            problems.append("`permission.%s` has unsupported type %s"
                            % (name, type(val).__name__))
    return rules, problems


def config_validity(binary, project, env_config):
    """One pre-flight call. Returns None if the config loads, else the message.

    opencode's strictness is asymmetric, and this is why the pre-flight matters:
    unknown KEY names are ignored silently, but an invalid effect VALUE
    (`edit: "nope"`) invalidates the entire config. When that happens, no agent
    resolves at all — so a single fatal report is the truth, not one per agent.
    """
    env = dict(os.environ)
    if env_config:
        env["OPENCODE_CONFIG"] = os.path.abspath(env_config)
    try:
        proc = subprocess.run([binary, "agent", "list"], cwd=project, env=env,
                              capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as e:
        return "could not run %s: %s" % (binary, e)
    blob = (proc.stderr or "") + (proc.stdout or "")
    if "Configuration is invalid" in blob or "Unrecognized key" in blob:
        clean = re.sub(r"\x1b\[[0-9;]*m", "", blob).strip()
        lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
        return " ".join(lines[:4])
    return None


def resolved_rules(binary, agent, project, env_config):
    """Ask the binary what it actually resolved. Returns (ruleset, total, error)."""
    env = dict(os.environ)
    if env_config:
        env["OPENCODE_CONFIG"] = os.path.abspath(env_config)
    try:
        proc = subprocess.run(
            [binary, "debug", "agent", agent],
            cwd=project, env=env, capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return None, 0, "timed out after 120s"
    except OSError as e:
        return None, 0, str(e)

    out = proc.stdout.strip()
    start = out.find("{")
    if start == -1:
        err = (proc.stderr or out).strip().splitlines()
        return None, 0, err[0] if err else "no JSON in output"
    try:
        data = json.loads(out[start:])
    except json.JSONDecodeError as e:
        return None, 0, "unparseable output: %s" % e

    rules = set()
    for r in data.get("permission") or []:
        if isinstance(r, dict):
            rules.add((r.get("permission"), r.get("pattern"), r.get("action")))
    return rules, len(rules), None


# ------------------------------------------------------------------ collection

def collect_agents(config, project, include_global):
    """Declared agents from config plus .opencode/agents/**.md. Returns (agents, findings)."""
    agents, findings = {}, []

    for name, spec in (config.get("agent") or {}).items():
        if isinstance(spec, dict):
            agents[name] = {"spec": spec, "source": "opencode.json"}
        else:
            findings.append(Finding(Finding.FATAL, name,
                                    "agent entry is not an object"))

    dirs = [os.path.join(project, ".opencode", "agents")]
    if include_global:
        dirs.append(os.path.expanduser("~/.config/opencode/agents"))

    for base in dirs:
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            for fn in sorted(files):
                if not fn.endswith(".md"):
                    continue
                path = os.path.join(root, fn)
                # Agent ID is the path below agents/, without .md — a
                # subdirectory nests the ID (agents/team/x.md -> team/x).
                agent_id = os.path.relpath(path, base)[:-3].replace(os.sep, "/")
                fm, err = parse_frontmatter(path)
                if err:
                    findings.append(Finding(Finding.WARN, agent_id,
                                            "could not read frontmatter: %s" % err))
                    continue
                if agent_id in agents:
                    findings.append(Finding(
                        Finding.WARN, agent_id,
                        "defined in both opencode.json and %s — the file layer wins"
                        % os.path.relpath(path, project)))
                agents[agent_id] = {"spec": fm,
                                    "source": os.path.relpath(path, project)}
    return agents, findings


def check_shape(config, agents, extra_keys):
    """Static hazards that need no binary — the silent-drop class."""
    findings = []
    allowed = KNOWN_AGENT_KEYS | set(extra_keys)

    if "agents" in config:
        findings.append(Finding(
            Finding.FATAL, "<config>",
            "top-level `agents` (plural) is not valid here — opencode rejects the "
            "whole config. Use `agent` (singular)."))

    for name, info in sorted(agents.items()):
        spec = info["spec"]
        if not isinstance(spec, dict):
            continue

        if "permissions" in spec:
            findings.append(Finding(
                Finding.FATAL, name,
                "`permissions` (plural array) is SILENTLY DISCARDED — this agent "
                "runs with default allow-all. Use `permission` (object).",
                detail=info["source"]))

        for key, why in MISPLACED_AGENT_KEYS.items():
            if key in spec and key != "permissions":
                findings.append(Finding(
                    Finding.WARN, name,
                    "`%s` inside an agent block is ignored (%s)" % (key, why),
                    detail=info["source"]))

        for key in spec:
            if key in allowed or key in MISPLACED_AGENT_KEYS or key == "permissions":
                continue
            near = difflib.get_close_matches(key, sorted(allowed), n=1, cutoff=0.7)
            hint = " — did you mean `%s`?" % near[0] if near else ""
            level = Finding.FATAL if near and near[0] == "permission" else Finding.WARN
            findings.append(Finding(
                level, name,
                "unknown key `%s` is silently ignored by opencode%s" % (key, hint),
                detail=info["source"]))
    return findings


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(
        description="Verify opencode agent permissions are actually in effect.")
    ap.add_argument("--project", default=".", help="project root (default: cwd)")
    ap.add_argument("--config", default=None,
                    help="config file (default: <project>/opencode.json[c])")
    ap.add_argument("--bin", default=None,
                    help="opencode binary (default: $OPENCODE_BIN or PATH)")
    ap.add_argument("--include-global", action="store_true",
                    help="also lint ~/.config/opencode/agents")
    ap.add_argument("--allow-key", action="append", default=[],
                    help="treat KEY as a known agent field (repeatable)")
    ap.add_argument("--allow-action", action="append", default=[],
                    help="treat ACTION as an enforced permission name, e.g. one "
                         "added by a newer opencode or a plugin (repeatable)")
    ap.add_argument("--fingerprint", metavar="FILE",
                    help="compare rule counts against FILE, then update it")
    ap.add_argument("--static-only", action="store_true",
                    help="skip the binary; shape checks only")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="emit machine-readable JSON")
    args = ap.parse_args()

    project = os.path.abspath(args.project)

    cfg_path = args.config
    if not cfg_path:
        for cand in ("opencode.json", "opencode.jsonc"):
            p = os.path.join(project, cand)
            if os.path.isfile(p):
                cfg_path = p
                break
    if not cfg_path or not os.path.isfile(cfg_path):
        print("oclint: no opencode.json[c] found in %s" % project, file=sys.stderr)
        return 2
    cfg_path = os.path.abspath(cfg_path)

    try:
        config = json.loads(strip_jsonc(open(cfg_path, encoding="utf-8").read()))
    except (OSError, json.JSONDecodeError) as e:
        print("oclint: cannot read %s: %s" % (cfg_path, e), file=sys.stderr)
        return 2

    binary = args.bin or os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
    if not args.static_only and not binary:
        print("oclint: opencode binary not found — pass --bin, set $OPENCODE_BIN, "
              "or use --static-only", file=sys.stderr)
        return 2

    agents, findings = collect_agents(config, project, args.include_global)
    findings += check_shape(config, agents, args.allow_key)

    # Only pass OPENCODE_CONFIG when the config is not the one opencode would
    # discover on its own — otherwise we would suppress the .opencode layer.
    default_names = {os.path.join(project, "opencode.json"),
                     os.path.join(project, "opencode.jsonc")}
    env_config = None if cfg_path in default_names else cfg_path

    report, fatal_agents = {}, {
        f.agent for f in findings if f.level == Finding.FATAL}

    invalid = None
    if not args.static_only:
        invalid = config_validity(binary, project, env_config)
        if invalid:
            findings.append(Finding(
                Finding.FATAL, "<config>",
                "opencode refuses to load this config, so NO agent resolves and "
                "nothing can be verified: %s" % invalid))

    if not args.static_only and not invalid:
        for name, info in sorted(agents.items()):
            spec = info["spec"]
            want, problems = expected_rules(spec.get("permission"), args.allow_action)
            for p in problems:
                findings.append(Finding(Finding.FAIL, name, p, detail=info["source"]))

            got, total, err = resolved_rules(binary, name, project, env_config)
            if err:
                findings.append(Finding(Finding.FAIL, name,
                                        "could not resolve: %s" % err))
                continue

            missing = sorted(want - got)
            for nm, pat, eff in missing:
                findings.append(Finding(
                    Finding.FAIL, name,
                    "declared rule NOT in effect: %s %s -> %s" % (nm, pat, eff),
                    detail=info["source"]))

            want_deny = {r for r in want if r[2] == "deny"}
            got_deny = {r for r in got if r[2] == "deny"}
            report[name] = {
                "source": info["source"],
                "declared": len(want),
                "in_effect": len(want & got),
                "missing": [list(m) for m in missing],
                "declared_denies": len(want_deny),
                "resolved_denies_matching": len(want_deny & got_deny),
                "total_rules": total,
            }

    # Fingerprint: totals are a change detector, never a pass mark. Measured
    # baselines vary with config shape, so an absolute number proves nothing.
    fp_changes = []
    if args.fingerprint and report:
        old = {}
        if os.path.isfile(args.fingerprint):
            try:
                old = json.load(open(args.fingerprint, encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                old = {}
        for name, r in report.items():
            prev = old.get(name)
            if prev is not None and prev != r["total_rules"]:
                fp_changes.append((name, prev, r["total_rules"]))
                findings.append(Finding(
                    Finding.INFO, name,
                    "rule-count changed since last run: %s -> %s"
                    % (prev, r["total_rules"])))
        try:
            json.dump({k: v["total_rules"] for k, v in report.items()},
                      open(args.fingerprint, "w", encoding="utf-8"), indent=2)
        except OSError as e:
            findings.append(Finding(Finding.WARN, "<fingerprint>",
                                    "could not write %s: %s" % (args.fingerprint, e)))

    failed = [f for f in findings if f.level in (Finding.FATAL, Finding.FAIL)]

    if args.as_json:
        print(json.dumps({
            "config": cfg_path,
            "project": project,
            "agents": report,
            "findings": [f.as_dict() for f in findings],
            "ok": not failed,
        }, indent=2))
        return 1 if failed else 0

    # ------------------------------------------------------------- human report
    print("oclint — %s" % cfg_path)
    print("        %d agent(s) declared\n" % len(agents))

    if report:
        print("%-22s %-26s %9s %9s %8s" % ("AGENT", "SOURCE", "DECLARED", "INEFFECT", "TOTAL"))
        print("-" * 80)
        bad = {f.agent for f in findings if f.level in (Finding.FATAL, Finding.FAIL)}
        for name, r in sorted(report.items()):
            if r["declared"] != r["in_effect"]:
                flag = "  <-- MISMATCH"
            elif name in bad:
                # Rules resolved, but at least one guards nothing. Green numbers
                # here would be the most dangerous output this tool could print.
                flag = "  <-- INERT"
            else:
                flag = ""
            print("%-22s %-26s %9d %9d %8d%s" % (
                name[:22], r["source"][:26], r["declared"], r["in_effect"],
                r["total_rules"], flag))
        print()

    order = {Finding.FATAL: 0, Finding.FAIL: 1, Finding.WARN: 2, Finding.INFO: 3}
    if findings:
        for f in sorted(findings, key=lambda x: (order[x.level], x.agent)):
            src = "  [%s]" % f.detail if f.detail else ""
            print("%-5s %-20s %s%s" % (f.level, f.agent, f.message, src))
        print()

    if failed:
        print("FAILED — %d rule(s) or shape error(s) mean your config does not do "
              "what it says." % len(failed))
    else:
        print("OK — every declared rule is in effect.")
    if fp_changes:
        print("note: %d agent(s) changed rule-count since the last fingerprint."
              % len(fp_changes))

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
