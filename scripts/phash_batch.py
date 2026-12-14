#!/usr/bin/env python3
"""Batch pHash kinship check (read-only; never deletes or bans).

Usage:
  python3 scripts/phash_batch.py <image1> [image2 ...]

Env: SENTINEL_REFS_DIR (default ./refs), SENTINEL_MISSED_DIR
     (default ./missed), SENTINEL_PHASH_THRESHOLD (default 10).

Each refs/ and missed/ hash is computed once per run. Output per input
image: pairwise distance to the other inputs, nearest references, and
same-template missed instances (dist <= threshold) with their
chat/mid/uid coordinates parsed from the sidecar .txt files.
"""

import glob
import os
import sys

import imagehash
from PIL import Image

THRESHOLD = int(os.environ.get("SENTINEL_PHASH_THRESHOLD", "10"))
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def phash_of(path):
    return imagehash.phash(Image.open(path).convert("RGB"))


def parse_meta(img_path):
    """missed sidecars are key=value text lines, not JSON."""
    txt_path = os.path.splitext(img_path)[0] + ".txt"
    meta = {}
    if os.path.exists(txt_path):
        with open(txt_path, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if "=" in line:
                    key, val = line.strip().split("=", 1)
                    meta[key.strip()] = val.strip()
    return meta


def load_hashes(paths):
    hashes = {}
    for path in paths:
        try:
            hashes[path] = phash_of(path)
        except Exception as exc:
            print(f"WARN skip {path}: {exc}", file=sys.stderr)
    return hashes


def main(argv):
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    refs_dir = os.environ.get("SENTINEL_REFS_DIR", "refs")
    missed_dir = os.environ.get("SENTINEL_MISSED_DIR", "missed")
    if not os.path.isdir(refs_dir):
        print(f"refs dir not found: {refs_dir}", file=sys.stderr)
        return 1
    ref_files = sorted(f for f in os.listdir(refs_dir) if f.lower().endswith(IMG_EXTS))
    if not ref_files:
        print("refs/ is empty", file=sys.stderr)
        return 1
    ref_hashes = load_hashes([os.path.join(refs_dir, f) for f in ref_files])
    missed_files = []
    for ext in ("*.png", "*.jpg", "*.jpeg"):
        missed_files += glob.glob(os.path.join(missed_dir, ext))
    missed_hashes = load_hashes(sorted(set(missed_files))) if os.path.isdir(missed_dir) else {}
    print(f"refs={len(ref_hashes)} missed={len(missed_hashes)} threshold<={THRESHOLD}")

    user_paths = argv[1:]
    user_hashes = {}
    for path in user_paths:
        try:
            user_hashes[path] = phash_of(path)
        except Exception as exc:
            print(f"ERROR cannot read {path}: {exc}", file=sys.stderr)
            return 1
        print(f"{path} phash={user_hashes[path]}")

    keys = list(user_hashes)
    if len(keys) > 1:
        print("\ninput pairwise distances:")
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                print(f"  {int(user_hashes[a] - user_hashes[b]):>3}  {a} <-> {b}")

    for path in keys:
        h = user_hashes[path]
        closest_refs = sorted(
            (int(h - rh), os.path.basename(p)) for p, rh in ref_hashes.items()
        )
        print(f"\n{path} nearest references:")
        for dist, name in closest_refs[:6]:
            print(f"  {dist:>3}  {name}")
        hits = sorted((int(h - mh), p) for p, mh in missed_hashes.items())
        same = [(d, p) for d, p in hits if d <= THRESHOLD]
        print(f"missed same-template instances (dist<={THRESHOLD}): {len(same)}")
        for dist, miss_path in same:
            meta = parse_meta(miss_path)
            print(
                f"  HIT dist={dist} {miss_path} "
                f"chat={meta.get('chat')} mid={meta.get('mid')} "
                f"uid={meta.get('uid')} uname={meta.get('uname')}"
            )
        if closest_refs and closest_refs[0][0] <= THRESHOLD:
            print("  => covered by reference library, no new template needed")
        else:
            print("  => new-variant candidate (add to refs/ only after human confirmation)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
