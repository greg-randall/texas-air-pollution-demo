#!/usr/bin/env python3
"""Download the newest input files from the public compilation and record exactly which commit they came from.

Resolves the head of the main branch to a commit hash first, then takes every file at that hash, so all the files
are guaranteed to come from the same revision even if the repository changes mid-download. A file whose saved copy
already matches the remote one (compared by git blob hash, no download) is kept and only re-pointed at the new
commit. Nothing is replaced until every file has downloaded; research/greg-contaminants-manifest.jsonl is rewritten
last, keeping any lines for files this script does not manage. build_dashboard.py runs this before every build.
Set GITHUB_TOKEN to raise GitHub's anonymous API limit of 60 requests an hour; a run uses at most five.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import urllib.request

REPO = "greg-randall/tceq-air-quality-events"
BRANCH = "main"
FILES = {"output/incidents.csv.zip": "greg-incidents.zip",
         "output/eer_master_all.csv.zip": "greg-master-index.zip",
         "output/incident_contaminants.csv.zip": "greg-incident-contaminants.zip",
         "contaminant_aliases_conservative.yaml": "greg-contaminant-aliases-conservative.yaml"}
MANIFEST = "greg-contaminants-manifest.jsonl"
# GitHub rejects requests without a User-Agent; keep it generic.
HEADERS = {"User-Agent": "texas-air-pollution-dashboard-fetch"}


def get(url, headers=HEADERS):
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)


def api(path):
    """One GitHub API call on the compilation's repository, as parsed JSON."""
    headers = dict(HEADERS)
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    with get(f"https://api.github.com/repos/{REPO}/{path}", headers) as response:
        return json.load(response)


def local_hashes(path):
    """(git blob sha1, sha256, bytes) of a file, from one read. The blob hash is what GitHub reports for a file."""
    size = path.stat().st_size
    blob, plain = hashlib.sha1(f"blob {size}\0".encode()), hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            blob.update(block)
            plain.update(block)
    return blob.hexdigest(), plain.hexdigest(), size


def download(url, dest):
    """Stream to dest with progress on stderr; return (bytes, sha256)."""
    digest, size, last = hashlib.sha256(), 0, 0.0
    started = time.monotonic()
    with get(url) as response, dest.open("wb") as out:
        total = int(response.headers.get("Content-Length") or 0)
        for block in iter(lambda: response.read(1024 * 1024), b""):
            out.write(block)
            digest.update(block)
            size += len(block)
            if time.monotonic() - last > 2:
                last = time.monotonic()
                of = f" of {total / 1e6:.1f} MB" if total else ""
                print(f"  {dest.name}: {size / 1e6:.1f} MB{of}", file=sys.stderr, flush=True)
    print(f"  {dest.name}: done, {size / 1e6:.1f} MB in {time.monotonic() - started:.0f}s", file=sys.stderr, flush=True)
    return size, digest.hexdigest()


def fetch(research):
    """Bring research/ up to the newest commit of the compilation. Returns 0 on success, 1 if it could not."""
    manifest_path = research / MANIFEST
    pending = []
    try:
        revision = api(f"commits/{BRANCH}")["sha"]
        print(f"Latest {BRANCH} commit: {revision}", file=sys.stderr, flush=True)
        entries = [json.loads(line) for line in manifest_path.read_text().splitlines() if line.strip()] \
            if manifest_path.exists() else []
        previous = {e["path"]: e for e in entries}
        if all(previous.get(name, {}).get("url", "").count(revision) and (research / name).exists()
               for name in FILES.values()):
            print("Already at that revision; nothing to download.", file=sys.stderr, flush=True)
            return 0
        fresh, downloaded = [], 0
        for remote, name in FILES.items():
            url = f"https://raw.githubusercontent.com/{REPO}/{revision}/{remote}"
            local, old = research / name, previous.get(name)
            if local.exists() and old:
                print(f"Checking {remote} against the remote copy ...", file=sys.stderr, flush=True)
                blob, plain, _ = local_hashes(local)
                if blob == api(f"contents/{remote}?ref={revision}")["sha"] and plain == old["sha256"]:
                    print("  unchanged; keeping the saved copy", file=sys.stderr, flush=True)
                    fresh.append({**old, "url": url, "verified": datetime.now().astimezone().isoformat()})
                    continue
            print(f"Downloading {remote} ...", file=sys.stderr, flush=True)
            temp = research / (name + ".pending")
            pending.append((temp, local))
            size, sha = download(url, temp)
            downloaded += 1
            fresh.append({"url": url, "path": name, "bytes": size, "sha256": sha,
                          "retrieved": datetime.now().astimezone().isoformat()})
    except (OSError, ValueError, KeyError) as exc:
        for temp, _ in pending:
            temp.unlink(missing_ok=True)
        print(f"Could not check for newer data; existing files kept: {exc}", file=sys.stderr)
        return 1
    for temp, final in pending:
        os.replace(temp, final)
    kept = [e for e in entries if e["path"] not in FILES.values()]
    manifest_path.write_text("".join(json.dumps(e) + "\n" for e in kept + fresh))
    print(f"Now at revision {revision}: {downloaded} downloaded, {len(fresh) - downloaded} unchanged.",
          file=sys.stderr, flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research", type=Path, default=Path(__file__).resolve().parent / "research")
    return fetch(parser.parse_args().research)


if __name__ == "__main__":
    raise SystemExit(main())
