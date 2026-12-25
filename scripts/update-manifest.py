#!/usr/bin/env python3
"""Merge newly built BCS module images into a deploy manifest JSON file."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os


def merge_manifest(
    existing: dict,
    *,
    branch: str,
    short_sha: str,
    registry: str,
    namespace: str,
    built_modules: list[dict],
    expected_chart: str = "",
) -> dict:
    """Update manifest images with immutable :sha-<short_sha> tags.

    When switching to a different branch, previous branch overrides are cleared
    so stale services from the old branch do not linger on the new branch.
    """
    prev_branch = existing.get("branch", "")
    images = dict(existing.get("images") or {}) if prev_branch == branch else {}

    for mod in built_modules:
        name = mod["name"]
        image_name = mod["image_name"]
        images[name] = f"{registry}/{namespace}/{image_name}:sha-{short_sha}"

    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = {
        "expected_chart": expected_chart or existing.get("expected_chart", ""),
        "branch": branch,
        "commit": short_sha,
        "updated_at": now,
        "images": dict(sorted(images.items())),
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, help="Path to deploy/<env>.json")
    parser.add_argument("--matrix-json", required=True, help="Actions matrix JSON from detect job")
    parser.add_argument("--branch", required=True)
    parser.add_argument("--short-sha", required=True)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--expected-chart", default="")
    args = parser.parse_args()

    if os.path.isfile(args.manifest):
        with open(args.manifest, "r", encoding="utf-8") as f:
            existing = json.load(f)
    else:
        existing = {}

    matrix_obj = json.loads(args.matrix_json)
    built_modules = matrix_obj.get("include") or []
    updated = merge_manifest(
        existing,
        branch=args.branch,
        short_sha=args.short_sha,
        registry=args.registry,
        namespace=args.namespace,
        built_modules=built_modules,
        expected_chart=args.expected_chart,
    )

    os.makedirs(os.path.dirname(os.path.abspath(args.manifest)), exist_ok=True)
    with open(args.manifest, "w", encoding="utf-8") as f:
        json.dump(updated, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(json.dumps(updated, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
