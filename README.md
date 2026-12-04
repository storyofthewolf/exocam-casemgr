# exocam-casemgr

Case management tools for [ExoCAM](https://github.com/storyofthewolf/ExoCAM) — an exoplanet climate model based on CESM 1.2.1. These scripts cover the full lifecycle of ExoCAM simulations: translating a YAML experiment matrix into ready-to-run CESM build scripts, scanning existing CASE directories into a queryable YAML registry, and managing disk space across the cases, run, and archive storage areas.

## Requirements

```bash
pip install pyyaml
```

Optional (for solar file `nw` validation in `scan.py`):
```bash
pip install netCDF4
```

Python 3.8+.

## Files

| File | Purpose |
|---|---|
| `build.py` | Build script generator — validation, Fortran patching, shell script writer; owns every compile (`generate`/`prep`/`make`/`patch`/`rebuild`) |
| `utils/inputs_utils.py` | Generated inputs behind `build.py prep` — turns `star` / `ic_template` in a matrix into the solar file, sea-ice albedos and `ncdata`. Never called directly; see "Generated inputs" |
| `scan.py` | CASE directory scanner → YAML registry |
| `utils/parse_utils.py` | Parsing primitives shared by build and inspect (no side effects) |
| `datamgr.py` | Data management — disk usage reporting and case retirement |
| `utils/manage_utils.py` | Shared utility layer for `datamgr.py` and `runmgr.py` — constants, disk helpers, case selection |
| `runmgr.py` | Run and case lifecycle management — check SLURM status, submit/continue/restart run control |
| `query.py` | Registry search and experiment matrix export |
| `tools/diff.py` | SourceMods diff tool — compare case Fortran against ExoCAM reference source |
| `config_registry.yaml` | Machine paths, CESM compset/res per config type, IC file table |
| `exp_matrices/experiment_matrix.example.yaml` | Annotated template for writing experiment matrices |
| `docs/DEVELOPER_NOTES.md` | Internals, per-module notes, and CLI recipes |
| `tests/` | Unit and fixture tests (`python3 -m unittest discover tests`) |

Modules ending in `_utils.py` are internal layers — imported by the tools above, never run directly. Everything else is a command-line tool you invoke.

---

## Workflow

### 1. Configure `config_registry.yaml`

Edit `config_registry.yaml` for your machine — set HPC paths and verify the IC file table matches what you have on disk.

```yaml
paths:
  cesm_scripts: /path/to/cesm1_2_1/scripts
  caseroot:     /path/to/scratch/cases
  rundir:       /path/to/scratch/rundir
  archive:      /path/to/scratch/archive
  long_term:    /path/to/long_term_storage
  exocam_root:  /path/to/ExoCAM
  exort_root:   /path/to/ExoRT
  generated_inputs:       /path/to/generated_inputs        # products of `build.py prep`
  stellar_interpolator: /path/to/stellar-interpolator  # only for star: {teff, ...} cases
```

`ic_templates` (tag → IC file) feeds `ic_template:` in a matrix; see "Prepare generated inputs".

### 2. Write an experiment matrix

Copy the example and edit:

```bash
cp exp_matrices/experiment_matrix.example.yaml exp_matrices/my_runs.yaml
```

The matrix has a `base` section (shared defaults) and a `cases` list. Each case inherits all base values and can override any of them. See `exp_matrices/experiment_matrix.example.yaml` for the full annotated parameter set, organized into these groups:

| Group | Keys |
|---|---|
| CESM config | `config_type`, `exort_pkg`, `cloud_scheme`, `nlev`, `mach`, `stop_option`, `stop_n`, `rest_n`, `resubmit`, `ntasks` |
| HPC batch | `account` (SLURM charge account), `job_name` (short queue label, per-case) |
| Run type | `run_type` (`startup`/`branch`/`hybrid`), `run_refcase`, `run_refdate`, `brnch_retain_casename` |
| Atmospheric composition | `exo_co2bar`, `exo_ch4bar`, `exo_h2bar`, `exo_o2bar`, `exo_c2h6bar`, `exo_nh3bar`, `exo_cobar`, `exo_n2bar_explicit` |
| Stellar forcing | `exo_scon`, `exo_solar_file`; or `star` (`sun` / `{teff, feh, logg}`) to generate the solar file with `build.py prep` |
| Generated inputs | `make_albedos` (default true once `star` is set), `ice_surface` (`blueice`/`mixed`), `ic_template` (registry tag), `ic_dry` — see "Prepare generated inputs" |
| Geophysical | `exo_surface_gravity`, `exo_planet_radius`, `exo_ndays`, `exo_porb`, `exo_sday`, `exo_eccen`, `exo_obliq` |
| Model options | `do_exo_atmconst`, `do_exo_rt`, `do_exo_synchronous`, `do_exo_gw`, `do_exo_simplevolc` |
| Radiation options | `exo_convect_plim`, `exo_rad_step`, `do_exo_rt_clearsky`, `do_exo_rt_spectral`, `do_exo_rt_carma` |
| Ocean/SOM forcing | `som_pop_frc_file` (aqua/mixed configs only) |
| CLM land files | `finidat`, `fsurdat` (land/mixed configs only) |
| CARMA aerosols | `carma_params` dict (if `do_exo_rt_carma: true`) |
| Volcanic forcing | `volc_params` dict (if `do_exo_simplevolc: true`) |

### 3. Prepare generated inputs (`build.py prep`) — only if the matrix asks for them

**Skip this step entirely if your matrix names no `star` and no `ic_template`.** Matrices
written before this feature are unaffected: they name their files directly and
build exactly as they always have.

Three per-case inputs are consequences of physics the matrix already states. Rather
than making them by hand in four separate repos and pasting the filenames in, name the
physics and let `prep` generate them:

| Matrix says | casemgr generates | using |
|---|---|---|
| `star: {teff: 3400, feh: 0.0, logg: 4.5}` | `exo_solar_file` = `btsettl_T3400_g4.5_m0.0_n68.nc` (resolution from `exort_pkg`) | stellar-interpolator → ExoRT's SED binner |
| `star: …` plus `make_albedos: true`, `ice_surface: blueice` | the four `cice_params` albedos, SED-weighted for that star | ExoCAM's `broadband_albedo_calculator` |
| `ic_template: ctrl40` plus `ic_dry: true` | `ncdata` = `ic_ctrl40_2bar_L40_dry_ic.nc` at the case's `pstd` and `nlev` | ExoCAM's `mod_ncdata` |

`star: sun` uses the shipped solar spectrum and generates only the albedos. Explicit
`exo_solar_file` / `cice_params` / `ncdata` in the matrix always win, with a warning.

```bash
python build.py generate my_runs.yaml --verify   # names every generated product; says which are not made yet
python build.py prep my_runs.yaml                # preview: present / MISSING per product
python build.py prep my_runs.yaml --execute      # make the missing ones
python build.py prep my_runs.yaml --case c1 --execute     # or just one case
```

**Run `prep` on Discover**, not locally — it reads the IC templates and stellar grid and
writes multi-MB netCDF files, all of which live there. `generate` stays local and pure:
it only computes the product *names*.

`prep` is idempotent by name. A product that already exists is left alone, so re-running
after adding cases generates only what is new, and two cases sharing a star or a pressure
share one product. Nothing is ever overwritten — delete a product to have it remade.

Products go under `paths.generated_inputs` (`solar/`, `albedo/`, `ic/<config_type>/`), each
with a `<file>.prep.yaml` manifest recording the recipe and the tool versions used.
`scan.py` reads those manifests back, so `query.py export` returns `star` / `ic_template`
rather than a product path — a matrix exported from a finished case re-generates instead of
pinning a file. `ic_templates` in `config_registry.yaml` maps the template tags to IC files.

If you skip this step, nothing silently goes wrong: `generate` writes each script with a
STEP 0 guard that exits before `create_newcase` naming the missing product and the `prep`
command that makes it.

> **Why generation is opt-in.** The albedo calculator's values for the Sun (blue ice
> 0.82/0.25, snow 0.98/0.59) are not the CICE-tuned defaults the config templates ship
> (0.67/0.30, 0.80/0.68). Generating by default would therefore have silently changed every
> existing solar matrix, so albedos are generated only when a matrix names a `star`.

### 4. Generate build scripts

```bash
python build.py generate my_runs.yaml
```

Scripts are written to `build_scripts/` by default. Use `--scripts-dir` to change the output directory:

```bash
python build.py --scripts-dir scripts/ generate my_runs.yaml
```

This validates every case and writes one self-contained script per case:
- `build_scripts/<case>_build.sh` — complete CESM `create_newcase` + `cesm_setup` + build script with the rendered `exoplanet_mod.F90` embedded inline as a heredoc (no staging directory needed)

The build script handles all config-specific file path updates:
- All configs: `user_nl_cam` (ncdata via `sed`; carma/volc/nl_cam params written via append or upsert)
- All configs: `${CASE}.run` SBATCH directives (`--account`, `-J`) patched after `cesm_setup`
- Land/mixed: `user_nl_clm` (finidat, fsurdat)
- Aqua/mixed: `user_docn.streams.txt.som` (pop_frc file path and name)

When a case names `star` or `ic_template`, the script also opens with a **STEP 0 required-inputs block**: one `# generated:` comment per input and an existence guard that exits before `create_newcase`, so a build cannot start on a missing generated product.

**Review the generated scripts before running.** To list available experiment matrices:

```bash
python build.py generate --list
```

To run generated scripts, select them (names, `--prefix`, or `--all`), preview, then add `--execute`. Output streams to `build_scripts/logs/<case>.build.<timestamp>.log` while each script runs, with `<case>.build.log` a symlink to the latest attempt:

```bash
python build.py make                                            # list the scripts; runs nothing
python build.py make --prefix ExoCAM_thai                       # preview: what would run
python build.py make --prefix ExoCAM_thai --execute             # build only — inspect, then submit later
python build.py make --all --execute                            # build every script
python build.py make --prefix ExoCAM_thai --execute --send-it   # build, then submit each passed case via sbatch
```

`make` **builds but does not submit** — review the cases, then launch them with
`runmgr.py submit` (the standalone launch step):

```bash
python runmgr.py submit my_case                       # preview
python runmgr.py submit --prefix ExoCAM_thai          # preview a whole set
python runmgr.py submit my_case --execute             # sbatch the built case as-is
```

`make --send-it` is the power-user shortcut that folds build + submit into one
step. Either way, `submit` makes no `xmlchange` calls — it runs exactly what you
built. Use `runmgr.py continue` / `restart` instead to manage a case that has
already run.

### Exit codes

Every verb exits with one of five codes, so a wrapping script can branch on the outcome without parsing the output:

| code | meaning |
|---|---|
| 0 | every requested case was acted on (or previewed as actionable), nothing wrong |
| 1 | at least one per-case error, or a fatal config/selection error |
| 2 | bad command-line usage |
| 3 | nothing failed, but some requested case was skipped by policy (active job, not built, nothing to do) |
| 4 | reserved: meant a declined `[yes/no]` gate, and no verb prompts since 2026-11 |

Precedence: 1 > 4 > 3 > 0. Preview mode (no `--execute`) reports the same code `--execute` would face. Read-only verbs (`check`, `report`, `xml --query`, `avg --info`) exit 0.

### Changing a compiled-in parameter (`build.py patch`)

`exoplanet_mod.F90` parameters are Fortran `parameter` constants compiled into the
binary — no `xmlchange` or `user_nl` path can reach them, and `generate` would
recreate the case and destroy the run. `build.py patch` is the **only** way to
change one in an already-built case: it rewrites the `parameter ::` line in place
and reruns `<case>.build`.

```bash
python build.py patch --prefix noO3_grp3 --set exo_convect_plim=5.0        # preview
python build.py patch --prefix noO3_grp3 --set exo_convect_plim=5.0 --execute
python build.py patch case_a case_b --set do_exo_rt_clearsky=true --execute
```

`--set VAR=VALUE` is repeatable and accepts any `EXO_PARAMS` member; values are
type-checked against the same table `generate --verify` uses, before anything is
touched. Preview by default; `--execute` acts on the whole set.

Notes:

- **Patching a gas bar warns.** `exo_n2bar` was computed at generate time as
  `target − sum(gases)` and is *not* recomputed, so patching a gas shifts total
  surface pressure by the delta. Harmless at trace (ppm) magnitudes; for a real
  composition change, regenerate instead.
- **`RUNNING`/`RESUBMITTED`/`QUEUED` cases are flagged, not blocked** — recompiling a queued
  case so its next segment picks up the new binary is a supported use. (`patch`
  does not submit.)
- **Experiment matrices are not updated.** A reminder prints; close the drift by
  hand or a future `generate` silently reverts the change.
- Like `rebuild`, `patch` never submits — relaunch with `runmgr.py continue` /
  `restart` as a separate step.

### Recompiling existing cases

After hand-editing source under `SourceMods` across an ensemble, `build.py rebuild`
recompiles every affected case in one pass:

```bash
python build.py rebuild --prefix exovolc_hunga_       # preview
python build.py rebuild --prefix exovolc_hunga_ --execute
python build.py rebuild case_a case_b --execute       # explicit names
```

`rebuild` **compiles and stops** — it never submits, never runs `xmlchange`, and
never touches `rpointer.*`. There is no `--send-it`: how a rebuilt case should
resume is your decision, because resuming where the run left off
(`runmgr.py continue`) is as common as relaunching from the reference point
(`runmgr.py restart`). Relaunch as a separate, explicit step:

```bash
python build.py rebuild --prefix grp3 --execute
python runmgr.py continue --prefix grp3 --execute     # CONTINUE_RUN=TRUE, keep going
#   ...or...
python runmgr.py restart --prefix grp3 --execute      # CONTINUE_RUN=FALSE + rpointer reset
```

`runmgr.py submit` runs whatever the XML already says — on a case whose
`CONTINUE_RUN` is `FALSE` it relaunches from the beginning, so prefer `continue`
when you mean to continue.

`patch` and `rebuild` divide by **scope of the source edit**, not by whether a
compile happens: `patch` automates the edit for `exoplanet_mod.F90` alone (the
parameters that change often enough to warrant a `--set` interface), while
`rebuild` recompiles after you have hand-edited any other file under `SourceMods`.

To run a single build script directly:

```bash
bash build_scripts/my_case_build.sh
```

#### Clone mode

When branching from a completed case, put `clone` in `base` so all cases share the same source:

```yaml
base:
  clone: my_completed_base_case
  stop_option: nyears
  stop_n: 20
  rest_n: 5
  resubmit: 4
  ntasks: 126

cases:
  - name: my_case_2x_co2
    exo_co2bar: 0.0008
  - name: my_case_4x_co2
    exo_co2bar: 0.0016
```

The generated script uses `create_clone`, inheriting SourceMods, namelists, and all CESM configuration from the source case. The `exoplanet_mod.F90` template is taken from the clone source's SourceMods rather than the repo default, so any custom parameter baselines are preserved. Only the parameters explicitly listed in the matrix are patched. `config_type`, `exort_pkg`, and `nlev` are optional — supply them to enable IC file lookup and `CAM_CONFIG_OPTS` update; omit them to inherit everything from the source. A clone's `nlev` rewrites `-nlev` in `CAM_CONFIG_OPTS` (verified in the build script), and `--verify` fails a case whose `ncdata` has a different level count.

#### Generating a clone matrix with query.py

```bash
# Sparse export — only run config in base, stubs in cases (scientific params inherited from clone source)
python query.py export my_base_case -o sweep.yaml \
    --clone --stop-option nyears --stop-n 20 --rest-n 5 \
    --resubmit 4 --ntasks 126 --account s2427
```

Then add per-case entries with only the parameters that differ from the clone source.

### 5. Search the registry and export experiment matrices

```bash
# List all cases
python query.py search

# Filter by exact name, prefix, or metadata
python query.py search ExoCAM_thai_ben1_L51_n68equiv
python query.py search --prefix ExoCAM_thai
python query.py search --config-type cam_land_fv --nlev 51
python query.py search --exort-pkg n68equiv

# Show all parameters for one or more cases (exact names required)
python query.py show ExoCAM_thai_ben1_L51_n68equiv
python query.py show case_a case_b

# Export a full matrix from one or more registry cases
python query.py export case_a case_b -o sweep.yaml \
    --stop-option nyears --stop-n 20 --rest-n 5 --resubmit 4 --ntasks 126 --account s2427

# Export a sparse clone matrix (minimal base, stubs per case)
python query.py export my_base_case -o clone_sweep.yaml \
    --clone --stop-option nyears --stop-n 20 --rest-n 5 \
    --resubmit 4 --ntasks 126 --account s2427
```

`mach` and `resubmit` are read automatically from `config_registry.yaml` if not supplied on the command line. Any required fields left blank are written as empty strings and flagged with a `# FIXME` header at the top of the output file.

For multi-case exports, shared parameters are automatically factored into `base`; only differing values appear per-case.

### 6. Inspect existing cases

```bash
# Bare case name — resolved relative to caseroot in config_registry.yaml (print only)
python scan.py my_case

# Scan all cases in caseroot and write active.yaml
python scan.py --update

# Multiple cases at once, write to active.yaml
python scan.py case1 case2 case3 --update

# Scan all cases in caseroot (pass the full path)
python scan.py /path/to/cases/

# Add new cases to an existing registry (merges with current active.yaml)
python scan.py my_new_case --registry active.yaml --update

# Scan long_term archive entries and write retired.yaml
python scan.py --retired --update
```

A CASE directory is recognized by the presence of `SourceMods/src.share/exoplanet_mod.F90`. The registry captures metadata from multiple sources per case:

| Source | Fields captured |
|---|---|
| `exoplanet_mod.F90` | All gas bars, radiation/run flags, orbital/geophysical params |
| `user_nl_cam` | `ncdata` (+ pressure/level parsed from filename), `carma_params`, `volc_params` |
| `user_nl_clm` | `finidat`, `fsurdat` (land/mixed only) |
| `user_docn.streams.txt.som` | `som_pop_frc_file` (aqua/mixed only) |
| `env_build.xml` | `nlev`, `exort_pkg`, `cloud_scheme` |
| `env_run.xml` | `run_type`, `run_refcase`, `run_refdate`, `brnch_retain_casename` |

The output YAML is organized into named groups:

```yaml
cases:
- meta:
    case_name: my_case
    config_type: cam_aqua_fv
    nlev: 40
    ncdata: /path/to/ic_1bar_L40.nc
  atmosphere:
    exo_co2bar: 0.0004
    exo_n2bar: 0.7901
    exo_pstd_computed_bar: 1.0
    ...
  geophysical:
    exo_ndays: 1.0
    exo_surface_gravity: 9.81
    ...
  model_options:
    do_exo_atmconst: 'true'
    do_exo_rt: 'true'
    exo_rad_step: 3
    ...
  diagnostics:
    warnings:
    - level mismatch: ncdata has L30 but CAM_CONFIG_OPTS has -nlev 40
```

Consistency warnings are generated for pressure mismatches, level mismatches, and solar file / exort package mismatches. When `netCDF4` is installed and the solar file is accessible, the `nw` spectral dimension is read directly from the file for a more reliable check; otherwise the tool falls back to a filename stem check.

### 7. Manage disk space and case lifecycle

#### Report disk usage (datamgr.py)

```bash
# Show disk usage across cases/, rundir/, and archive/ (default when called with no args)
python datamgr.py
python datamgr.py report               # explicit
python datamgr.py report case1 case2   # specific cases only
```

#### Purge and move files (datamgr.py clean)

All destructive subcommands are **non-destructive by default**. `--execute` is required to make any changes. There is no `--all` flag — cases must be selected explicitly, either by name or with a `--prefix` bulk filter (the two are mutually exclusive). `--execute` is the confirmation: it acts on the whole set without asking again, so read the preview first.

```bash
# Preview what each command would do (safe default — nothing is changed)
python datamgr.py clean purge-bld my_case
python datamgr.py clean purge-restarts my_case --keep 1
python datamgr.py clean purge-hist my_case --models atm lnd
python datamgr.py clean purge-hist --prefix exovolc --models all   # bulk: every matching case, all hist components
python datamgr.py clean purge-logs my_case
python datamgr.py clean move-hist my_case --models atm

# Add --execute to actually perform the action (no further prompt)
python datamgr.py clean purge-bld my_case --execute
python datamgr.py clean purge-restarts my_case --keep 1 --execute
python datamgr.py clean move-hist my_case --models atm --execute
```

#### Average history files (datamgr.py)

```bash
python datamgr.py avg my_case --info                   # inspect available files
python datamgr.py avg my_case --last 10 --execute     # average last 10 timesteps
```

#### Subcommand reference

| Subcommand | What it does |
|---|---|
| `datamgr.py report` | Disk usage table: CASEDIR, BLD, RUN, HIST, LOGS, REST, TOTAL per case. Bare invocation scans all cases and clobbers `usage.yaml`. Named-case or `--prefix` invocations print only. `--cached` prints last saved snapshot. `--files` shows file+directory counts instead of sizes (what Discover's 600,000-file nobackup quota charges; `usage.yaml` keeps both). Where `showquota` exists, a closing line gives the quota used, free and hard limit. |
| `datamgr.py avg` | Inspect or compute time-averaged history files using ncra (NCO). |
| `runmgr.py submit` | `sbatch` a built case as-is — no `xmlchange`. The launch step after `build.py make`. Requires `<case>.run` (skips with a message if not built). Hard-blocks RUNNING/RESUBMITTED/QUEUED (a just-submitted case reads `QUEUED`, so it cannot be sbatched twice); every other status proceeds with its label shown. Preview-only without `--execute`. |
| `runmgr.py continue` | Set `CONTINUE_RUN=TRUE`, optionally update `STOP_N` and `RESUBMIT` (default 0), then `sbatch` the run script. Hard-blocks on RUNNING/RESUBMITTED/QUEUED; every other status proceeds with its label shown. Preview-only without `--execute`. |
| `runmgr.py restart` | Set `CONTINUE_RUN=FALSE`, apply `--set VAR=VALUE` `xmlchange` calls, then `sbatch`. Use to fix and rerun from scratch after a completed or failed run. Same gating as `continue`. |
| `datamgr.py clean purge-bld` | Delete `rundir/<case>/bld/`. `bld/` is the case's EXEROOT and holds `cesm.exe`, so a full purge means the case must be rebuilt before it runs again. `--logs-only` (alias `--objects-only`) removes only the `.o`/`.mod` files (~90% of a build's ~1,500 files) and keeps `cesm.exe`, the libraries and the logs: the case still continues without a rebuild. Use it to reclaim file-count quota. `runmgr.py check` reminds you: after its status lines it names each checked case that has written a `cam.h0` file and still holds objects (`sbx_` cases excluded), with this command and the quota line. |
| `datamgr.py clean purge-restarts` | Trim old restart sets in `archive/<case>/rest/`, keeping the N most recent (default: 1). |
| `datamgr.py clean purge-hist` | Delete history NetCDF files from `archive/<case>/<model>/hist/` (all history streams — `.h0.`, `.h1.`, … — for the targeted components). Requires `--keep-years N` or `--models` as a safety guard; `--models all` targets every history component (`rest/` excluded) and satisfies the guard. `--keep-years N` retains the N most recent model years (cutoff shared across all targeted components). |
| `datamgr.py clean purge-logs` | Delete log files from `archive/<case>/<model>/logs/` and `caseroot/<case>/logs/`. Both locations safe to purge after a run. `--no-archive-logs` / `--no-case-logs` skip one side. |
| `datamgr.py clean move-hist` | Move history files to long-term storage, preserving directory structure. Source hist/ is left empty. |
| `datamgr.py retire` | Retire a completed case (three tiers — see below). |

#### Retiring a case with `retire`

`retire` is the end-of-life command for a case. Three tiers of increasing preservation:

| Tier | Invocation | What is written to long-term |
|---|---|---|
| Tombstone | bare (no flags) | `case.yaml` only |
| Preserve artifacts | `--keep-*` flags | `case.yaml` (implicit) + selected files |
| Complete erasure | `--purge` | **Nothing** — no record written |

`--keep-config`, `--keep-years N`, and `--keep-restarts` may be freely combined. `--purge` is mutually exclusive with all three. Avg files (filenames containing `"avg"`) are always moved to long-term unconditionally (except under `--purge`). If long-term storage already holds a record for a case, that case is skipped; `--replace-existing` deletes the existing record first and retires into a clean one.

```bash
# Preview (no --execute — always safe to run first)
python datamgr.py retire my_case --keep-config --keep-years 5 --keep-restarts

# Tier 1: tombstone only (case.yaml written, everything deleted)
python datamgr.py retire my_case --execute

# Tier 2: save config files only
python datamgr.py retire my_case --keep-config --execute

# Tier 2: save config files, 1 year of history, and most recent restart
python datamgr.py retire my_case --keep-config --keep-years 1 --keep-restarts --execute

# Tier 3: complete erasure (prominent warning shown in the preview and again under --execute)
python datamgr.py retire my_case --purge --execute
```

Run any subcommand with `--help` for full options.

---

## Config types

| `config_type` | Dynamics | Ocean/Land |
|---|---|---|
| `cam_aqua_fv` | Finite-volume | Aquaplanet |
| `cam_land_fv` | Finite-volume | Land surface |
| `cam_mixed_fv` | Finite-volume | Mixed ocean+land |
| `cam_aqua_se_ne5` | Spectral-element (ne5) | Aquaplanet |
| `cam_aqua_se_ne16` | Spectral-element (ne16) | Aquaplanet |

## High-pressure atmospheres

For total surface pressure > 1 bar, set `exo_n2bar_explicit` in the case spec. N2 is otherwise computed implicitly as `1 - sum(other gases)`. The `exo_n2bar` Fortran parameter line is patched with the explicit value when `exo_n2bar_explicit` is set; for standard 1-bar cases the expression line is left unchanged and evaluated by the Fortran compiler. Use `nlev` and IC files consistent with your total pressure — the tool validates these against `config_registry.yaml`.

## Fortran expression evaluation

`parse_utils.py` evaluates arithmetic expressions in `exoplanet_mod.F90` parameter lines rather than treating them as opaque strings. Parameters defined as multiplicative factors of Earth values (e.g. `0.91*6.37122e6_R8`) are evaluated to their numeric result. Parameters defined in terms of previously defined parameters (e.g. `1.0 - exo_co2bar - exo_ch4bar`) are resolved by substituting the already-parsed values. This means `scan.py` correctly recovers numeric values for gravity, radius, and N2 bar even from older cases that use expression-style definitions.
