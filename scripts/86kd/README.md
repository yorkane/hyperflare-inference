# hyperflare_86kd exact-donor exporter

`scripts/86kd/` applies the export-side patch set published in the independent
`a775828b-dot/hyperflare_86kd` repository at commit
`85bbc2a967b8153d4af3e185d906b3ffe86e1bc2`. That repository has no license file
or SPDX identifier at the pinned commit, so this repository stores provenance
identifiers and SHA-256 values only. `prepare.py` fetches the patch bytes into a
temporary work directory, verifies them, and applies them to fresh dependency
checkouts. The patch bytes are not copied into this repository, published, or
redistributed.

## Roles

| Role | FlashInfer | recipes | Helios | Behavior |
|---|---|---|---|---|
| exact exporter (this directory) | `5a8ceed80ccc58e11a4d49ccc910f52967699c09` | `20e360ba903f56d870eb05b2baaa84f2553c9d9a` | `3d1614ccf524c9ab3f326335c1611d498ef89136` | Prepares a core and applies the two donor patches. |
| v0.7.3 serving | not used | not used | `026d20da3e6e043a0da8268be737b6e416006fba` | Loads and serves an exported core; it does not run this Python exporter. |

The pins are not interchangeable. The v0.7.3 preparation dependency pins
FlashInfer `de3a55e7` and imports `b12x._lib.device_constants`; that module is
absent at `5a8ceed8`. This directory implements only the exact-donor exporter.
The v0.7.3 serving runtime uses Helios at `026d20da` and does not execute the
exporter.

## Serving and export boundaries

- No Rust, Helios, or Flare source is patched. Both donor patches change Python
  preparation code in FlashInfer and `hyperflare-recipes`.
- The v0.7.3 serving checkout needs no Rust change for this exporter. Serving
  and core loading are not exercised by this layer; no GPU export, load, or
  request test is performed.
- Serving loads the official SM120 (GB202) core directly. This directory is an
  offline, optional reproduction of the donor patch layer; it is not part of
  the serving path and does not enable any export optimization in that
  deployment, including the donor twoshot collective configuration.
- An already exported core does not contain these export-side changes. Its
  captured graphs and tuning were fixed when it was exported. Serving that core
  with v0.7.3 does not add the donor tuning; re-export with the exact-exporter
  pins is required to obtain it.
- The donor Helios pin `3d1614c` is an ancestor of the v0.7.3 checkout head
  `026d20da` (158 commits behind). The receipt records that relationship.
  Core-format compatibility for a donor-exported core is an upstream Helios
  property and is not qualified here.

## Patch contents

The two patches contain eight hunks across five files. `donor-lock.json`
records the complete pre-image, post-image, and hunk-count identity for each
file.

| Patch | SHA-256 |
|---|---|
| `deploy/patches/flashinfer-pcie-sm120.patch` | `c7c318c99a4634616d0ce069f73a03d1c8286060f4120f8c36be1ff7f1156795` |
| `deploy/patches/hyperflare-recipes-sm120-pcie.patch` | `080ffe6b45118cd5767cf79274d93e9c474dfa8bfe41d4761dbeca61ea0c2878` |

| File | Hunk | Change |
|---|---|---|
| `flashinfer/experimental/b12x/comm/pcie/_collective_tuning.py` | `-155,8 +155,7` | Replaces the unconditional yield with a plain-oneshot predicate so alternative implementation checks run first. |
| same | `-171,7 +170,26` | For payloads above 1024 packs, keeps fixed-grid `remote_push_full` / `remote_push_rsag` configurations or the query default, avoiding a per-shape oneshot grid sweep. |
| same | `-183,13 +201,8` | Removes the pack-derived extra block grid from other implementations and keeps the fixed grid set. |
| same | `-216,23 +229,8` | Replaces the twoshot block count derived from pack count and world size with the fixed `1,2,4,8,16,32,64` set. |
| `flashinfer/experimental/b12x/comm/pcie/_preparation.py` | `-11,6 +11,14` | Declares the five PCIe preparation modules as `__b12x_source_dependencies__`. |
| `hyperflare_recipes/components/mhc_overlap.py` | `-99,6 +99,9` | Adds the `HYPERFLARE_DISABLE_FUSED_MHC_ONESHOT` gate: unset or exactly `1` disables fused mHC; `0` or any other value leaves it enabled. |
| `hyperflare_recipes/components/vocabulary_sampling.py` | `-184,7 +184,7` | Corrects the `_transition_bias` call to match its parameter list. |
| `hyperflare_recipes/recipes/deepseek41/decoder.py` | `-1349,7 +1349,7` | Passes `reserve_sms=2` to routed experts. |

## Replay

One command fetches the donor, verifies both patch SHA-256 values, fetches both
dependency commits, checks the pre-images, runs `git apply --check`, applies
the patches, checks the post-images, and writes a receipt:

```sh
python3 scripts/86kd/prepare.py run --temp-root /path/to/tmp
```

The temporary root is selected by `--temp-root`, then `HF86KD_TEMP_ROOT`, then
the explicit `--workdir` parent, and finally the platform temporary directory
(`TMPDIR` on Unix systems). An explicit `--workdir` must be a new or empty
direct child of the selected temporary root.
The command prints the work directory and receipt path. An existing clean donor
checkout can be reused read-only with `--donor-dir`; its patches are copied into
the work directory and re-hashed before use.

Verify a completed receipt and both applied trees:

```sh
python3 scripts/86kd/prepare.py verify --workdir /path/to/tmp/hf86kd-exact-XXXXXXXX
```

Move the work directory, including the temporary donor patches, to an explicit
trash root:

```sh
python3 scripts/86kd/prepare.py clean \
  --workdir /path/to/tmp/hf86kd-exact-XXXXXXXX \
  --trash-root /path/to/trash
```

The trash root is selected by `--trash-root`, then `HF86KD_TRASH_ROOT`, then
the receipt's recorded hint, and finally `<temporary-root>/hf86kd-trash`.
`clean` uses only a move operation. It requires the work directory to be a
direct child of the receipt's temporary root, rejects a symlink work directory,
and requires the work-directory marker
written by `run` (or the `hf86kd-exact-` name used by receipts without a
marker). On hosts with shared temporary and trash volumes, pass both roots
explicitly or set the two environment variables; the tool assumes no host path.

Validate the manifest without network access:

```sh
python3 scripts/86kd/prepare.py selfcheck
```

`run` exits `0` only after all hashes, checkouts, apply checks, post-images,
reverse checks, and unexpected-path checks pass. A failure writes a receipt
with `status: failed` and exits `2`. The work directory is retained for
diagnosis. Git hooks are disabled, caller Git configuration is isolated, and no
donor script is executed. No persistent environment or global Git
configuration is changed.

The FlashInfer checkout is about 1.1 GiB. The tool downloads public Git source
only; it does not download weights, build kernels, export a core, or start a
service.

## Receipt

`receipt.json` records the donor URL, commit, license status, patch paths,
SHA-256 values, sizes, per-file hunks, each target commit, pre-image and
post-image hashes, apply output, diff line counts, serving compatibility, the
temporary-root layout, and the verification results. `clean` adds the trash
root and destination after the move. The receipt contains no patch text and no
donor source. `verify` re-hashes the copied patches, checks both target heads,
re-checks the post-images, confirms the patches reverse cleanly, and rejects any
worktree change outside the declared files.

## Tests

```sh
python3 -m unittest discover -s scripts/86kd/tests -v
```

The tests build synthetic repositories and patches. They cover successful
application and receipt verification, patch hash mismatch, dirty donor,
pre-image and post-image mismatch, embedded patch text in the manifest,
temporary-root rejection, legacy receipts without layout metadata, clean to
an explicit trash root, proxy credential redaction, and a donor script that
must never run.
