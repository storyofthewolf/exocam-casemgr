# AGENTS.md: exocam-casemgr-v2

Case management tooling for ExoCAM (`v2` branch), supporting both ExoCAM 1.x and ExoCAM 2.0 (`ExoCAM-refactor` / `ExoRT-refactor`) on NASA Discover (SLURM). For production 1.x-only work, see `exocam-casemgr` (`main`).

Detailed internals, modification recipes, known limitations, and design history live in `docs/INTERNALS.md`. User-facing CLI usage lives in `README.md`.

## Git workflow and tests

- Bug fixes, docs, and small changes go directly to the current branch (`v2`); do not branch or ask.
- Significant features or refactors require asking before committing whether to branch or commit to `v2`.
- Tests: `python3 -m unittest discover tests`.

## ExoCAM 2.0 / ExoRT v2 specifics (vs. 1.x)

- **`exort_pkg: exort`** routes a case through `package_roots.exort` in `config_registry.yaml` (pointing at `ExoCAM-refactor` and `ExoRT-refactor`). Treated as production by `_sandbox_errors` for `exort` cases, so non-`sbx_` 2.0 cases are allowed while 1.x cases on those roots are not. Packages without a `package_roots` entry resolve byte-identically to `main`.
- An `exort` newcase uses `data/stellar/` (n84 sun), `NTHRDS_ATM=1`, `-usr_src ${EXORT}/3dmodels/src.cam.exort`, a pre-`create_newcase` guard verifying `src.cam.exort/sys_rootdir.F90` compiles in its own data root, and requires `do_exo_clouds`/`do_exo_haze` in the config `exoplanet_mod.F90`.
- **Shared `exoplanet_mod.F90` and namelists.** On `ExoCAM-refactor`, FV configs assemble `exoplanet_mod.F90` via `install_sourcemods.sh` (`cesm1.2.1/SourceMods/src.share/` + `configs/<cfg>/exoplanet_values`) and namelists via `install_namelists.sh` (run in STEP 2 after `install_sourcemods.sh`). 1.x trees fall back to direct file copies. `_orbit_ignored_warnings` warns when orbital params are set with `orb_iyear >= 0` in `user_nl_cpl`.
- **`tools/diff.py`** resolves `exocam_root`/`exort_root` from `package_roots` and falls back from `configs/<cfg>/SourceMods` to the shared `cesm1.2.1/SourceMods` tree.

## Layout and verbs

Run the five user-facing verbs from the repo root. Support modules live in `utils/` (`parse_utils.py`, `manage_utils.py`, `inputs_utils.py`) and `tools/diff.py`. Machine paths and CESM configs live in `config_registry.yaml`.

| Verb | Role |
|---|---|
| `build.py` | `prep` (generate missing star/albedo/IC inputs on HPC), `generate` (validate matrix and write self-contained `*_build.sh`; `--verify` checks types, files, and science warnings without writing), `make` (run build scripts; `--send-it` also submits fresh builds), `patch` (edit `exoplanet_mod.F90` in place and rebuild), `rebuild` (recompile after hand-edits in `SourceMods`). |
| `runmgr.py` | `check` (CaseStatus + SLURM `squeue`/`sacct` probe, optional `--info`, `--energy`, `--energy --keep`, `--fields`), `xml` (`--query` / `--change` without launching), `submit` (sbatch as-is), `continue` (`CONTINUE_RUN=TRUE` + sbatch), `restart` (`CONTINUE_RUN=FALSE`, resets `rpointer.*` for branch/hybrid, + sbatch). |
| `datamgr.py` | `report` (disk survey), `clean` (`purge-bld`, `purge-restarts`, `purge-hist`, `purge-logs`, `move-hist`), `avg` (N-year averaging), `retire` (archival; `--replace-existing` to overwrite existing long-term record). |
| `scan.py` | Walks case dirs and writes `active.yaml` / `retired.yaml`. `--update` clobbers the registry (no merge). |
| `query.py` | Searches the registry and exports experiment matrices. |
| `tools/diff.py` | Diffs case `SourceMods` against stock ExoCAM/ExoRT before retiring (skips `exoplanet_mod.F90`). |

## Operating rules and invariants

- **Preview by default, `--execute` to act.** Every mutating verb prints a preview without `--execute` and executes the whole batch with `--execute`. No interactive `[yes/no]` prompts; never pipe `yes` or add `input()`. Keep `allow_abbrev=False` and keep every action explicit on the CLI.
- **No implicit `--all`.** Destructive `datamgr.py` and `runmgr.py` verbs require explicit case names or `--prefix` (mutually exclusive). `build.py make` with no names/`--prefix`/`--all` only lists scripts. `runmgr.py check` defaults to all discoverable cases.
- **Exit codes (branch on these, not stdout).** `0` OK, `1` failed, `2` CLI usage error, `3` partial (policy skip such as active job, missing `bld/`, duplicate retire without `--replace-existing`). `4` is reserved/unused. One failed case never aborts a batch.
- **Compilation lives only in `build.py`.** No `runmgr.py` verb runs `<case>.build`. `build.py patch` and `rebuild` never touch run state (`xmlchange`, `rpointer.*`, or `sbatch`); relaunch explicitly with `runmgr.py`. Only `make --send-it` submits fresh builds.
- **Active job gating.** `ACTIVE_STATUSES` is `RUNNING`, `RESUBMITTED`, `QUEUED`. `runmgr.py` submit/continue/restart and `datamgr.py retire` hard-block active jobs; `build.py patch`/`rebuild`, `runmgr.py xml --change`, and `datamgr.py clean` flag them without blocking.
- **Matrix is the sole arbiter for newcases.** Unspecified `GAS_BAR_PARAMS` are forced to `0.0`, `exo_n2bar` is filled numerically, and omitted `prescribed_ozone_file` is forced to the zeroVMR file. Clones preserve their source composition unless overridden.
- **Verified namelist writes.** File-path keys (`ncdata`, `finidat`, `fsurdat`) use `_nl_upsert_verified_lines` (anchored delete-then-append plus a verify check that exits 1 on mismatch). Never set those inside `nl_cam_params`. Per-case dict groups merge one level deep with `base` (`key: null` deletes an inherited key).
- **Generated inputs (`build.py prep`) are opt-in.** Only matrices naming `star` or `ic_template` trigger generation into `paths.generated_inputs`. `generate` stays local and pure and emits a STEP 0 guard; `prep --execute` runs on Discover and never overwrites existing products.
- **REST_N <= STOP_N guard.** Unit-normalized `rest_n > stop_n` is a hard error in `build.py generate`/`--verify` and a preview warning in `runmgr.py`.
- **Sandbox trials and overlays (`sbx_`).** Non-production `exocam_root`/`exort_root`, `source_overlay`, `overlay_set`, and `sandbox: <record>` trees are restricted to `sbx_*` cases. `scan.py` ignores `sbx_*`; `datamgr.py move-hist` and non-`--purge` `retire` refuse them. Overlays install only files listed in `BASE.yaml` and verify `stock_md5` at generate and build time.
- **`utils/parse_utils.py` is pure.** Keep it free of filesystem discovery or writes. `parse_user_nl_cam` uses a curated whitelist by design.

## Deliberately not done (ask owner first)

- Do not add workflow meta-verbs (multi-step orchestration belongs in skills).
- Do not add SE newcase template paths (SE is unused in practice).
- Do not add `.r.`/`.i.` existence verification to `restart`'s `rpointer.*` reset.
- Do not change `render_exoplanet_mod`'s trailing-comment whitespace handling (changes generated script bytes for every case).
