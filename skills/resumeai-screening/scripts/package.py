#!/usr/bin/env python3
"""Build dist/resumeai-screening.zip (skill folder at the zip root) for claude.ai upload.

    python3 scripts/package.py
"""
import os
import sys
import zipfile

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = os.path.basename(SKILL_DIR)
SKIP_DIRS = {"tests", "__pycache__", "work", "out", "dist", ".pytest_cache"}
SKIP_FILES = {".gitignore", ".DS_Store"}


def build(dest_dir: str = os.path.join(SKILL_DIR, "dist")) -> str:
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{NAME}.zip")
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(SKILL_DIR):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for f in sorted(files):
                if f in SKIP_FILES or f.endswith(".pyc"):
                    continue
                path = os.path.join(root, f)
                zf.write(path, os.path.join(NAME, os.path.relpath(path, SKILL_DIR)).replace(os.sep, "/"))
    return dest


if __name__ == "__main__":
    out = build()
    print(f"{out} ({os.path.getsize(out):,} bytes)")
    sys.exit(0)
