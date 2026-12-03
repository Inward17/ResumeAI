#!/usr/bin/env python3
"""Build dist/resumeai-screening.zip (skill folder at the zip root) for zip-upload installs.

    python3 scripts/package.py

Allowlist only: SKILL.md, README.md, scripts/*.py, references/*, examples/**. Anything
else in the folder (.env, work/, out/, tests, caches, links) never ships.
"""
import fnmatch
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import is_link_like  # noqa: E402

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = os.path.basename(SKILL_DIR)
ALLOW = ["SKILL.md", "README.md", "scripts/*.py", "references/*", "examples/*"]
DENY_PARTS = {"__pycache__", ".env"}


def allowed(rel: str) -> bool:
    parts = rel.split("/")
    if DENY_PARTS & set(parts) or any(p.startswith(".") for p in parts):
        return False
    if rel.startswith("examples/"):
        return not rel.endswith(".pyc")
    return any(fnmatch.fnmatchcase(rel, pat) and rel.count("/") == pat.count("/") for pat in ALLOW)


def build(dest_dir: str = os.path.join(SKILL_DIR, "dist")) -> str:
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{NAME}.zip")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(SKILL_DIR, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not is_link_like(os.path.join(root, d)))
            for f in sorted(files):
                path = os.path.join(root, f)
                rel = os.path.relpath(path, SKILL_DIR).replace(os.sep, "/")
                if allowed(rel) and not is_link_like(path):
                    zf.write(path, f"{NAME}/{rel}")
    return dest


if __name__ == "__main__":
    out = build()
    print(f"{out} ({os.path.getsize(out):,} bytes)")
