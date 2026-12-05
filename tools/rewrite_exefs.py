#!/usr/bin/env python3
"""Windows/Linux/macOS frontend to nxnative's REAL native NSO rewriter.

Input: locally extracted Switch ExeFS/ (main, rtld, sdk, subsdk*).
Output: native-rewritten *.patched.bin plus fixup/gate tables and manifest.
It does NOT compile a host or make an IPA, and is NOT an emulator.
Requires a local checkout of widmonstertony/nxnative, Capstone 5, and lz4.
No Xcode, Apple Developer account, Metal Windows SDK, prod.keys, or network.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from nso_probe import inspect_exefs
from game_targets import target_from_id
from rewrite_checkpoint import fingerprint, run_module

MODULE_NAME = re.compile(r"(?:main|rtld|sdk|subsdk[0-9]+)\Z")
TITLE_ID = re.compile(r"[0-9a-fA-F]{16}\Z")
EXPECTED_FILES = ("patched.bin", "fixups.tsv", "gates.tsv")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as src:
        for part in iter(lambda: src.read(1024 * 1024), b""):
            h.update(part)
    return h.hexdigest()


def checked_upstream(root: Path) -> Path:
    rewrite = root / "dm" / "tools" / "patch_nso.py"
    required = ("nso.py", "nso_asm.py")
    if not rewrite.is_file() or any(not (rewrite.parent / p).is_file() for p in required):
        raise ValueError(
            f"Not a compatible nxnative checkout: {root} "
            "(missing dm/tools/patch_nso.py, nso.py or nso_asm.py)"
        )
    return rewrite


def git_revision(root: Path) -> str | None:
    try:
        run = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=15,
        )
        rev = run.stdout.strip()
        return rev if re.fullmatch(r"[0-9a-f]{40}", rev) else None
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def run_rewrite(exefs: Path, upstream: Path, output: Path, *,
                title_id: str, jobs: int = 1,
                resume: bool = False,
                python: str = sys.executable,
                runner=None) -> dict:
    if not TITLE_ID.fullmatch(title_id):
        raise ValueError("title ID must be 16 hexadecimal digits")
    if jobs < 1 or jobs > 32:
        raise ValueError("jobs must be between 1 and 32")
    rewrite = checked_upstream(upstream.resolve())
    report = inspect_exefs(exefs)
    if not report["ready_for_rewriter"]:
        raise ValueError("ExeFS preflight failed: " + json.dumps(report["errors"]))
    names = {m["filename"] for m in report["modules"]}
    if "main" not in names:
        raise ValueError("ExeFS must contain a valid main module")
    if not all(MODULE_NAME.fullmatch(n) for n in names):
        raise ValueError("unsafe module name in ExeFS")

    output = output.resolve()
    if output == exefs.resolve() or output == upstream.resolve():
        raise ValueError("output must not overwrite source or the upstream checkout")
    output.mkdir(parents=True, exist_ok=True)
    if runner is None:
        runner = subprocess.run

    env = os.environ.copy()
    env["DM_GAME"] = title_id.upper()
    # The legacy fork uses multiprocessing.get_context('fork') inside in_parallel().
    # Windows cannot fork; 1 worker forces its built-in serial path and avoids
    # calling signal.pthread_sigmask(), which is also Unix-only.
    effective_jobs = 1 if os.name == "nt" else jobs
    env["DM_REWRITE_J"] = str(effective_jobs)
    # One worker by default reduces aggregate memory pressure, especially on
    # a 4 GiB host. External profile directories are not covered by the
    # checkpoint fingerprint; force a fresh rewrite if any are supplied.
    if resume and env.get("DM_GAMES_DIR"):
        print("[nx18] external game profiles: checkpoint reuse disabled", flush=True)
        resume = False
    revision = git_revision(upstream)
    toolchain = fingerprint(upstream.resolve(), env, python, revision)
    # Invalidate an earlier complete manifest before any new attempt.
    # A failed run must not leave a stale manifest usable by build_guest18.
    mf = output / "rewrite-manifest.json"
    mf.unlink(missing_ok=True)
    # Explicitly do not read/copy prod.keys or original game files into this repository.
    manifest = {
        "schema_version": 1,
        "stage": "switch-arm64-static-rewrite-only",
        "source_exefs": str(exefs.resolve()),
        "source_revision": revision,
        "toolchain_fingerprint": toolchain,
        "title_id": title_id.upper(),
        "target_name": target_from_id(title_id).name,
        "target_priority": target_from_id(title_id).priority,
        "upstream_rewriter": str(rewrite),
        "platform": "Windows-compatible Python subprocess",
        "requested_workers": jobs,
        "effective_workers": effective_jobs,
        "modules": [],
        "host_or_ipa_built": False,
        "gameplay_verified": False,
    }
    # Do the smaller modules first; a failure in a very large main no longer
    # discards the work that could have been completed independently.
    module_order = {m["filename"]: i for i, m in enumerate(report["modules"])}
    for module in sorted(report["modules"], key=lambda m: m["filename"] == "main"):
        name = module["filename"]
        inp = (exefs / name).resolve(strict=True)
        input_sha = sha256_file(inp)
        identity = {"toolchain": toolchain, "input_sha256": input_sha,
                    "title_id": title_id.upper(), "module": name}
        print(f"[nx18] processing {name} ({module['file_bytes']} bytes)…", flush=True)
        def invoke(stage):
            argv = [python, str(rewrite), str(inp), str(stage), name]
            runner(argv, cwd=str(upstream / "dm"), env=env, check=True)
        try:
            products, reused = run_module(output, name, identity, EXPECTED_FILES,
                                          invoke, resume=resume)
        except (OSError, subprocess.CalledProcessError) as error:
            raise RuntimeError(f"nxnative rewriter failed on {name}: {error}") from error
        print(f"[nx18] {name}: " + ("verified checkpoint reused" if reused else "rewrite committed"), flush=True)

        manifest["modules"].append({
            "name": name,
            "nso_input_sha256": input_sha,
            "nso_build_id": module["module_id_hex"],
            "rewriter_outputs": products,
        })
    manifest["modules"].sort(key=lambda m: module_order[m["name"]])
    mf.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"[nx18] {len(manifest['modules'])} modules rewritten; manifest: {mf}", flush=True)
    print("[nx18] Native runtime / signing / shaders / actual game gameplay NOT tested.", flush=True)
    return manifest


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exefs", type=Path, help="Extracted, decrypted ExeFS directory")
    parser.add_argument("--upstream", required=True, type=Path,
                        help="Local nxnative checkout, e.g. vendor/nxnative")
    parser.add_argument("--output", type=Path, default=Path("work") / "rewrite")
    parser.add_argument("--title-id", default="0100B51020B68000",
                        help="Switch base title ID (default: Terminator 2D)")
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--resume", action="store_true",
                        help="Reuse only verified module checkpoints from this toolchain and input")
    args = parser.parse_args(argv)
    try:
        run_rewrite(args.exefs.resolve(), args.upstream, args.output,
                    title_id=args.title_id, jobs=args.jobs, resume=args.resume)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"[nx18] ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
