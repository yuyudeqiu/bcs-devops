#!/usr/bin/env python3
"""Match changed files from git diff against config/modules.json and emit Actions matrix JSON."""

import argparse
import fnmatch
import json
import os
import re
import sys


def match_pattern(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against simple git-like glob patterns."""
    norm_path = path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")

    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3]
        return norm_path == prefix or norm_path.startswith(prefix + "/")

    if norm_pat.startswith("**/"):
        sub = norm_pat[3:]
        return fnmatch.fnmatch(norm_path, sub) or fnmatch.fnmatch(
            os.path.basename(norm_path), sub
        )

    return fnmatch.fnmatch(norm_path, norm_pat)


def matches_any(path: str, patterns: list[str]) -> bool:
    return any(match_pattern(path, p) for p in patterns)


def sanitize_branch_tag(branch: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", branch).strip("-.")
    return (slug[:120] or "branch")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--changed-files", required=True, help="Path to newline-separated changed files")
    parser.add_argument("--branch", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--force-modules", default="", help="Comma-separated module names to build explicitly")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    parser.add_argument("--github-summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    parser.add_argument("--diff-base", default="")
    args = parser.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    ignore_patterns = cfg.get("ignore_patterns", [])
    modules = cfg.get("modules", [])

    with open(args.changed_files, "r", encoding="utf-8") as f:
        all_files = [line.strip() for line in f if line.strip()]

    effective_files = [p for p in all_files if not matches_any(p, ignore_patterns)]

    forced = {m.strip() for m in args.force_modules.split(",") if m.strip()}
    selected = []
    skipped = []

    if forced:
        unknown = forced - {m["name"] for m in modules}
        if unknown:
            print(f"ERROR: unknown module(s) requested: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 1
        for mod in modules:
            if mod["name"] in forced:
                selected.append(mod)
            else:
                skipped.append((mod["name"], "not in force_modules"))
    else:
        for mod in modules:
            hit = next((p for p in effective_files if matches_any(p, mod["paths"])), None)
            if hit:
                selected.append(mod)
            else:
                skipped.append((mod["name"], "no matching change"))

    matrix_obj = {"include": selected}
    branch_slug = sanitize_branch_tag(args.branch)
    short_sha = args.sha[:9]

    print(f"Branch: {args.branch} (tag: {branch_slug})")
    print(f"Commit: {args.sha} (short: {short_sha})")
    print(f"Diff base: {args.diff_base or 'n/a'}")
    print(f"Changed files: {len(all_files)} total, {len(effective_files)} after ignore")
    print(f"Selected modules: {[m['name'] for m in selected]}")

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as out:
            out.write(f"has_changes={'true' if selected else 'false'}\n")
            out.write(f"matrix={json.dumps(matrix_obj, separators=(',', ':'))}\n")
            out.write(f"branch_slug={branch_slug}\n")
            out.write(f"short_sha={short_sha}\n")
            out.write(f"commit_sha={args.sha}\n")

    if args.github_summary:
        lines = [
            "### Change Detection Summary",
            "",
            f"- **Branch**: `{args.branch}` (tag `{branch_slug}`)",
            f"- **Commit**: `{short_sha}`",
            f"- **Diff Base**: `{args.diff_base or 'manual force'}`",
            f"- **Files Changed**: {len(all_files)} total / {len(effective_files)} effective",
            "",
            "| Module | Action | Reason |",
            "|---|---|---|",
        ]
        for m in selected:
            reason = "manual force" if forced else "matched diff"
            lines.append(f"| `{m['name']}` | Build | {reason} |")
        for name, reason in skipped:
            lines.append(f"| `{name}` | Skip | {reason} |")
        if all_files:
            lines.extend(["", "<details><summary>Changed files</summary>", "", "```"])
            lines.extend(all_files[:80])
            if len(all_files) > 80:
                lines.append(f"... ({len(all_files) - 80} more)")
            lines.extend(["```", "</details>"])
        with open(args.github_summary, "a", encoding="utf-8") as sm:
            sm.write("\n".join(lines) + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
