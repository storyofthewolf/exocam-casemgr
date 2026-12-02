# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Git workflow

- **Bug fixes, docs, small changes** → commit directly to `main`. Do NOT branch,
  do NOT ask. If the prompt obviously describes a fix, just commit.
- **Significant feature changes, new features, or refactors** → before
  committing, ASK whether to create a new branch or commit to `main`. Do not
  branch automatically and do not assume.
- When in doubt, lean toward committing to `main`.

## What this is

ExoCAM case management tools — Python scripts that automate building, inspecting, and managing [ExoCAM](https://github.com/storyofthewolf/ExoCAM) simulation cases on HPC systems. ExoCAM is a fork of CESM 1.2.1 for exoplanet climate modeling. Scripts cover the full simulation lifecycle: YAML experiment matrix → CESM shell build scripts → YAML registry → disk management.

Target runtime: NASA Discover (SLURM HPC). Build scripts are generated locally, reviewed, then run on the cluster.

## Architecture

### Data flow

```
experiment_matrix.yaml
  + config_registry.yaml
       ↓
  build.py prep              ← ONLY if the matrix names `star` / `ic_template` (inputs_utils.py).
  │                            Generates the solar file, cice albedos and ncdata into
  │                            paths.generated_inputs, each with a .prep.yaml manifest.
  │                            Runs on the HPC; idempotent by name; never overwrites.
  │                            A matrix naming neither key skips this entirely.
       ↓
  build.py generate          ← local + pure: names the generated products, never makes them
       ↓
  scripts/<case>_build.sh    ← self-contained shell script: create_newcase/create_clone + build
                               (rendered exoplanet_mod.F90 embedded as inline heredoc;
                                STEP 0 guard refuses to start without its generated inputs)

CASE directories on HPC
       ↓
  build.py patch             ← in-place exoplanet_mod.F90 edit + <case>.build
                               (the only way to change a compiled-in parameter
                                without recreating the case)
       ↓
  scan.py
       ↓
  active.yaml                ← queryable YAML registry (active cases)
  retired.yaml               ← queryable YAML registry (retired cases)
       ↓
  query.py                   ← search registry, export experiment matrices

cases/ + rundir/ + archive/ on HPC
       ↓
  datamgr.py clean            ← surgical output housekeeping: purge-bld, purge-restarts,
  │                             purge-hist, purge-logs, move-hist
  datamgr.py                  ← disk reporting, averaging, retirement lifecycle
  diff.py                    ← SourceMods diff before retiring
```

### Repository layout

```
build.py  datamgr.py  query.py  runmgr.py  scan.py   # the five user-facing verbs, run from the repo root
config_registry.yaml                                 # machine paths + CESM config (edited per user/machine)
utils/        parse_utils.py, manage_utils.py, inputs_utils.py — support package, never run directly
tools/        diff.py — standalone SourceMods diff helper
docs/         DEVELOPER_NOTES.md
exp_matrices/ experiment matrices (only the README + example are tracked)
build_scripts/ generated *_build.sh + logs/ (untracked)
tests/        unittest suite: python3 -m unittest discover tests
notes/        local-only working notes (gitignored)
```

The verbs insert the repo root on `sys.path` and import `from utils.<module> import …`. Modules under `utils/` and `tools/` locate `config_registry.yaml` and the registries via a `REPO_ROOT` computed one level above their own directory. Prose elsewhere in this file refers to the support modules by bare filename (`manage_utils.py`); they live under `utils/` since 2026-09-14.

### Module roles

- **`utils/parse_utils.py`** — pure parsing primitives; no filesystem side effects (invariant)
- **`utils/inputs_utils.py`** — generated inputs (`build.py prep`): the matrix declares physics (`star`, `ic_template`, `ice_surface`), casemgr makes the input files and parameters. Pure planning layer (`plan_inputs` — names, recipes, the effective `exo_solar_file`/`ncdata`; runs anywhere) is kept apart from the engines (`make_solar_file`/`make_albedos`/`make_ic_file` — run by `prep --execute` only, where the data lives). Engines are imported from their home repos via `paths.*` (stellar-interpolator; `ExoRT/tools/makeStellarSpectrum_fromSED.py`; `ExoCAM/tools/py_progs/broadband_albedo_calculator.py` + `mod_ncdata.py`). Products carry a `<file>.prep.yaml` manifest that `scan.py` reads back. See "build.py prep — generated inputs" below.
- **`build.py`** — validates experiment matrix, generates self-contained shell build scripts; `prep` materializes missing generated inputs (solar file, cice albedos, ncdata) on the HPC, idempotent by name; `generate --verify` checks matrix coherency (value types + netCDF file existence) without generating; `patch` edits `exoplanet_mod.F90` in place in existing cases and rebuilds; `rebuild` recompiles existing cases after a hand-edit anywhere under `SourceMods` (compiles and stops — no submission, no XML edits). **Compilation lives here and only here** — no `runmgr.py` verb runs `<case>.build`.
- **`scan.py`** — walks CASE directories, extracts metadata, writes grouped YAML registry
- **`query.py`** — searches registry, exports experiment matrices
- **`datamgr.py`** — case data management: `report` (disk survey), `clean` (surgical purge/move), `avg` (permanent N-year averaging), `retire` (end-of-life archival)
- **`utils/manage_utils.py`** — shared utility layer imported by `datamgr.py`, `runmgr.py`, and `build.py`: constants (`ARCHIVE_MODELS`, `HIST_MODELS`, `MODEL_STEM`, `AVG_HIST_DEFAULT_MODELS`), `load_paths()`, disk helpers (`dir_size_bytes`, `fmt_size`, `list_files_with_size`), `discover_cases()`, hist-year filtering, `restart_sets()`, `announce_batch()` (the one line printed before an `--execute` acts on a whole case set, shared by datamgr's clean/retire verbs, runmgr's run-control verbs and build's patch/rebuild; it asks nothing — see "Run-control gating"), `ACTIVE_STATUSES` (the one definition of "a job is active" — `RUNNING`/`RESUBMITTED` — consumed by runmgr's hard blocks and datamgr's block/flag sites), `hist_info_line()` (the single `--info` hist-dir formatter behind `datamgr.py avg --info` and `runmgr.py check --info`), `preview_hint()` (one trailing `--execute` reminder), `_require_cases()` (explicit-names-or-`--prefix` selection with mutual-exclusion + no-`--all` guard, shared by every `datamgr.py` destructive verb), `submit_case()` (the single `sbatch` code path, shared by `runmgr.py submit` and `build.py make --send-it`)
- **`runmgr.py`** — run control tool; `check` subcommand (CaseStatus parsing, SLURM probe, optional hist/energy info; `--energy --keep` retains the atm average as the run-time counterpart to `datamgr avg`); `xml` subcommand (ad-hoc `--query VAR` / `--change VAR=VALUE` over a case set — no CONTINUE_RUN forcing, no sbatch; the only way to inspect/edit XML without launching a run); `submit` subcommand (sbatch a built case as-is, no xmlchange — the launch step after `build.py make`; requires `<case>.run`); `continue` subcommand (set CONTINUE_RUN=TRUE, update STOP_N/RESUBMIT, sbatch); `restart` subcommand (set CONTINUE_RUN=FALSE, apply arbitrary `--set VAR=VALUE` xmlchange calls, sbatch); Shared helpers `_resolve_cases()` (explicit-names-or-`--prefix`, no `--all`), `_parse_set_pairs()`, `_apply_xmlchange()` (the single `./xmlchange` code path), `_probe_status()` (CaseStatus + SLURM probe), `_rest_stop_warning()` (advisory REST_N > STOP_N check over pending edits merged onto live XML), and `_rpointer_reset_plan()`/`_reset_rpointers()`/`_find_refdir()` (branch/hybrid `run/rpointer.*` reset from the `RUN_REFCASE`/`RUN_REFDATE` reference set, used by `restart`) back the run-control subcommands. Nothing in runmgr compiles, and nothing in build.py touches run state: `build.py patch` and `build.py rebuild` lazily import `_probe_status()` from here for their status columns, and that is the only crossing.
- **`tools/diff.py`** — SourceMods diff tool; used before retiring to check for custom Fortran worth preserving
- **`config_registry.yaml`** — machine-specific paths, CESM config per config_type, IC file table; must be edited per user/machine

### Key non-obvious behaviors

- `scan.py --update` **clobbers** the registry — does not merge with pre-existing content. Live rows take precedence over archive rows on name collision.
- **Generated inputs are opt-in and named, never silent** (since 2026-09-13). A matrix that says nothing about the star, the albedos or an IC template builds exactly as before. `star: sun` or `star: {teff, feh, logg}` generates `exo_solar_file` (for a non-solar star) and, with `make_albedos: true` (the default once `star` is set), the four `cice_params` from that spectrum; `ic_template: <tag>` generates `ncdata` from a registry template at the case's `pstd`/`nlev`. Explicit `exo_solar_file`/`cice_params`/`ncdata` always win, with a warning. `generate` computes the product names and emits a **STEP 0 required-inputs block** (one `# generated:` comment per input + an existence guard that `exit 1`s before `create_newcase`); `prep --execute` makes what is missing. A missing product at `--verify` time is a warning (`run build.py prep`), not a failure — the name is right, the file is simply not built yet. **The albedo calculator's solar values (blue ice 0.82/0.25, snow 0.98/0.59) do not reproduce the CICE-tuned template defaults (0.67/0.30, 0.80/0.68)**, which is why generation requires an explicit `star` key: turning it on by default would have silently changed every solar matrix.
- `build.py generate` never executes scripts; `build.py make` runs them (preview by default, `--execute` to run). **Build output streams to a per-attempt log while the script runs** (since 2026-09-13): `make` writes `scripts-dir/logs/<case>.build.<YYYYmmdd-HHMMSS>.log` with `<case>.build.log` a symlink to the latest attempt; `rebuild_case()` (used by `patch` and `rebuild`) writes `<case>/logs/casemgr_rebuild.<ts>.log` + `casemgr_rebuild.log`, inside the case's own CESM log dir so `purge-logs` tidies them. `_run_streaming()` hands the subprocess the open file, so a build in progress can be tailed, a hung build shows as a file that stopped growing, a killed build keeps everything up to the kill, and attempts are never overwritten. (Previously `make` buffered in memory and wrote afterward; `rebuild_case` returned one line and kept nothing.) `make` **builds but does not submit** — submission is a separate step (`runmgr.py submit`, or `make --send-it` to fold both together). The run verbs are distinct: `submit` (launch a built case as-is, no xmlchange), `continue` (CONTINUE_RUN=TRUE), `restart` (CONTINUE_RUN=FALSE + fixes). `xml` is the odd one out — it changes/queries XML but **never** launches a job, so it has no `submit`/`continue`/`restart` semantics; `--change` previews by default and applies on `--execute`, like the other verbs (RUNNING/RESUBMITTED cases are flagged in the preview, not hard-blocked). See "Run-control gating" below.
- `build.py make` accepts explicit `NAME` positionals (bare case name or full `*_build.sh` filename) to run a named subset, in addition to `--prefix`. If neither `NAME` args nor `--prefix` nor `--all` is given, it just **lists** the scripts in `scripts-dir` and exits — it does not run anything. `--all` is required to intentionally run every script in `scripts-dir` at once, mirroring the "no implicit --all" convention used by destructive `datamgr.py`/`runmgr.py` subcommands.
- `datamgr.py` status-gates like the run-control verbs: `retire` **hard-blocks** RUNNING/RESUBMITTED cases (probe via `runmgr._probe_status`, lazily imported — the same pattern as `build.py patch`); `clean purge-restarts`/`purge-hist`/`move-hist` **flag** active jobs in the preview without blocking. `retire` has a **duplicate guard** (owner decision, 2026-07-13; replaced the earlier unconditional hard block): if `long_term/<case>` already exists — normally the product of a workflow mis-step, since a case should never live in both active and retired space — the case is **skipped** for offline resolution unless `--replace-existing` is given (a per-case `[yes/no]` until 2026-11). With it, the entire existing record (case.yaml, config, preserved data) is deleted in pass 2 so the new retirement fully replaces it (never mixed onto it — `shutil.move` onto an existing path would silently overwrite a file or nest a directory, `rest/<date>/<date>`). The preview says which will happen. Without `--replace-existing`, a record that appears between preview and execution still blocks the case (TOCTOU re-check). `move-hist` never overwrites — files already present in long-term are skipped and left in the archive. `avg --last` overwrites an existing avg file (`ncra -O`), disclosed in the preview, and acts on `--execute` like the clean verbs. `purge-restarts --keep 0` and `purge-hist --keep-years 0` are explicit delete-alls with an honest "keeping NONE" preview; negative values are rejected.
- All destructive `datamgr.py` operations (including `clean`) default to **preview mode**; `--execute` required to act. Under `--execute` the `clean` verbs print every preview, then act on the whole set without asking again — matching `retire` and the runmgr run-control verbs. The two-pass flow (print all previews → `announce_batch()` → act) is driven by `_run_batch()` (datamgr.py). In preview mode a single `preview_hint()` reminder prints after the last `[preview]` block.
- Per-case `nl_cam_params`/`carma_params`/`volc_params`/`cice_params`/`overlay_set` blocks **merge one level deep** with the base block (`resolve_case`, `MERGED_GROUP_KEYS`): the case overrides only the inner keys it names and inherits the rest — base-specified keys are never silently dropped. An explicit `key: null` in a per-case block deletes the inherited key. A **bare group stub** (`nl_cam_params:` with nothing under it, YAML null — e.g. every inner key commented out) inherits the base group unchanged; deletion is per inner key only, never wholesale. (Previously a per-case block replaced the whole base dict, and a bare stub nulled it, either of which could silently shed base ozone keys and flip that one case to the zero-ozone newcase default.)
- `exoplanet_mod.F90` is embedded inline in each build script via heredoc — no staging directory. **A missing template is a generate-time error, not a placeholder** (`_missing_template_error`, since 2026-09-13): a newcase always needs the rendered F90 (the config template copied into SourceMods carries modern-Earth defaults, so without it the matrix is no longer the sole arbiter), and a clone that sets any `EXO_PARAMS`/`exo_n2bar_explicit` needs its source F90 readable to apply them — i.e. generate clones **on the HPC**, where `caseroot` is mounted. The one allowed case is a clone that sets no exoplanet_mod parameter: it is warned and its script says `inherited unchanged from the clone source`. The old behavior emitted an `# install manually` comment and a script that compiled the inherited source regardless — a successful build then said nothing about whether the requested experiment was configured.
- In clone mode, `user_nl_cam` is copied verbatim from the clone source, so namelist params use **upsert** semantics — since 2026-07-13 implemented as **delete-then-append** (`sed -i "/^KEY\s*=/d"` + `echo >>`): every existing line for the key is deleted, then exactly one is appended. This also collapses duplicates inherited from a clone source built by pre-2026-06 scripts, whose upsert appended instead of replacing (e.g. duplicated cice albedos). **CESM's namelist duplicate policy is last-value-wins**, so those legacy duplicates never corrupted runs, and the scan parsers (`parse_user_nl_cam`/`parse_user_nl_cice`) mirror last-wins so the registry reports the value a run actually used; duplicated keys are flagged in the row's `warnings` field.
- **Every namelist file-path key goes through a verified upsert** (`_nl_upsert_verified_lines`, build.py — since 2026-08-26). `ncdata` (user_nl_cam) and `finidat`/`fsurdat` (user_nl_clm) were previously written with an unanchored, single-quote-only in-place sed (`sed -i "s|ncdata = '.*'|...|"`). That pattern matched the substring inside commented-out `!ncdata = '...'` lines while missing a live line written with **double** quotes, so a clone faithfully rewrote six dead comments and ran on the clone template's hardcoded IC. It destroyed all 14 `exovolc_ben2_*` runs (aborted at timestep 2 in `MAPZ_MODULE`) and silently mis-initialized a hab1 case. The replacement is delete-then-append with an anchored key pattern (`^[[:space:]]*KEY[[:space:]]*=`, so `!KEY` never matches and quote style is irrelevant), **followed by a verify step in the generated script**: exactly one live line for the key must exist and it must carry the intended value, or the build `exit 1`s before `cesm_setup`. A silent no-op is no longer possible — that was the whole failure mode, and it went undetected for weeks because it only surfaced when a case happened to crash.
- **A clone that sets no `ncdata` warns at generate time — it does not fail** (owner decision, 2026-08-26). Nothing is emitted for such a case, so nothing can fail: it inherits whatever IC the clone source's `user_nl_cam` hardcodes. That inheritance is **deliberately kept working**. The `hungatonga`/`pinatubo`/`tambora` suites (63 built cases, all verified on the correct `cam_mixed_fv_modern` IC) rely on it, and the eruption clone templates deliberately keep a live `ncdata` line rather than commenting it out. The alternative was considered and rejected: commenting `ncdata` out of the templates would make an omitted key fail loudly at CESM startup, but it would break the mixed-fv workflow and force every matrix to restate its IC. **The named per-case warning is what makes inheritance safe** — the hazard was never a template holding a value, it was casemgr *claiming* to override that value and silently not doing it, which is now impossible (see the verified-upsert entry above). `exovolc_hab1_control_actest` ran hab1 on hab2's atmosphere exactly this way, and would now be named in the generate output.
- **Namelist quoting is not casemgr's business.** Reading was always quote-agnostic and comment-skipping (`_RE_NL_STR` in parse_utils.py: `["\']([^"\']+)["\']`, plus a `lstrip().startswith('!')` skip). Writing now matches on the *key*, not the value, so `ncdata = '…'`, `ncdata = "…"`, `ncdata ='…'` and extra interior whitespace are all handled identically — `cam_mixed_fv_modern_eruption` really does use the no-space `ncdata ='…'` form, which the old value-matching pattern could not touch at all. Whatever casemgr writes comes out single-quoted (`_format_nl_scalar`), so touched files converge on one style on their own. The only convention that matters is CESM's: `!` must start the line to comment a key out.
- **A key with a dedicated verified block must not also be set via `nl_cam_params`.** `_build_nl_upsert_block` runs *after* the dedicated block and would silently win, defeating the verify guard. `validate_case` rejects `ncdata`/`finidat`/`fsurdat` inside `nl_cam_params` with a message pointing at the top-level key.
- `exo_solar_file` (Fortran, not a namelist) keeps replace-in-place sed but is now comment-guarded (`/^[[:space:]]*!/! s|…|`) — it cannot be anchored at start-of-line because the live line is a `character(len=256), parameter ::` declaration.
- **An `EXO_PARAMS` key the template does not declare warns at generate time** (`_unmatched_exo_params`, since 2026-10-30). `render_exoplanet_mod` substitutes by line match, so such a key does nothing. The trigger was `do_am_fixes`/`do_am_fix_lbl` (ExoCAM PR #14, angular-momentum fixer), which at the time only the `cam_aqua_fv` template declared (ExoCAM `b149140` has since propagated it to `cam_land_fv` and `cam_mixed_fv`; `cam_aqua_se` still lacks it). It is a warning, not an error, because no stock template declares `do_exo_rt_carma`/`do_exo_simplevolc`, and matrices (the example among them) set those to `false` harmlessly. `patch` already reports unmatched params per case. `--verify` does not run this check; it never reads the template.
- **Per-config newcase XML lives in the registry** (`cesm_config.<type>.xmlchange`, since 2026-11-20). `_build_config_xml_block` emits one `./xmlchange KEY="value"` per entry at the end of STEP 5, before `cesm_setup`; values may use the script's `${EXOCAM}`/`${EXORT}` and must be quoted strings in YAML (bare `NULL`/`off` is not a string). `cam_land_fv` carries the landplanet land domain from its README (`LND_DOMAIN_PATH=${EXOCAM}/cesm1.2.1/initial_files/cam_land_fv`, `LND_DOMAIN_FILE=domain.lnd.fv4x5_landplanet.nc`) and river routing off (`RTM_MODE=NULL`, `ROF_GRID=null`); `cam_mixed_fv` carries `RTM_MODE=NULL` (owner decision 2026-11-20, both per the config READMEs). Before this, every `cam_land_fv` newcase kept the stock Earth land map (1466 land cells) against a landplanet restart covering 3312, and died at startup. Clones get nothing (they inherit the source's XML). `--verify` existence-checks any `*_DOMAIN_FILE`/`*_DOMAIN_PATH` pair.
- **IC paths: `resolve_ic_path`.** Absolute, `$VAR` or `~` → verbatim; `<config>/<file>` → under `initial_files/` (the `ic_templates` convention, so one config can borrow another's IC); bare filename → under `initial_files/<config_type>/`. `cam_mixed_fv` borrows the aqua ICs, so its table entry is `cam_aqua_fv/control_L51.cam.i.nc` — until 2026-11-20 it was a bare name looked for in `initial_files/cam_mixed_fv/`, where it does not exist, and `--verify` could not see it because it only checked matrix-named `ncdata`. `--verify` now also checks the table-resolved IC of a newcase.
- **ExoRT 2.0 cases: `exort_pkg: exort`** (ExoCAM `EXOCAM2_PLAN.md` Phase 3.2; branch `v2` until ExoCAM 2.0 ships). The registry's `package_roots.exort` names the ExoCAM-refactor and ExoRT-refactor checkouts; `case_paths_override` puts a package's roots under the matrix `paths:` block per case, and `_sandbox_errors` treats them as production (`package_roots`), so a non-`sbx_` `exort` case is allowed while a 1.x case on those roots is not. A package with no entry resolves exactly as before (1.x scripts byte-identical to `main`'s). An `exort` newcase gets: the n84 sun from `data/stellar/` (`inputs_utils.solar_dir`; 1.x keeps `data/solar/`), `NTHRDS_ATM=1` (ExoRT's OpenMP check is not done), `-usr_src ${EXORT}/3dmodels/src.cam.exort`, and a pre-`create_newcase` guard that refuses a checkout whose `src.cam.exort/sys_rootdir.F90` compiles in any data root but itself (ExoRT owns that line; never fix it per case). `generate` makes the same check where the checkout is readable (`_exort_rootdir_errors`), and refuses a config `exoplanet_mod.F90` without `do_exo_clouds`/`do_exo_haze` (`_exort_v2_errors`: a 1.x ExoCAM tree). Both flags are matrix-settable `EXO_PARAMS`. At the 2.0 release delete `package_roots.exort`: main becomes 2.0.
- `exort_pkg` ending in `*` signals custom RT copied into SourceMods. In newcase mode this is a validation error; in clone mode it is allowed and triggers `_build_usr_src_fix_block` to rewrite the inherited `-usr_src` path.
- **Sandbox trial cases are marked by name: `sbx_` first** (`SANDBOX_PREFIX`, manage_utils.py; owner decision 2026-11-01). **Since 2026-11-22 a matrix naming `sandbox: <record>` builds them in their own tree**, `<paths.sandbox>/<record>/{cases,rundir,archive}`, one per dev record; older ones stay in the production caseroot/rundir/archive, and every verb finds a case by name in either place (`case_paths`). `scan.py` never registers one, `datamgr.py move-hist` and non-`--purge` `retire` refuse one, and `generate` refuses a source overlay or a non-production `exocam_root`/`exort_root` on any case without the prefix. See "Sandbox trials and source overlays" below.
- `runmgr.py check` defaults to **all discoverable cases** when given no names — unlike every destructive subcommand, which requires explicit names.
- `user_nl_cam` scanning is a **curated whitelist by design** (owner decision, 2026-07-12). `nl_cam_params` is open-ended on the build side — any CAM namelist key upserts into `user_nl_cam` — but `parse_user_nl_cam` extracts only named keys (`ncdata`, `bnd_topo`, `gw_drag_file`, `prescribed_ozone_file`/`_datapath`) plus the `carma_*`/`volc_*` prefix groups. The scanned namelist mixes shipped-template defaults with matrix-set keys, so scanning everything would drag boilerplate into the registry and pin it in exported matrices. Keys are added **à la carte** when they become scientifically worth round-tripping — see "Adding a scanned user_nl_cam key" below. On export the scanned keys are re-nested under `nl_cam_params` (`_NL_CAM_SCANNED_KEYS` in query.py); clone exports drop them (composition is inherited from the clone source).

---

## runmgr.py check — internals

### CaseStatus parsing

`$caseroot/<case>/CaseStatus` is read and only the **last non-blank line** is used. Each line is parsed as `<event> <YYYY-MM-DD> <HH:MM:SS>` by splitting off the last two whitespace tokens; everything before is the event prefix.

Segment history counts (run ok/failed, first start, last success) are intentionally **not reported**. CaseStatus is inherited verbatim when a case is cloned, so cumulative counts from the full file are unreliable for clone cases.

Event prefix → status label mapping (matched by `str.startswith`):

| Event prefix | Status label |
|---|---|
| `run SUCCESSFUL` | `COMPLETE` |
| `run FAILED` | `FAILED` |
| `run started` | `RUNNING` |
| `build complete` | `BUILT` |
| `cesm_setup` | `CLEANED` (covers `cesm_setup -clean`) |
| (anything else) | `UNKNOWN` |

Output per case is a single columnar line: case name left-justified to the longest name in the current output set, status tag `[STATUS]` left-justified to 15 characters, then the timestamp. All results are collected before printing so `max_name_len` is known. Example:

```
cam_mixed_fv_modern               [COMPLETE]       2026-03-07 13:00:02
cam_mixed_fv_modern_eruption      [BUILT]          2026-05-13 02:23:19
cam_mixed_fv_modern_eruption_it2  [FAILED]         2026-05-09 16:24:59
```

If `CaseStatus` is missing (no caseroot dir), status is shown as `NO_CASEDIR`.

### SLURM probe

One `squeue --me -h -o %j` **snapshot per process** (`_active_jobs()`, memoized — these are one-command-per-process CLI tools) replaces the old per-case `squeue --name <case>` spawn; **every** case is membership-tested against the snapshot, whatever its last CaseStatus event. `_resolve_status()` is the single resolver (`_probe_status()` wraps it for callers holding a case dir; `cmd_check` calls it directly — it no longer carries its own copy of the logic):
- **Job found + last event was `run SUCCESSFUL`** → status shown as `RESUBMITTED`
- **Job found + last event was `run started`** → `RUNNING` (the raw label)
- **Job found + any other last event** (`build complete`, `run FAILED`, …) → status shown as `QUEUED` — the case was submitted but has not started its segment. Before 2026-09-13 the queue was only consulted after `run started`/`run SUCCESSFUL`, so a just-submitted case read `BUILT` and `runmgr.py submit` would happily sbatch it a second time. `QUEUED` is in `ACTIVE_STATUSES`, so every hard-block and flag site treats it as an active job.
- **No job + last event was `run started`** → the job left the queue without CESM writing a final event. Since 2026-09-13 the probe first asks SLURM itself: `_sacct_verdict()` reads the last job ID that `submit_case()` recorded in `<case>/casemgr_jobs.log` and runs `sacct -j <id> -n -X -P -o State` (one spawn per *ambiguous* case only, so bulk previews stay cheap). `TIMEOUT` → `WALLCLOCK`, `CANCELLED` → `CANCELLED`, `OUT_OF_MEMORY` → `OOM`, `FAILED`/`NODE_FAIL`/`PREEMPTED`/… → `CRASHED` (`_SACCT_LABELS`). `COMPLETED` with no `run SUCCESSFUL` is contradictory and is not mapped. With no record, no `sacct`, or an unmapped state, the older heuristic applies: `cases/<case>/run.out` is checked (`_run_out_walltimeout`):
  - timeout found → status shown as `WALLCLOCK`
  - otherwise → status shown as `RUNNING?` (started but no longer queued — likely crashed without writing to CaseStatus)
  None of `CANCELLED`/`OOM`/`CRASHED` is in `ACTIVE_STATUSES`; like `WALLCLOCK` and `FAILED` they are exactly the states the run-control verbs exist to relaunch from.
- **`FileNotFoundError`** (squeue not in PATH) or **non-zero exit code** → snapshot is `None`, probe silently omitted, original status label retained. A raw `RUNNING` label can therefore be **stale** (a crashed run also leaves `run started` as the last event); `datamgr.py retire` still hard-blocks it — fail safe — but prints a NOTE explaining the label is unverified and to re-run where squeue works.

**The probe matches on the SLURM job name (`-J`), so per-case correctness depends on `-J` equalling the case name.** `build.py` (`_build_run_script_block`) therefore defaults `#SBATCH -J` to the full case name (`${CASE}`) for every build — an explicit matrix `job_name` overrides it. Without this, CESM truncates `-J` to a short, non-unique label (e.g. all of `exocam_ML_grp3_pt*` collapse to `exocam_M`); `squeue --name <full_case>` then matches nothing and running cases show as `RUNNING?`. **Build scripts generated before this default must be regenerated** — the fix only affects newly rendered `.run` patch blocks, not `.run` files already on the HPC.

### Job-ID persistence (casemgr_jobs.log)

`submit_case()` (manage_utils.py, the single `sbatch` path) appends `<ISO timestamp> <job_id> <verb>` to `<caseroot>/<case>/casemgr_jobs.log` on every successful submission (`record_job()`; `verb` is `submit` / `continue` / `restart` / `make --send-it`). `last_job()` reads the newest line. Best effort: an unwritable case dir never turns a successful sbatch into a reported failure. `CaseStatus` could not serve this purpose — it is inherited verbatim by clones and never carries the job ID. Consumers: `_sacct_verdict()` (above) and `check --info`, which prints a `last job:` line. Added 2026-09-13 as the first of the review's agent-wrapping items: it turns the `RUNNING?` inference into a scheduler fact.

### WALLCLOCK detection (run.out)

A SLURM wall-clock kill never updates `CaseStatus` (it would otherwise read `RUNNING?`), but it leaves a `CANCELLED ... DUE TO TIME LIMIT` line in `cases/<case>/run.out`. `_run_out_walltimeout(run_out_path)` resolves the `RUNNING?` ambiguity:

1. `run.out` is **appended to on every run attempt**, so only the segment after the **last** `CSM EXECUTION BEGINS HERE` line is examined — a timeout in an earlier segment followed by a fresh success must not register.
2. Returns `True` if any line in that last segment contains **both** `CANCELLED` and `DUE TO TIME LIMIT`. Missing/unreadable file → `False`.

`WALLCLOCK` is a probe-derived label (like `RESUBMITTED`/`RUNNING?`), not a `CaseStatus` event mapping. The run-control verbs (`continue`/`restart`/`submit`) show it in the per-case preview and proceed — a timed-out case is exactly what the user is relaunching. Wired into all four probe sites: `check`, `continue`, `restart`, `submit`.

## Run-control gating (continue / restart / submit / xml --change)

All four run-control verbs follow the package rule **preview, then `--execute`**, the same as `build.py make`/`patch`/`rebuild` and the `datamgr.py` verbs:

1. **Without `--execute`** the verb prints the per-case preview and exits (`(preview only — rerun with --execute …)`). This is what gets reviewed.
2. **With `--execute`** it prints the same preview, one `announce_batch()` line, and acts on the whole set. **There is no `[yes/no]`**: the flag is the confirmation.

**Why no prompt** (owner decision, 2026-11-20). The batch `[yes/no]` was a second gate for a person at a terminal. Through hpc-tether a verb has no terminal (stdin is `/dev/null`), so the prompt either aborted on EOF or an agent piped `echo yes` into it — a gate that confirmed nothing and taught the agent to answer prompts. The approval now lives where the 2026-09-25 entry under "Deliberately not done" asked for it: in the harness. The hpc-tether site file's `confirm = ["* --execute*", "* --send-it*"]` for this repo makes any command carrying an action flag wait for the owner's approval in Claude Code, and hpc-tether's skill has the agent run the preview first (the second look the prompt used to give). That only works because every action is named in the command line — keep it so: no action switched on by a matrix value, config default or environment variable, `allow_abbrev=False` on every parser (916d52e), and no new `input()`. A command now behaves identically whoever runs it. Exit code 4 (`EXIT_ABORTED`) is no longer produced and is kept reserved.

Status handling within the preview:
- **RUNNING / RESUBMITTED / QUEUED** → **hard block**: dropped from the set, never submitted (a job is already active or waiting to start), with an explicit `— skipping (job already active)` line.
- **anything else** → proceeds. The preview prints the case and its status label (`<case>  [BUILT]`) and nothing more.

**The label is reported, not judged** (owner decision, 2026-07-27). An earlier version appended `<- not COMPLETE` (`<- not BUILT/COMPLETE` for `submit`) to any status that wasn't the expected one. It was removed: the text restated the label printed immediately beside it, gated nothing (it fed only its own `print`), and misfired on the states these verbs exist to handle — `FAILED` and `WALLCLOCK` are the normal reasons to relaunch, and **`build.py rebuild` appends `build complete` to `CaseStatus`, so every case in a rebuilt ensemble reads `BUILT` and drew the flag** on the intended rebuild → restart workflow. Passing `--execute` after reading the preview is the decision point.

`xml --query` (no `--change`) is read-only and never gates. `announce_batch(action, n)` in `manage_utils.py` is the shared pre-act line (it replaced `batch_confirm`, which replaced runmgr's private `_batch_confirm`); `submit_case()` (in `manage_utils.py`) is the single `sbatch` path used by all three submitting verbs — `continue`/`restart` no longer carry their own inline `subprocess.run(['sbatch', …])` block. `_apply_xmlchange` raises `RuntimeError` (caught per-case) when `./xmlchange` is missing, so a bad case dir reports an error instead of crashing the batch.

## Exit codes — the interface for a wrapping script or agent

Every verb in `build.py`, `runmgr.py`, and `datamgr.py` returns an exit code from one convention (`manage_utils.py`: `EXIT_*` constants + the `Outcome` tally; each `cmd_*` returns `outcome.exit_code()` and `main()` passes it to `sys.exit`). Added 2026-09-13 (review finding 3): before this, most verbs printed per-case `ERROR`/`SKIP` lines and exited 0, so a caller could not tell success from partial or total failure. The terminal output is for people; the exit code is what an agent wrapping these tools should branch on.

| code | name | meaning |
|---|---|---|
| 0 | `EXIT_OK` | every requested case was acted on (or, in preview, was actionable) and nothing went wrong |
| 1 | `EXIT_FAILED` | at least one per-case error (missing case dir, `xmlchange`/`sbatch`/`ncra`/compile failure, a `generate` case skipped for errors), or a fatal config/selection error (every `sys.exit("ERROR: …")`) |
| 2 | `EXIT_USAGE` | argparse's own code for bad command-line usage |
| 3 | `EXIT_PARTIAL` | nothing failed, but at least one requested case was **skipped by policy**: an active job hard-blocked (`RUNNING`/`RESUBMITTED`/`QUEUED`), a case not built, nothing to do for it (`bld/ not found`, no restart sets, no hist files), a retire duplicate skipped for lack of `--replace-existing` |
| 4 | `EXIT_ABORTED` | **reserved, no longer produced**: it meant a declined batch `[yes/no]`, and the prompts were removed 2026-11-20. Kept so a caller that checks for 4 still parses |

- **Precedence** when several apply: `FAILED > ABORTED > PARTIAL > OK`. An abort after a preview that already reported an error is still 1 — the caller must look at that case either way.
- **Preview mode uses the same rule** over what the preview found, so a dry run already tells a caller what `--execute` would face (`submit` on a `QUEUED` case previews as 3).
- **Read-only verbs** (`check`, `report`, `xml --query`, `avg --info`, a bare `make` listing) exit 0 unless they cannot run at all.
- **One failed case never stops the batch** — the tally counts, it does not branch. `datamgr.py`'s `_run_batch` also now catches a per-case `OSError` (reports it, counts it, continues) instead of crashing mid-batch.
- `make --send-it`: a build failure *or* a submission failure is 1; `_cmd_send_it` returns the not-submitted count.
- `tests/test_exit_codes.py` drives the real CLIs against a temp fixture (fake `squeue` on PATH) for each code.

### restart — rpointer.* reset for branch/hybrid cases

`restart` sets `CONTINUE_RUN=FALSE` to relaunch from `RUN_REFCASE`/`RUN_REFDATE`, but CESM's component models read `run/rpointer.*` for the actual restart filenames — independent of those XML vars. A prior run segment (e.g. `continue`) advances `rpointer.*` past the reference point; the reference `.r.`/`.i.` files are still sitting untouched in `run/`, but the pointer no longer names them, and the restart fails at startup. This surfaced in real operation (2026-07-27).

For every case where live XML reads `RUN_TYPE=branch` or `hybrid`, `restart` locates `archive/<RUN_REFCASE>/rest/<RUN_REFDATE>-00000/` (falling back to `long_term/` if the reference case has since been retired — the same two locations, in the same order, that `build.py`'s generated `RUN_REFDIR` block resolves at build time), and copies every `rpointer.*` file there into `<case>/run/`, overwriting whatever is present. This is disclosed in the preview (`rpointer.*: reset from <refdir>/`) and happens for the whole batch under the verb's own `--execute` — no separate flag.

- All five `rpointer.{atm,drv,ice,lnd,ocn}` files are reset together, never just `rpointer.atm` — the driver and every component read their own pointer at startup, so resetting a subset would leave the fileset internally inconsistent.
- `startup`-type cases never carry `RUN_REFCASE`/`RUN_REFDATE` and are unaffected — no rpointer line appears in their preview.
- If the reference `rest/` set can't be found (missing `RUN_REFCASE`/`RUN_REFDATE`, or no matching directory in either `archive` or `long_term`), the preview prints a `WARNING` and `rpointer.*` is left untouched — the restart will likely still fail at startup, but neither verb guesses.
- **The reset deliberately stops at locating the reference set — it does not verify the `.r.`/`.i.` files the copied pointers name** (owner decision, 2026-07-27). The pointers are resolved from the case's own `RUN_REFCASE`/`RUN_REFDATE` and copied directly out of the same `archive/` restart set that holds those files, so a mismatch would mean the archive set itself is corrupt. Checking further is overkill; don't add it.
- `_rpointer_reset_plan()` / `_reset_rpointers()` / `_find_refdir()` (runmgr.py) are the implementation, private to `restart`; verified against real `hybrid`/`branch` cases on Discover (preview-only dry run) before landing. `build.py rebuild` deliberately does **not** reset rpointers — see its section below.

## build.py rebuild — recompile an ensemble after a hand-edit

```
build.py rebuild --prefix noO3_grp3 --execute
build.py rebuild case_a case_b --execute
```

Added 2026-07-27 for the case that prompted it: an across-the-ensemble bug fix to hardcoded Fortran (e.g. hand-edited `exoplanet_mod.F90`, or another file under `SourceMods`) where every case in a matrix needs the identical rebuild, with nothing else changing. Owner decision, 2026-07-27: it lives in `build.py`, not `runmgr.py` — **no runmgr verb runs `<case>.build`**, and that test (does it compile?) is what divides the two modules.

**The division of labor with `patch` is scope of the source edit, not whether a compile happens.** `patch` *automates* the edit for one file — `exoplanet_mod.F90`, whose `parameter` constants change often enough to be worth a `--set` interface — then rebuilds. It is deliberately limited to that file: extending it to arbitrary `SourceMods` source edits would be far more arduous than just editing the file. `rebuild` is the general escape hatch for exactly that — you hand-edit any file anywhere under `SourceMods`, and `rebuild` recompiles the ensemble. It makes no source edit of its own, and takes no `--set` of any kind: if a parameter or XML value also needs to change, that's `patch` or `runmgr.py restart`'s job, run separately.

**`rebuild` compiles and stops — no `--send-it`** (owner decision, 2026-07-27; an earlier iteration had one). It never submits, never runs `xmlchange`, and never touches `run/rpointer.*`, because **how a rebuilt case should resume is a decision the verb cannot make**: continuing an in-progress run from where it left off (`runmgr.py continue`, `CONTINUE_RUN=TRUE`) is as common as relaunching from the reference point (`runmgr.py restart`, `CONTINUE_RUN=FALSE` + rpointer reset), and forcing either would be wrong half the time. Wanting to rebuild *without* resetting `CONTINUE_RUN` is a real, routine situation. A `NOTE` after the batch points at `runmgr.py submit` / `continue` / `restart`.

`--send-it` stays exclusive to `make`, where it belongs: a brand-new case has no run state to preserve, so building and submitting can safely fold into one step. A rebuilt case has run state, so they cannot.

Relaunching is therefore always a second, explicit command. `build.py rebuild --help` carries the three recipes as workflow guidance, and the post-batch NOTE points at it:

| After a rebuild, to… | run |
|---|---|
| resume where the run left off (common) | `runmgr.py continue` — sets `CONTINUE_RUN=TRUE`, leaves `rpointer.*` alone |
| relaunch from the reference point (branch/hybrid) | `runmgr.py restart` — sets `CONTINUE_RUN=FALSE` + resets `rpointer.*` |
| launch a case that has never run | `runmgr.py submit` — sbatch as-is |

**`submit` submits whatever the XML already says** — it makes no `xmlchange` calls at all. On a case whose `CONTINUE_RUN` is already `TRUE` it happens to continue correctly, but on one set to `FALSE` it relaunches from the beginning, overwriting a run the user meant to continue. `continue` is the correct verb whenever continuation is the intent, since it sets the var explicitly and previews the value (`CONTINUE_RUN: TRUE -> TRUE`) before the confirm.

- **RUNNING/RESUBMITTED are flagged, never blocked** — the same policy as `patch`, and safe precisely because `rebuild` does not resubmit. Recompiling a queued case so its next segment picks up the new binary is a supported use.
- Cases with no `<case>.build` are skipped before anything is touched.
- A failed compile is reported per-case; the rest of the batch continues (same pattern as `patch`).
- The only cross-module import is `runmgr._probe_status` for the status column — the same lazy import `patch` uses. `rebuild` touches no run-control state, so it needs nothing else from runmgr.

### --energy computation

1. List `*.cam.h0.*.nc` files in `$archive/<case>/atm/hist/` excluding filenames containing `"avg"`. Sort lexicographically (= chronological for CESM date strings).
2. Take the last 12, or with `-n`/`--energy-years N` the last `12*N` (or fewer, with a warning printed). `-n` requires `--energy` and must be ≥ 1; the report line states the month count actually used (`Last 120mo: …`).
3. Run `ncra -O <file1> ... <fileN> <out>`. Without `--keep`, `<out>` is a per-invocation `mkstemp` temp file (`runmgr_energy_<case>_*.nc`). If `ncra` is not found, print a warning and skip.
4. Open the output with `netCDF4`. Extract `TS`, `FSNT`, `FLNT`. If any variable is missing, print a warning and skip.
5. Compute area weights: `w = cos(lat * π/180)`, broadcast across the lon dimension, normalize to sum to 1.
6. Compute global means via `sum(data * w2d)`.
7. Print `Last Nmo:  TS = 287.3 K    Etop = +0.8 W/m²` (Etop = FSNT_mean − FLNT_mean, signed, 1 decimal).
8. The temp file is deleted in a `finally` block, even on error — **unless `--keep` was given** (see below), in which case the average is the deliverable and is left in place.

### --keep — retain the atm average

`check <case> --energy --keep` stops discarding the averaged file `--energy` already produces and writes it into `$archive/<case>/atm/hist/` instead of a temp file. It is the **run-time counterpart to `datamgr avg`**: same atm output, same naming, produced during routine energy monitoring rather than at retirement. The two are *not* redundant — `datamgr avg` is a retirement/archival pass that averages **all** components (atm/lnd/ice) as part of end-of-life prep; `check --energy --keep` averages **atm only** (the component whose h0 carries TS/FSNT/FLNT) as a byproduct of the monitoring you already run, and that atm avg is the scientifically important artifact. Neither is deprecated.

- Requires `--energy` (`--keep` alone → `ERROR: --keep requires --energy.`, exit 1).
- Filename mirrors `datamgr avg`'s convention: with `-n N` → `<case>.cam.h0.avg_last{N}yr.nc`; bare 12-month (`--keep` without `-n`) → `<case>.cam.h0.avg_last12mo.nc`. With `-n N` the inputs are identical to `datamgr avg --last N --models atm` — both go through `select_last_monthly_hist()` (manage_utils.py), the **one** history-selection rule: the last `12*N` files of the component's primary monthly stream (`PRIMARY_HIST_STREAM`: `cam.h0`, `clm2.h0`, `cice.h`, …), avg products and every other stream (`h1`, `h2`, …) excluded. So the kept file is interchangeable with that product. Before 2026-09-13 `datamgr avg` selected the last N *calendar-year labels* over every file in `hist/`: a partial final year shortened the window to a few months, and an h1 stream was averaged in with the h0 files under the same `avg_last{N}yr` name.
- `ncra -O` overwrites an existing avg file at the target; the kept path is printed on a `Saved avg:` line under the energy report. `_energy_balance(keep_path=…)` is the single code path — `keep_path=None` restores the temp-and-delete behavior.

### --fields — semantic spot checks (agent-first)

Design and boundary: `docs/DESIGN_check_fields.md`. Code: `utils/fields_check.py` (logic, returns one dict per case — the JSON record); `runmgr.py` only parses flags and prints. Sets: `field_sets.yaml` (data, not code; `check --list-sets`).

- `check <cases|--prefix> --fields @monitor [--last N] [--source archive|run] [--expect zero] [--json]`. One window → one area-weighted global mean per `report` field, a verdict per `verify` field (present, finite, not all zero / all zero). No series, maps, profiles or files: those are exocam-trend / exocam-analysis.
- **Weights are the file's own `gw`** (fallback: cell-edge weights from `lat`, `lat_edge_weights`). No import from any other exocam repo. `--energy` still uses cos(lat) at grid points, so the two can differ slightly. That is known, and goes away when `--energy` retires (planned, not done — see the DESIGN note).
- Exit codes: 0 all pass, 1 any `fail`, 3 any `skipped` or short window, 2 usage (all usage errors go to stderr with nothing on stdout). `--json` prints only JSON lines, one per case, in request order; a requested case not on disk gets a `NOT_FOUND` / `skipped` record.
- Derived fields (`energy_top`, `energy_bot`) are `+`/`−` of reported names, parsed by `parse_expression`, never `eval`'d. A `report` field must be 2-D (lat, lon).
- Reads only the requested variables with netCDF4 — no `ncra`, no temp file; per-month means averaged with equal weight. Window via `select_last_monthly_hist`, the same months as `datamgr avg --last N`.
- Verified 2026-11-03 against real output: S5 0157-12 `@energy` equals exocam-trend's values to the digits printed (TS 417.816, energy_top 26.595); D1 `@clearsky` flags 0110-12 (flag off) and passes 0120-12.

---

## RUN_REFDIR — resolving a branch/hybrid reference restart set

`_branch_var_block` (build.py) emits `RUN_REFCASE`/`RUN_REFDATE` plus a shell block that resolves `RUN_REFDIR` **in the generated script, at build time on the HPC** — not at generate time in Python:

```bash
REST_SUBDIR=${RUN_REFCASE}/rest/${RUN_REFDATE}-00000
if   [ -d "${ARCHIVE}/${REST_SUBDIR}" ];   then RUN_REFDIR=${ARCHIVE}/${REST_SUBDIR}
elif [ -d "${LONG_TERM}/${REST_SUBDIR}" ]; then RUN_REFDIR=${LONG_TERM}/${REST_SUBDIR}
else  echo "ERROR: ..." ; exit 1 ; fi
```

A reference case is either still in the active archive or has been retired to long-term storage by `datamgr.py retire`. Before 2026-08-08 the line was hardcoded to `${ARCHIVE}/...`, so a hybrid/branch build off a retired refcase could not reach its restart set and failed at the `cp ${RUN_REFDIR}/*` step.

- **The probe must run on the HPC, not at generate time.** Build scripts are generated locally (the documented workflow), where neither `archive` nor `long_term` is mounted. A Python-side `os.path.exists()` test would therefore report "not found" for *every* case and silently emit the wrong root — the same bug, minus the error message. This is why there is no `refcase_root` YAML key: detection happens where the filesystem is, and no suite has to declare anything. (A `refcase_root: long_term` placeholder briefly existed in two volcano suites as a proposal; it was removed when this landed.)
- **Active is tried first.** A case present in both roots is mid-retirement, and the active copy is the current one.
- **Neither root → hard `exit 1`** naming both searched paths, before `create_newcase`/`create_clone` runs. Under the script's `set -e` this aborts the build immediately rather than letting an unset `RUN_REFDIR` reach `cp`.
- Same two locations, same order, as `runmgr.py restart`'s rpointer reset (`_find_refdir`) — the two must not disagree about where a reference set lives.
- Emitted for `run_type: branch`/`hybrid` only; `startup` cases get no block. Applies to newcase and clone alike (both call `_branch_var_block`).

---

## build.py patch — in-place SourceMods edit + rebuild

```
build.py patch --prefix noO3_grp3 --set exo_convect_plim=5.0 --execute
build.py patch case_a case_b --set do_exo_rt_clearsky=true --execute
```

Rewrites the matching `parameter ::` line in `<case>/SourceMods/src.share/exoplanet_mod.F90` and runs `./<case>.build`. **No `clean_build`** — for a file already present under `SourceMods`, the CESM dependency scan picks up the change. (Other scenarios do require a clean rebuild; `patch` does not cover them.)

- `--set VAR=VALUE`, repeatable, over any `EXO_PARAMS` member. Validated against `PARAM_TYPES` — the same tags `generate --verify` enforces — before anything is touched.
- Case selection via `_require_cases()`: explicit names or `--prefix`, mutually exclusive, no `--all`. Same convention as every destructive verb.
- Preview by default; `--execute` acts on the whole set.
- Reuses `_RE_PARAM_LINE` + `_fortran_value`, so declaration spacing and trailing `!!` comments survive. Commented-out `parameter` lines are never touched.
- **Gas bars warn.** `exo_n2bar` was computed at generate time as `target − sum(gases)` and is *not* recomputed here, so patching a gas shifts total surface pressure by the delta. Harmless at trace (ppm) magnitudes — the model self-adjusts — but a real composition change should go through `generate`.
- `RUNNING`/`RESUBMITTED` are **flagged with a count before the confirm, not blocked**. Recompiling a queued case so its next resubmit segment picks up the new binary is a deliberate, supported use. (Contrast the run-control verbs, which hard-block these.)
- A failed `.build` is reported per-case without aborting the batch. The source edit has already landed, so rerunning `<case>.build` after fixing the cause suffices — no re-patch needed.
- Experiment matrices are **not** updated; a reminder prints. Close the drift by hand or a future `generate` silently reverts the change.

**Known wart:** `render_exoplanet_mod` has the same whitespace bug `patch_exoplanet_mod` fixes — `_RE_PARAM_LINE`'s value group `([^!\n]+)` greedily eats the spaces before a trailing `!!` comment. Invisible in `generate` because it renders into a throwaway heredoc from a pristine template. Fixing it would change generated-script bytes for every case.

---

## build.py prep — generated inputs (star → solar file → albedos; ic_template → ncdata)

```
build.py generate suite.yaml --verify       # names the generated inputs; warns which are not yet made
build.py prep suite.yaml                    # preview: present / MISSING per product (run on the HPC)
build.py prep suite.yaml --execute          # make the missing ones; idempotent by name
build.py prep suite.yaml --case c1 --execute
```

Added 2026-09-13 (PROPOSED_PLANS.md — a local-only working note, not in the repo — "build.py prep", agreed with owner). Three per-case inputs used to be made by hand across four repos and pasted in as filenames; they are consequences of physics the matrix already states, so **the matrix declares physics and casemgr makes the input files and parameters.**

| Matrix key | Default | Produces | Engine (home repo) |
|---|---|---|---|
| `star: sun` \| `{teff, feh, logg[, method]}` | absent = no generation | `exo_solar_file` (`btsettl_T<teff>_g<logg>_m<feh>_<res>.nc`, `<res>` from `exort_pkg`; `sun` → the shipped `G2V_SUN_<res>.nc`) | stellar-interpolator (`interpolate`, `write_sed`) → `ExoRT/tools/makeStellarSpectrum_fromSED.make_stellar_file` |
| `make_albedos` | `true` (only acts when `star` is set) | `cice_params` via `<solar-stem>__<ice_surface>.albedos.sh` | `ExoCAM/tools/py_progs/broadband_albedo_calculator.compute_cice_albedos` |
| `ice_surface` | `blueice` (only value; `mixed` is rejected — CICE does its own area mixing, so a pre-mixed spectrum double-counts it) | the reflectance used for `albice*`; snow always `snow100um` | — |
| `ic_template: <tag>` | absent = `ic_files` table lookup as before | `ncdata` (`ic_<tag>_<P>bar_L<nlev>[_dry]_ic.nc`) | `ExoCAM/tools/py_progs/mod_ncdata.modify_ncdata` |
| `ic_dry` | `true` | zero Q/CLDLIQ/CLDICE in the generated IC | — |

- **Where things run.** `generate` stays local and pure: it resolves the product *names* (`inputs_utils.plan_inputs`, via `build.apply_inputs`, which fills `spec['exo_solar_file']`/`spec['ncdata']` where the matrix is silent and records the plan in `spec['_inputs']`), and emits the STEP 0 guard. It never opens an input file — it cannot, they are on Discover. `prep` runs where the data is, checks existence, and makes only what is missing, in dependency order (solar → albedo → ic), each product written to a `.partial` sibling and renamed, with a `<file>.prep.yaml` manifest (recipe, engine dirs + git SHAs, casemgr SHA). Nothing is ever overwritten; delete a product to remake it. `prep` acts on `--execute` like every verb; it is not destructive.
- **Albedos travel as a sourced shell fragment, not as numbers in the script.** `generate` cannot compute them (the spectrum is on the HPC), so the product is `<generated_inputs>/albedo/<solar-stem>__<surface>.albedos.sh` defining `ALBICEV/ALBICEI/ALBSNOWV/ALBSNOWI`; the build script `source`s it, upserts the four `user_nl_cice` keys with delete-then-append, verifies exactly one live line per key, and leaves a `! casemgr generated albedos: <product>` comment that `scan.py` reads back. `albice*` come from `ice_surface`, `albsnow*` from the snow spectrum, both computed from **exactly the binned `.nc` the model sees** (the calculator reads ExoRT files directly).
- **Chain B semantics are the IDL's** (`changepress_cesm.pro`): fields are left alone in hybrid-sigma space and only `PS` (flat) and `P0` are rewritten; a level change (when `nlev` ≠ the template's) cuts the new grid from the bottom of the 66-level WACCM file and interpolates in pressure first. `mod_ncdata.py` reproduces every IDL-made `ic_*bar_L40*` file in `initial_files/cam_aqua_fv` **byte for byte** from `control_L40.cam.i.0009-01-01-00000.nc` (`tests/test_generated_inputs.py::Engines`), and its level change is bit-identical to the `mod_cam.i.file.py` it replaces. IDL is legacy; nothing calls it.
  - **Read the byte-for-byte claim narrowly.** That test passes `nlev=40` against a 40-level template, so `level_changed` is false and `modify_ncdata` takes the `shutil.copyfile` branch — **`change_levels()` is never exercised by it**, nor is `ps_mode='scaled'`. What is verified is one path: flat-PS rescale + dry, no level change, on an aquaplanet file. Both engines were read against their IDL originals on 2026-09-18 (`changepress_cesm.pro`, `changevert_cesm.pro`) and agree on the cut-from-bottom index, linear-in-pressure interpolation, coordinate arrays, unbounded extrapolation and the PS/P0 ordering.
  - **Winds are a known, accepted divergence.** `changevert_cesm.pro` **zeroes** `US`/`VS` on a level change (its `interpol` calls are commented out, lines 183-184 and 207-208); `mod_ncdata.py` interpolates them, inheriting that from `mod_cam.i.file.py`, which diverged from the IDL the same way and was never checked against it. Owner decision 2026-09-18: **keep interpolating, revisit later** — wind specification is not critical at present. Consequence: a level-changed IC made by casemgr carries a spun-up wind field where an IDL-made one starts from rest. O(1) in the wind field, not a rounding effect. Removing `US`/`VS` from `LEV_FIELDS` (mod_ncdata.py) is all that is needed to match the IDL.
  - **`PS` flat does not discard topography**, even for land/mixed: a CAM `ncdata` file carries no `PHIS` (topography arrives via the separate `bnd_topo` boundary file — which is why `parse_utils.py` scans them as distinct keys). A flat-`PS` IC over real terrain is a spin-up transient the model re-diagnoses from its own `PHIS`, and the IDL says so in its own comment (`changepress_cesm.pro:29-30`). The `scaled` mode, present and algebraically identical in both, is the option that preserves a spatially varying template `PS`.
- **Products live under `paths.generated_inputs`** (`solar/`, `solar/sed/`, `albedo/`, `ic/<config_type>/`), never inside the ExoCAM/ExoRT checkouts. `ic_templates` in the registry maps a short tag to a file under `initial_files/` (or an absolute path); the tag is part of the product name, so never reuse one for a different file. `<P>` uses `bar_to_pressure_str`, so a gas-sum `pstd` like `1.000123` names an honest, odd file.
- **Registry round-trip.** `scan.py` reads the manifests beside the products a case references (`generated_inputs` group: `star_teff/feh/logg/method`, `ice_surface`, `albedo_product`, `ic_template`, `ic_dry`, `ic_pstd_bar`); `query.py export` then emits `star`/`ice_surface`+`make_albedos`/`ic_template`+`ic_dry` in place of the product paths (`_apply_inputs_export`), so a regenerated matrix re-generates rather than pins a path. Hand-made inputs (no manifest) export exactly as before. Clone exports drop the generated-input keys with everything else outside `_CLONE_BASE_FIELDS`.
- **Discover prerequisites — done 2026-09-18.** `paths.stellar_interpolator` is `/gpfsm/dhome/etwolf/pythonWorkspace/stellar-interpolator` (code only; dhome has a 1 GB user quota). The BT-Settl grid (3.8 GB, 332 `lte*.dat.txt`) is at `/gpfsm/dnb07/projects/p54/users/etwolf/btsettl_grid`, so **`paths.btsettl_grid` is required, not optional** — the default `<stellar_interpolator>/grid` would not fit in dhome. `paths.generated_inputs` is `/gpfsm/dnb07/projects/p54/users/etwolf/generated_inputs` — p54, **not** `cesm_scratch`: the products are regenerable but are live inputs to running cases, and their `.prep.yaml` manifests are archival. ExoCAM (`49a0b23`), ExoRT (`e67fe8c`) and casemgr are current on Discover. `prep --execute` first ran for real on 2026-09-25 (products + manifests checked).

---

## Sandbox trials and source overlays

Owner decisions, 2026-11-01 (recorded in the exocam-operations hub, `program/DECISIONS.md`). A trial — a debug clone, a feature validation run, one cell of a sweep — is a case named `sbx_<record>_<tag>` (e.g. `sbx_cldfrc_p05_sigma`). It lives in the production directories; the marker is a **prefix** so no production `--prefix` can select a trial (a suffix such as `<parent>__dbg01` would match `--prefix <parent>`). A separate sandbox tree remains possible later as a path profile for new `sbx_` cases; nothing here would need renaming. (Today the build scripts never set `RUNDIR`/`EXEROOT`/`DOUT_S_ROOT` — CESM's machine defaults place them — so a caseroot override alone would not isolate a run.)

| Tool | What it does with `sbx_*` |
|---|---|
| `build.py generate` | refuses `source_overlay`/`overlay_set`, or a matrix `paths:` `exocam_root`/`exort_root` that differs from the registry, on a case **without** the prefix (`_sandbox_errors`, inside `validate_case`); writes `casemgr_provenance.yaml` into every `sbx_` case |
| `scan.py` | never registers one (`find_case_dirs` skips them, with a stderr count) |
| `datamgr.py` | `move-hist` refuses; `retire` refuses unless `--purge` (which writes nothing to long-term — the owner's cleanup) |
| `runmgr.py`, other `datamgr` verbs | unchanged |

**Source overlays.** A trial that changes one or two model files carries them beside its matrix rather than in a model checkout:

```
<record>/src/BASE.yaml                  files: {src.cam/cloud_fraction.F90: {stock_md5: <md5 | null>}}, exocam_commit: <sha>
<record>/src/src.cam/cloud_fraction.F90
<record>/suites/sweep.yaml              base: {source_overlay: ../src}   cases: [{name: sbx_…, overlay_set: {cldfrc_pmode: 1}}]
```

- `source_overlay` is relative to the matrix file (or absolute). **Deploy the matrix and its overlay directory together, keeping their relative layout** — e.g. `exp_matrices/<record>/suites/` and `exp_matrices/<record>/src/` on Discover.
- Only the files listed in `BASE.yaml` are installed (never a glob), so a `.orig` or `.diff` beside them is inert. Paths must be `src.<component>/<file>`.
- `overlay_set` rewrites `parameter ::` lines **inside the overlay files**, typed by each line's own declaration (`integer`, `logical`, `real`), keeping trailing comments and their spacing. A key must match **exactly one** active line across the overlay files — zero (a silent no-op) or two (ambiguous) is an error. The intent: every variant behind one switch in one file, stock bit-for-bit at the stock value.
- Rendered files are **embedded in the build script** like `exoplanet_mod.F90` (`_heredoc_overlay`), installed right after it (newcase STEP 3, clone STEP 2) — nothing new is pushed to the HPC and no model checkout changes.
- **Stale base, twice.** `generate` compares `stock_md5` with the SourceMods the case starts from (the ExoCAM config's for a newcase, the clone source's for a clone) when that file is readable — mismatch is an error; unreadable is a note. The build script always checks the md5 of the file it is about to replace and `exit 1`s on mismatch (a `null` stock_md5 means the file must not exist yet), then checks the written file's md5 against the rendered one. A new file is fine for a fresh case (it has never been configured, so no `clean_build` question arises).
- **Provenance.** Every `sbx_` case gets `<case>/casemgr_provenance.yaml`: the matrix, clone/refcase, the overlay directory, `exocam_commit`, `overlay_set`, each file's rendered and stock md5 (static, from `generate`), plus `exocam_root`/`exort_root` with `git rev-parse HEAD` and a dirty flag resolved **at build time** (`unknown` if not a git checkout).
- Larger changes (many files, an ExoRT refactor) keep the dev-clone route: point the matrix's `paths.exocam_root`/`exort_root` at a dev checkout — which also requires the `sbx_` prefix.

### Sandbox trees (owner decision, 2026-11-22)

**Where.** `paths.sandbox` in `config_registry.yaml` is the sandbox root. A matrix with a top-level `sandbox: <record>` (one path component; the hub's `dev/<id>`) builds every case in `<sandbox>/<record>/cases`, sets `RUNDIR=<record>/rundir/<case>/run`, `EXEROOT=<record>/rundir/<case>/bld` and `DOUT_S_ROOT=<record>/archive/<case>` right after the case directory exists (`_sandbox_dirs_block`; CESM's machine defaults would otherwise put the run and the archive under production scratch, so moving the case root alone isolates nothing), and writes its scripts and build logs to `<record>/build_scripts/` unless `--scripts-dir` is given. Such a matrix builds only `sbx_` cases (a generate-time error otherwise) and may not also set `paths.caseroot`/`rundir`/`archive`. A clone still comes from wherever its source lives (`_clone_source_root`: production, or another record's tree), named `CLONE_ROOT` in the script only when it differs from `CASEROOT`; a branch/hybrid reference is looked for in this record's archive, production, any record, then long-term (`_sandbox_branch_var_block`). A plain matrix generates byte-identical scripts to before. An `sbx_` case in a matrix with no `sandbox:` still builds in production, with a warning.

**Finding.** `manage_utils.case_paths(paths, case)` returns the record's tree for an `sbx_` case found in one (`sandbox_record_of`), else `paths` unchanged; `case_root(paths, key, case)` is the per-case root every verb now joins with the case name, and `discover_cases` lists both trees. A production name never costs a sandbox scan.

A `--within DIR` option on the acting verbs, paired with an hpc-tether site-file setting so a sandbox action needed no approval, was built and dropped the same week (owner, 2026-11-23): it tied the two tools together. casemgr is trusted outright in the owner's site file instead; `--execute` stays the preview/act switch.

## build.py generate --verify

`build.py generate <matrix> --verify` checks matrix coherency and **generates no scripts** (exits 1 if any case fails). It catches transposition mistakes — wrong value types, missing input files — before they reach the rendered build scripts. Beyond those hard checks it raises a small number of **scientific-consistency warnings** (see below), which never fail a case or affect the exit code — `--verify` asks, it does not presume to know the science.

Three checks per resolved case spec (`verify_case` in `build.py`), returning `(errors, warnings, notes)`:

1. **Type tags** — every matrix value with a `PARAM_TYPES` entry is checked against `bool` / `int` / `real` / `str` (`_check_type`). `bool` accepts python bool or the strings `true`/`false`; `int` accepts ints or integral-valued numerics (rejects `26.5`); `real` accepts any numeric; `str` rejects numeric/bool. `PARAM_TYPES` is the authoritative table — add new params there. (A python bool is explicitly rejected for int/real/str since `bool` is an `int` subclass.)
2. **NetCDF file existence** — each field in `NCFILE_FIELDS` (`ncdata`, `exo_solar_file`, `som_pop_frc_file`, `finidat`, `fsurdat`) is resolved to a path using **the same logic as its build block** (`ncdata` → `resolve_ic_path`; `finidat`/`fsurdat` → `cam_land_fv` IC dir; solar/pop_frc → verbatim), then existence-checked locally.

Existence checking assumes `--verify` runs on the HPC, where every input file should live. A var-free path whose file **or its parent directory** is absent is a hard **failure** (`file not found` / `directory not found`) — a missing dir is the common symptom of a mistyped/transposed path. The only SKIPPED (`·` note) case is a path that still contains an **unexpanded `$VAR`** (the env var isn't set, so it genuinely can't be resolved). Config-restricted fields present under the wrong `config_type` (e.g. `finidat` on an aqua config) are noted as ignored, not checked.

3. **Scientific consistency** (`_verify_o2_ozone`, `_verify_ozone_convect_plim`, `_verify_no_absorber`) — O2 vs ozone, ozone vs `exo_convect_plim`, and a newcase with no CO2/CH4/C2H6/NH3/CO/H2 at all (N2 + H2O only; the templates' 400 ppm CO2 / 1.7 ppm CH4 are not inherited). **Warnings only.** See "Composition inheritance → `--verify` consistency warnings" below for the rules.

Beyond these three, `validate_case` itself (so **both** plain `generate` and `--verify`) hard-fails a case where the restart interval outruns the segment length — see "REST_N ≤ STOP_N guard" below.

Verify mode runs the type/nc checks **before** `validate_case`, because `validate_case` coerces values to float (via `compute_pstd_from_spec`) and would raise on a mistyped numeric; `--verify` reports a clean `type:` message instead. `validate_case` only runs if types pass. `validate_case` itself also runs the same type checks first (shared `_type_errors()`) and returns early on failure, so **plain `generate` is exactly as strict as `--verify` and `patch --set`** — a mistyped `PARAM_TYPES` value fails the case with a clean `type:` error instead of reaching `_fortran_value`, whose int branch would silently truncate a non-integral (`26.5` → `26`) or crash on a non-numeric. Output: `OK:` / `FAIL:` per case, `-` lines for errors, `!` lines for warnings, `·` lines for skip notes, then a summary count. A case with warnings but no errors still reports `OK` and exits 0.

---

## REST_N ≤ STOP_N guard

`_verify_rest_stop` (build.py) is a **hard error** in `validate_case`, so it blocks both plain `generate` and `--verify`, for newcase and clone alike (the `xmlchange` block that writes these is identical for both).

**The failure it prevents** (observed in real operation, 2026-07-21): when the restart interval is longer than the run, the segment ends before a restart write is ever reached. CESM still emits an end-of-run restart, but the fileset is **incomplete**, and the crash does not appear until the *next* submission — a `CONTINUE_RUN=TRUE` that cannot find the full set it needs to resume. Catching it at generate time is the only place the user sees it before burning the allocation twice.

- Units are normalized to days through `_OPTION_DAYS` before comparing, so a legitimate cross-unit pairing (`stop_option: nyears/stop_n: 5` with `rest_option: nmonths/rest_n: 12`) is **not** false-failed. The originally reported trigger (`REST_OPTION == STOP_OPTION and REST_N > STOP_N`) is the same-unit special case, where the comparison is exact.
- `rest_n == stop_n` is **allowed** — one restart lands exactly at the end of the segment.
- `nsteps`/`nstep` (timestep-dependent, unknowable from the matrix) and `date`/`ifdays0` (absolute markers, not intervals) are **skipped**, not guessed at.
- Runs after `_type_errors` has passed (`validate_case` returns early on type failure), so a mistyped `rest_n` reports as a clean `type:` error rather than reaching the comparison.
- The `_OPTION_DAYS` values are approximate (`nmonth` = 30.4375 days) and only need to order correctly across units; every real matrix uses matching units, where precision is irrelevant.

**At run time the same condition is a warning, not a block.** `runmgr.py continue --set` / `restart --set` / `xml --change` print a `! WARNING:` line in the per-case preview when the pending edit would leave `REST_N` outrunning `STOP_N`; whether to pass `--execute` then decides. Rationale: by then the case exists and the user may be deliberately staging an odd pair, so runmgr reports rather than refuses — the opposite of generate time, where nothing is lost by failing early.

`_rest_stop_warning()` (runmgr.py) is the shared helper, and it lazily imports `_OPTION_DAYS` from `build.py` (the `datamgr → runmgr._probe_status` pattern) so the build-time and run-time guards can never disagree about what a REST/STOP pair means. Run-time specifics that differ from the build-time check:

- The four values are **live per-case XML**, not a matrix, so pending `--set`/`--change` pairs are merged over what the env xmls currently hold (later `--set` wins, matching `_apply_xmlchange` order). Consequence: **`--set STOP_N=2` alone can warn** — shrinking the run below an untouched `REST_N` causes the identical failure.
- **Silent unless a REST/STOP var is actually being changed.** A case already violating the condition draws no comment when you edit something unrelated — the guard reports on your edit, not on pre-existing state.
- Silent when either side can't be read from the env xmls (unbuilt or odd case dir), and when either `_OPTION` is `nsteps`/`date`/`ifdays0`.
- `xml --query` is read-only and never warns.

---

## Config types

| `config_type` | Description |
|---|---|
| `cam_aqua_fv` | Aquaplanet, finite-volume dynamics |
| `cam_land_fv` | Land/continent, finite-volume |
| `cam_mixed_fv` | Mixed ocean/land, finite-volume |
| `cam_aqua_se_ne5` / `ne16` | Aquaplanet, spectral-element dynamics |

SE configs strip the `_ne5`/`_ne16` suffix when resolving SourceMods template directories.

Config-conditional logic (present in both `build.py` and `scan.py`):
- `cam_land_fv`, `cam_mixed_fv` → parse/sed `user_nl_clm` for `finidat`/`fsurdat`
- `cam_aqua_fv`, `cam_aqua_se_*`, `cam_mixed_fv` → parse/sed `user_docn.streams.txt.som` for SOM forcing file

`_infer_config_type()` in `scan.py` decides config_type from SourceMods subdirectory presence:
- `src.cice` + `src.clm` → `cam_mixed_fv`
- `src.cice` only → aqua; the grid discriminates SE from FV (identical SourceMods trees): ATM_GRID/GRID read from `env_case.xml`/`env_build.xml`/`env_run.xml` via `parse_atm_grid` — `ne5np4` → `cam_aqua_se_ne5`, `ne16np4` → `cam_aqua_se_ne16`, anything else (or no grid found) → `cam_aqua_fv`
- `src.clm` only → `cam_land_fv`
- neither → `unknown`

**This decision tree is the authoritative source for config_type — it must stay consistent with `config_registry.yaml` entries.**

---

## Composition inheritance — the matrix is the sole arbiter

**For a newcase, the experiment matrix is the only source of atmospheric composition. Nothing is inherited from the ExoCAM config templates.** Silence in the matrix uniformly means *no O2, no O3*.

This is enforced in two places, by two different mechanisms, because composition arrives through two different files:

| Parameter | Lives in | Silence in matrix → |
|---|---|---|
| `GAS_BAR_PARAMS` (`exo_o2bar`, `exo_co2bar`, …) | `exoplanet_mod.F90` | forced to `0.0` (`render_exoplanet_mod`) |
| `prescribed_ozone_file` / `_datapath` | `user_nl_cam` | forced to the zeroVMR file (`generate_shell_script`) |

The ozone default is `{exocam_root}/cesm1.2.1/initial_files/cam_aqua_fv/ozone_1.9x2.5_L26_zeroVMR.nc` — a single shared file used by *every* config_type. `ZERO_OZONE_IC_DIR` / `ZERO_OZONE_FILE` in `build.py` are the only constants to change if the ExoCAM `initial_files` tree is reorganized. The datapath is derived from `paths.exocam_root`, never hardcoded.

The two ozone keys are set **as a unit**, and `prescribed_ozone_file` is the **owner key**: a matrix naming the file owns the whole ozone setting and must supply its own datapath. A datapath **alone** cannot hold ozone on — if `prescribed_ozone_file` is absent (including when a per-case `prescribed_ozone_file: null` deleted it while the base datapath survived the deep-merge), generate warns and forces the zeroVMR default for **both** keys, and `--verify` raises a matching warning. This keeps `_effective_ozone_file` (which keys on the file only) truthful. `prescribed_ozone_cycle_yr` / `_name` / `_type` ship with the namelist and are never touched.

**Why this matters.** `cam_mixed_fv`'s shipped `namelist_files/user_nl_cam` carries modern-Earth ozone. Before this rule, a matrix mentioning neither `exo_o2bar` nor ozone produced a case with **no O2 and full ozone** — incoherent, since ozone is photochemically produced from O2, and silently so. The config templates deliberately retain their per-config defaults (aqua/land neutral, mixed Earth-like); those serve users driving ExoCAM by hand, and casemgr simply ignores them.

**Clone is exempt.** `generate_clone_script` never applies these defaults. A clone preserves its source case's composition — that is the point of cloning. See "Pressure and N2 handling" below for the corresponding `is_clone` split in `render_exoplanet_mod`.

**Consequence:** matrices written before this rule that relied on inheriting Earth-like ozone will produce no-ozone cases when regenerated. Audit before regenerating.

### `--verify` consistency warnings

`generate --verify` raises **warnings** (never failures; exit code unaffected) for combinations that are scientifically contradictory. `_effective_ozone_file()` models the newcase default, so a matrix silent on ozone is checkable rather than unknown:

- `exo_o2bar == 0.0` with a non-zeroVMR ozone file → ozone without its precursor.
- `exo_o2bar > 0.0` with a zeroVMR file (**including by default**) → O2 without the ozone it would produce.
- no non-condensable absorber at all (newcase only) → the matrix built N2 + H2O; the templates' CO2/CH4 are not inherited (`_verify_no_absorber`, 2026-11-20).
- ozone present and `exo_convect_plim < 4.e3` Pa → convection reaching the stratosphere is a numerical stability hazard. This is a **floor, not an equality**: values above `4.e3` merely clamp convection lower and are safe. Without ozone the parameter is freely tunable and nothing is warned.

Detection keys on the **absence of the `zeroVMR` substring**, never on the stock ozone filename — that tag drifts between input datasets; the zeroVMR convention is stable.

**Clone specs are exempt from the silent-matrix reasoning.** A clone matrix silent on ozone inherits it from the clone source — unknown at verify time, not zeroVMR — so `_effective_ozone_file` returns `None` there and both checks skip. They still run when a clone matrix explicitly names `prescribed_ozone_file`.

---

## Pressure and N2 handling

`render_exoplanet_mod` behaves differently for newcase vs clone (controlled by its `is_clone` flag):

- **Newcase (`is_clone=False`) — clean slate.** Every radiatively-active gas in `GAS_BAR_PARAMS` (CO2, CH4, C2H6, NH3, CO, H2, O2) that is *not* named in the matrix is forced to `0.0` — the template's modern-Earth defaults (e.g. `exo_o2bar = 0.2095`) must not leak in. N2 is **always** emitted as an explicit numeric fill: `exo_n2bar_explicit` if set, otherwise `compute_pstd_from_spec(spec) − sum(specified gases)`. The Fortran `1 - sum(others)` expression line is never relied upon for newcase.
- **Clone (`is_clone=True`) — preserve composition.** Only the gas params named in the matrix are substituted; all unspecified gases and N2 keep whatever the clone-source `exoplanet_mod.F90` has. `exo_n2bar` is patched only when `exo_n2bar_explicit` is set (high-pressure case); otherwise the source's expression line is left intact.

`_fortran_value` formats gas bar values at 12 significant figures (`%.12g`) so the full input precision of the N2 fill survives without float noise. Params tagged `int` in `PARAM_TYPES` (currently `exo_rad_step`) render as **bare integers** — never a decimal or `_r8` suffix, which would contradict the declared Fortran type — regardless of whether the value arrived as a YAML int or a `patch --set` string.

Total surface pressure (`compute_pstd_from_spec`) is the sum of individual gas bar values: `exo_n2bar_explicit + sum(others)` when explicit N2 is set, else `sum(others)` (defaulting to 1.0 for ≤1 bar). Pressure strings (e.g. `"1bar"`, `"0.1bar"`) are IC file table keys and must exactly match substrings in IC filenames.

---

## Common modification patterns

### Adding a new registry field
1. Add the key to the appropriate group's field list in `scan._REGISTRY_GROUPS`.
2. Add collection logic in `inspect_case()` in `scan.py`.
3. If it should appear in exported matrices, add it to `_BASE_FIELD_ORDER` in `query.py`.

### Adding a new config_type
1. Add an entry to `config_registry.yaml` under `cesm_config` (`res`, `compset`, `phys`, and any `xmlchange` the config's README lists after `create_newcase`).
2. Add IC file entries under `ic_files` in `config_registry.yaml`.
3. Verify `_infer_config_type()` in `scan.py` will assign the new type correctly.
4. Verify config-conditional blocks in `build.py` and `scan.py` cover the new type.

### Adding a new EXO_PARAMS parameter
1. Add the parameter name to the `EXO_PARAMS` set in `build.py`.
2. Ensure the corresponding `parameter ::` declaration exists in the `exoplanet_mod.F90` template.
3. If it should be scanned into the registry, add it to `inspect_case()` in `scan.py` and to `_REGISTRY_GROUPS`.
4. For `generate --verify` type checking, add it to `PARAM_TYPES` in `build.py` with its `bool`/`int`/`real`/`str` tag (params absent from `PARAM_TYPES` are not type-checked).
5. If it is a radiatively-active gas partial pressure, add it to `GAS_BAR_PARAMS` — otherwise newcase will not zero it (breaking "matrix is sole arbiter") and it will not be subtracted from the N2 fill (silently shifting total surface pressure). Adding to `GAS_BAR_PARAMS` also makes `build.py patch` warn when it is patched in place.

### Adding a scanned user_nl_cam key (curated whitelist)
1. Add the key to the `keys` whitelist in `parse_user_nl_cam` (parse_utils.py). Quoted string values are caught as-is; a bare numeric/logical key would need the `_RE_NL_VAL` path (currently only the `carma_*`/`volc_*` prefixes use it).
2. Add it to the appropriate group in `scan._REGISTRY_GROUPS` and collect it in `inspect_case()` (`row[key] = nl.get(key)`).
3. Add it to `_NL_CAM_SCANNED_KEYS` in query.py — `_row_to_base` then nests it under `nl_cam_params` in exported matrices automatically (`nl_cam_params` is already in `_BASE_FIELD_ORDER`).
4. Re-scan on the HPC (`scan.py --update`) to populate the new field.

### Adding an IC template for `build.py prep`
1. Add `tag: <path under cesm1.2.1/initial_files/ or absolute>` to `ic_templates` in `config_registry.yaml`. Keep tags short — the tag is embedded in every product name (`ic_<tag>_…`) — and never reuse a tag for a different file.
2. Nothing else: `inputs_utils.ic_template_path` resolves it and `mod_ncdata` handles any level count ≤ 66.

### Adding a new netCDF file field to `--verify`
1. Add `(field, resolver, restrict_config_types)` to `NCFILE_FIELDS` in `build.py`.
2. The resolver must mirror how the field's build block turns the value into a path (reuse `resolve_ic_path` / `_resolve_clm_field` / `_resolve_verbatim_field` or add one). Existence checking is otherwise automatic, including local/HPC skip handling.

### Extending `query.py export` output fields
1. Add the registry key to `_BASE_FIELD_ORDER` in `query.py`.
2. If it should appear in clone-mode sparse exports, add it to `_CLONE_BASE_FIELDS`.
3. If the registry key name differs from the matrix key name, add a rename entry to `_KEY_RENAMES`.

---

## Design invariants — do not violate

- `parse_utils.py` must remain free of filesystem side effects. It reads files via paths passed to it; it never discovers or writes files itself.
- All destructive `datamgr.py` operations (including `clean`) require `--execute`. Without it, every command only prints what it would do.
- No `--all` flag exists for destructive operations in either tool. Cases must be selected explicitly — either by name or via a `--prefix` bulk filter (mutually exclusive). `_require_cases()` (manage_utils.py) enforces this for every `datamgr.py` destructive verb, including all `clean` verbs and `retire`.
- `build.py generate` generates scripts but never executes them. `build.py make` runs them (preview by default, `--execute` to run).
- **Compilation lives in `build.py`.** No `runmgr.py` verb runs `<case>.build` — `generate`/`make` (fresh builds), `patch` (exoplanet_mod.F90 edit + rebuild), and `rebuild` (recompile after a hand-edit) are the only entry points to a compiler. "Does it compile?" is the dividing line between the two modules, not "does it submit?" — `make --send-it` sbatches from `build.py` via the shared `submit_case()`.
- **`build.py` never changes the run state of an existing case.** `patch` and `rebuild` recompile and stop: no `xmlchange`, no `rpointer.*` reset, no `sbatch`. How a rebuilt case resumes (`continue` vs `restart`) is the user's decision, made with `runmgr.py`. `make --send-it` is the one exception and is confined to *fresh* cases, which have no run state to preserve.
- `build.py patch` is the **only** way to change an `exoplanet_mod.F90` parameter in an already-built case. `generate` cannot: it renders the F90 into a fresh build script whose first act is `create_newcase`/`create_clone`, which would recreate the case and destroy the run. These are Fortran `parameter` constants compiled into the binary — no `xmlchange` or `user_nl` path can reach them.
- For a newcase, the experiment matrix is the sole arbiter of atmospheric composition. Nothing is inherited from the config templates. See "Composition inheritance" above.
- `rest_n` must never exceed `stop_n` (unit-normalized). Enforced as a hard error in `validate_case`, so no generated build script can write a REST/STOP pair that produces an incomplete restart fileset. See "REST_N ≤ STOP_N guard" above.
- `scan.py --update` clobbers the registry with exactly the cases scanned in the current run. It does not merge with pre-existing registry content.
- **A namelist write that is supposed to happen must not be able to no-op silently.** Every file-path key written into a namelist by a generated build script goes through `_nl_upsert_verified_lines`, which verifies its own result and `exit 1`s if the key is missing, duplicated, or carries the wrong value. Adding a new such key means using that helper, not a fresh `sed`. See "Every namelist file-path key goes through a verified upsert" above.
- **A sandbox tree holds only `sbx_` cases.** See "Sandbox trees".
- **Non-production code builds only into a `sbx_` case, and a `sbx_` case never reaches the registry or long-term storage.** A source overlay or a non-registry `exocam_root`/`exort_root` without the prefix is a generate-time error; `scan.py` skips `sbx_*`; `move-hist` and non-`--purge` `retire` refuse them. See "Sandbox trials and source overlays".
- `exoplanet_mod.F90` is always skipped by `diff.py` (it is patched per-case and is not meaningful to diff).
- **A generated input is opt-in, named in the matrix, and guarded in the script.** casemgr generates `exo_solar_file`/`cice_params`/`ncdata` only when the matrix names `star`/`ic_template`; explicit values always win; the generated script refuses to start without the product (STEP 0). No engine runs inside `generate`, and `prep` never overwrites a product. The engines stay in their home repos (stellar-interpolator, ExoRT, ExoCAM); casemgr only orchestrates.

---

## Known limitations

### Pre-existing registry rows lack run_type (scan.py)
Cases scanned before `run_type` support was added will not have `run_type`, `run_refcase`, `run_refdate`, or `brnch_retain_casename`. `query.py export` defaults `run_type` to `'startup'` for backward compatibility. Re-scan with `scan.py` to populate from live `env_run.xml`.

### Custom RT packages not supported in `create_newcase` builds (build.py)
`generate_shell_script` only supports RT packages via `-usr_src ../ExoRT/3dmodels/*`. Cases with custom RT copied into SourceMods must use clone mode (`create_clone` inherits SourceMods from the source case).

### `n68equiv.haze` registered as `n68equiv` (scan.py)
`scan.py` does not distinguish the `.haze` suffix in `-usr_src` paths. No fix planned — `n68equiv.haze` is expected to merge into `n68equiv` in a future ExoRT update.

### Newcase template: one shared exoplanet_mod.F90 (ExoCAM 2.0)
On ExoCAM `refactor` the FV configs have no `exoplanet_mod.F90` of their own: one shared copy in `cesm1.2.1/SourceMods/src.share/`, plus each config's `configs/<cfg>/exoplanet_values`. `config_exoplanet_template` runs ExoCAM's `install_sourcemods.sh` once per config into a temporary directory and returns the assembled file, and `render_exoplanet_mod` applies the matrix on top as for a 1.x config. An installer error stops generate. A config with its own file (every 1.x config) is read directly, as before. The values are ExoCAM's to set, not the registry's.

### Newcase namelists: shared files plus the config's lines (ExoCAM 2.0)
On ExoCAM `refactor` the namelists are `cesm1.2.1/namelist_files/` plus each config's own lines in `configs/<cfg>/namelist_files/`. STEP 2 of a newcase script runs `install_namelists.sh ${CONFIG_TYPE} ${CASEROOT}/${CASE}` after `install_sourcemods.sh`, because its ozone check reads the case's `exoplanet_mod.F90`; a tree without the script (1.x) still gets `cp namelist_files/*`. The later upserts (ncdata, ozone defaults, `nl_*_params`) delete and append by key, so they work the same on the assembled files. `diff.py` compares a case's namelists with the installers' output for its config (`namelist_reference_dir`), falling back to `configs/<cfg>/namelist_files` if they fail. Mixed's `orb_iyear = 2000` makes `exo_eccen`/`exo_obliq`/`exo_mvelp` inert; `_orbit_ignored_warnings` warns (generate and --verify) when a matrix sets one of them and the case's `user_nl_cpl` (config files via `config_cpl_files`, or the clone source's) has `orb_iyear >= 0`.

### diff.py: the ExoCAM 2.0 layout
`diff.py` takes a case's `exocam_root`/`exort_root` from `package_roots` for its `exort_pkg` (`roots_for_package`), and `find_exocam_counterpart` falls back from `configs/<cfg>/SourceMods` to the shared `cesm1.2.1/SourceMods` tree, so a 2.0 case's shared files compare as `IDENTICAL`/`MODIFIED`, not `CASE ONLY`. It does not read `COMPONENTS`: a shared file of a component the config does not install still counts as found.

### diff.py: non-standard ExoRT package directory paths
`build_exort_fileset` constructs the ExoRT reference as `{exort_root}/3dmodels/src.cam.{exort_pkg}/`. Experimental branches outside this path cause RT detection to silently return `{}` — affected files appear as `CASE ONLY`. Cases with non-standard RT are flagged with `*` in `query.py search` output. Future fix: add `paths.exort_pkg_dirs` map to `config_registry.yaml`.

### Legacy `ic_files` names do not state their real pressure (config_registry.yaml)
From a PS survey: `ic_1bar_L51_ic.nc` is actually 1.12 bar, `ic_1.2bar_L40_ic.nc` is 1.0 bar, `ic_10bar_L51_zmean_ic.nc` is 2 bar. The names are table keys, not measurements — don't infer an IC's pressure from its filename. Products made by `build.py prep` are named from their recipe, so this cannot recur for them.

---

## Deliberately not done — don't implement without the owner

- ~~A non-interactive `--yes` on the batch `[yes/no]` gate.~~ **Resolved 2026-11-20.** Decided 2026-09-25: "a flag the agent can type is a gate the agent can answer," to be revisited only paired with a harness-level permission rule. That rule now exists (hpc-tether `confirm` patterns on `--execute`/`--send-it`), so the prompt was removed outright rather than given a `--yes` bypass: `--execute` is the one gate, and the harness holds the approval. See "Run-control gating".
- **Multi-step workflows as new verbs or a workflow layer.** Sequences of existing verbs (launch, clear-sky on/off, rebuild → continue/restart) are orchestrated by the skills (`exocam-experiment`, `exocam-model-rules`), not by code here. Decided 2026-09-25 for launch; reaffirmed 2026-10-25 for clear-sky. Code earns a place only for what an agent cannot do reliably by calling verbs.
- **SE newcase template paths** (codex review finding 5). SE is never used in practice and is likely to be dropped from future ExoCAM revisions.
- **Verifying the `.r.`/`.i.` files named by reset `rpointer.*`** — see the rpointer section.
- **The `render_exoplanet_mod` trailing-comment whitespace wart** — fixable, but it changes generated-script bytes for every case; do it deliberately, alone, if ever.

## Open items (verified 2026-10-25)

- **Clone matrices silently ignore `nlev`/`cloud_scheme`** — never written to `CAM_CONFIG_OPTS` for a clone. A generate-time warning like the clone-without-`ncdata` one would close it.
- **Stale docs:** `build.py`'s module docstring says "three subcommands" and omits `prep` and `rebuild`; README's `build.py make` examples (around line 169) show a bare `make` as building, but it only lists; `exp_matrices/experiment_matrix.example.yaml` header still describes `exo_build.py` and a staged `exoplanet_mod.F90`.
- **M-dwarf albedos:** raw calculator values (current) vs. CICE template values scaled by the star/sun ratio — owner question, undecided.
- **Per-case machine-readable outcomes** (e.g. `--json`) on the write verbs, so an agent sequencing verbs knows *which* cases failed without parsing text. Exit codes are batch-level.
