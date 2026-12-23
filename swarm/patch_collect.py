"""Runs on the worker host, sent over ssh stdin: python3 -I - '<json opts>' < patch_collect.py

Prints one header line (MARK + json: patch size, sha256, what was skipped), then the raw patch bytes.
The patch = every change to a file in the base commit (the shipped files) + new files that look like source.
A new file is left out, and reported, when git ignores it (.gitignore, git's standard excludes, or a pattern
in opts["exclude"]), when it sits in a build dir (a new dir holding a file named in opts["markers"], whatever
the dir is called), or when it is a nested git repo, binary, over opts["max_kb"], or an absolute symlink.
A private index is used, so nothing the worker staged or committed matters.
"""
import collections
import glob
import hashlib
import json
import os
import stat
import subprocess
import sys

MARK = "SWARM_PATCH "


def main() -> None:
    o = json.loads(sys.argv[1])
    gitdir, base = o["git_dir"], o["base"]
    os.chdir(o["dir"])
    env = {**os.environ, "GIT_INDEX_FILE": os.path.join(gitdir, "swarm-index")}

    def git(*args: str, data: bytes = b"") -> bytes:
        cp = subprocess.run(["git", f"--git-dir={gitdir}", "--work-tree=.", *args], input=data,
                            capture_output=True, env=env)
        if cp.returncode != 0:
            sys.exit(f"git {args[0]}: {cp.stderr.decode(errors='replace').strip()[-300:]}")
        return cp.stdout

    def paths(raw: bytes) -> list:
        return [os.fsdecode(p) for p in raw.split(b"\0") if p]

    git("read-tree", base)
    git("add", "-u")
    base_dirs = set()
    for p in paths(git("ls-tree", "-r", "-z", "--name-only", base)):
        d = os.path.dirname(p)
        while d and d not in base_dirs:
            base_dirs.add(d)
            d = os.path.dirname(d)

    build: dict = {}  # dir -> marker found in it, or ""

    def marker(d: str) -> str:
        if d not in build:
            build[d] = "" if d in base_dirs else next(
                (m for m in o["markers"] if glob.glob(os.path.join(glob.escape(d), m))), "")
        return build[d]

    def why_not(p: str) -> tuple:
        """(path to report, reason) when p is not source, else ()."""
        parts = p.rstrip("/").split("/")
        for i in range(1, len(parts) + p.endswith("/")):
            d = "/".join(parts[:i])
            if marker(d):
                return d + "/", f"build dir, has {marker(d)}"
        if p.endswith("/"):
            return p, "nested git repo"
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(p)
            if os.path.isabs(target):
                return p, "absolute symlink"
            rel = os.path.normpath(os.path.join(os.path.dirname(p), target))
            if rel == ".." or rel.startswith("../"):
                return p, "escaping symlink"
            return ()
        if st.st_size > o["max_kb"] * 1024:
            return p, f"over {o['max_kb']} KB"
        with open(p, "rb") as fh:
            return (p, "binary") if b"\0" in fh.read(8000) else ()

    # -x patterns outrank .gitignore, so a "!pattern" in the repo cannot bring a secret or tool file back.
    rules = ["--exclude-standard", *(a for x in o["exclude"] for a in ("-x", x))]
    keep, skipped = [], collections.Counter()
    for p in paths(git("ls-files", "-o", "-z", *rules)):
        no = why_not(p)
        if no:
            skipped[no] += 1
        else:
            keep.append(p)
    try:
        with open(os.path.join(gitdir, "swarm-ignored"), "rb") as fh:
            before = set(paths(fh.read()))  # ignored files that were shipped: not the worker's
    except OSError:
        before = set()
    for p in paths(git("ls-files", "-o", "-i", "--directory", "-z", *rules)):
        if p not in before:
            skipped[(p, "ignored")] += 1
    if keep:
        git("update-index", "--add", "-z", "--stdin", data=b"\0".join(os.fsencode(p) for p in keep) + b"\0")
    patch = git("diff-index", "--cached", "--binary", "--no-ext-diff", "--no-color", "-p", "-M",
                "--src-prefix=a/", "--dst-prefix=b/", base)
    rows = [f"{p} ({why}{f', {n} files' if n > 1 else ''})" for (p, why), n in skipped.items()]
    head = {"bytes": len(patch), "sha256": hashlib.sha256(patch).hexdigest(),
            "skipped": rows[:40] + ([f"and {len(rows) - 40} more"] if len(rows) > 40 else [])}
    sys.stdout.buffer.write((MARK + json.dumps(head) + "\n").encode() + patch)


main()
