#!/usr/bin/env python3
"""Replay the exact-donor hyperflare_86kd export patch layer.

The donor repository has no license file or SPDX identifier at the pinned commit. This tool therefore keeps no
donor source or patch text in this repository: it fetches the pinned donor
commit into a temporary directory, verifies each patch by SHA-256, and applies
the verified bytes to fresh checkouts of the two export dependencies.

Only Git plumbing and file reads are used against donor content. Donor scripts
are never executed, and the caller's Git configuration and Python environment
are not modified.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


SCHEMA = 1
PROFILE = "exact-donor"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = Path(__file__).resolve().with_name("donor-lock.json")
DEFAULT_TRASH_DIRNAME = "hf86kd-trash"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
DIFF_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")


class LayerError(RuntimeError):
    """A replay precondition or verification step failed."""


def log(message: str) -> None:
    print(f"[86kd] {message}", file=sys.stderr, flush=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def environment_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value).expanduser() if value else None


def resolve_directory(path: Path | str, label: str, *, create: bool = False) -> Path:
    """Resolve an absolute directory and reject a symlink at the selected root."""
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raw = (Path.cwd() / raw).resolve()
    if raw.is_symlink():
        raise LayerError(f"{label} must not be a symlink: {raw}")
    if create:
        raw.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not raw.is_dir():
        raise LayerError(f"{label} is not a directory: {raw}")
    resolved = raw.resolve(strict=True)
    if resolved.is_symlink():
        raise LayerError(f"{label} must not be a symlink: {resolved}")
    return resolved


def select_temp_root(args: argparse.Namespace, workdir: Path | None = None) -> Path:
    raw = getattr(args, "temp_root", None)
    if raw is None:
        raw = environment_path("HF86KD_TEMP_ROOT")
    if raw is None and workdir is not None:
        raw = workdir.expanduser().parent
        if not raw.is_absolute():
            raw = (Path.cwd() / raw).resolve()
    if raw is None:
        raw = Path(tempfile.gettempdir())
    return resolve_directory(raw, "temp root", create=True)


def trash_root_hint(args: argparse.Namespace, temp_root: Path) -> Path:
    raw = getattr(args, "trash_root", None)
    if raw is None:
        raw = environment_path("HF86KD_TRASH_ROOT")
    if raw is None:
        return temp_root / DEFAULT_TRASH_DIRNAME
    path = Path(raw).expanduser()
    return path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()


def select_trash_root(
    args: argparse.Namespace, temp_root: Path, receipt: dict[str, Any] | None = None
) -> Path:
    raw = getattr(args, "trash_root", None)
    if raw is None:
        raw = environment_path("HF86KD_TRASH_ROOT")
    if raw is None and receipt is not None:
        layout = receipt.get("layout")
        if isinstance(layout, dict) and isinstance(layout.get("trash_root_hint"), str):
            raw = layout["trash_root_hint"]
    if raw is None:
        raw = temp_root / DEFAULT_TRASH_DIRNAME
    return resolve_directory(raw, "trash root", create=True)


def redact(text: str, proxy: str | None) -> str:
    """Remove proxy credentials from diagnostics and receipts."""
    if not text:
        return text
    if proxy:
        text = text.replace(proxy, "<redacted-proxy>")
    return re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1<redacted>@", text)


def run_command(
    command: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 1800,
    proxy: str | None = None,
    what: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        }
    )
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise LayerError(f"{what or command[0]} timed out after {timeout}s") from exc
    if result.returncode != 0:
        detail = (
            f"{what or command[0]} failed with exit {result.returncode}: "
            f"{' '.join(command)}\n"
            f"stdout:\n{result.stdout[-4000:]}\n"
            f"stderr:\n{result.stderr[-4000:]}"
        )
        raise LayerError(redact(detail, proxy))
    return result


class Git:
    """Git runner with repository hooks disabled and caller config isolated."""

    def __init__(self, hooks_dir: Path, proxy: str | None = None) -> None:
        self.hooks_dir = hooks_dir
        self.proxy = proxy

    def __call__(self, args: list[str], *, cwd: Path, timeout: int = 1800) -> subprocess.CompletedProcess[str]:
        command = [
            "git",
            "-c",
            f"core.hooksPath={self.hooks_dir}",
            "-c",
            "advice.detachedHead=false",
            "-c",
            "protocol.version=2",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.safecrlf=false",
        ]
        if self.proxy:
            command.extend(["-c", f"http.proxy={self.proxy}", "-c", f"https.proxy={self.proxy}"])
        command.extend(args)
        return run_command(command, cwd=cwd, timeout=timeout, proxy=self.proxy, what=f"git {args[0]}")


def read_text_file(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise LayerError(f"expected a regular file: {path}")
    data = path.read_bytes()
    if b"\0" in data:
        raise LayerError(f"unexpected binary content: {path}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LayerError(f"patch is not UTF-8 text: {path}") from exc


def validate_manifest(lock: dict[str, Any], lock_path: Path) -> None:
    if lock.get("schema") != SCHEMA:
        raise LayerError(f"unsupported lock schema in {lock_path}: {lock.get('schema')!r}")
    if lock.get("profile") != PROFILE:
        raise LayerError(f"lock profile is not {PROFILE!r}: {lock.get('profile')!r}")

    donor = lock.get("donor")
    if not isinstance(donor, dict) or not HEX40.match(str(donor.get("commit", ""))):
        raise LayerError("donor.commit must be a full 40-character commit ID")
    if not isinstance(donor.get("url"), str) or not donor["url"].startswith(("https://", "file://")):
        raise LayerError("donor.url must be an HTTPS or file Git URL")

    targets = lock.get("targets")
    if not isinstance(targets, list) or not targets:
        raise LayerError("lock must contain at least one target")
    target_names: set[str] = set()
    for target in targets:
        name = target.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name) or name in target_names:
            raise LayerError(f"invalid or duplicate target name: {name!r}")
        target_names.add(name)
        if not HEX40.match(str(target.get("commit", ""))):
            raise LayerError(f"target {name} commit must be a full commit ID")
        if not isinstance(target.get("url"), str) or not target["url"].startswith(("https://", "file://")):
            raise LayerError(f"target {name} URL must be HTTPS or file")
        files = target.get("files")
        if not isinstance(files, dict) or not files:
            raise LayerError(f"target {name} must list expected files")
        for path, hashes in files.items():
            if not isinstance(path, str) or path.startswith("/") or ".." in Path(path).parts:
                raise LayerError(f"target {name} has an unsafe path: {path!r}")
            if not isinstance(hashes, dict):
                raise LayerError(f"target {name} file hashes are malformed: {path}")
            for key in ("pre_sha256", "post_sha256"):
                if not HEX64.match(str(hashes.get(key, ""))):
                    raise LayerError(f"target {name} {path} has an invalid {key}")

    patches = donor.get("patches")
    if not isinstance(patches, list) or not patches:
        raise LayerError("donor must declare at least one patch")
    seen_targets: set[str] = set()
    for patch in patches:
        target = patch.get("target")
        if target not in target_names:
            raise LayerError(f"patch target is not declared: {target!r}")
        if target in seen_targets:
            raise LayerError(f"duplicate patch for target: {target}")
        seen_targets.add(target)
        path = patch.get("path")
        if not isinstance(path, str) or path.startswith("/") or ".." in Path(path).parts:
            raise LayerError(f"unsafe donor patch path: {path!r}")
        if not HEX64.match(str(patch.get("sha256", ""))):
            raise LayerError(f"donor patch has an invalid sha256: {path}")
        if not isinstance(patch.get("size"), int) or patch["size"] <= 0:
            raise LayerError(f"donor patch has an invalid size: {path}")
        if not isinstance(patch.get("hunks"), int) or patch["hunks"] <= 0:
            raise LayerError(f"donor patch has an invalid hunk count: {path}")
        files = patch.get("files")
        if not isinstance(files, dict) or not files:
            raise LayerError(f"donor patch has no expected files: {path}")
        if any(not isinstance(count, int) or count <= 0 for count in files.values()):
            raise LayerError(f"donor patch has an invalid per-file hunk count: {path}")
        if sum(files.values()) != patch["hunks"]:
            raise LayerError(f"donor patch file hunk counts do not sum to the total: {path}")
        target_files = lock["targets"][[t["name"] for t in targets].index(target)]["files"]
        if set(files) != set(target_files):
            raise LayerError(f"donor patch file list differs from target file list: {path}")
    if seen_targets != target_names:
        raise LayerError("every target must have exactly one donor patch")

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            if "diff --git " in value or "\n@@ " in value:
                raise LayerError("lockfile must not embed donor patch text")

    walk(lock)


def load_lock(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise LayerError(f"lockfile not found: {path}")
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LayerError(f"cannot read lockfile {path}: {exc}") from exc
    validate_manifest(lock, path)
    lock["_path"] = str(path.resolve())
    lock["_sha256"] = sha256_file(path)
    return lock


def verify_patch_bytes(path: Path, spec: dict[str, Any], label: str) -> tuple[str, list[dict[str, Any]]]:
    if not path.is_file() or path.is_symlink():
        raise LayerError(f"{label}: patch is not a regular file: {path}")
    actual_size = path.stat().st_size
    if actual_size != spec["size"]:
        raise LayerError(f"{label}: patch size {actual_size} != expected {spec['size']}")
    actual_sha = sha256_file(path)
    if actual_sha != spec["sha256"]:
        raise LayerError(f"{label}: patch sha256 {actual_sha} != expected {spec['sha256']}")
    files = parse_patch(path)
    expected = spec["files"]
    actual_paths = {item["path"] for item in files}
    if actual_paths != set(expected):
        raise LayerError(f"{label}: patch touches {sorted(actual_paths)}, expected {sorted(expected)}")
    total = 0
    for item in files:
        wanted = expected[item["path"]]
        if len(item["hunks"]) != wanted:
            raise LayerError(
                f"{label}: {item['path']} has {len(item['hunks'])} hunks, expected {wanted}"
            )
        total += len(item["hunks"])
    if total != spec["hunks"]:
        raise LayerError(f"{label}: patch has {total} hunks, expected {spec['hunks']}")
    return actual_sha, files


def parse_patch(path: Path) -> list[dict[str, Any]]:
    text = read_text_file(path)
    current: dict[str, Any] | None = None
    files: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.startswith("diff --git "):
            match = DIFF_RE.match(line)
            if not match or match.group(1) != match.group(2):
                raise LayerError(f"{path}:{number}: unsupported diff header: {line}")
            rel = match.group(1)
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise LayerError(f"{path}:{number}: unsafe patch path: {rel}")
            current = {"path": rel, "hunks": []}
            files.append(current)
            continue
        if line.startswith(
            (
                "new file mode ",
                "deleted file mode ",
                "old mode ",
                "new mode ",
                "rename from ",
                "rename to ",
                "copy from ",
                "copy to ",
                "similarity index ",
                "GIT binary patch",
                "Binary files ",
            )
        ):
            raise LayerError(f"{path}:{number}: only in-place text patches are supported: {line}")
        if line.startswith("@@ "):
            if current is None:
                raise LayerError(f"{path}:{number}: hunk before file header")
            match = HUNK_RE.match(line)
            if not match:
                raise LayerError(f"{path}:{number}: unsupported hunk header: {line}")
            old_start = int(match.group(1))
            old_lines = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_lines = int(match.group(4)) if match.group(4) is not None else 1
            current["hunks"].append(
                {
                    "index": len(current["hunks"]) + 1,
                    "old_start": old_start,
                    "old_lines": old_lines,
                    "new_start": new_start,
                    "new_lines": new_lines,
                    "section": match.group(5),
                }
            )
    if not files:
        raise LayerError(f"no file patches found in {path}")
    return files


def verify_checkout(repo: Path, commit: str, label: str, git: Git, *, require_clean: bool = True) -> str:
    if not repo.is_dir():
        raise LayerError(f"{label}: checkout is missing: {repo}")
    head = git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()
    if head != commit:
        raise LayerError(f"{label}: HEAD is {head}, expected {commit}")
    if require_clean:
        status = git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo).stdout
        if status.strip():
            raise LayerError(f"{label}: checkout is not clean:\n{status[:2000]}")
    return head


def fetch_checkout(repo: Path, url: str, commit: str, label: str, git: Git) -> str:
    if repo.exists():
        raise LayerError(f"{label}: refusing to reuse existing directory: {repo}")
    repo.mkdir(parents=True)
    git(["init", "-q"], cwd=repo)
    git(["remote", "add", "origin", url], cwd=repo)
    first_error: LayerError | None = None
    try:
        git(["fetch", "--depth", "1", "origin", commit], cwd=repo, timeout=1800)
        target = "FETCH_HEAD"
    except LayerError as exc:
        first_error = exc
        try:
            git(
                [
                    "fetch",
                    "origin",
                    "+refs/heads/*:refs/remotes/origin/*",
                    "+refs/tags/*:refs/tags/*",
                ],
                cwd=repo,
                timeout=1800,
            )
            git(["cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo)
            target = commit
        except LayerError:
            raise LayerError(
                f"{label}: cannot fetch {commit} from {url}; shallow fetch error: {first_error}"
            ) from None
    git(["checkout", "-q", "--detach", target], cwd=repo)
    return verify_checkout(repo, commit, label, git)


def verify_files(repo: Path, files: dict[str, dict[str, str]], key: str, label: str) -> dict[str, str]:
    observed: dict[str, str] = {}
    for rel, hashes in files.items():
        path = repo / rel
        if not path.is_file() or path.is_symlink():
            raise LayerError(f"{label}: expected regular file is missing: {rel}")
        actual = sha256_file(path)
        expected = hashes[key]
        if actual != expected:
            raise LayerError(f"{label}: {rel} {key} is {actual}, expected {expected}")
        observed[rel] = actual
    return observed


def apply_verified_patch(
    repo: Path,
    patch: Path,
    target: dict[str, Any],
    label: str,
    git: Git,
) -> dict[str, Any]:
    pre = verify_files(repo, target["files"], "pre_sha256", label)
    check = git(["apply", "--check", "--verbose", str(patch)], cwd=repo)
    applied = git(["apply", "--verbose", str(patch)], cwd=repo)
    post = verify_files(repo, target["files"], "post_sha256", label)
    git(["apply", "--reverse", "--check", str(patch)], cwd=repo)
    git(["diff", "--check"], cwd=repo)

    expected = {f" M {rel}" for rel in target["files"]}
    status = {
        line
        for line in git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo).stdout.splitlines()
        if line
    }
    if status != expected:
        raise LayerError(f"{label}: checkout changed unexpected paths: {sorted(status ^ expected)}")

    numstat: list[dict[str, Any]] = []
    for line in git(["diff", "--numstat", "--no-renames"], cwd=repo).stdout.splitlines():
        if not line:
            continue
        added, deleted, rel = line.split("\t", 2)
        if rel not in target["files"]:
            raise LayerError(f"{label}: unexpected diff path: {rel}")
        numstat.append({"path": rel, "added": int(added), "deleted": int(deleted)})
    if {item["path"] for item in numstat} != set(target["files"]):
        raise LayerError(f"{label}: diff does not cover every expected file")

    return {
        "pre_sha256": pre,
        "post_sha256": post,
        "apply_check": (check.stdout + check.stderr).strip(),
        "apply": (applied.stdout + applied.stderr).strip(),
        "reverse_check": "ok",
        "numstat": numstat,
    }


def serving_compatibility(lock: dict[str, Any], flashinfer_tree: Path) -> dict[str, Any]:
    notes: list[str] = []
    head = "unknown"
    pin = "unknown"
    helios: dict[str, Any] = {"commit": lock["helios"]["commit"], "checked": False}
    try:
        head = run_command(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT).stdout.strip()
        helios["head"] = head
        if head == lock["compatibility"]["v073_head"]:
            helios["v073_head_matches_lock"] = True
        else:
            helios["v073_head_matches_lock"] = False
            notes.append("The serving checkout HEAD differs from the lock's recorded v0.7.3 HEAD.")
        exists = subprocess.run(
            ["git", "cat-file", "-e", f"{lock['helios']['commit']}^{{commit}}"],
            cwd=REPO_ROOT,
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
        )
        helios["checked"] = exists.returncode == 0
        if helios["checked"]:
            ancestor = subprocess.run(
                ["git", "merge-base", "--is-ancestor", lock["helios"]["commit"], "HEAD"],
                cwd=REPO_ROOT,
                env={**os.environ, "LC_ALL": "C"},
                capture_output=True,
                text=True,
            )
            helios["ancestor_of_head"] = ancestor.returncode == 0
            if ancestor.returncode == 0:
                behind = run_command(
                    ["git", "rev-list", "--count", f"{lock['helios']['commit']}..HEAD"], cwd=REPO_ROOT
                ).stdout.strip()
                helios["commits_behind_head"] = int(behind)
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        match = re.search(
            r"flashinfer-python\s*=\s*\{[^}]*\brev\s*=\s*\"([0-9a-f]{40})\"", pyproject, re.S
        )
        if match:
            pin = match.group(1)
    except (LayerError, OSError, ValueError) as exc:
        notes.append(f"Serving compatibility probe was incomplete: {exc}")

    donor_pin = lock["compatibility"]["exact_exporter_flashinfer_pin"]
    device_constants = flashinfer_tree / "flashinfer/experimental/b12x/_lib/device_constants.py"
    result = {
        "v073_head": head,
        "v073_export_flashinfer_pin": pin,
        "exact_exporter_flashinfer_pin": donor_pin,
        "pins_equal": pin == donor_pin,
        "donor_has_device_constants": device_constants.is_file(),
        "helios": helios,
        "exporter_separation": lock["compatibility"]["note"],
        "notes": notes,
    }
    if not result["pins_equal"]:
        result["mixable"] = False
        result["reason"] = (
            "The exact exporter pins FlashInfer 5a8ceed8; the v0.7.3 preparation dependency pins de3a55e7 "
            "and imports b12x._lib.device_constants, which is absent at the exact-exporter pin. "
            "The v0.7.3 serving runtime does not execute this exporter."
        )
    return result


def write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def prepare_workdir(path: Path | None, temp_root: Path) -> Path:
    if path is None:
        workdir = Path(tempfile.mkdtemp(prefix="hf86kd-exact-", dir=str(temp_root)))
    else:
        raw = Path(path).expanduser()
        if not raw.is_absolute():
            raw = (Path.cwd() / raw).resolve()
        if raw.is_symlink():
            raise LayerError(f"workdir must not be a symlink: {raw}")
        if raw.parent.resolve() != temp_root:
            raise LayerError(
                f"workdir parent must equal the selected temp root {temp_root}: {raw.parent}"
            )
        if raw.exists():
            if raw.is_symlink() or not raw.is_dir() or any(raw.iterdir()):
                raise LayerError(f"workdir must be new or empty: {raw}")
        else:
            raw.mkdir(mode=0o700)
        workdir = raw.resolve()
    if workdir.is_symlink():
        raise LayerError(f"workdir must not be a symlink: {workdir}")
    if workdir.parent != temp_root:
        raise LayerError(f"workdir is not a direct child of the temp root: {workdir}")
    if workdir == REPO_ROOT or REPO_ROOT in workdir.parents:
        raise LayerError(f"workdir must not be inside the repository: {workdir}")
    return workdir


def receipt_temp_root(receipt: dict[str, Any]) -> Path:
    """Return the receipt's temp root and enforce a direct, non-symlink workdir child."""
    raw_workdir = Path(receipt.get("workdir", ""))
    if not raw_workdir.is_absolute():
        raise LayerError(f"receipt workdir must be absolute: {raw_workdir}")
    if raw_workdir.is_symlink():
        raise LayerError(f"receipt workdir must not be a symlink: {raw_workdir}")
    workdir = raw_workdir.resolve()
    layout = receipt.get("layout")
    if layout is None:
        return workdir.parent
    if not isinstance(layout, dict) or not isinstance(layout.get("temp_root"), str):
        raise LayerError("receipt layout is malformed")
    temp_root = resolve_directory(Path(layout["temp_root"]), "receipt temp root")
    if workdir.parent != temp_root:
        raise LayerError(
            f"receipt workdir is not a direct child of its temp root {temp_root}: {workdir}"
        )
    return temp_root


def command_run(args: argparse.Namespace) -> int:
    if args.profile != PROFILE:
        raise LayerError(
            f"profile {args.profile!r} is not implemented here; this exporter implements "
            "exact-donor only, and the v0.7.3 serving runtime does not execute it"
        )
    lock = load_lock(Path(args.lock))
    workdir_arg = Path(args.workdir) if args.workdir else None
    temp_root = select_temp_root(args, workdir_arg)
    workdir = prepare_workdir(workdir_arg, temp_root)
    hooks = workdir / ".empty-hooks"
    hooks.mkdir(mode=0o700)
    marker = workdir / ".hf86kd-workdir"
    marker.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "kind": "hyperflare-86kd-exact-donor-workdir",
                "temp_root": str(temp_root),
                "created_at": utc_now(),
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    marker.chmod(0o444)
    git = Git(hooks, proxy=args.git_proxy or os.environ.get("HF86KD_GIT_PROXY"))
    proxy = git.proxy
    patches_dir = workdir / "patches"
    patches_dir.mkdir(mode=0o700)
    receipt_path = workdir / "receipt.json"
    receipt: dict[str, Any] = {
        "schema": SCHEMA,
        "kind": "hyperflare-86kd-exact-donor-receipt",
        "status": "running",
        "profile": PROFILE,
        "generated_at": utc_now(),
        "command": [redact(item, proxy) for item in sys.argv],
        "workdir": str(workdir),
        "layout": {
            "temp_root": str(temp_root),
            "trash_root_hint": str(trash_root_hint(args, temp_root)),
        },
        "lock": {"path": lock["_path"], "sha256": lock["_sha256"]},
        "donor": {
            "url": lock["donor"]["url"],
            "commit": lock["donor"]["commit"],
            "license": lock["donor"]["license"],
            "patches": [],
        },
        "targets": [],
        "environment": {
            "python": platform.python_version(),
            "git": subprocess.run(
                ["git", "--version"], capture_output=True, text=True, check=False
            ).stdout.strip(),
            "platform": platform.platform(),
        },
    }

    try:
        donor_dir = Path(args.donor_dir).resolve() if args.donor_dir else workdir / "donor"
        if args.donor_dir:
            log(f"verifying reused donor checkout {donor_dir}")
            verify_checkout(donor_dir, lock["donor"]["commit"], "donor", git)
            receipt["donor"]["reused"] = True
        else:
            log(f"fetching donor {lock['donor']['commit']}")
            fetch_checkout(donor_dir, lock["donor"]["url"], lock["donor"]["commit"], "donor", git)
            receipt["donor"]["reused"] = False
        receipt["donor"]["head"] = lock["donor"]["commit"]
        receipt["donor"]["clean"] = True

        verified_patches: dict[str, Path] = {}
        parsed: dict[str, list[dict[str, Any]]] = {}
        for spec in lock["donor"]["patches"]:
            source = (donor_dir / spec["path"]).resolve()
            if donor_dir not in source.parents:
                raise LayerError(f"donor patch escapes the donor checkout: {spec['path']}")
            digest, files = verify_patch_bytes(source, spec, f"donor {spec['path']}")
            copied = patches_dir / source.name
            if copied.exists():
                raise LayerError(f"duplicate donor patch basename: {source.name}")
            shutil.copyfile(source, copied)
            copied.chmod(0o444)
            copied_digest = sha256_file(copied)
            if copied_digest != digest:
                raise LayerError(f"copied patch hash changed: {copied}")
            verified_patches[spec["target"]] = copied
            parsed[spec["target"]] = files
            receipt["donor"]["patches"].append(
                {
                    "target": spec["target"],
                    "path": spec["path"],
                    "size": spec["size"],
                    "sha256": digest,
                    "copied_to": str(copied.relative_to(workdir)),
                    "hunks": sum(len(item["hunks"]) for item in files),
                    "files": [
                        {"path": item["path"], "hunks": item["hunks"]} for item in files
                    ],
                }
            )

        target_records: list[dict[str, Any]] = []
        for target in lock["targets"]:
            name = target["name"]
            repo = workdir / "src" / name
            log(f"fetching {name} {target['commit']}")
            fetch_checkout(repo, target["url"], target["commit"], name, git)
            log(f"applying verified donor patch to {name}")
            applied = apply_verified_patch(repo, verified_patches[name], target, name, git)
            target_records.append(
                {
                    "name": name,
                    "url": target["url"],
                    "commit": target["commit"],
                    "head": target["commit"],
                    "clean_before": True,
                    "patch": receipt["donor"]["patches"][
                        [item["target"] for item in lock["donor"]["patches"]].index(name)
                    ]["path"],
                    **applied,
                }
            )
            receipt["targets"] = target_records
            write_receipt(receipt_path, receipt)

        flashinfer_tree = workdir / "src" / "flashinfer"
        receipt["compatibility"] = serving_compatibility(lock, flashinfer_tree)
        receipt["verification"] = {
            "donor_pin": "ok",
            "patch_sha256": "ok",
            "target_pins": "ok",
            "pre_images": "ok",
            "apply_check": "ok",
            "post_images": "ok",
            "reverse_check": "ok",
            "no_donor_scripts_executed": True,
            "scope": "Patch application and source-image hashes only; this layer does not export or serve a core.",
        }
        receipt["status"] = "ok"
        receipt["completed_at"] = utc_now()
        write_receipt(receipt_path, receipt)
        log(f"receipt: {receipt_path}")
        print(
            json.dumps(
                {
                    "status": "ok",
                    "profile": PROFILE,
                    "workdir": str(workdir),
                    "receipt": str(receipt_path),
                    "targets": [
                        {
                            "name": item["name"],
                            "commit": item["commit"],
                            "files": len(item["post_sha256"]),
                        }
                        for item in target_records
                    ],
                },
                indent=2,
            )
        )
        return 0
    except LayerError as exc:
        receipt["status"] = "failed"
        receipt["error"] = str(exc)
        receipt["completed_at"] = utc_now()
        try:
            write_receipt(receipt_path, receipt)
            log(f"failed receipt: {receipt_path}")
        except OSError:
            pass
        raise


def load_receipt(args: argparse.Namespace) -> tuple[Path, dict[str, Any]]:
    if args.receipt:
        path = Path(args.receipt).resolve()
    elif args.workdir:
        path = Path(args.workdir).resolve() / "receipt.json"
    else:
        raise LayerError("verify requires --workdir or --receipt")
    if not path.is_file():
        raise LayerError(f"receipt not found: {path}")
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LayerError(f"cannot read receipt {path}: {exc}") from exc
    if receipt.get("kind") != "hyperflare-86kd-exact-donor-receipt" or receipt.get("schema") != SCHEMA:
        raise LayerError(f"not an exact-donor receipt: {path}")
    if receipt.get("status") != "ok":
        raise LayerError(f"receipt status is {receipt.get('status')!r}, not 'ok'")
    return path, receipt


def lock_material(lock: dict[str, Any]) -> dict[str, Any]:
    return {
        "donor": lock["donor"]["commit"],
        "patches": sorted(
            (
                patch["target"],
                patch["path"],
                patch["sha256"],
                patch["size"],
                patch["hunks"],
                tuple(sorted((path, count) for path, count in patch["files"].items())),
            )
            for patch in lock["donor"]["patches"]
        ),
        "targets": sorted(
            (
                target["name"],
                target["commit"],
                tuple(
                    sorted(
                        (path, hashes["pre_sha256"], hashes["post_sha256"])
                        for path, hashes in target["files"].items()
                    )
                ),
            )
            for target in lock["targets"]
        ),
    }


def receipt_material(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "donor": receipt["donor"]["commit"],
        "patches": sorted(
            (
                patch["target"],
                patch["path"],
                patch["sha256"],
                patch["size"],
                patch["hunks"],
                tuple(sorted((item["path"], len(item["hunks"])) for item in patch["files"])),
            )
            for patch in receipt["donor"]["patches"]
        ),
        "targets": sorted(
            (
                target["name"],
                target["commit"],
                tuple(
                    sorted(
                        (path, target["pre_sha256"][path], value)
                        for path, value in target["post_sha256"].items()
                    )
                ),
            )
            for target in receipt["targets"]
        ),
    }


def command_verify(args: argparse.Namespace) -> int:
    receipt_path, receipt = load_receipt(args)
    temp_root = receipt_temp_root(receipt)
    workdir = Path(receipt["workdir"]).resolve()
    if not workdir.is_dir():
        raise LayerError(f"workdir is not a directory: {workdir}")
    hooks = workdir / ".empty-hooks"
    if not hooks.is_dir():
        raise LayerError(f"workdir is incomplete; missing {hooks}")
    if receipt.get("layout") is not None:
        marker = workdir / ".hf86kd-workdir"
        if not marker.is_file() or marker.is_symlink():
            raise LayerError(f"workdir marker is missing: {marker}")
        try:
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LayerError(f"cannot read workdir marker {marker}: {exc}") from exc
        if marker_data.get("temp_root") != str(temp_root):
            raise LayerError(f"workdir marker temp root differs from the receipt: {marker}")
    git = Git(hooks, proxy=args.git_proxy or os.environ.get("HF86KD_GIT_PROXY"))
    lock_path = Path(receipt["lock"]["path"])
    if not lock_path.is_file():
        lock_path = DEFAULT_LOCK
    lock = load_lock(lock_path)
    lock_hash_matches = lock["_sha256"] == receipt["lock"]["sha256"]
    if not lock_hash_matches and receipt_material(receipt) != lock_material(lock):
        raise LayerError("current lockfile material differs from the receipt")

    checks: list[str] = [f"layout:{temp_root}"]
    if not lock_hash_matches:
        checks.append("lock:metadata-changed")
    for patch in receipt["donor"]["patches"]:
        copied = workdir / patch["copied_to"]
        if copied.is_symlink() or not copied.is_file():
            raise LayerError(f"patched copy is missing: {copied}")
        if sha256_file(copied) != patch["sha256"]:
            raise LayerError(f"patched copy hash differs: {copied}")
        checks.append(f"patch:{patch['target']}")

    for target in receipt["targets"]:
        repo = workdir / "src" / target["name"]
        verify_checkout(repo, target["commit"], target["name"], git, require_clean=False)
        lock_target = next(item for item in lock["targets"] if item["name"] == target["name"])
        verify_files(repo, lock_target["files"], "post_sha256", target["name"])
        patch_spec = next(item for item in lock["donor"]["patches"] if item["target"] == target["name"])
        copied = workdir / "patches" / Path(patch_spec["path"]).name
        verify_patch_bytes(copied, patch_spec, f"verify {target['name']}")
        git(["apply", "--reverse", "--check", str(copied)], cwd=repo)
        git(["diff", "--check"], cwd=repo)
        expected = {f" M {rel}" for rel in lock_target["files"]}
        status = {
            line
            for line in git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo).stdout.splitlines()
            if line
        }
        if status != expected:
            raise LayerError(f"{target['name']}: unexpected worktree changes: {sorted(status ^ expected)}")
        checks.append(f"target:{target['name']}")

    print(
        json.dumps(
            {
                "status": "ok",
                "receipt": str(receipt_path),
                "workdir": str(workdir),
                "checks": checks,
            },
            indent=2,
        )
    )
    return 0


def command_selfcheck(args: argparse.Namespace) -> int:
    lock = load_lock(Path(args.lock))
    summary = {
        "status": "ok",
        "profile": lock["profile"],
        "lock_sha256": lock["_sha256"],
        "donor": lock["donor"]["commit"],
        "patches": [
            {
                "target": patch["target"],
                "path": patch["path"],
                "sha256": patch["sha256"],
                "hunks": patch["hunks"],
                "files": len(patch["files"]),
            }
            for patch in lock["donor"]["patches"]
        ],
        "targets": [
            {"name": target["name"], "commit": target["commit"], "files": len(target["files"])}
            for target in lock["targets"]
        ],
    }
    print(json.dumps(summary, indent=2))
    return 0


def command_clean(args: argparse.Namespace) -> int:
    receipt_path, receipt = load_receipt(args)
    temp_root = receipt_temp_root(receipt)
    raw_workdir = Path(receipt["workdir"])
    if raw_workdir.is_symlink():
        raise LayerError(f"workdir must not be a symlink: {raw_workdir}")
    workdir = raw_workdir.resolve()
    if not workdir.is_dir():
        raise LayerError(f"workdir is not a directory: {workdir}")
    if workdir.parent != temp_root:
        raise LayerError(f"workdir is not a direct child of the temp root {temp_root}: {workdir}")
    marker = workdir / ".hf86kd-workdir"
    if marker.is_symlink():
        raise LayerError(f"workdir marker must not be a symlink: {marker}")
    if not marker.is_file() and not workdir.name.startswith("hf86kd-exact-"):
        raise LayerError(f"refusing to move a workdir without an exact-donor marker: {workdir}")
    if marker.is_file():
        try:
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LayerError(f"cannot read workdir marker {marker}: {exc}") from exc
        if marker_data.get("temp_root") != str(temp_root):
            raise LayerError(f"workdir marker temp root differs from the receipt: {marker}")

    trash_root = select_trash_root(args, temp_root, receipt)
    if trash_root == workdir or workdir in trash_root.parents:
        raise LayerError(f"trash root must not be inside the workdir: {trash_root}")
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    destination = trash_root / f"{workdir.name}-{stamp}"
    suffix = 1
    while destination.exists():
        destination = trash_root / f"{workdir.name}-{stamp}-{suffix}"
        suffix += 1
    shutil.move(str(workdir), str(destination))
    receipt["clean"] = {
        "status": "moved",
        "trash_root": str(trash_root),
        "moved_to": str(destination),
        "moved_at": utc_now(),
    }
    moved_receipt = destination / "receipt.json"
    if moved_receipt.is_file():
        try:
            write_receipt(moved_receipt, receipt)
        except OSError as exc:
            raise LayerError(f"moved to {destination}, but cannot update the receipt: {exc}") from exc
    print(
        json.dumps(
            {
                "status": "ok",
                "moved": str(destination),
                "receipt": str(moved_receipt if moved_receipt.is_file() else receipt_path),
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="fetch exact pins, verify patches, apply, and write a receipt")
    run.add_argument("--workdir", help="new or empty direct child of the selected temp root")
    run.add_argument(
        "--temp-root",
        help="temporary root; defaults to HF86KD_TEMP_ROOT or the platform temporary directory",
    )
    run.add_argument(
        "--trash-root",
        help="trash root recorded for clean; defaults to HF86KD_TRASH_ROOT or the temp-root trash directory",
    )
    run.add_argument("--donor-dir", help="existing clean donor checkout at the pinned commit; read-only")
    run.add_argument("--lock", default=str(DEFAULT_LOCK), help="lockfile path")
    run.add_argument("--profile", default=PROFILE, help="profile name; only exact-donor is implemented")
    run.add_argument("--git-proxy", help="per-command HTTP(S) proxy for Git fetches; never written to global config")
    run.set_defaults(func=command_run)

    verify = sub.add_parser("verify", help="re-check a completed receipt and its applied trees")
    verify.add_argument("--workdir")
    verify.add_argument("--receipt")
    verify.add_argument("--git-proxy")
    verify.set_defaults(func=command_verify)

    selfcheck = sub.add_parser("selfcheck", help="validate the lockfile without network access")
    selfcheck.add_argument("--lock", default=str(DEFAULT_LOCK))
    selfcheck.set_defaults(func=command_selfcheck)

    clean = sub.add_parser("clean", help="move a completed workdir to an explicit trash root")
    clean.add_argument("--workdir")
    clean.add_argument("--receipt")
    clean.add_argument(
        "--trash-root",
        help="trash root; defaults to HF86KD_TRASH_ROOT or the receipt temp-root trash directory",
    )
    clean.set_defaults(func=command_clean)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LayerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
