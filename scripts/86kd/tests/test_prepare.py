"""Tests for the exact-donor replay tool using synthetic Git repositories.

The fixtures contain no donor content. Each test builds small local repositories,
generates its own patches, and exercises the same fetch, hash, apply, receipt,
and verification paths used for the real donor pins.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


HERE = Path(__file__).resolve().parent
PREPARE = HERE.parent / "prepare.py"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"},
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr}")
    return result


def create_repo(path: Path, files: dict[str, str], message: str) -> str:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD").stdout.strip()


def make_patch(repo: Path, updates: dict[str, str], destination: Path) -> dict[str, object]:
    """Modify tracked files, capture the diff, then restore the checkout."""
    before = {rel: sha256(repo / rel) for rel in updates}
    for rel, content in updates.items():
        (repo / rel).write_text(content, encoding="utf-8")
    diff = git(repo, "diff", "--no-color", "--binary").stdout
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(diff, encoding="utf-8")
    after = {rel: sha256(repo / rel) for rel in updates}
    git(repo, "checkout", "--", *updates)
    hunks = sum(1 for line in diff.splitlines() if line.startswith("@@ "))
    files = {
        rel: {"pre_sha256": before[rel], "post_sha256": after[rel]} for rel in sorted(updates)
    }
    per_file: dict[str, int] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = line.split(" b/", 1)[1]
            per_file[current] = 0
        elif line.startswith("@@ "):
            assert current is not None
            per_file[current] += 1
    return {"hunks": hunks, "files": files, "per_file": per_file, "path": destination}


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.donor = root / "donor"
        self.targets: dict[str, dict[str, object]] = {}
        self.patches: dict[str, dict[str, object]] = {}
        self._build()

    def _build(self) -> None:
        flash = self.root / "flashinfer"
        flash_commit = create_repo(
            flash,
            {
                "pkg/a.py": "alpha\nbeta\ngamma\ndelta\nepsilon\n",
                "pkg/b.py": "one\ntwo\nthree\n",
            },
            "flash base",
        )
        flash_patch = make_patch(
            flash,
            {
                "pkg/a.py": "alpha\nBETA\ngamma\ndelta\nepsilon\n",
                "pkg/b.py": "one\ntwo\nTHREE\n",
            },
            self.root / "work" / "flash.patch",
        )
        self.targets["flashinfer"] = {
            "url": flash.as_uri(),
            "commit": flash_commit,
            "files": flash_patch["files"],
        }
        self.patches["flashinfer"] = flash_patch

        recipes = self.root / "recipes"
        recipes_commit = create_repo(
            recipes,
            {"pkg/c.py": "red\ngreen\nblue\n"},
            "recipes base",
        )
        recipes_patch = make_patch(
            recipes,
            {"pkg/c.py": "red\nGREEN\nblue\n"},
            self.root / "work" / "recipes.patch",
        )
        self.targets["hyperflare-recipes"] = {
            "url": recipes.as_uri(),
            "commit": recipes_commit,
            "files": recipes_patch["files"],
        }
        self.patches["hyperflare-recipes"] = recipes_patch

        self.donor.mkdir(parents=True)
        git(self.donor, "init", "-q", "-b", "main")
        for name, patch in self.patches.items():
            rel = f"deploy/patches/{name}.patch"
            target = self.donor / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(patch["path"], target)
            patch["donor_path"] = rel
        evil = self.donor / "deploy/patches/evil.sh"
        evil.write_text("#!/bin/sh\ntouch \"$SENTINEL\"\n", encoding="utf-8")
        evil.chmod(0o755)
        (self.donor / "README.md").write_text("synthetic donor\n", encoding="utf-8")
        git(self.donor, "add", "-A")
        git(self.donor, "commit", "-q", "-m", "donor fixture")
        self.donor_commit = git(self.donor, "rev-parse", "HEAD").stdout.strip()

    def lock(self, **overrides: object) -> dict[str, object]:
        patches = []
        for name, patch in self.patches.items():
            path = self.donor / patch["donor_path"]
            patches.append(
                {
                    "target": name,
                    "path": patch["donor_path"],
                    "sha256": sha256(path),
                    "size": path.stat().st_size,
                    "hunks": patch["hunks"],
                    "files": patch["per_file"],
                }
            )
        lock: dict[str, object] = {
            "schema": 1,
            "profile": "exact-donor",
            "description": "synthetic",
            "donor": {
                "url": self.donor.as_uri(),
                "commit": self.donor_commit,
                "license": "synthetic fixture",
                "patches": patches,
            },
            "targets": [
                {
                    "name": name,
                    "url": target["url"],
                    "commit": target["commit"],
                    "files": target["files"],
                }
                for name, target in self.targets.items()
            ],
            "helios": {
                "url": "https://example.invalid/hyperflare-inference.git",
                "commit": self.donor_commit,
                "patched": False,
            },
            "compatibility": {
                "v073_head": "0" * 40,
                "v073_export_flashinfer_pin": "1" * 40,
                "exact_exporter_flashinfer_pin": "2" * 40,
                "pins_mixable": False,
                "note": "separate exporters",
            },
        }
        lock.update(overrides)
        return lock

    def write_lock(self, lock: dict[str, object], name: str = "lock.json") -> Path:
        path = self.root / name
        path.write_text(json.dumps(lock), encoding="utf-8")
        return path


class PrepareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="86kd-test-")
        self.root = Path(self.temp.name)
        self.fixture = Fixture(self.root)
        self.sentinel = self.root / "donor-script-ran"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "SENTINEL": str(self.sentinel),
            "HF86KD_TEMP_ROOT": str(self.root),
            "HF86KD_TRASH_ROOT": str(self.root / "trash"),
        }
        return subprocess.run(
            [sys.executable, str(PREPARE), *args],
            text=True,
            capture_output=True,
            env=env,
        )

    def run_ok(self, lock_path: Path, workdir: Path) -> dict[str, object]:
        result = self.invoke("run", "--lock", str(lock_path), "--workdir", str(workdir))
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads((workdir / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "ok")
        self.assertFalse(self.sentinel.exists(), "donor script executed")
        return receipt

    def test_applies_both_targets_and_verifies(self) -> None:
        lock = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        receipt = self.run_ok(lock, workdir)
        self.assertEqual(len(receipt["targets"]), 2)
        self.assertEqual(receipt["verification"]["post_images"], "ok")
        self.assertFalse(receipt["compatibility"]["pins_equal"])
        self.assertFalse(receipt["compatibility"]["donor_has_device_constants"])
        self.assertEqual(receipt["layout"]["temp_root"], str(self.root.resolve()))
        self.assertEqual(workdir.resolve().parent, self.root.resolve())
        self.assertTrue((workdir / ".hf86kd-workdir").is_file())
        self.assertIn("BETA", (workdir / "src/flashinfer/pkg/a.py").read_text())
        self.assertIn("GREEN", (workdir / "src/hyperflare-recipes/pkg/c.py").read_text())
        self.assertEqual(stat.S_IMODE((workdir / "patches/flashinfer.patch").stat().st_mode), 0o444)
        receipt_text = (workdir / "receipt.json").read_text(encoding="utf-8")
        self.assertNotIn("diff --git", receipt_text)
        self.assertNotIn("@@ -", receipt_text)

        verified = self.invoke("verify", "--workdir", str(workdir))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["status"], "ok")

    def test_selfcheck_rejects_embedded_patch_text(self) -> None:
        lock = self.fixture.lock()
        lock["note"] = "diff --git a/x b/x"
        path = self.fixture.write_lock(lock)
        result = self.invoke("selfcheck", "--lock", str(path))
        self.assertEqual(result.returncode, 2)
        self.assertIn("must not embed", result.stderr)

    def test_rejects_tampered_patch_hash(self) -> None:
        lock = self.fixture.lock()
        lock["donor"]["patches"][0]["sha256"] = "0" * 64
        path = self.fixture.write_lock(lock)
        workdir = self.root / "workdir"
        result = self.invoke(
            "run", "--lock", str(path), "--workdir", str(workdir), "--donor-dir", str(self.fixture.donor)
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("patch sha256", result.stderr)
        receipt = json.loads((workdir / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "failed")
        self.assertEqual(receipt["targets"], [])

    def test_rejects_dirty_donor_checkout(self) -> None:
        (self.fixture.donor / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        lock = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        result = self.invoke(
            "run", "--lock", str(lock), "--workdir", str(workdir), "--donor-dir", str(self.fixture.donor)
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("not clean", result.stderr)

    def test_rejects_wrong_post_image(self) -> None:
        lock = self.fixture.lock()
        lock["targets"][0]["files"]["pkg/a.py"]["post_sha256"] = "0" * 64
        path = self.fixture.write_lock(lock)
        workdir = self.root / "workdir"
        result = self.invoke("run", "--lock", str(path), "--workdir", str(workdir))
        self.assertEqual(result.returncode, 2)
        self.assertIn("post_sha256", result.stderr)
        receipt = json.loads((workdir / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], "failed")

    def test_rejects_pre_image_mismatch(self) -> None:
        lock = self.fixture.lock()
        lock["targets"][1]["files"]["pkg/c.py"]["pre_sha256"] = "0" * 64
        path = self.fixture.write_lock(lock)
        result = self.invoke("run", "--lock", str(path), "--workdir", str(self.root / "workdir"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("pre_sha256", result.stderr)

    def test_verify_detects_post_apply_tamper(self) -> None:
        lock = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        self.run_ok(lock, workdir)
        (workdir / "src/flashinfer/pkg/a.py").write_text("tampered\n", encoding="utf-8")
        result = self.invoke("verify", "--workdir", str(workdir))
        self.assertEqual(result.returncode, 2)
        self.assertIn("post_sha256", result.stderr)

    def test_rejects_non_exact_profile(self) -> None:
        result = self.invoke("run", "--profile", "other", "--workdir", str(self.root / "workdir"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("exact-donor only", result.stderr)
        self.assertIn("v0.7.3 serving", result.stderr)

    def test_rejects_workdir_outside_temp_root(self) -> None:
        other = self.root / "other"
        other.mkdir()
        lock = self.fixture.write_lock(self.fixture.lock())
        result = self.invoke(
            "run",
            "--lock",
            str(lock),
            "--workdir",
            str(self.root / "workdir"),
            "--temp-root",
            str(other),
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("temp root", result.stderr)

    def test_explicit_workdir_parent_selects_temp_root(self) -> None:
        spec = importlib.util.spec_from_file_location("prepare_86kd", PREPARE)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        old = os.environ.pop("HF86KD_TEMP_ROOT", None)
        try:
            root = module.select_temp_root(
                SimpleNamespace(temp_root=None), self.root / "standalone"
            )
        finally:
            if old is not None:
                os.environ["HF86KD_TEMP_ROOT"] = old
        self.assertEqual(root, self.root.resolve())

    def test_verify_accepts_receipt_without_layout(self) -> None:
        lock = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        self.run_ok(lock, workdir)
        receipt_path = workdir / "receipt.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt.pop("layout")
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        verified = self.invoke("verify", "--workdir", str(workdir))
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_verify_accepts_lock_metadata_change(self) -> None:
        lock_path = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        self.run_ok(lock_path, workdir)
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        lock["description"] = "updated prose only"
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        verified = self.invoke("verify", "--workdir", str(workdir))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn("lock:metadata-changed", json.loads(verified.stdout)["checks"])

    def test_verify_rejects_lock_material_change(self) -> None:
        lock_path = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        self.run_ok(lock_path, workdir)
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        lock["targets"][0]["files"]["pkg/a.py"]["post_sha256"] = "0" * 64
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        verified = self.invoke("verify", "--workdir", str(workdir))
        self.assertEqual(verified.returncode, 2)
        self.assertIn("material differs", verified.stderr)

    def test_clean_moves_to_explicit_trash_root(self) -> None:
        lock = self.fixture.write_lock(self.fixture.lock())
        workdir = self.root / "workdir"
        self.run_ok(lock, workdir)
        trash = self.root / "explicit-trash"
        result = self.invoke(
            "clean",
            "--workdir",
            str(workdir),
            "--trash-root",
            str(trash),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(workdir.exists())
        destination = next(trash.iterdir())
        self.assertTrue((destination / "receipt.json").is_file())
        clean_receipt = json.loads((destination / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(clean_receipt["clean"]["trash_root"], str(trash.resolve()))
        self.assertEqual(clean_receipt["clean"]["moved_to"], str(destination))

    def test_redacts_proxy_credentials(self) -> None:
        spec = importlib.util.spec_from_file_location("prepare_86kd", PREPARE)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(
            module.redact("https://user:secret@example.invalid/x", None),
            "https://<redacted>@example.invalid/x",
        )
        self.assertEqual(
            module.redact("proxy http://u:p@127.0.0.1:1", "http://u:p@127.0.0.1:1"),
            "proxy <redacted-proxy>",
        )

    def test_manifest_has_no_patch_text(self) -> None:
        lock_path = PREPARE.parent / "donor-lock.json"
        text = lock_path.read_text(encoding="utf-8")
        self.assertNotIn("diff --git", text)
        self.assertNotIn("@@ -", text)
        self.assertIsNone(re.search(r"^\+[^\"]", text, re.M))

    def test_public_files_have_no_host_root_constants(self) -> None:
        for name in ("README.md", "prepare.py", "donor-lock.json"):
            text = (PREPARE.parent / name).read_text(encoding="utf-8")
            self.assertNotIn("TMP_ROOT =", text, name)
            self.assertNotIn("TRASH_ROOT =", text, name)

    def test_lock_pins_are_exact(self) -> None:
        lock = json.loads((PREPARE.parent / "donor-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["donor"]["commit"], "85bbc2a967b8153d4af3e185d906b3ffe86e1bc2")
        self.assertEqual(
            [patch["sha256"] for patch in lock["donor"]["patches"]],
            [
                "c7c318c99a4634616d0ce069f73a03d1c8286060f4120f8c36be1ff7f1156795",
                "080ffe6b45118cd5767cf79274d93e9c474dfa8bfe41d4761dbeca61ea0c2878",
            ],
        )
        self.assertEqual(
            [target["commit"] for target in lock["targets"]],
            [
                "5a8ceed80ccc58e11a4d49ccc910f52967699c09",
                "20e360ba903f56d870eb05b2baaa84f2553c9d9a",
            ],
        )
        self.assertEqual(lock["helios"]["commit"], "3d1614ccf524c9ab3f326335c1611d498ef89136")


if __name__ == "__main__":
    unittest.main(verbosity=2)
