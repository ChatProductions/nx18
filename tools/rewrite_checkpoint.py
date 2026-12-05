"""Verified, per-module restart checkpoints for the offline NSO rewriter."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def fingerprint(root: Path, env: dict, python: str, revision: str | None) -> str:
    # Rewriter imports helpers and build-specific patch profiles, so hashing
    # only patch_nso.py would incorrectly reuse stale output after profile edits.
    h = hashlib.sha256()
    h.update(json.dumps([revision, python, sorted((k, v) for k, v in env.items()
                                                  if k.startswith('DM_'))]).encode())
    for folder in (root / 'dm/tools', root / 'dm/games'):
        for p in sorted(folder.rglob('*')):
            if p.is_file() and p.suffix in ('.py', '.tsv', '.json', '.txt'):
                h.update(p.relative_to(root).as_posix().encode() + b'\0')
                h.update(bytes.fromhex(sha256_file(p)))
    return h.hexdigest()


def run_module(output: Path, name: str, identity: dict, required: tuple,
               invoke, *, resume: bool = False) -> tuple[dict, bool]:
    """Invoke into isolated staging; reuse only exact, fully verified outputs."""
    checkpoint = output / f'.{name}.rewrite-checkpoint.json'
    prefix = name + '.'

    def inspect(folder: Path) -> dict:
        result = {}
        for p in sorted(folder.glob(prefix + '*')):
            if not p.is_file() or p.is_symlink():
                continue
            suffix = p.name[len(prefix):]
            result[suffix] = {'relative_path': p.name, 'bytes': p.stat().st_size,
                              'sha256': sha256_file(p)}
        for suffix in required:
            if suffix not in result or (suffix != 'gates.tsv' and not result[suffix]['bytes']):
                raise RuntimeError(f'rewriter did not produce expected {prefix}{suffix}')
        return result

    def publish_shared(products: dict) -> None:
        if "build_src.sha256" in products:
            shutil.copyfile(output / (prefix + "build_src.sha256"),
                            output / "build_src.sha256")

    if resume and checkpoint.is_file():
        try:
            previous = json.loads(checkpoint.read_text(encoding='utf-8'))
            products = inspect(output)
            if previous == {'identity': identity, 'products': products}:
                publish_shared(products)
                return products, True
        except (OSError, ValueError, RuntimeError):
            pass
    checkpoint.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='.rewrite-', dir=output) as tmp:
        stage = Path(tmp)
        invoke(stage)
        shared = stage / "build_src.sha256"
        if shared.is_file():
            shared.rename(stage / (prefix + "build_src.sha256"))
        products = inspect(stage)
        # Keep old output until a full new module is available. Remove obsolete
        # sidecars, then move staged output; publish the checkpoint last.
        for p in output.glob(prefix + '*'):
            if p.is_file():
                p.unlink()
        for item in products.values():
            rel = item['relative_path']
            os.replace(stage / rel, output / rel)
        pending = stage / 'checkpoint.json'
        pending.write_text(json.dumps({'identity': identity, 'products': products},
                                      indent=2) + '\n', encoding='utf-8')
        publish_shared(products)
        os.replace(pending, checkpoint)
    return products, False
