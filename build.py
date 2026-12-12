#!/usr/bin/env python3
"""
ExoCAM case build tool. Three subcommands:

  generate  Read one or more experiment matrix YAMLs (+ each matrix's config
            registry YAML), validate each case (types, required fields, IC
            lookup), and write one self-contained shell build script per case
            (create_newcase or, in clone mode, create_clone + build). The
            rendered exoplanet_mod.F90 is embedded as an inline heredoc — no
            staging directory. Scripts are only written, never executed. When
            several matrices are passed, each is processed in turn under its own
            header and a combined total is reported. --verify checks matrix
            coherency (types, netCDF file existence, scientific-consistency
            warnings) and generates nothing.

  make      Run generated *_build.sh scripts from scripts-dir: explicit NAME
            args, --prefix, or --all (a bare `make` just lists the scripts).
            Preview by default; --execute runs them. Builds but does not
            submit; --send-it also sbatches each case
            (submission otherwise belongs to runmgr.py submit). --no-build
            stops short of <case>.build, leaving the case set up but
            uncompiled so SourceMods can be hand-edited first.

  patch     Edit exoplanet_mod.F90 parameters in place in existing cases and
            rerun <case>.build — the only way to change a compiled-in Fortran
            parameter without recreating the case (generate would destroy the
            run via create_newcase/create_clone). Preview by default;
            --execute acts.

Every acting verb previews by default and acts on --execute without asking
again: the flag is the confirmation (no [yes/no] prompts since 2026-11).

For a newcase the experiment matrix is the sole arbiter of atmospheric
composition: unspecified gases render as 0.0 and silence on ozone injects the
zeroVMR default. Clones preserve their source case's composition. See
CLAUDE.md for the full rules.
"""

import argparse
import datetime
import hashlib
import os
import random
import re
import shlex
import subprocess
import sys

try:
    import yaml
except ImportError:
    sys.exit("pyyaml is required: pip install pyyaml")

sys.path.insert(0, os.path.dirname(__file__))
from utils.parse_utils import compute_pstd_bar
import utils.inputs_utils as inputs_utils
from utils.manage_utils import (submit_case, load_paths, discover_cases,
                          _require_cases, announce_batch, preview_hint,
                          ACTIVE_STATUSES, DEFAULT_CONFIG, SANDBOX_PREFIX,
                          is_sandbox_case, valid_record, record_paths,
                          case_root,
                          Outcome, EXIT_OK, EXIT_FAILED)

# Parameters that map directly to exoplanet_mod.F90 Fortran parameter names
EXO_PARAMS = {
    'exo_co2bar', 'exo_ch4bar', 'exo_c2h6bar', 'exo_nh3bar', 'exo_cobar',
    'exo_h2bar', 'exo_o2bar',
    'exo_surface_gravity', 'exo_planet_radius',
    'exo_ndays', 'exo_porb', 'exo_sday',
    'exo_scon', 'exo_eccen', 'exo_obliq', 'exo_mvelp', 'exo_ve',
    'exo_convect_plim', 'exo_rad_step',
    'exo_albdif', 'exo_albdir',
    'do_exo_synchronous', 'do_exo_rt', 'do_exo_atmconst',
    'do_exo_rt_clearsky', 'do_exo_rt_spectral', 'do_exo_rt_carma',
    'do_exo_gw', 'do_exo_simplevolc', 'do_carma_exort',
    'do_am_fixes', 'do_am_fix_lbl',
    'do_exo_clouds', 'do_exo_haze',
    'do_exo_condense_co2',   # ExoCAM 2.0 co2-condense branch (EXOCAM2_PLAN.md Phase 3b)
    # CLM soil colour 21 albedos (src.clm iniTimeConst.F90), the land configs' bare ground
    'exo_lnd_albvis_dry', 'exo_lnd_albifr_dry', 'exo_lnd_albvis_sat', 'exo_lnd_albifr_sat',
    # specific heat of CO2 gas, J/kg/K (feeds the derived exo_cpdair)
    'cpco2',
    # CO2 ice-cloud microphysics: nuclei per kg of air, nucleation saturation ratio
    'exo_co2_ncloud', 'exo_co2_supersat',
    'Tmax', 'swFluxLimit', 'lwFluxLimit',
}

REQUIRED_FIELDS = ['config_type', 'exort_pkg', 'nlev', 'mach',
                   'stop_option', 'stop_n', 'rest_option', 'rest_n', 'resubmit', 'ntasks']
# Fields required for clone mode (config/compset/mach are inherited from the source case)
REQUIRED_FIELDS_CLONE = ['clone', 'stop_option', 'stop_n', 'rest_option', 'rest_n', 'resubmit', 'ntasks']

SOLAR_FILE_STEMS = {
    'n68equiv':   'n68',
    'n84equiv':   'n84',
    'n28archean': 'n28',
    'n42h2o':     'n42',
    'exort':      'n84',     # ExoRT 2.0 (src.cam.exort): the n84 grid
}

# The ExoRT 2.0 package. It keeps its stellar files in data/stellar/ (the 1.x
# packages: data/solar/), needs an ExoCAM 2.0 exoplanet_mod.F90 (do_exo_clouds,
# do_exo_haze), reads its data from the root compiled into its sys_rootdir.F90,
# and runs one thread per ATM task until ExoRT's OpenMP check is done.
EXORT_V2_PKG = 'exort'

# The two checkout roots a registry `package_roots.<exort_pkg>` entry may
# override (ExoCAM 2.0 pre-release: an `exort` case builds from the refactor
# checkouts of both repos, every other package from main's).
PACKAGE_ROOT_KEYS = ('exocam_root', 'exort_root')

# --- Type verification (build.py generate --verify) -------------------------
# Authoritative type tags for matrix values, checked by --verify. Keys not
# listed here are not type-checked. 'bool' accepts python bool or the strings
# true/false (any case); 'int' accepts ints or integral-valued strings; 'real'
# accepts any numeric (int or float); 'str' must not be numeric/bool.
PARAM_TYPES = {
    # exoplanet_mod reals (gas bars, geophysical, orbital, RT tuning)
    'exo_co2bar': 'real', 'exo_ch4bar': 'real', 'exo_c2h6bar': 'real',
    'exo_nh3bar': 'real', 'exo_cobar': 'real', 'exo_h2bar': 'real',
    'exo_o2bar': 'real', 'exo_n2bar_explicit': 'real',
    'exo_surface_gravity': 'real', 'exo_planet_radius': 'real',
    'exo_ndays': 'real', 'exo_porb': 'real', 'exo_sday': 'real',
    'exo_scon': 'real', 'exo_eccen': 'real', 'exo_obliq': 'real',
    'exo_mvelp': 'real', 'exo_ve': 'real',
    'exo_convect_plim': 'real', 'exo_albdif': 'real', 'exo_albdir': 'real',
    'Tmax': 'real', 'swFluxLimit': 'real', 'lwFluxLimit': 'real',
    # generated inputs (build.py prep) -- `star` is a mapping or 'sun', not type-tagged
    'make_albedos': 'bool', 'ic_dry': 'bool',
    'ice_surface': 'str', 'ic_template': 'str',
    # exoplanet_mod ints
    'exo_rad_step': 'int',
    # exoplanet_mod logicals
    'do_exo_synchronous': 'bool', 'do_exo_rt': 'bool', 'do_exo_atmconst': 'bool',
    'do_exo_rt_clearsky': 'bool', 'do_exo_rt_spectral': 'bool',
    'do_exo_rt_carma': 'bool', 'do_exo_gw': 'bool', 'do_exo_simplevolc': 'bool',
    'do_carma_exort': 'bool',
    'do_am_fixes': 'bool', 'do_am_fix_lbl': 'bool',
    'do_exo_clouds': 'bool', 'do_exo_haze': 'bool',
    'do_exo_condense_co2': 'bool',
    'exo_lnd_albvis_dry': 'real', 'exo_lnd_albifr_dry': 'real',
    'exo_lnd_albvis_sat': 'real', 'exo_lnd_albifr_sat': 'real',
    'cpco2': 'real',
    'exo_co2_ncloud': 'real', 'exo_co2_supersat': 'real',
    # matrix run/control fields
    'nlev': 'int', 'stop_n': 'int', 'rest_n': 'int', 'resubmit': 'int',
    'ntasks': 'int',
    'config_type': 'str', 'exort_pkg': 'str', 'mach': 'str',
    'stop_option': 'str', 'rest_option': 'str', 'clone': 'str',
    'run_type': 'str', 'run_refcase': 'str', 'run_refdate': 'str',
    # sandbox source overlay (overlay_set is a mapping, checked in plan_overlay)
    'source_overlay': 'str',
}


# --- REST_N <= STOP_N guard -------------------------------------------------
# Approximate length in days of each CESM *_OPTION unit, used only to compare
# a restart interval against a run length. The values need not be exact -- they
# only have to order correctly across units (an nmonth is longer than an nday,
# shorter than an nyear), and every real matrix uses matching units anyway,
# where the comparison is exact regardless.
#
# 'nsteps'/'nstep' are deliberately absent: a step is the model timestep, which
# depends on the resolution and is not knowable from the matrix. 'date'/'ifdays0'
# are absent because they are absolute markers, not intervals. A case using any
# of these is skipped by _verify_rest_stop rather than guessed at.
_OPTION_DAYS = {
    'nsecond': 1.0 / 86400.0, 'nseconds': 1.0 / 86400.0,
    'nminute': 1.0 / 1440.0,  'nminutes': 1.0 / 1440.0,
    'nhour':   1.0 / 24.0,    'nhours':   1.0 / 24.0,
    'nday':    1.0,           'ndays':    1.0,
    'nmonth':  30.4375,       'nmonths':  30.4375,
    'nyear':   365.0,         'nyears':   365.0,
}


def _verify_rest_stop(spec):
    """Error when the restart interval exceeds the run length (REST_N > STOP_N).

    A run whose restart interval is longer than the run itself never reaches a
    restart write during the segment. CESM still emits an end-of-run restart,
    but the fileset it leaves behind is incomplete, and a subsequent
    CONTINUE_RUN=TRUE crashes because the model cannot find the full set it
    needs to resume. The failure surfaces only on the *next* submission, long
    after the build, so it is caught here at generate time.

    Units are normalized through _OPTION_DAYS before comparing, so a legitimate
    cross-unit pairing (stop_option=nyears/stop_n=5 with rest_option=nmonths/
    rest_n=12) is not false-failed. When either option is a unit that cannot be
    expressed in days (nsteps -- timestep-dependent; date/ifdays0 -- absolute
    markers), the check is skipped rather than guessed at.

    Returns a list of error strings. Assumes types already passed _type_errors,
    which validate_case runs (and returns early on) before calling this.
    """
    for field in ('stop_option', 'stop_n', 'rest_option', 'rest_n'):
        if spec.get(field) is None:
            return []  # a missing field is already reported as such

    stop_unit = str(spec['stop_option']).strip().lower()
    rest_unit = str(spec['rest_option']).strip().lower()
    if stop_unit not in _OPTION_DAYS or rest_unit not in _OPTION_DAYS:
        return []  # nsteps/date/ifdays0 -- not expressible as a fixed interval

    try:
        stop_n = int(spec['stop_n'])
        rest_n = int(spec['rest_n'])
    except (TypeError, ValueError):
        return []  # a bad type is already reported by the type check

    stop_days = stop_n * _OPTION_DAYS[stop_unit]
    rest_days = rest_n * _OPTION_DAYS[rest_unit]
    if rest_days <= stop_days:
        return []

    if stop_unit == rest_unit:
        detail = (f"rest_n={rest_n} exceeds stop_n={stop_n} "
                  f"(both {stop_unit})")
    else:
        detail = (f"rest_n={rest_n} {rest_unit} (~{rest_days:g} days) exceeds "
                  f"stop_n={stop_n} {stop_unit} (~{stop_days:g} days)")
    return [f"rest/stop: {detail}. The run ends before a restart interval is "
            f"reached, so the restart fileset written is incomplete and a "
            f"later CONTINUE_RUN=TRUE will crash. Set rest_n <= stop_n."]


# No-ozone default for newcase builds. exocam-casemgr takes the experiment
# matrix as the sole arbiter of atmospheric composition, so a newcase inherits
# nothing: unspecified gases are forced to 0.0 (see render_exoplanet_mod), and
# ozone is likewise forced off unless the matrix asks for it. Without this, a
# cam_mixed_fv newcase would silently inherit modern-Earth ozone from the
# shipped namelist_files/user_nl_cam while its O2 was being zeroed -- an
# incoherent atmosphere (ozone is photochemically produced from O2).
#
# The zeroVMR file is a single shared file living under the cam_aqua_fv IC
# directory, used by every config_type. If the ExoCAM initial_files tree is
# ever reorganized, this is the only place that needs to change.
ZERO_OZONE_IC_DIR = 'cam_aqua_fv'
ZERO_OZONE_FILE = 'ozone_1.9x2.5_L26_zeroVMR.nc'


def _zero_ozone_defaults(paths):
    """Return the prescribed_ozone_* keys that turn ozone off for a newcase.

    Only _datapath and _file are defaulted; _cycle_yr, _name and _type ship with
    namelist_files/user_nl_cam and are left alone. The datapath is derived from
    paths.exocam_root rather than hardcoded, so it tracks config_registry.yaml.
    """
    root = paths.get('exocam_root', '$EXOCAM')
    return {
        'prescribed_ozone_datapath': f"{root}/cesm1.2.1/initial_files/{ZERO_OZONE_IC_DIR}",
        'prescribed_ozone_file': ZERO_OZONE_FILE,
    }


# Approximate lower bound on exo_convect_plim (Pa) when ozone is present. With
# a stratospheric inversion, convection must be cut off near the tropopause;
# allowing it higher is a numerical stability hazard. Values above this are
# safe (convection is simply clamped lower), so this is a floor, not an
# equality. Without ozone the parameter is freely tunable.
OZONE_CONVECT_PLIM_FLOOR = 4.0e3


def _check_type(value, type_tag):
    """Return None if value matches type_tag, else a short reason string."""
    if type_tag == 'bool':
        if isinstance(value, bool):
            return None
        if isinstance(value, str) and value.strip().lower() in ('true', 'false'):
            return None
        return f"expected boolean, got {type(value).__name__} {value!r}"
    if type_tag == 'int':
        if isinstance(value, bool):
            return f"expected int, got boolean {value!r}"
        if isinstance(value, int):
            return None
        try:
            f = float(value)
        except (TypeError, ValueError):
            return f"expected int, got {value!r}"
        if f != int(f):
            return f"expected int, got non-integral {value!r}"
        return None
    if type_tag == 'real':
        if isinstance(value, bool):
            return f"expected real, got boolean {value!r}"
        if isinstance(value, (int, float)):
            return None
        try:
            float(value)
        except (TypeError, ValueError):
            return f"expected real, got {value!r}"
        return None
    if type_tag == 'str':
        if isinstance(value, bool):
            return f"expected string, got boolean {value!r}"
        if isinstance(value, (int, float)):
            return f"expected string, got numeric {value!r}"
        return None
    return None


def _type_errors(spec):
    """Type-check every spec value with a PARAM_TYPES entry.

    Returns a list of error strings. Shared by verify_case and validate_case
    so plain `generate` is exactly as strict as `--verify` and `patch --set`:
    an unvalidated value must never reach _fortran_value, whose int branch
    would silently truncate a non-integral (26.5 -> 26) or crash on a
    non-numeric.
    """
    errors = []
    for key, type_tag in PARAM_TYPES.items():
        if key not in spec:
            continue
        reason = _check_type(spec[key], type_tag)
        if reason:
            errors.append(f"type: {key}: {reason}")
    return errors


def _expand_local_path(path):
    """Expand $VARS and ~ in a path. Return (expanded, resolvable) where
    resolvable is False if the result still contains an unexpanded shell var
    (e.g. $EXOCAM not set in the local env) — such paths point at the HPC and
    cannot be existence-checked locally."""
    expanded = os.path.expandvars(os.path.expanduser(path))
    return expanded, '$' not in expanded


# NetCDF file fields and how each resolves to a path, mirroring the build
# blocks. (field, resolver) where resolver(value, spec, paths) -> path str.
def _resolve_ncdata_field(value, spec, paths):
    return resolve_ic_path(value, spec.get('config_type', ''), paths)


def _resolve_clm_field(value, spec, paths):
    if value.startswith('/'):
        return value
    exocam = paths.get('exocam_root', '$EXOCAM')
    return f"{exocam}/cesm1.2.1/initial_files/cam_land_fv/{value}"


def _resolve_verbatim_field(value, spec, paths):
    # exo_solar_file and som_pop_frc_file are used verbatim by the build blocks.
    return value


# (field, resolver, restrict_config_types or None for all)
NCFILE_FIELDS = [
    ('ncdata',          _resolve_ncdata_field,   None),
    ('exo_solar_file',  _resolve_verbatim_field, None),
    ('som_pop_frc_file', _resolve_verbatim_field,
     ('cam_aqua_fv', 'cam_aqua_se_ne5', 'cam_aqua_se_ne16', 'cam_mixed_fv')),
    ('finidat', _resolve_clm_field, ('cam_land_fv', 'cam_mixed_fv')),
    ('fsurdat', _resolve_clm_field, ('cam_land_fv', 'cam_mixed_fv')),
]


def _effective_ozone_file(spec):
    """The prescribed_ozone_file a build will actually end up with, or None.

    Newcase: the matrix value if it sets one, else the zeroVMR no-ozone
    default that generate_shell_script injects — silence is checkable, not
    unknown, and the consistency checks can reason about it.

    Clone: the matrix value if set, else None. generate_clone_script applies
    no ozone default (a clone inherits its source's composition), so a clone
    matrix silent on ozone is genuinely unknown here — the consistency checks
    must skip it rather than assume the zeroVMR default and raise false
    warnings.
    """
    nl_cam = spec.get('nl_cam_params') or {}
    explicit = nl_cam.get('prescribed_ozone_file')
    if explicit:
        return explicit
    if spec.get('clone'):
        return None
    return ZERO_OZONE_FILE


def _verify_o2_ozone(spec):
    """Warn on an O2 / ozone combination that is scientifically contradictory.

    Ozone is photochemically produced from O2, so the two must agree:

      exo_o2bar == 0.0  ->  prescribed_ozone_file must be a zeroVMR file
      exo_o2bar >  0.0  ->  prescribed_ozone_file must NOT be a zeroVMR file

    Keyed on the presence of the substring 'zeroVMR' in the filename, which is
    the canonical marker for a no-ozone run. The stock ozone filename is
    deliberately not matched against -- that tag drifts between input datasets,
    whereas the zeroVMR convention is stable.

    This is a WARNING, not a failure: it flags a combination the user should
    justify, and --verify does not presume to know the science.

    A newcase matrix silent on prescribed_ozone_file gets no ozone, since
    newcase injects the zeroVMR default (_zero_ozone_defaults). Silence is
    therefore checkable, not unknown, and a silent matrix with O2 present
    still warns. Skipped: a matrix silent on exo_o2bar (the gas is zeroed and
    ozone is off — coherent), and a CLONE matrix silent on ozone (the clone
    inherits ozone from its source, so silence is unknown, not zeroVMR).
    """
    if 'exo_o2bar' not in spec:
        return []

    try:
        o2 = float(spec['exo_o2bar'])
    except (TypeError, ValueError):
        return []  # a bad type is already reported by the type check

    ozone_file = _effective_ozone_file(spec)
    if ozone_file is None:
        return []  # clone silent on ozone — inherited from source, unknown here
    is_zero_vmr = 'zeroVMR' in str(ozone_file)

    if o2 == 0.0 and not is_zero_vmr:
        return [f"o2/ozone: exo_o2bar = 0.0 (no O2) but prescribed_ozone_file = "
                f"'{ozone_file}' supplies ozone. Ozone is produced from O2 -- "
                f"expected a zeroVMR file. Verify this is intended."]
    if o2 > 0.0 and is_zero_vmr:
        default_note = '' if 'prescribed_ozone_file' in (spec.get('nl_cam_params') or {}) \
            else ' (the newcase no-ozone default; set prescribed_ozone_file to add ozone)'
        return [f"o2/ozone: exo_o2bar = {o2} (O2 present) but "
                f"prescribed_ozone_file = '{ozone_file}' is a zeroVMR (no ozone) "
                f"file{default_note}. Verify this is intended."]
    return []


def _verify_ozone_convect_plim(spec):
    """Warn when ozone is present but exo_convect_plim sits below its floor.

    With ozone the stratospheric temperature inversion demands that convection
    be cut off around the tropopause; letting it reach higher is a numerical
    stability hazard. 4.e3 Pa is the established approximate floor. Values at or
    above it are fine (convection is merely clamped lower).

    A newcase matrix silent on prescribed_ozone_file gets the zeroVMR default,
    i.e. no ozone, so exo_convect_plim is then freely tunable and nothing is
    warned. A clone matrix silent on ozone inherits it from the source —
    unknown here, so the check is skipped rather than assumed.
    """
    if 'exo_convect_plim' not in spec:
        return []
    ozone_file = _effective_ozone_file(spec)
    if ozone_file is None:
        return []  # clone silent on ozone — inherited from source, unknown here
    if 'zeroVMR' in str(ozone_file):
        return []  # no ozone -> exo_convect_plim is free to be tuned

    try:
        plim = float(spec['exo_convect_plim'])
    except (TypeError, ValueError):
        return []

    if plim < OZONE_CONVECT_PLIM_FLOOR:
        return [f"ozone/plim: prescribed_ozone_file supplies ozone but "
                f"exo_convect_plim = {plim} is below the ~{OZONE_CONVECT_PLIM_FLOOR:g} Pa "
                f"floor; convection reaching the stratosphere is a numerical "
                f"stability hazard."]
    return []


# Non-condensable gases that absorb in the thermal IR (H2 through CIA). O2 is
# left out: an N2-O2 atmosphere with nothing else is still radiatively bare.
ABSORBER_GAS_PARAMS = (
    'exo_co2bar', 'exo_ch4bar', 'exo_c2h6bar', 'exo_nh3bar', 'exo_cobar',
    'exo_h2bar',
)


def _verify_no_absorber(spec):
    """Warn when a newcase has no non-condensable absorbing gas.

    The matrix is the sole arbiter of composition (render_exoplanet_mod zeroes
    every gas the matrix does not name), so a matrix silent on gases builds an
    N2 atmosphere with only water vapour for a greenhouse -- not the configs'
    shipped 400 ppm CO2 / 1.7 ppm CH4. That may be intended; it is also an easy
    way to get a much colder planet than expected, or to put the radiation
    into a regime it was never run in. Clones are skipped: they inherit
    unspecified gases from the source.
    """
    if spec.get('clone'):
        return []
    for key in ABSORBER_GAS_PARAMS:
        try:
            if float(spec.get(key, 0.0)) > 0.0:
                return []
        except (TypeError, ValueError):
            return []  # a bad type is already reported by the type check
    return ["composition: no CO2, CH4, C2H6, NH3, CO or H2 -- the atmosphere is "
            "N2 (+ any O2) with only H2O as a greenhouse gas. The config "
            "templates' 400 ppm CO2 / 1.7 ppm CH4 are not inherited; set "
            "exo_co2bar/exo_ch4bar in the matrix if you want them. Verify this "
            "is intended."]


def verify_case(spec, registry, paths):
    """Coherency check for a single resolved case spec.

    Checks (no geophysical/scientific validation):
      1. Type tags: every matrix value with a PARAM_TYPES entry matches its type.
      2. NetCDF existence: every nc-file field resolves to an existing file.
         --verify is intended to run on the HPC, where every input file should
         live, so a var-free path whose file (or directory) is absent is a hard
         FAILURE. Only paths that still contain an unexpanded $VAR (env var not
         set) are SKIPPED — those genuinely can't be checked.
      3. Consistency warnings: O2 vs ozone, ozone vs exo_convect_plim, and a
         newcase with no absorbing gas at all. These are questions, not
         verdicts — they never fail a case.

    Returns (errors, warnings, notes): all lists of strings. errors are hard
    failures; warnings flag combinations to justify; notes are informational
    (skipped/unresolvable file checks).
    """
    errors = []
    warnings = []
    notes = []

    # 1. Type checks
    errors.extend(_type_errors(spec))

    # 2. NetCDF file existence
    config_type = spec.get('config_type', '')
    product_paths = {it.path for it in (spec.get('_inputs') or [])}
    for field, resolver, restrict in NCFILE_FIELDS:
        if field not in spec or not spec[field]:
            continue
        if restrict is not None and config_type not in restrict:
            # field present but irrelevant for this config — note it, don't check
            notes.append(
                f"nc: {field} present but config_type={config_type or '?'} "
                f"does not use it (ignored at build time)")
            continue
        raw = resolver(str(spec[field]), spec, paths)
        local, resolvable = _expand_local_path(raw)
        if not resolvable:
            notes.append(f"nc: {field}: SKIPPED (unresolved path, runs on HPC): {raw}")
            continue
        # --verify is intended to run on the HPC, where every input file should be
        # present. A var-free path whose file isn't there is a broken path that
        # needs fixing — a hard failure, whether the parent dir is missing or the
        # file alone is. (A missing parent dir is the more common symptom of a
        # mistyped/transposed path.)
        if not os.path.isfile(local):
            if raw in product_paths:
                # A planned input product that prep has not made yet is an
                # un-prepped state, not a matrix error: the name is right,
                # the file is simply not built. Say so and point at prep.
                warnings.append(f"nc: {field}: generated input not yet made "
                                f"(run build.py prep on the HPC): {local}")
                continue
            parent = os.path.dirname(local)
            if parent and not os.path.isdir(parent):
                errors.append(f"nc: {field}: directory not found: {local}")
            else:
                errors.append(f"nc: {field}: file not found: {local}")

    # 2b. Newcase inputs the matrix does not name: the IC from the ic_files
    # table, and a config's domain file (cesm_config.<type>.xmlchange). The
    # loop above only sees matrix fields, so a bad table entry -- cam_mixed_fv
    # looking for its IC in the wrong folder until 2026-11-20 -- passed.
    if not spec.get('clone'):
        derived = []
        if not spec.get('ncdata'):
            try:
                ic_file, _ = find_ic_file(spec, registry)
                derived.append(('ncdata (ic_files table)',
                                resolve_ic_path(ic_file, config_type, paths)))
            except (ValueError, KeyError, TypeError):
                pass  # validate_case reports a missing table entry
        xml = (registry.get('cesm_config', {}).get(config_type, {})
               .get('xmlchange') or {})
        for key, fname in xml.items():
            if key.endswith('_DOMAIN_FILE') and key[:-4] + 'PATH' in xml:
                ddir = str(xml[key[:-4] + 'PATH']).replace(
                    '${EXOCAM}', paths.get('exocam_root', '$EXOCAM'))
                derived.append((key, f"{ddir}/{fname}"))
        for label, raw in derived:
            local, resolvable = _expand_local_path(raw)
            if not resolvable:
                notes.append(f"nc: {label}: SKIPPED (unresolved path, runs on HPC): {raw}")
            elif not os.path.isfile(local):
                errors.append(f"nc: {label}: file not found: {local}")

    # 3. Scientific consistency warnings (never fail the case)
    nl_cam = spec.get('nl_cam_params') or {}
    if (not spec.get('clone')
            and 'prescribed_ozone_datapath' in nl_cam
            and 'prescribed_ozone_file' not in nl_cam):
        warnings.append(
            "ozone: prescribed_ozone_datapath set without "
            "prescribed_ozone_file — the pair is owned as a unit; generate "
            "will force the zeroVMR no-ozone default for both")
    warnings.extend(_verify_o2_ozone(spec))
    warnings.extend(_verify_ozone_convect_plim(spec))
    warnings.extend(_verify_no_absorber(spec))

    return errors, warnings, notes


# Fortran parameter line pattern for replacement
_RE_PARAM_LINE = re.compile(
    r'^(\s+(?:real\(r8\)|integer|logical)[^:]*parameter\s*::\s*)(\w+)(\s*=\s*)([^!\n]+)(.*)',
    re.IGNORECASE
)


def load_yaml(path):
    with open(path) as f:
        return yaml.safe_load(f)


# Namelist param-group dicts stored under a single matrix key. These merge
# one level deep in resolve_case rather than replacing wholesale.
NL_GROUP_KEYS = ('carma_params', 'volc_params', 'nl_cam_params', 'cice_params')
# Other mapping-valued keys with the same one-level merge: a base block can
# set an overlay switch shared by every case and a case can set its own.
MERGED_GROUP_KEYS = NL_GROUP_KEYS + ('overlay_set',)


def resolve_case(base, overrides):
    """Merge a per-case matrix entry over the base block.

    Scalar keys: the per-case value replaces the base value.

    Param-group dicts (MERGED_GROUP_KEYS): merge one level deep — a
    per-case block overrides only the inner keys it names and inherits the
    rest of the base block. Base-specified keys are never silently dropped
    (a case naming just `nhtfrq` must not shed the base's ozone keys and
    silently flip to the zero-ozone newcase default). To remove an inherited
    inner key for one case, set it to an explicit `null` in the per-case
    block — null-valued inner keys are deleted after the merge. A bare
    `nl_cam_params:` stub (the whole group null, e.g. every inner key
    commented out) inherits the base group unchanged — deletion is per
    inner key only, never wholesale.
    """
    spec = dict(base)
    spec.update(overrides)
    for group in MERGED_GROUP_KEYS:
        base_grp = base.get(group)
        over_grp = overrides.get(group)
        if isinstance(base_grp, dict) and isinstance(over_grp, dict):
            spec[group] = {**base_grp, **over_grp}
        elif isinstance(base_grp, dict) and over_grp is None:
            # Group absent from the per-case block, or present as a bare
            # null stub: inherit the base group. Without this, the stub's
            # None (stamped by spec.update above) would silently shed the
            # base keys — the exact zero-ozone flip the merge prevents.
            spec[group] = dict(base_grp)
        if spec.get(group) is None and group in spec:
            # Bare null stub with no base group: drop the key entirely so
            # None never reaches the namelist rendering or the registry.
            del spec[group]
            continue
        if isinstance(spec.get(group), dict):
            # Drop explicit nulls (the deletion marker) so they neither
            # reach the namelist upsert nor linger in the resolved spec.
            spec[group] = {k: v for k, v in spec[group].items()
                           if v is not None}
    return spec


# CAM's advected-constituent count (pcnst) is fixed at configure time: CAM4
# with RK clouds advects Q, CLDLIQ, CLDICE (3); MG adds NUMLIQ, NUMICE (5).
# CO2 condensation (do_exo_condense_co2, ExoCAM co2-condense branch) adds the
# CLDICE_CO2 tracer, so the case needs one more slot. Set it with -nadv (the
# total), not -nadv_tt: build-namelist turns the test-tracer package on for
# any -nadv_tt.
STOCK_NADV = {'rk': 3, 'mg': 5}


def _co2_condense_nadv_opt(spec):
    """'-nadv N' for a CO2-condensing case, else ''."""
    if str(spec.get('do_exo_condense_co2', 'false')).lower() != 'true':
        return ''
    scheme = spec.get('cloud_scheme', 'rk')
    if scheme not in STOCK_NADV:
        raise SystemExit(f"do_exo_condense_co2: no advected-tracer count known for "
                         f"cloud_scheme '{scheme}'")
    return f"-nadv {STOCK_NADV[scheme] + 1}"


# CPP macros for CAM's configure (-cppdefs), e.g. ExoRT 2.0's optional physics
# (src.cam.exort/exo_radiation_cam_intr.F90: EXORT_CO2CLD, EXORT_CARMA,
# EXORT_SRF_EMISS). A CO2-condensing case on src.cam.exort gets EXORT_CO2CLD
# (the CO2 ice cloud radiative effect) unless co2_cloud_rt is false; `cppdefs`
# (a name or a list of names) adds others. cam.buildnml.csh passes
# CAM_CONFIG_OPTS to configure unquoted, so -cppdefs can carry one macro only:
# '-DA -DB' would split into two words.
def _cppdefs_opt(spec):
    """'-cppdefs -DNAME' for the case, else ''."""
    extra = spec.get('cppdefs') or []
    names = [extra] if isinstance(extra, str) else list(extra)
    names = [str(n).strip() for n in names]
    names = [n[2:] if n.startswith('-D') else n for n in names]
    if (str(spec.get('do_exo_condense_co2', 'false')).lower() == 'true'
            and spec.get('exort_pkg') == 'exort'
            and str(spec.get('co2_cloud_rt', 'true')).lower() == 'true'
            and 'EXORT_CO2CLD' not in names):
        names.append('EXORT_CO2CLD')
    if len(names) > 1:
        raise SystemExit(f"cppdefs: CAM_CONFIG_OPTS can pass one CPP macro, got {names} "
                         f"(cam.buildnml.csh splits the -cppdefs string on spaces)")
    return f"-cppdefs -D{names[0]}" if names else ''


def compute_n2bar(spec):
    """Return explicit n2bar if set, else 1 - sum(others) for <=1 bar atmospheres."""
    if 'exo_n2bar_explicit' in spec:
        return float(spec['exo_n2bar_explicit'])
    gas_others = ['exo_co2bar', 'exo_ch4bar', 'exo_c2h6bar', 'exo_o2bar',
                  'exo_h2bar', 'exo_nh3bar', 'exo_cobar']
    others = sum(float(spec.get(k, 0.0)) for k in gas_others)
    if others <= 1.0:
        return 1.0 - others
    return None


def compute_pstd_from_spec(spec):
    """Compute total pressure in bar from spec dict."""
    gas_keys = ['exo_co2bar', 'exo_ch4bar', 'exo_c2h6bar', 'exo_o2bar',
                'exo_h2bar', 'exo_nh3bar', 'exo_cobar']
    others = sum(float(spec.get(k, 0.0)) for k in gas_keys)
    if 'exo_n2bar_explicit' in spec:
        return others + float(spec['exo_n2bar_explicit'])
    if others <= 1.0:
        return 1.0
    return others


def bar_to_pressure_str(bar_val):
    """Convert 1.0 -> '1bar', 0.1 -> '0.1bar', 10.0 -> '10bar'."""
    # round to 6 significant figures to avoid float noise, then strip trailing zeros
    s = f"{round(bar_val, 6):g}"
    return s + 'bar'


def resolve_ic_path(ic_file, config_type, paths):
    """
    Resolve an IC file reference to a full ncdata path.

    - absolute, or starting with a `$VAR` or `~`: used verbatim.
    - relative with a directory component (`cam_aqua_fv/control_L51.cam.i.nc`):
      under `{exocam_root}/cesm1.2.1/initial_files/`, the same convention as
      `ic_templates`. This is how one config borrows another's IC — cam_mixed_fv
      uses the aqua atmosphere ICs, which live only in initial_files/cam_aqua_fv/.
    - a bare filename: under `initial_files/<config_type>/`.

    Before 2026-11-20 any path with a '/' was used verbatim, so a relative
    `<config>/<file>` entry reached the namelist as a relative path; and the
    cam_mixed_fv table entry, a bare filename, was looked for in
    initial_files/cam_mixed_fv/, where it does not exist.
    """
    if ic_file.startswith(('/', '$', '~')):
        return ic_file
    base = f"{paths.get('exocam_root', '$EXOCAM')}/cesm1.2.1/initial_files"
    if '/' in ic_file:
        return f"{base}/{ic_file}"
    return f"{base}/{config_type}/{ic_file}"


def find_ic_file(spec, registry):
    """
    Look up IC filename in registry.ic_files[config_type][pressure_str][nlev].
    Returns (ic_filename, pressure_str) or raises ValueError.
    """
    if 'ncdata' in spec:
        return spec['ncdata'], None

    config_type = spec['config_type']
    nlev = int(spec['nlev'])
    pstd = compute_pstd_from_spec(spec)
    pressure_str = bar_to_pressure_str(pstd)

    ic_table = registry.get('ic_files', {}).get(config_type, {})
    if pressure_str not in ic_table:
        raise ValueError(
            f"No IC file entry for {config_type} / {pressure_str} in config_registry.yaml. "
            f"Add it or use ncdata."
        )
    level_table = ic_table[pressure_str]
    if nlev not in level_table:
        available = list(level_table.keys())
        raise ValueError(
            f"No IC file for {config_type} / {pressure_str} / L{nlev}. "
            f"Available levels: {available}. Use nlev from that list or add an entry."
        )
    return level_table[nlev], pressure_str


def validate_case(spec, registry):
    """Return list of error strings. Empty list = valid."""
    # Type tags first, and alone: the checks below (and rendering after them)
    # coerce values to float, so a mistyped param must fail here with a clean
    # message rather than crash the coercion or silently truncate in
    # _fortran_value's int branch. Under --verify this never fires —
    # verify_case runs the same check and only calls validate_case when it
    # passes.
    errors = _type_errors(spec)
    if errors:
        return errors

    if spec.get('clone'):
        for field in REQUIRED_FIELDS_CLONE:
            if field not in spec:
                errors.append(f"missing required field: {field}")
        # No IC table lookup for clones. The build script only touches ncdata
        # when the matrix sets it explicitly (find_ic_file then returns the
        # value verbatim, which cannot fail), and a table lookup keyed on
        # matrix-only gases is wrong by construction: the clone inherits its
        # unspecified gases from the source case, so the pressure computed
        # here (and hence the ic_files key) does not reflect the real
        # atmosphere. It used to hard-fail coherent clone gas sweeps whose
        # partial sum had no table entry.
    else:
        for field in REQUIRED_FIELDS:
            if field not in spec:
                errors.append(f"missing required field: {field}")

        # IC file lookup
        try:
            find_ic_file(spec, registry)
        except ValueError as e:
            errors.append(str(e))

    # restart interval must not outrun the segment length (applies to both
    # newcase and clone — the xmlchange block below is identical for each)
    errors.extend(_verify_rest_stop(spec))

    # A namelist key that has its own dedicated, verified build block must not
    # also be set through nl_cam_params: the group upsert runs after the
    # dedicated block and would silently win, defeating the verify guard.
    # ncdata is a top-level matrix key; say so rather than letting one path
    # quietly override the other.
    nl_cam = spec.get('nl_cam_params') or {}
    if 'ncdata' in nl_cam:
        errors.append(
            "ncdata must not be set inside nl_cam_params — use the top-level "
            "'ncdata:' key, which is resolved against the IC table and written "
            "with a verified upsert."
        )
    if (spec.get('run_type') == 'hybrid' and spec.get('finidat')
            and spec.get('config_type') in ('cam_land_fv', 'cam_mixed_fv')):
        errors.append(
            "finidat cannot be set for a hybrid run: CLM starts from "
            f"{spec.get('run_refcase', 'RUN_REFCASE')}'s own clm2.r restart "
            "(CESM passes it as -clm_startfile, and CLM refuses both). Drop the "
            "finidat key."
        )
    for k in ('finidat', 'fsurdat'):
        if k not in nl_cam:
            continue
        errors.append(
            f"{k} belongs in user_nl_clm and must not be set inside "
            f"nl_cam_params — use the top-level '{k}:' key."
        )

    # solar file / exort package consistency
    solar = spec.get('exo_solar_file', '')
    exort_pkg = spec.get('exort_pkg', '')
    if solar and exort_pkg and exort_pkg in SOLAR_FILE_STEMS:
        stem = SOLAR_FILE_STEMS[exort_pkg]
        if stem not in os.path.basename(solar):
            errors.append(
                f"solar file '{os.path.basename(solar)}' doesn't match "
                f"exort_pkg='{exort_pkg}' (expected stem '{stem}')"
            )

    # exort_pkg asterisk: custom RT copied into SourceMods — create_newcase cannot replicate.
    # Clone mode is exempt: RT source is inherited from the clone source, not via -usr_src.
    if spec.get('exort_pkg', '').endswith('*') and not spec.get('clone'):
        pkg = spec['exort_pkg']
        errors.append(
            f"exort_pkg='{pkg}': the '*' suffix indicates custom RT source copied into "
            f"SourceMods of the originating case. create_newcase cannot replicate this. "
            f"Use clone mode (add 'clone: <source_case>' to base) or manually strip '*' "
            f"and copy RT files into SourceMods after case creation."
        )

    # branch/hybrid: run_refcase and run_refdate required
    if spec.get('run_type') in ('branch', 'hybrid'):
        for field in ('run_refcase', 'run_refdate'):
            if not spec.get(field):
                errors.append(f"missing required field for run_type={spec['run_type']}: {field}")

    # synchronous rotation consistency
    if str(spec.get('do_exo_synchronous', 'false')).lower() == 'true':
        sday = spec.get('exo_sday')
        ndays = spec.get('exo_ndays')
        if sday is not None and ndays is not None:
            expected = 86400.0 * float(ndays)
            if abs(float(sday) - expected) / expected > 0.01:
                errors.append(
                    f"synchronous rotation: exo_sday={sday} but 86400*exo_ndays={expected:.0f}. "
                    f"Set exo_sday = 86400 * exo_ndays for synchronous mode."
                )

    errors.extend(_sandbox_errors(spec, registry))

    return errors


def _sandbox_errors(spec, registry):
    """Non-production code may only build into a sandbox trial case.

    A source overlay, or a matrix `paths:` block pointing exocam_root /
    exort_root anywhere but the registry's production checkouts, compiles code
    that is not the released model. Such a case must carry the sbx_ name
    marker, so scan.py never registers it, datamgr.py never moves it to
    long-term storage, and no production --prefix can select it.
    """
    name = spec.get('name', '')
    if is_sandbox_case(name):
        return []
    reasons = []
    for key in ('source_overlay', 'overlay_set'):
        if spec.get(key) is not None:
            reasons.append(f"'{key}' is set")
    override = spec.get('_paths_override') or {}
    # Production means the registry's checkout for this case's RT package.
    prod = package_roots(registry, spec.get('exort_pkg'))
    for key in PACKAGE_ROOT_KEYS:
        val = override.get(key)
        if val and os.path.normpath(str(val)) != os.path.normpath(str(prod.get(key) or '')):
            reasons.append(f"paths.{key} is {val}, not the registry's {prod.get(key)}")
    if not reasons:
        return []
    return [f"case '{name}' builds non-production code ({'; '.join(reasons)}) "
            f"— name it {SANDBOX_PREFIX}<record>_<tag> so it stays a sandbox trial"]


def package_roots(registry, exort_pkg):
    """The production exocam_root / exort_root for a case on `exort_pkg`.

    A registry `package_roots.<pkg>` entry overrides paths.exocam_root /
    exort_root for that RT package; any other package gets paths' own. Before
    ExoCAM 2.0 is released this is how an `exort` case reaches the refactor
    checkouts while every n68equiv case stays on main's (owner decision
    2026-11-23). Delete the entry at the release, when main becomes 2.0.
    """
    paths = registry.get('paths', {}) or {}
    roots = {k: paths.get(k) for k in PACKAGE_ROOT_KEYS}
    pkg = str(exort_pkg or '').rstrip('*')
    entry = (registry.get('package_roots') or {}).get(pkg) or {}
    roots.update({k: entry[k] for k in PACKAGE_ROOT_KEYS if entry.get(k)})
    return roots


def case_paths_override(registry, spec, matrix_override):
    """The paths override one case builds with: its RT package's roots (only
    when the registry has a `package_roots` entry for it), then the matrix's
    `paths:` block on top. A case with no entry gets the matrix block as is,
    so 1.x cases resolve exactly as they always have."""
    pkg = str(spec.get('exort_pkg') or '').rstrip('*')
    entry = (registry.get('package_roots') or {}).get(pkg) or {}
    merged = {k: entry[k] for k in PACKAGE_ROOT_KEYS if entry.get(k)}
    merged.update(matrix_override or {})
    return merged


def _exort_v2_errors(spec, template_path):
    """An `exort` (ExoRT 2.0) newcase needs an ExoCAM 2.0 exoplanet_mod.F90:
    ExoRT 2.0 reads do_exo_clouds / do_exo_haze from it, and a 1.x file has
    neither, so the build would fail on the missing names after an hour in the
    queue. Checked wherever the template is readable."""
    if str(spec.get('exort_pkg') or '') != EXORT_V2_PKG or spec.get('clone'):
        return []
    if not template_path or not os.path.isfile(template_path):
        return []
    with open(template_path) as f:
        text = f.read()
    missing = [p for p in ('do_exo_clouds', 'do_exo_haze')
               if not re.search(rf'^\s*logical\b.*::\s*{p}\b', text, re.M | re.I)]
    if not missing:
        return []
    return [f"exort_pkg='{EXORT_V2_PKG}' needs an ExoCAM 2.0 config, but {template_path} "
            f"declares no {', '.join(missing)}: point exocam_root at the refactor "
            f"checkout (registry package_roots.{EXORT_V2_PKG})"]


def _fortran_value(name, value):
    """Format a Python value as a Fortran parameter RHS."""
    if isinstance(value, bool) or str(value).lower() in ('true', 'false'):
        v = str(value).lower()
        return f'.{v}.'
    if PARAM_TYPES.get(name) == 'int':
        # Integer parameters render as bare integers — a decimal or _r8
        # suffix contradicts the declared Fortran type. Keyed on PARAM_TYPES
        # rather than the value's Python type so string values arriving from
        # `patch --set exo_rad_step=4` take this branch too.
        return str(int(float(value)))
    try:
        f = float(value)
        # use scientific notation for very small/large values
        if abs(f) != 0 and (abs(f) < 1e-3 or abs(f) >= 1e8):
            s = f"{f:.10e}"
        else:
            # ensure there's always a decimal point so Fortran parses as real.
            # 12 sig figs preserves full input precision (matters for exo_n2bar,
            # the pressure-balancing fill gas) without float noise.
            s = f"{f:.12g}"
            if '.' not in s and 'e' not in s:
                s += '.0'
        return f"{s}_r8"
    except (ValueError, TypeError):
        return str(value)


# Radiatively-active gas bar params (excludes N2, which is the filling gas).
GAS_BAR_PARAMS = (
    'exo_co2bar', 'exo_ch4bar', 'exo_c2h6bar', 'exo_nh3bar', 'exo_cobar',
    'exo_h2bar', 'exo_o2bar',
)


# The orbit: with orb_iyear >= 0 (user_nl_cpl) CESM computes Earth's orbit for
# that year (Berger 1978) and shr_orb_mod ignores these three exoplanet_mod
# parameters; only orb_iyear < 0 reads them. cam_mixed_fv ships 2000.
ORBIT_EXO_PARAMS = ('exo_eccen', 'exo_obliq', 'exo_mvelp')


def config_cpl_files(exocam_root, config):
    """user_nl_cpl files a newcase of `config` receives, in install order:
    the shared one (ExoCAM 2.0 layout), then the config's own. Missing files
    are left out."""
    cesm = os.path.join(exocam_root, 'cesm1.2.1')
    cands = [os.path.join(cesm, 'namelist_files', 'user_nl_cpl'),
             os.path.join(cesm, 'configs', config, 'namelist_files', 'user_nl_cpl')]
    return [p for p in cands if os.path.isfile(p)]


def _orb_iyear(cpl_files):
    """The live orb_iyear set by these user_nl_cpl files (last wins), or None."""
    value = None
    for path in cpl_files:
        with open(path) as f:
            for line in f:
                m = re.match(r"\s*orb_iyear\s*=\s*(-?\d+)", line, re.I)
                if m:
                    value = int(m.group(1))
    return value


def _orbit_ignored_warnings(spec, cpl_files):
    """Warn when the matrix sets an orbit parameter that the case's
    orb_iyear >= 0 makes inert (e.g. exo_obliq on cam_mixed_fv)."""
    named = [k for k in ORBIT_EXO_PARAMS if k in spec]
    if not named:
        return []
    year = _orb_iyear(cpl_files)
    if year is None or year < 0:
        return []
    return [f"orbit: {', '.join(named)} has no effect: user_nl_cpl sets orb_iyear = "
            f"{year}, so CESM uses Earth's orbit for that year and ignores "
            f"{'/'.join(ORBIT_EXO_PARAMS)}. Set orb_iyear = -1 in user_nl_cpl to use them."]


_ASSEMBLED_TEMPLATES = {}


def config_exoplanet_template(configs_dir, config):
    """Path of the exoplanet_mod.F90 a newcase of `config` starts from.

    A config with its own SourceMods/src.share/exoplanet_mod.F90 (every 1.x
    config, cam_aqua_se, circumbinary): that file. ExoCAM 2.0 layout (a
    COMPONENTS file and no exoplanet_mod of its own): one shared file plus the
    config's exoplanet_values, put together by ExoCAM's install_sourcemods.sh,
    which is run once per config into a temporary directory so a casemgr case
    starts from exactly what a manual install gets. render_exoplanet_mod then
    applies the matrix on top, as for a 1.x config.

    Returns the path; an installer failure raises SystemExit with its message.
    A path that does not exist is returned unchanged for the caller to report.
    """
    own = os.path.join(configs_dir, config, 'SourceMods', 'src.share', 'exoplanet_mod.F90')
    exocam_cesm = os.path.dirname(os.path.normpath(configs_dir))
    installer = os.path.join(exocam_cesm, 'install_sourcemods.sh')
    shared = os.path.join(exocam_cesm, 'SourceMods', 'src.share', 'exoplanet_mod.F90')
    if (os.path.exists(own)
            or not os.path.isfile(os.path.join(configs_dir, config, 'COMPONENTS'))
            or not (os.path.isfile(installer) and os.path.isfile(shared))):
        return own
    key = (os.path.realpath(installer), config)
    if key not in _ASSEMBLED_TEMPLATES:
        import atexit
        import shutil
        import tempfile
        tmp = tempfile.mkdtemp(prefix=f'exoplanet_mod.{config}.')
        atexit.register(shutil.rmtree, tmp, True)
        r = subprocess.run(['sh', installer, config, tmp],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"ERROR: {installer} {config} failed:\n"
                             f"{(r.stderr or r.stdout).strip()}")
        _ASSEMBLED_TEMPLATES[key] = os.path.join(tmp, 'src.share', 'exoplanet_mod.F90')
    return _ASSEMBLED_TEMPLATES[key]


def render_exoplanet_mod(template_path, spec, is_clone=False):
    """
    Read exoplanet_mod.F90 template, substitute values from spec.
    Returns modified file content as string.
    Only touches active (uncommented) parameter lines for params in EXO_PARAMS.
    The derived constants block is passed through unchanged.

    Newcase (is_clone=False): start from a clean slate — every radiatively-active
    gas not named in the matrix is forced to 0.0 (the template's modern-Earth
    defaults, e.g. exo_o2bar=0.2095, must not leak in), and N2 is always emitted
    as an explicit numeric fill = target_pressure - sum(specified gases).

    Clone (is_clone=True): preserve the source case's composition — only the gas
    params named in the matrix are substituted; unspecified gases and N2 keep
    whatever the clone-source template has.
    """
    substitutions = {}
    for k, v in spec.items():
        if k in EXO_PARAMS:
            substitutions[k] = v

    if is_clone:
        # Only patch exo_n2bar when explicitly set (high-pressure atmospheres).
        # For <=1 bar cases the Fortran expression line is correct as-is.
        n2bar = compute_n2bar(spec)
        if 'exo_n2bar_explicit' in spec and n2bar is not None:
            substitutions['exo_n2bar'] = n2bar
    else:
        # Clean slate: zero every unspecified gas, then fill with explicit N2.
        for gas in GAS_BAR_PARAMS:
            substitutions.setdefault(gas, 0.0)
        if 'exo_n2bar_explicit' in spec:
            substitutions['exo_n2bar'] = float(spec['exo_n2bar_explicit'])
        else:
            target = compute_pstd_from_spec(spec)
            specified = sum(float(spec.get(g, 0.0)) for g in GAS_BAR_PARAMS)
            substitutions['exo_n2bar'] = target - specified

    lines_out = []
    with open(template_path) as f:
        for line in f:
            stripped = line.lstrip()
            if stripped.startswith('!') or not stripped.strip():
                lines_out.append(line)
                continue

            m = _RE_PARAM_LINE.match(line)
            if m:
                param_name = m.group(2)
                if param_name in substitutions:
                    prefix   = m.group(1)   # type declaration + '::'
                    spaces   = m.group(3)   # ' = '
                    old_rhs  = m.group(4)
                    suffix   = m.group(5)   # inline comment (!! ...) or empty

                    new_val = _fortran_value(param_name, substitutions[param_name])
                    # preserve spacing before comment
                    lines_out.append(f"{prefix}{param_name}{spaces}{new_val}{suffix}\n")
                    continue

            lines_out.append(line)

    return ''.join(lines_out)


def _unmatched_exo_params(template_path, spec):
    """EXO_PARAMS the matrix names that have no active `parameter ::` line in
    the template. render_exoplanet_mod substitutes by line match, so such a
    key would silently do nothing -- e.g. do_am_fixes (ExoCAM PR #14), which
    the FV templates declare but cam_aqua_se does not. The caller warns rather than
    fails: no stock template declares do_exo_rt_carma/do_exo_simplevolc, and
    matrices that set them false against one are harmless and must keep working.
    """
    declared = set()
    with open(template_path) as f:
        for line in f:
            if line.lstrip().startswith('!'):
                continue
            m = _RE_PARAM_LINE.match(line)
            if m:
                declared.add(m.group(2))
    return sorted(k for k in spec if k in EXO_PARAMS and k not in declared)


# ---------------------------------------------------------------------------
# In-place SourceMods patching (build.py patch)
# ---------------------------------------------------------------------------
#
# `generate` renders exoplanet_mod.F90 from a template into a fresh build
# script whose first act is create_newcase/create_clone -- running it against a
# live case would recreate it and destroy the run. `patch` is the in-place
# counterpart: it edits <case>/SourceMods/src.share/exoplanet_mod.F90 directly
# and recompiles via <case>.build. exo_convect_plim and friends are Fortran
# `parameter` constants baked into the binary, so there is no xmlchange or
# user_nl path that could change them -- editing + rebuilding is the only way.
#
# Per project convention: no clean_build. Changing a parameter in a file that
# already exists under SourceMods only requires <case>.build.

EXO_MOD_RELPATH = os.path.join('SourceMods', 'src.share', 'exoplanet_mod.F90')

#: --scripts-dir when not given. A sandbox matrix (generate) moves the
#: default into its record's tree; an explicit value wins.
DEFAULT_SCRIPTS_DIR = 'build_scripts'


def patch_exoplanet_mod(exo_path, updates):
    """Rewrite `parameter ::` lines in an existing exoplanet_mod.F90 in place.

    `updates` maps param name -> new value. Only active (uncommented) parameter
    lines are touched, using the same regex and value formatter as
    render_exoplanet_mod, so declaration spacing and trailing !! comments are
    preserved exactly.

    Returns (new_text, applied) where `applied` maps param name -> (old_rhs,
    new_rhs) for each line actually rewritten. Params in `updates` that never
    matched a line are absent from `applied` -- the caller reports those.
    """
    applied = {}
    lines_out = []
    with open(exo_path) as f:
        for line in f:
            stripped = line.lstrip()
            if stripped.startswith('!') or not stripped.strip():
                lines_out.append(line)
                continue

            m = _RE_PARAM_LINE.match(line)
            if m:
                param_name = m.group(2)
                if param_name in updates:
                    prefix  = m.group(1)
                    spaces  = m.group(3)
                    old_rhs = m.group(4)
                    suffix  = m.group(5)

                    # group(4) is [^!]+, so it greedily absorbs the run of
                    # spaces separating the value from a trailing !! comment.
                    # Hand that gap back to the suffix, or the rewritten line
                    # reads `5.0_r8!! Sets the minimum...`.
                    gap = old_rhs[len(old_rhs.rstrip()):]
                    new_val = _fortran_value(param_name, updates[param_name])
                    applied[param_name] = (old_rhs.strip(), new_val)
                    lines_out.append(
                        f"{prefix}{param_name}{spaces}{new_val}{gap}{suffix}\n")
                    continue

            lines_out.append(line)

    return ''.join(lines_out), applied


def _attempt_log_path(logs_dir, stem):
    """Return (log_path, latest_link) for a new per-attempt log.

    Every build attempt gets its own file, logs_dir/<stem>.<YYYYmmdd-HHMMSS>.log,
    and logs_dir/<stem>.log is a symlink to the most recent one. Attempts are
    never overwritten, so a failed-then-fixed build keeps both records.
    """
    os.makedirs(logs_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    log_path = os.path.join(logs_dir, f'{stem}.{ts}.log')
    n = 1
    while os.path.exists(log_path):      # two attempts in one second
        n += 1
        log_path = os.path.join(logs_dir, f'{stem}.{ts}-{n}.log')
    return log_path, os.path.join(logs_dir, f'{stem}.log')


def _point_latest(latest_link, log_path):
    """Make latest_link a symlink to log_path (same dir, relative target).

    Best effort: on a filesystem without symlinks the per-attempt file is
    still the record; the link is a convenience.
    """
    try:
        if os.path.islink(latest_link) or os.path.exists(latest_link):
            os.remove(latest_link)
        os.symlink(os.path.basename(log_path), latest_link)
    except OSError:
        pass


def _run_streaming(cmd, cwd, log_path, env=None):
    """Run cmd with stdout+stderr streamed straight into log_path.

    The log exists and grows while the command runs, so a build in progress
    can be tailed, a hung build shows as a file that stopped growing, and a
    killed build leaves everything up to the kill. Buffering in memory and
    writing afterward (the pre-2026-09-13 behavior) gave none of that: the
    log did not exist until the script exited, and was lost if it never did.
    Returns the exit code, or raises OSError if the command cannot launch.
    """
    with open(log_path, 'w') as log:
        log.write(f"# {' '.join(cmd)}\n# cwd: {cwd}\n"
                  f"# started: {datetime.datetime.now().isoformat(timespec='seconds')}\n")
        log.flush()
        proc = subprocess.run(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT, env=env)
        log.write(f"# finished: {datetime.datetime.now().isoformat(timespec='seconds')}"
                  f"  exit {proc.returncode}\n")
    return proc.returncode


def _log_tail(log_path, skip_prefix='# '):
    """Last non-comment line of a log, for the one-line failure summary."""
    try:
        with open(log_path) as f:
            lines = [l.rstrip() for l in f if l.strip() and not l.startswith(skip_prefix)]
    except OSError:
        return 'no output'
    return lines[-1] if lines else 'no output'


def rebuild_case(case_dir, case_name):
    """Run ./<case_name>.build in case_dir. Returns (ok, detail).

    No clean_build: for parameters in a file already present under SourceMods,
    the CESM dependency scan picks up the change and recompiles dependents.

    Output streams to <case_dir>/logs/casemgr_rebuild.<timestamp>.log
    (latest: logs/casemgr_rebuild.log); `detail` names the log either way,
    plus the last output line on failure. That directory is the case's own
    CESM log dir, so `datamgr clean purge-logs` tidies these with the rest.
    """
    script = f'./{case_name}.build'
    if not os.path.exists(os.path.join(case_dir, f'{case_name}.build')):
        return False, f'{case_name}.build not found'
    log_path, latest = _attempt_log_path(os.path.join(case_dir, 'logs'), 'casemgr_rebuild')
    try:
        rc = _run_streaming([script], case_dir, log_path)
    except OSError as e:
        return False, f'build failed to launch: {e}'
    _point_latest(latest, log_path)
    if rc != 0:
        return False, f'build failed (exit {rc}): {_log_tail(log_path)}  [log: {log_path}]'
    return True, f'built  [log: {log_path}]'


# ---------------------------------------------------------------------------
# Generated inputs (build.py prep) -- see inputs_utils.py
# ---------------------------------------------------------------------------

def _clone_source_root(spec, registry, paths_override):
    """The caseroot that holds the clone source. A sandbox matrix builds its
    own cases in its record's tree, but clones from wherever the source
    lives: production, or another record's tree for a sandbox source
    (manage_utils.case_root). A plain matrix's caseroot override still
    applies, as before."""
    base = dict(registry.get('paths', {}) or {})
    override = paths_override or {}
    if override.get('caseroot') and not spec.get('_sandbox_record'):
        base['caseroot'] = override['caseroot']
    return case_root(base, 'caseroot', spec.get('clone', ''))


def _sandbox_dirs_block(spec):
    """For a case built in a sandbox tree: put its run, build and archive
    directories there too. CESM's machine defaults would otherwise place them
    under the production scratch root (RUNDIR/EXEROOT) and archive
    (DOUT_S_ROOT), so moving the case directory alone isolates nothing. Set
    right after the case directory exists, before cesm_setup."""
    if not spec.get('_sandbox_record'):
        return []
    return [
        "",
        f"# Sandbox case (record {spec['_sandbox_record']}): run, build and archive",
        "# stay inside the sandbox tree, beside the case directory.",
        "./xmlchange RUNDIR=${RUNDIR}/${CASE}/run",
        "./xmlchange EXEROOT=${RUNDIR}/${CASE}/bld",
        "./xmlchange DOUT_S_ROOT=${ARCHIVE}/${CASE}",
    ]


def _effective_paths(registry, paths_override):
    """registry.paths with every matrix-level override applied."""
    paths = dict(registry.get('paths', {}) or {})
    paths.update({k: v for k, v in (paths_override or {}).items() if v})
    return paths


def apply_inputs(spec, registry, paths):
    """Resolve the case's generated inputs INTO the spec (mutates it).

    Where the matrix is silent, fills exo_solar_file / ncdata with the generated
    product paths and records the plan under spec['_inputs'] (list of
    inputs_utils.InputProduct) and spec['_albedo_product'] (path or None), which the
    script generators turn into the required-inputs block and the albedo
    upsert. Explicit matrix values are never overwritten.

    Returns (warnings, errors) -- errors are user-facing strings and mean the
    case must be skipped. Must run after _type_errors has passed (it computes
    the total pressure).
    """
    spec['_inputs'] = []
    spec['_albedo_product'] = None
    pstd_bar = pressure_str = None
    if not spec.get('clone') or spec.get('config_type'):
        try:
            pstd_bar = compute_pstd_from_spec(spec)
            pressure_str = bar_to_pressure_str(pstd_bar)
        except (TypeError, ValueError):
            pstd_bar = pressure_str = None
    try:
        items, effective, warnings = inputs_utils.plan_inputs(
            spec, registry, paths, pstd_bar=pstd_bar, pressure_str=pressure_str)
    except inputs_utils.InputSpecError as e:
        return [], [f"generated inputs: {e}"]
    if 'exo_solar_file' in effective and not spec.get('exo_solar_file'):
        spec['exo_solar_file'] = effective['exo_solar_file']
    if 'ncdata' in effective and not spec.get('ncdata'):
        spec['ncdata'] = effective['ncdata']
    spec['_albedo_product'] = effective.get('albedo_product')
    spec['_inputs'] = items
    return warnings, []


def _exort_rootdir_guard(spec):
    """Shell lines that refuse an `exort` (ExoRT 2.0) newcase whose ExoRT
    checkout compiles in a data root other than itself. ExoRT owns the root,
    in src.cam.exort/sys_rootdir.F90 (ExoCAM 2.0 plan, Phase 3, 2026-11-23);
    a case reading another checkout's data/ would run silently on the wrong
    k-coefficients. Emitted before create_newcase so it fails fast."""
    if str(spec.get('exort_pkg') or '') != EXORT_V2_PKG:
        return []
    return [
        "# Guard: ExoRT 2.0 reads its data from the root compiled into",
        "# sys_rootdir.F90, which must name this checkout. ExoRT owns that line:",
        "# fix it in the checkout, never in the case.",
        "SYS_ROOTDIR=${EXORT}/3dmodels/src.cam.exort/sys_rootdir.F90",
        "EXORT_DATA_ROOT=$(sed -n -E \"s/^[[:space:]]*character[^!]*exort_rootdir[[:space:]]*=[[:space:]]*'([^']*)'.*/\\1/p\" \"${SYS_ROOTDIR}\")",
        'if [ -z "${EXORT_DATA_ROOT}" ] || '
        '[ "$(cd "${EXORT_DATA_ROOT}" 2>/dev/null && pwd -P)" != "$(cd "${EXORT}" && pwd -P)" ]; then',
        '  echo "ERROR: ${SYS_ROOTDIR} compiles in exort_rootdir=\'${EXORT_DATA_ROOT}\', not this checkout (${EXORT})."',
        "  exit 1",
        "fi",
        "",
    ]


def _exort_threads_lines(spec):
    """ExoRT 2.0 runs one OpenMP thread per ATM task until its OpenMP check
    (ExoRT REFACTOR_PLAN §1.1) is done; set it rather than inherit the
    machine default."""
    if str(spec.get('exort_pkg') or '') != EXORT_V2_PKG:
        return []
    return ["./xmlchange -file env_mach_pes.xml -id NTHRDS_ATM -val 1"]


def _exort_rootdir_errors(spec, exort_root):
    """generate-time twin of _exort_rootdir_guard, where the checkout is
    readable (on Discover). Returns error strings."""
    if str(spec.get('exort_pkg') or '') != EXORT_V2_PKG or spec.get('clone') or not exort_root:
        return []
    path = os.path.join(exort_root, '3dmodels', 'src.cam.exort', 'sys_rootdir.F90')
    if not os.path.isfile(path):
        return []
    with open(path) as f:
        roots = re.findall(r"^\s*character[^!\n]*exort_rootdir\s*=\s*'([^']*)'", f.read(), re.M)
    if len(roots) == 1 and os.path.realpath(roots[0]) == os.path.realpath(exort_root):
        return []
    return [f"{path} compiles in exort_rootdir={roots or 'nothing'}, not this "
            f"checkout ({exort_root}): an exort case would read another checkout's data"]


def _build_required_inputs_block(spec, case_name):
    """Shell lines that make a build refuse to start without its generated
    inputs. Emitted before create_newcase/create_clone so a missing product
    fails fast, naming the prep command that makes it. One comment per input
    records how it was made, so the script is the provenance record too."""
    items = spec.get('_inputs') or []
    if not items:
        return []
    lines = [
        "# -----------------------------------------------------------",
        "# STEP 0: required generated inputs (made by `build.py prep`)",
        "# -----------------------------------------------------------",
    ]
    for it in items:
        lines.append(f"# generated: {it.summary}")
        lines.append(
            f'[ -f "{it.path}" ] || {{ echo "ERROR: {case_name}: missing generated '
            f'{it.kind} input {it.path} -- run: build.py prep <matrix> --case '
            f'{case_name} --execute (on the HPC)"; exit 1; }}')
    lines.append("")
    return lines


def _build_albedo_block(spec, case_name):
    """Source the prep albedo product and upsert its four values into
    user_nl_cice, then verify exactly one live line per key. The values are
    read at build time from the product file (generate never sees them --
    the solar file lives on the HPC), so the product's existence is guarded
    by the required-inputs block above."""
    product = spec.get('_albedo_product')
    if not product:
        return []
    lines = [
        "",
        f"# Generated cice albedos (build.py prep): {os.path.basename(product)}",
        f'source "{product}"',
        # Provenance the scanner can read back: which product these four
        # values came from (its manifest names the star and ice surface).
        f'if [ -f user_nl_cice ]; then sed -i -E "/^{inputs_utils.ALBEDO_PROVENANCE_PREFIX}/d" user_nl_cice; fi; '
        f'echo "{inputs_utils.ALBEDO_PROVENANCE_PREFIX} {product}" >> user_nl_cice',
    ]
    for key in inputs_utils.ALBEDO_KEYS:
        var = inputs_utils.ALBEDO_SHELL_VARS[key]
        pat = f'^[[:space:]]*{key}[[:space:]]*='
        lines.append(
            f'[ -n "${{{var}:-}}" ] || {{ echo "ERROR: {case_name}: {var} not '
            f'defined by {product}"; exit 1; }}')
        lines.append(
            f'if [ -f user_nl_cice ]; then sed -i -E "/{pat}/d" user_nl_cice; fi; '
            f'echo "{key} = ${{{var}}}" >> user_nl_cice')
    for key in inputs_utils.ALBEDO_KEYS:
        pat = f'^[[:space:]]*{key}[[:space:]]*='
        lines.append(
            f'[ "$(grep -cE \'{pat}\' user_nl_cice)" -eq 1 ] || {{ echo "ERROR: '
            f'{case_name}: expected exactly one live \'{key}\' line in '
            f'user_nl_cice"; exit 1; }}')
    return lines


def _sed_escape_replacement(s):
    """Escape a value for use in a sed s|pat|repl| replacement string.

    Backslash first, then '&' (re-inserts the match) and the '|' delimiter.
    Theoretical hardening — real namelist/path values contain none of these —
    but corruption here would be silent, so every interpolated replacement
    goes through this.
    """
    return s.replace('\\', r'\\').replace('&', r'\&').replace('|', r'\|')


def _nl_upsert_lines(param_dict, target='user_nl_cam'):
    """
    Return shell lines that upsert key = value entries into a namelist file
    (default user_nl_cam; pass target='user_nl_cice' etc. for others).
    For each key: delete every existing line for it, then append exactly one.
    Guarantees exactly one line per key -- never a duplicate -- including
    collapsing duplicates inherited from a clone source built by pre-2026-06
    scripts.

    Type dispatch via _format_nl_value:
    - bool        -> .true. / .false.  (unquoted Fortran logical)
    - int/float   -> bare number       (no quotes)
    - str logical -> .true. / .false.  (unquoted, passed through)
    - str numeric -> bare number       (unquoted, coerced)
    - str other   -> 'value'           (single-quoted, e.g. file paths)
    - list/tuple  -> comma-separated array, each element by the rules above
    """
    lines = []
    for key, val in param_dict.items():
        nl_val = _format_nl_value(val)
        # Delete every existing line for the key, then append exactly one.
        # Anchoring on the key (^[[:space:]]*KEY[[:space:]]*=) avoids
        # matching a different key that merely contains this one as a
        # substring, and tolerates source formatting (extra spaces/tabs,
        # trailing inline comments). Delete-then-append (rather than
        # replace-in-place) also collapses pre-existing duplicates — clones
        # inherit their source namelist verbatim, and cases built by
        # pre-2026-06 scripts carry appended duplicates (CESM reads the last
        # value, but one line per key is the contract here). The [ -f ]
        # guard keeps sed from failing under set -e when the namelist
        # doesn't exist yet.
        pat = f'^[[:space:]]*{key}[[:space:]]*='
        lines.append(
            f'if [ -f {target} ]; then sed -i -E "/{pat}/d" {target}; fi; '
            f'echo "{key} = {nl_val}" >> {target}'
        )
    return lines


def _nl_upsert_verified_lines(key, value, target='user_nl_cam', label=None):
    """
    Upsert a single namelist key = 'value' entry and then VERIFY the result,
    aborting the build if it did not take.

    Used for the file-path keys that must be right or the run is silently
    wrong on the wrong input data (ncdata, finidat, fsurdat). These were
    previously written with an unanchored, single-quote-only in-place sed:

        sed -i "s|ncdata = '.*'|ncdata = '<path>'|" user_nl_cam

    That pattern matched the substring inside commented `!ncdata = '...'`
    lines while missing a live line written with double quotes, so a clone
    faithfully rewrote six dead comments and inherited the template's
    hardcoded IC. It destroyed 14 exovolc_ben2_* runs (2026-08-26) and
    silently mis-initialized at least one hab1 case.

    Delete-then-append fixes both defects at once: the delete pattern is
    anchored at start-of-line (so `!ncdata` never matches) and matches the
    key rather than the value (so quote style is irrelevant). The verify
    step then makes a no-op impossible to miss: exactly one live line for
    the key must exist and it must name the intended value.
    """
    nl_val = _format_nl_value(value)
    pat = f'^[[:space:]]*{key}[[:space:]]*='
    what = label or key
    return [
        f'if [ -f {target} ]; then sed -i -E "/{pat}/d" {target}; fi',
        f'echo "{key} = {nl_val}" >> {target}',
        f'if [ "$(grep -cE \'{pat}\' {target})" -ne 1 ]; then',
        f'  echo "ERROR: {what}: expected exactly one live \'{key}\' line in {target} after upsert."',
        f'  grep -nE \'{pat}\' {target} || true',
        f'  exit 1',
        f'fi',
        f'if ! grep -qF {shlex.quote(f"{key} = {nl_val}")} {target}; then',
        f'  echo "ERROR: {what}: {key} line in {target} does not carry the intended value."',
        f'  grep -nE \'{pat}\' {target} || true',
        f'  exit 1',
        f'fi',
    ]


def _build_nl_upsert_block(spec):
    """
    Return shell lines to upsert carma_params, volc_params, and/or nl_cam_params
    into user_nl_cam (and cice_params into user_nl_cice) using
    delete-then-append semantics (one line per key, duplicates collapsed).

    Used by BOTH build paths. Clone needs it because create_clone copies the
    namelist verbatim from the source case. Newcase needs it too: the namelist
    copied from ${EXOCAM}/.../${CONFIG_TYPE}/namelist_files/ is not empty --
    cam_mixed_fv ships prescribed_ozone_* set to modern Earth. A plain append
    there would leave two lines for the same key, and the resulting value would
    depend on how the namelist reader treats duplicates. Upsert guarantees one
    line per key, so a matrix nl_cam_params entry always overrides the shipped
    default rather than racing it.
    """
    lines = []
    for group_key in ('carma_params', 'volc_params', 'nl_cam_params'):
        params = spec.get(group_key)
        if params:
            lines.append(f"")
            lines.append(f"# Upsert {group_key} in user_nl_cam")
            lines.extend(_nl_upsert_lines(params))
    cice_params = spec.get('cice_params')
    if cice_params:
        lines.append(f"")
        lines.append(f"# Upsert cice_params in user_nl_cice")
        lines.extend(_nl_upsert_lines(cice_params, target='user_nl_cice'))
    return lines


def _format_nl_value(val):
    """
    Format a Python value as a CESM namelist RHS (for use inside echo "...").
    Multi-valued entries (nhtfrq, mfilt, fincl*, ...) may be given as a YAML
    list — each element is formatted by the scalar rules and joined with
    commas, so [0, -24] -> 0, -24 and [TS, FSNT] -> 'TS', 'FSNT'.
    A plain string containing commas (YAML reads nhtfrq: 0,-24 as a string)
    is treated as an array only if every piece coerces to a number or Fortran
    logical; otherwise it is quoted whole like any genuine string. String
    arrays must therefore use YAML list syntax, not a comma-joined string.
    """
    if isinstance(val, (list, tuple)):
        return ', '.join(_format_nl_scalar(v) for v in val)
    if isinstance(val, str) and ',' in val:
        parts = [p.strip() for p in val.split(',')]
        if all(parts):
            formatted = [_format_nl_scalar(p) for p in parts]
            if not any(f.startswith("'") for f in formatted):
                return ', '.join(formatted)
    return _format_nl_scalar(val)


def _format_nl_scalar(val):
    """Format a single scalar value as a namelist RHS token."""
    # bool must be checked before int (bool is a subclass of int in Python)
    if isinstance(val, bool):
        return '.true.' if val else '.false.'
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        s = f'{val:g}'
        if '.' not in s and 'e' not in s:
            s += '.0'
        return s
    # str: pass through Fortran logicals unquoted; try numeric coercion; otherwise single-quote
    s = str(val)
    if s.lower() in ('.true.', '.false.'):
        return s
    # integer-looking strings stay integers: Fortran reads 1 into a real
    # fine, but errors reading 1.0 into an integer (nhtfrq, mfilt, ...)
    try:
        return str(int(s))
    except ValueError:
        pass
    try:
        f = float(s)
        formatted = f'{f:g}'
        if '.' not in formatted and 'e' not in formatted:
            formatted += '.0'
        return formatted
    except ValueError:
        pass
    # Genuine string (file path etc.) — single-quote it
    return f"'{s.replace(chr(39), chr(92) + chr(39))}'"


def _build_clm_update_block(spec, paths, label=None):
    """
    For land/mixed configs, return sed lines to update finidat and fsurdat
    in user_nl_clm if those keys are present in the spec.
    """
    if spec.get('config_type') not in ('cam_land_fv', 'cam_mixed_fv'):
        return []
    lines = []
    if spec.get('run_type') == 'hybrid':
        # A hybrid starts CLM from RUN_REFCASE's own restart: CESM passes it as
        # -clm_startfile, which CLM build-namelist turns into finidat, and it
        # dies if user_nl_clm sets finidat too ("Can NOT set both
        # -clm_startfile option AND finidat"). The shipped land/mixed
        # user_nl_clm carries a finidat line, so drop it (the exovolc_* hybrids
        # have none). A branch is different: the restart goes to nrevsn and a
        # finidat line is harmless, so it is left alone.
        lines += [
            "",
            "# Hybrid: CLM starts from RUN_REFCASE's restart (-clm_startfile), so",
            "# user_nl_clm must not set finidat",
            'if [ -f user_nl_clm ]; then sed -i -E "/^[[:space:]]*finidat[[:space:]]*=/d" user_nl_clm; fi',
            "if grep -qE '^[[:space:]]*finidat[[:space:]]*=' user_nl_clm 2>/dev/null; then",
            f'  echo "ERROR: {label or "case"}: finidat still set in user_nl_clm (hybrid)"',
            "  exit 1",
            "fi",
        ]
    exocam = paths.get('exocam_root', '$EXOCAM')
    land_ic_base = f"{exocam}/cesm1.2.1/initial_files/cam_land_fv"
    for key in ('finidat', 'fsurdat'):
        val = spec.get(key)
        if val:
            # allow absolute paths through unchanged; prefix relative names
            path_val = val if val.startswith('/') else f"{land_ic_base}/{val}"
            if not lines:
                lines.append("")
                lines.append("# Update CLM initial and surface data file paths in user_nl_clm")
            lines.extend(_nl_upsert_verified_lines(
                key, path_val, target='user_nl_clm', label=label
            ))
    return lines


def _build_compile_block(step_no):
    """Emit the final build step, skippable via CASEMGR_SKIP_BUILD=1.

    `build.py make --no-build` sets that env var so a case is created,
    configured and cesm_setup'd but left uncompiled — the debugging /
    experimentation workflow where SourceMods gets hand-edited before the
    first compile. Anything else (a bare run of the script by hand, or a
    plain `make`) leaves the var unset and builds as always.
    """
    return [
        "# -----------------------------------------------------------",
        f"# STEP {step_no}: build  (submission is always manual)",
        "# -----------------------------------------------------------",
        "if [ \"${CASEMGR_SKIP_BUILD:-0}\" = \"1\" ]; then",
        "  echo \"Skipping build (CASEMGR_SKIP_BUILD=1): ${CASE}\"",
        "  echo \"Case is set up but NOT compiled.\"",
        "  echo \"To build after editing SourceMods:\"",
        "  echo \"  cd ${CASEROOT}/${CASE} && ./${CASE}.build\"",
        "  echo \"  (or: build.py rebuild ${CASE} --execute)\"",
        "else",
        "  ./${CASE}.build",
        "  echo \"Build complete: ${CASE}\"",
        "  echo \"To submit: cd ${CASEROOT}/${CASE} && ./${CASE}.run\"",
        "fi",
    ]


def _build_run_script_block(spec):
    """
    Return shell lines to patch SBATCH directives into ${CASE}.run after cesm_setup.
    account: upsert — replace existing #SBATCH --account= line, or append if absent.
    job_name (-J): upsert — replace existing #SBATCH -J line, or append if absent.
    The job name always defaults to the full case name (${CASE}) so that
    `squeue --name <case>` uniquely identifies the job; an explicit matrix
    job_name overrides it. account is skipped if absent from the spec.
    """
    lines = []
    account  = spec.get('account')
    # Default -J to the full case name (CESM otherwise truncates it to a short,
    # non-unique label that runmgr's squeue --name probe can't match).
    job_name = spec.get('job_name') or '${CASE}'
    lines += [
        "",
        "# -----------------------------------------------------------",
        "# Patch SBATCH directives in ${CASE}.run",
        "# -----------------------------------------------------------",
    ]
    if account:
        lines.append(
            f"if grep -q '^#SBATCH --account=' ${{CASE}}.run; then\n"
            f"    sed -i 's|^#SBATCH --account=.*|#SBATCH --account={account}|' ${{CASE}}.run\n"
            f"else\n"
            f"    sed -i '0,/^#SBATCH /s|^#SBATCH |#SBATCH --account={account}\\n#SBATCH |' ${{CASE}}.run\n"
            f"fi"
        )
    if job_name:
        # Double-quote the sed expressions so a ${CASE} default expands at
        # runtime; an explicit literal job_name is unaffected by double-quoting.
        lines.append(
            f"if grep -q '^#SBATCH -J ' ${{CASE}}.run; then\n"
            f'    sed -i "s|^#SBATCH -J .*|#SBATCH -J {job_name}|" ${{CASE}}.run\n'
            f"else\n"
            f'    sed -i "0,/^#SBATCH /s|^#SBATCH |#SBATCH -J {job_name}\\n#SBATCH |" ${{CASE}}.run\n'
            f"fi"
        )
    return lines


def _build_usr_src_fix_block():
    """
    Return shell lines to update -usr_src in CAM_CONFIG_OPTS so it points to
    this case's own SourceMods/src.cam/ rather than the clone source's path.

    Only emitted when exort_pkg ends with '*', meaning the RT source was copied
    into the clone source's SourceMods and create_clone inherited that -usr_src
    path verbatim.

    xmlquery returns 'env_build.xml: CAM_CONFIG_OPTS = <value>'; sed
    's/^[^=]*= //' strips the prefix to get the bare value. The new -usr_src
    path is inlined directly into the sed replacement string with double quotes
    so the shell expands $CASEROOT/$CASE/$USR_SRC_DIR at runtime before sed
    sees the string. xmlchange then receives a fully-expanded plain path.
    Note: CESM 1.2.1's xmlquery does not support --value.
    """
    return [
        "",
        "# -----------------------------------------------------------",
        "# Fix stale -usr_src in CAM_CONFIG_OPTS (custom RT clone)",
        "# create_clone inherited -usr_src pointing to the source case;",
        "# update it to point to this case's own SourceMods directory.",
        "# xmlquery output: 'env_build.xml: CAM_CONFIG_OPTS = <value>'",
        "# sed strips everything up to and including the first ' = '.",
        "# $CASEROOT and $CASE are set by CESM before this script runs.",
        "# -----------------------------------------------------------",
        "OLD_CAM_OPTS=$(./xmlquery CAM_CONFIG_OPTS | sed 's/^[^=]*= //')",
        "OLD_USR_SRC=$(echo \"${OLD_CAM_OPTS}\" | grep -oP '(?<=-usr_src )\\S+')",
        "USR_SRC_DIR=$(basename \"${OLD_USR_SRC}\")",
        "NEW_CAM_OPTS=$(echo \"${OLD_CAM_OPTS}\" | sed \"s|-usr_src [^ ]*|-usr_src ${CASEROOT}/${CASE}/SourceMods/src.cam/${USR_SRC_DIR}|\")",
        "./xmlchange CAM_CONFIG_OPTS=\"${NEW_CAM_OPTS}\"",
    ]


def _build_docn_update_block(spec):
    """
    For aqua/mixed configs, return a sed line to update the pop_frc* filename
    in user_docn.streams.txt.som if som_pop_frc_file is present in the spec.
    """
    if spec.get('config_type') not in ('cam_aqua_fv', 'cam_aqua_se_ne5',
                                        'cam_aqua_se_ne16', 'cam_mixed_fv'):
        return []
    val = spec.get('som_pop_frc_file')
    if not val:
        return []
    dirname  = os.path.dirname(val)
    basename = os.path.basename(val)
    target = 'user_docn.streams.txt.som'
    # The stream file puts each tag and its value on separate lines:
    #     <filePath>
    #        /path/to/dir
    #     </filePath>
    # The previous line-oriented sed ('s|<filePath>.*</filePath>|...|') never
    # matched that layout, so som_pop_frc_file was a silent no-op and cases
    # ran on the template's forcing file (found 2026-12-05,
    # sbx_co2c_marsaqua_on1). Replace the value line after <filePath> and
    # <fileNames> inside <fieldInfo> (the domain block is left alone), then
    # verify, so a template of any other shape stops the build.
    edit = (
        '/<fieldInfo>/ {inf = 1} '
        '/<\\/fieldInfo>/ {inf = 0} '
        'inf && prev ~ /<filePath>/  {match($0, /^[[:space:]]*/); $0 = substr($0, 1, RLENGTH) dir} '
        'inf && prev ~ /<fileNames>/ {match($0, /^[[:space:]]*/); $0 = substr($0, 1, RLENGTH) file} '
        '{prev = $0; print}'
    )
    show = (
        '/<fieldInfo>/ {inf = 1} '
        '/<\\/fieldInfo>/ {inf = 0} '
        'inf && prev ~ /<filePath>/  {d = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", d)} '
        'inf && prev ~ /<fileNames>/ {f = $0; gsub(/^[[:space:]]+|[[:space:]]+$/, "", f)} '
        '{prev = $0} END {print d "/" f}'
    )
    return [
        "",
        f"# Set the SOM ocean forcing file in {target} (fieldInfo), then verify",
        f"awk -v dir={shlex.quote(dirname)} -v file={shlex.quote(basename)} "
        f"{shlex.quote(edit)} {target} > {target}.tmp && mv {target}.tmp {target} || exit 1",
        f"som_got=$(awk {shlex.quote(show)} {target})",
        f'if [ "$som_got" != {shlex.quote(val)} ]; then',
        f'  echo "ERROR: som_pop_frc_file: {target} fieldInfo names \'$som_got\', not {val}."',
        f'  exit 1',
        f'fi',
    ]


def _missing_template_error(spec, is_clone, template_path):
    """Decide what a missing exoplanet_mod.F90 template means for this case.

    Returns an error string (the case must be skipped) or None (the case may
    proceed with the clone source's F90 inherited unchanged).

    A generated script that carries no rendered F90 still compiles — and a
    successful build then says nothing about whether the requested experiment
    was configured. That is the same silent-no-op class as the 2026-08-26
    ncdata bug, so it is not allowed to reach a script:

      newcase            -> always an error. The ExoCAM config template is
                            copied into SourceMods with its modern-Earth
                            defaults, so without the rendered F90 the matrix
                            is no longer the sole arbiter of composition.
      clone, matrix sets -> error. Those parameters can only be applied by
        any EXO_PARAMS       rendering the clone source's F90, which is not
                            reachable from here (generate on the HPC).
      clone, no EXO_PARAMS -> allowed: nothing was requested of the F90, so
                            inheriting the clone source's copy unchanged is
                            exactly what a clone means. Warned at generate time.
    """
    where = template_path or '<no template path could be formed>'
    if not is_clone:
        return (f"exoplanet_mod.F90 template not found: {where} — a newcase "
                f"script must carry the rendered F90 (the matrix is the sole "
                f"arbiter of composition). Generate where exocam_root is mounted.")
    requested = sorted(k for k in spec if k in EXO_PARAMS or k == 'exo_n2bar_explicit')
    if requested:
        return (f"clone source exoplanet_mod.F90 not found: {where} — the matrix "
                f"sets {', '.join(requested)}, which can only be applied by "
                f"rendering that file. Generate on the HPC (where caseroot is "
                f"mounted), or drop those keys to inherit the clone source's "
                f"exoplanet_mod.F90 unchanged.")
    return None


def _heredoc_exoplanet_mod(exoplanet_mod_content):
    """
    Return shell lines that write exoplanet_mod.F90 inline via heredoc.

    content None means the case is a clone that sets no exoplanet_mod
    parameters and the clone source's F90 was not readable at generate time
    (_missing_template_error allowed it): the inherited file is used as-is.
    No "install manually" placeholder — that text invited a build that
    silently ignored the matrix.
    """
    if exoplanet_mod_content is None:
        return [
            "# exoplanet_mod.F90: inherited unchanged from the clone source.",
            "# (The matrix sets no exoplanet_mod parameters, and the source F90",
            "#  was not readable when this script was generated.)",
        ]
    lines = ["cat > SourceMods/src.share/exoplanet_mod.F90 << 'EXOPLANET_MOD_EOF'"]
    lines.extend(exoplanet_mod_content.splitlines())
    lines.append("EXOPLANET_MOD_EOF")
    return lines


# ---------------------------------------------------------------------------
# Source overlays (sandbox trials)
# ---------------------------------------------------------------------------
#
# A trial that changes one or two model source files carries them as an
# overlay directory beside its matrix instead of a model checkout:
#
#   <overlay>/BASE.yaml                 which files, and the stock file each was cut from
#   <overlay>/src.cam/cloud_fraction.F90
#
#   BASE.yaml:
#     exocam_commit: <sha>              informational: where the stock file came from
#     files:
#       src.cam/cloud_fraction.F90:
#         stock_md5: <md5 of the stock file it replaces>   (null: a file new to SourceMods)
#
# Matrix keys: `source_overlay: <dir>` (relative to the matrix file, or
# absolute) and `overlay_set: {param: value}`, which rewrites `parameter ::`
# lines inside the overlay files the way EXO_PARAMS rewrite exoplanet_mod.F90
# — so every variant lives behind one switch in one file. The rendered files
# are embedded in the build script like exoplanet_mod.F90: nothing new is
# pushed to the HPC and no model checkout changes. Only BASE.yaml's list is
# copied (never a glob), so stray .orig/.diff files in the directory are inert.
#
# Guards: an overlay needs a sbx_ case (_sandbox_errors); every overlay_set key
# must match exactly one active parameter line; a stale base fails at generate
# time when the stock file is readable there, and always at build time, where
# the script checks the md5 of the file it is about to replace.

OVERLAY_BASE_FILE = 'BASE.yaml'
OVERLAY_EOF = 'CASEMGR_OVERLAY_EOF'
PROVENANCE_FILE = 'casemgr_provenance.yaml'
_RE_OVERLAY_RELPATH = re.compile(r'^src\.[A-Za-z0-9_]+/[A-Za-z0-9_.\-]+$')


def _md5_text(text):
    return hashlib.md5(text.encode()).hexdigest()


def _md5_file(path):
    with open(path, 'rb') as f:
        return hashlib.md5(f.read()).hexdigest()


def _heredoc_normal(text):
    """The exact bytes a quoted heredoc writes for `text`: its lines, each
    newline-terminated. Overlay md5s are taken on this form so the build-time
    check compares like with like."""
    return '\n'.join(text.splitlines()) + '\n'


def _overlay_rhs(decl, value):
    """Fortran RHS for an overlay parameter, typed by its own declaration.
    Returns (rhs, error)."""
    d = decl.lower()
    if d.lstrip().startswith('logical'):
        why = _check_type(value, 'bool')
        return (None, why) if why else (f".{str(value).strip().lower()}.", None)
    if d.lstrip().startswith('integer'):
        why = _check_type(value, 'int')
        return (None, why) if why else (str(int(float(value))), None)
    why = _check_type(value, 'real')
    if why:
        return None, why
    return _fortran_value('_overlay_real', value), None


def _apply_overlay_set(files, settings):
    """Rewrite `parameter ::` lines in the overlay files.

    files: {relpath: text}. Returns (new_files, errors). A key must match
    exactly one active (uncommented) parameter line across all overlay files:
    zero matches would be a setting that silently does nothing, two would be
    ambiguous.
    """
    errors = []
    hits = {k: [] for k in settings}
    split = {rel: text.splitlines(keepends=True) for rel, text in files.items()}
    for rel, lines in split.items():
        for i, line in enumerate(lines):
            if line.lstrip().startswith('!'):
                continue
            m = _RE_PARAM_LINE.match(line)
            if m and m.group(2) in hits:
                hits[m.group(2)].append((rel, i, m))
    for key, value in settings.items():
        found = hits[key]
        if len(found) != 1:
            where = ', '.join(f"{r}:{i + 1}" for r, i, _ in found) or 'none'
            errors.append(f"overlay_set: {key} must match exactly one active "
                          f"parameter line in the overlay files (found {len(found)}: {where})")
            continue
        rel, i, m = found[0]
        rhs, why = _overlay_rhs(m.group(1), value)
        if why:
            errors.append(f"overlay_set: {key}: {why}")
            continue
        old_rhs = m.group(4)
        gap = old_rhs[len(old_rhs.rstrip()):]    # spacing before a trailing comment
        eol = '\n' if split[rel][i].endswith('\n') else ''
        split[rel][i] = f"{m.group(1)}{key}{m.group(3)}{rhs}{gap}{m.group(5)}{eol}"
    return {rel: ''.join(lines) for rel, lines in split.items()}, errors


def plan_overlay(spec):
    """Read and render a case's source overlay.

    Returns (plan, errors). plan is None when the case has no overlay;
    otherwise {'dir', 'exocam_commit', 'set', 'files': [{'rel', 'content',
    'md5', 'stock_md5'}]} with content already rendered and heredoc-normal.
    """
    src = spec.get('source_overlay')
    settings = spec.get('overlay_set')
    if src is None:
        if settings:
            return None, ["overlay_set given without source_overlay"]
        return None, []
    if settings is not None and not isinstance(settings, dict):
        return None, [f"overlay_set must be a mapping of parameter: value, got {settings!r}"]
    settings = settings or {}

    odir = os.path.expanduser(str(src))
    if not os.path.isabs(odir):
        odir = os.path.join(spec.get('_matrix_dir') or os.getcwd(), odir)
    odir = os.path.normpath(odir)
    base_path = os.path.join(odir, OVERLAY_BASE_FILE)
    if not os.path.isdir(odir):
        return None, [f"source_overlay directory not found: {odir}"]
    if not os.path.isfile(base_path):
        return None, [f"source_overlay has no {OVERLAY_BASE_FILE}: {base_path}"]
    try:
        base = load_yaml(base_path) or {}
    except yaml.YAMLError as exc:
        return None, [f"{base_path}: not valid YAML: {exc}"]
    entries = base.get('files')
    if not isinstance(entries, dict) or not entries:
        return None, [f"{base_path}: 'files' must map each overlaid file "
                      f"(src.<component>/<file>) to its stock_md5"]

    errors, texts, stock = [], {}, {}
    for rel, meta in entries.items():
        rel = str(rel)
        if not _RE_OVERLAY_RELPATH.match(rel):
            errors.append(f"{base_path}: '{rel}' is not src.<component>/<file>")
            continue
        if not isinstance(meta, dict) or 'stock_md5' not in meta:
            errors.append(f"{base_path}: '{rel}' needs stock_md5 (null for a file "
                          f"new to SourceMods)")
            continue
        path = os.path.join(odir, rel)
        if not os.path.isfile(path):
            errors.append(f"overlay file listed in {OVERLAY_BASE_FILE} not found: {path}")
            continue
        with open(path) as f:
            texts[rel] = f.read()
        stock[rel] = meta['stock_md5']
    if errors:
        return None, errors

    rendered, errors = _apply_overlay_set(texts, settings)
    if errors:
        return None, errors

    files = []
    for rel in entries:
        content = _heredoc_normal(rendered[rel])
        if any(line.strip() == OVERLAY_EOF for line in content.splitlines()):
            errors.append(f"{rel}: contains the heredoc delimiter line {OVERLAY_EOF}")
            continue
        files.append({'rel': rel, 'content': content, 'md5': _md5_text(content),
                      'stock_md5': stock[rel]})
    if errors:
        return None, errors
    return {'dir': odir, 'exocam_commit': base.get('exocam_commit'),
            'set': dict(settings), 'files': files}, []


def _overlay_stale_errors(plan, sourcemods_dir):
    """Generate-time stale-base check against the SourceMods the case will
    start from (the ExoCAM config for a newcase, the clone source's for a
    clone). Returns (errors, checked). Unreadable here (generating off the
    HPC) is not an error: the build script repeats the check where it runs."""
    if not plan or not sourcemods_dir or not os.path.isdir(sourcemods_dir):
        return [], False
    errors = []
    for f in plan['files']:
        path = _stock_file_path(sourcemods_dir, f['rel'])
        if f['stock_md5'] is None:
            if os.path.exists(path):
                errors.append(f"overlay {f['rel']}: {OVERLAY_BASE_FILE} says it is new "
                              f"to SourceMods, but {path} exists")
        elif not os.path.isfile(path):
            errors.append(f"overlay {f['rel']}: stock file missing: {path}")
        elif _md5_file(path) != f['stock_md5']:
            errors.append(f"overlay {f['rel']}: stale base — {path} has md5 "
                          f"{_md5_file(path)}, the overlay was cut from {f['stock_md5']}")
    return errors, True


def _stock_file_path(sourcemods_dir, rel):
    """Where a case's stock copy of SourceMods/<rel> comes from.

    ExoCAM 2.0 layout: a config directory holding a COMPONENTS file keeps only
    its own files under SourceMods/; the rest come from the shared tree
    <exocam_root>/cesm1.2.1/SourceMods/, for the components COMPONENTS lists
    (install_sourcemods.sh). Any other directory (a 1.x config, a clone
    source) is the whole SourceMods, so the plain join is returned."""
    own = os.path.join(sourcemods_dir, rel)
    cfgdir = os.path.dirname(os.path.normpath(sourcemods_dir))
    complist = os.path.join(cfgdir, 'COMPONENTS')
    if os.path.exists(own) or not os.path.isfile(complist):
        return own
    with open(complist) as fh:
        comps = {w for line in fh if not line.lstrip().startswith('#')
                 for w in line.split()}
    comp = rel.split('/', 1)[0]
    if not comp.startswith('src.') or comp[len('src.'):] not in comps:
        return own
    shared = os.path.join(os.path.dirname(os.path.dirname(cfgdir)), 'SourceMods', rel)
    return shared if os.path.exists(shared) else own


def _stock_sourcemods_dir(spec, registry, paths_override):
    """The SourceMods a case starts from, before any overlay: the clone
    source's for a clone, the ExoCAM config's for a newcase."""
    paths = _effective_paths(registry, paths_override)
    if spec.get('clone'):
        caseroot = _clone_source_root(spec, registry, paths_override)
        return os.path.join(caseroot, spec['clone'], 'SourceMods') if caseroot else None
    exocam_root = paths.get('exocam_root', '')
    config = str(spec.get('config_type', '')).replace('_ne5', '').replace('_ne16', '')
    if not exocam_root or not config:
        return None
    return os.path.join(exocam_root, 'cesm1.2.1', 'configs', config, 'SourceMods')


def _overlay_summary(plan):
    shown = ', '.join(f"{k}={v}" for k, v in plan['set'].items()) or 'none'
    names = ', '.join(f['rel'] for f in plan['files'])
    return f"overlay: {names} from {plan['dir']} (overlay_set: {shown})"


def _heredoc_overlay(plan):
    """Shell lines that install a rendered overlay into the case's SourceMods.
    Run from the case directory, after SourceMods exists and before the build.
    Each file: check the file being replaced is the stock base, write, then
    check the written md5."""
    if not plan:
        return []
    shown = ', '.join(f"{k}={v}" for k, v in plan['set'].items()) or 'none'
    lines = [
        "# Source overlay (sandbox trial): " + plan['dir'],
        f"# overlay_set: {shown}",
    ]
    for f in plan['files']:
        target = f"SourceMods/{f['rel']}"
        if f['stock_md5'] is None:
            lines += [
                f'if [ -e {target} ]; then',
                f'  echo "ERROR: overlay {f["rel"]} is new to SourceMods, but {target} exists"',
                "  exit 1",
                "fi",
            ]
        else:
            lines += [
                f'if [ "$(md5sum < {target} | cut -c1-32)" != "{f["stock_md5"]}" ]; then',
                f'  echo "ERROR: stale overlay base: {target} is not the stock file '
                f'the overlay was cut from (md5 {f["stock_md5"]})"',
                "  exit 1",
                "fi",
            ]
        lines.append(f"mkdir -p SourceMods/{os.path.dirname(f['rel'])}")
        lines.append(f"cat > {target} << '{OVERLAY_EOF}'")
        lines.extend(f['content'].splitlines())
        lines.append(OVERLAY_EOF)
        lines += [
            f'[ "$(md5sum < {target} | cut -c1-32)" = "{f["md5"]}" ] || '
            f'{{ echo "ERROR: {target} was not written as rendered"; exit 1; }}',
        ]
    return lines


def _provenance_block(case_name, spec, plan, matrix_file):
    """Shell lines writing <case>/casemgr_provenance.yaml for a sandbox trial:
    what was asked for (static, from generate) and which model commits were
    actually compiled (resolved at build time, where the checkouts are)."""
    if not is_sandbox_case(case_name):
        return []
    doc = {
        'case': case_name,
        'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        'matrix': os.path.abspath(matrix_file) if matrix_file else None,
    }
    for key in ('clone', 'run_type', 'run_refcase', 'run_refdate', 'exort_pkg'):
        if spec.get(key) is not None:
            doc[key] = spec[key]
    if plan:
        doc['overlay'] = {
            'dir': plan['dir'],
            'exocam_commit': plan['exocam_commit'],
            'set': plan['set'],
            'files': {f['rel']: {'md5': f['md5'], 'stock_md5': f['stock_md5']}
                      for f in plan['files']},
        }
    body = yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)
    lines = [
        "# Provenance stamp (sandbox trial): what was asked, and the model commits compiled",
        f"cat > {PROVENANCE_FILE} << 'CASEMGR_PROVENANCE_EOF'",
        *body.splitlines(),
        "CASEMGR_PROVENANCE_EOF",
    ]
    for var, key in (('EXOCAM', 'exocam'), ('EXORT', 'exort')):
        lines += [
            f'echo "{key}_root: ${{{var}}}" >> {PROVENANCE_FILE}',
            f'echo "{key}_sha: $(git -C ${{{var}}} rev-parse HEAD 2>/dev/null || echo unknown)"'
            f' >> {PROVENANCE_FILE}',
            f'echo "{key}_dirty: $([ -n "$(git -C ${{{var}}} status --porcelain 2>/dev/null)" ]'
            f' && echo true || echo false)" >> {PROVENANCE_FILE}',
        ]
    return lines


def _branch_var_block(spec):
    """Return shell variable lines for branch/hybrid cases (RUN_REFCASE, RUN_REFDATE, RUN_REFDIR).

    RUN_REFDATE is YYYY-MM-DD (from env_run.xml), but CESM names restart directories
    YYYY-MM-DD-SSSSS (date + seconds). The seconds field is always 00000, so -00000
    is appended unconditionally when constructing RUN_REFDIR.

    RUN_REFDIR is resolved by the generated script at build time, not here: a
    reference case is either still in the active archive or has been retired to
    long-term storage by `datamgr.py retire`, and only the HPC can say which.
    Build scripts are generated locally, where neither root is mounted, so a
    generate-time probe would report "not found" for every case and silently
    emit the wrong root. The two roots are tried in order, active first, since
    a case that lives in both is mid-retirement and the active copy is current.
    """
    if spec.get('_sandbox_record'):
        return _sandbox_branch_var_block(spec)
    return [
        f"RUN_REFCASE={spec['run_refcase']}",
        f"RUN_REFDATE={spec['run_refdate']}",
        "REST_SUBDIR=${RUN_REFCASE}/rest/${RUN_REFDATE}-00000",
        "# Locate the reference restart set: active archive, else long-term",
        "# storage (where datamgr.py retire moves a retired case).",
        'if [ -d "${ARCHIVE}/${REST_SUBDIR}" ]; then',
        "  RUN_REFDIR=${ARCHIVE}/${REST_SUBDIR}",
        'elif [ -d "${LONG_TERM}/${REST_SUBDIR}" ]; then',
        "  RUN_REFDIR=${LONG_TERM}/${REST_SUBDIR}",
        "else",
        '  echo "ERROR: no restart set for RUN_REFCASE=${RUN_REFCASE} '
        'RUN_REFDATE=${RUN_REFDATE}"',
        '  echo "  looked in: ${ARCHIVE}/${REST_SUBDIR}"',
        '  echo "             ${LONG_TERM}/${REST_SUBDIR}"',
        "  exit 1",
        "fi",
    ]


def _sandbox_branch_var_block(spec):
    """RUN_REFDIR for a case in a sandbox tree. Its own ARCHIVE is the
    record's, so the reference is looked for there (a reference in the same
    record), then in the production archive, then in any sandbox record,
    then in long-term storage -- resolved at build time, like the plain
    block, because generate may run where none of these is mounted."""
    return [
        f"RUN_REFCASE={spec['run_refcase']}",
        f"RUN_REFDATE={spec['run_refdate']}",
        "REST_SUBDIR=${RUN_REFCASE}/rest/${RUN_REFDATE}-00000",
        f"PROD_ARCHIVE={spec.get('_prod_archive') or 'EDIT_ME'}",
        f"SANDBOX={spec.get('_sandbox_root') or 'EDIT_ME'}",
        "# Locate the reference restart set: this record's archive, production,",
        "# any sandbox record, else long-term storage.",
        "RUN_REFDIR=",
        'for d in "${ARCHIVE}" "${PROD_ARCHIVE}" ${SANDBOX}/*/archive "${LONG_TERM}"; do',
        '  if [ -d "${d}/${REST_SUBDIR}" ]; then RUN_REFDIR=${d}/${REST_SUBDIR}; break; fi',
        "done",
        'if [ -z "${RUN_REFDIR}" ]; then',
        '  echo "ERROR: no restart set for RUN_REFCASE=${RUN_REFCASE} '
        'RUN_REFDATE=${RUN_REFDATE}"',
        '  echo "  looked in: ${ARCHIVE}, ${PROD_ARCHIVE}, ${SANDBOX}/*/archive, ${LONG_TERM}"',
        "  exit 1",
        "fi",
    ]


def _build_branch_pre_setup(spec):
    """Lines to insert before cesm_setup for branch/hybrid cases."""
    if spec.get('run_type') not in ('branch', 'hybrid'):
        return []
    return [
        "# -----------------------------------------------------------",
        "# cesm_setup requires RUN_TYPE=startup; switch to branch after",
        "# -----------------------------------------------------------",
        "./xmlchange RUN_TYPE=startup",
    ]


def _build_branch_post_setup(spec, paths):
    """Lines to insert after cesm_setup (and SBATCH patches) for branch/hybrid cases."""
    run_type = spec.get('run_type')
    if run_type not in ('branch', 'hybrid'):
        return []
    retain = spec.get('brnch_retain_casename', 'false').upper()
    rundir = paths.get('rundir', 'EDIT_ME')
    return [
        "",
        "# -----------------------------------------------------------",
        "# copy restart files to rundir",
        "# -----------------------------------------------------------",
        f"cp ${{RUN_REFDIR}}/* {rundir}/${{CASE}}/run",
        "",
        "# -----------------------------------------------------------",
        "# apply branch/hybrid configuration",
        "# -----------------------------------------------------------",
        f"./xmlchange RUN_TYPE={run_type}",
        "./xmlchange CONTINUE_RUN=FALSE",
        f"./xmlchange BRNCH_RETAIN_CASENAME={retain}",
        "./xmlchange RUN_REFCASE=${RUN_REFCASE}",
        "./xmlchange RUN_REFDATE=${RUN_REFDATE}",
    ]


def _build_config_xml_block(cfg, config_type):
    """xmlchange lines a config type needs on every newcase, from
    `cesm_config.<type>.xmlchange` in config_registry.yaml.

    These are the settings each ExoCAM config README lists after
    create_newcase -- for cam_land_fv the landplanet land domain
    (LND_DOMAIN_PATH/LND_DOMAIN_FILE). Without it a land case keeps the stock
    Earth land map (1466 land cells) while the landplanet restart covers all
    3312, and the run dies at startup (found 2026-11-20). Values may use the
    script's shell variables (${EXOCAM}, ${EXORT}); they are double-quoted so
    the shell expands them before xmlchange sees them. Newcase only: a clone
    inherits the source case's XML.
    """
    items = cfg.get('xmlchange') or {}
    if not items:
        return []
    lines = [f"# {config_type} settings (config_registry.yaml cesm_config.{config_type}.xmlchange)"]
    for key, val in items.items():
        lines.append(f'./xmlchange {key}="{val}"')
    return lines


def generate_shell_script(case_name, spec, registry, ic_file, outdir, exoplanet_mod_content):
    """Write <outdir>/<case_name>_build.sh. Return the script path."""
    paths = dict(registry.get('paths', {}))
    # per-matrix path overrides (passed in via spec)
    for k in ['cesm_scripts', 'caseroot', 'rundir', 'archive', 'exocam_root', 'exort_root']:
        if k in spec.get('_paths_override', {}):
            paths[k] = spec['_paths_override'][k]

    config_type = spec['config_type']
    cfg = registry.get('cesm_config', {}).get(config_type, {})

    # Force ozone off unless the matrix asks for it, so a newcase inherits no
    # composition from the shipped namelist. prescribed_ozone_file is the
    # owner key, and the pair is set as a unit: a matrix that names the file
    # owns the whole ozone setting and must supply its own datapath rather
    # than silently keeping the zeroVMR directory; a datapath alone cannot
    # hold ozone on (a stray datapath — e.g. the file deleted per-case via
    # `prescribed_ozone_file: null` — would otherwise suppress the zeroVMR
    # default and silently resurrect the shipped template's ozone). Copied,
    # not mutated in place -- spec is the caller's and is read again for
    # verification and reporting.
    spec = dict(spec)
    nl_cam = dict(spec.get('nl_cam_params') or {})
    if 'prescribed_ozone_file' not in nl_cam:
        if 'prescribed_ozone_datapath' in nl_cam:
            print(f"  WARNING: {case_name}: prescribed_ozone_datapath set "
                  f"without prescribed_ozone_file — the pair is owned as a "
                  f"unit; forcing the zeroVMR no-ozone default for both.")
        nl_cam.update(_zero_ozone_defaults(paths))
    spec['nl_cam_params'] = nl_cam

    exort_pkg   = spec['exort_pkg']
    nlev        = spec['nlev']
    phys        = cfg.get('phys', 'cam4')
    cloud_opts  = '-chem none -microphys mg1' if spec.get('cloud_scheme') == 'mg' else ''
    nadv_opt    = _co2_condense_nadv_opt(spec)
    if nadv_opt:
        cloud_opts = f"{cloud_opts} {nadv_opt}".strip()
    cppdefs_opt = _cppdefs_opt(spec)
    if cppdefs_opt:
        cloud_opts = f"{cloud_opts} {cppdefs_opt}".strip()
    pstd        = compute_pstd_from_spec(spec)

    # solar file: use spec override, or build default from registry
    solar_file = spec.get('exo_solar_file', '')
    if not solar_file:
        stem = SOLAR_FILE_STEMS.get(exort_pkg, exort_pkg)
        solar_file = (f"{paths.get('exort_root','$EXORT')}"
                      f"/data/{inputs_utils.solar_dir(exort_pkg)}/G2V_SUN_{stem}.nc")

    ic_path = resolve_ic_path(ic_file, config_type, paths)

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    script_path = os.path.join(outdir, f"{case_name}_build.sh")

    lines = [
        "#!/bin/bash",
        f"# ExoCAM build script: {case_name}",
        f"# Generated: {now} by build.py",
        f"# VALIDATION: pstd={pstd:.4g}bar | ncdata={ic_file} | nlev={nlev} | exort={exort_pkg}",
        "#",
        "# Review this script before running.",
        "# To run:  bash " + os.path.basename(script_path),
        "# To check syntax only:  bash -n " + os.path.basename(script_path),
        "",
        "set -e   # exit on first error",
        "set -x   # print every command before executing (the log)",
        "",
        f"CASE={case_name}",
        f"CESM_SCRIPTS={paths.get('cesm_scripts', 'EDIT_ME')}",
        f"CASEROOT={paths.get('caseroot', 'EDIT_ME')}",
        f"EXOCAM={paths.get('exocam_root', 'EDIT_ME')}",
        f"EXORT={paths.get('exort_root', 'EDIT_ME')}",
        f"RUNDIR={paths.get('rundir', 'EDIT_ME')}",
        f"ARCHIVE={paths.get('archive', 'EDIT_ME')}",
        f"LONG_TERM={paths.get('long_term', 'EDIT_ME')}",
        f"CONFIG_TYPE={config_type}",
        f"EXORT_PKG={exort_pkg}",
        *(_branch_var_block(spec) if spec.get('run_type') in ('branch', 'hybrid') else []),
        "",
        "# Guard: exort_pkg with '*' suffix indicates custom RT — cannot build via create_newcase",
        "if [[ \"$EXORT_PKG\" == *\\* ]]; then",
        "  echo \"ERROR: EXORT_PKG='$EXORT_PKG' contains '*' — custom RT source cannot be used with create_newcase.\"",
        "  echo \"Use clone mode or manually copy RT files into SourceMods.\"",
        "  exit 1",
        "fi",
        "",
        *_build_required_inputs_block(spec, case_name),
        *_exort_rootdir_guard(spec),
        "# -----------------------------------------------------------",
        "# STEP 1: create case",
        "# -----------------------------------------------------------",
        "cd ${CESM_SCRIPTS}",
        (f"./create_newcase -case ${{CASEROOT}}/${{CASE}}"
         f" -res {cfg.get('res','EDIT_ME')}"
         f" -mach {spec['mach']}"
         f" -compset {cfg.get('compset','EDIT_ME')}"),
        "",
        "# -----------------------------------------------------------",
        "# STEP 2: copy ExoCAM SourceMods and namelists",
        "# -----------------------------------------------------------",
        "cd ${CASEROOT}/${CASE}",
        *_sandbox_dirs_block(spec),
        # ExoCAM 2.0 layout: a config with a COMPONENTS file is assembled from
        # the shared tree plus its own files; any other config is copied whole.
        "if [ -f ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/COMPONENTS ]; then",
        "  sh ${EXOCAM}/cesm1.2.1/install_sourcemods.sh ${CONFIG_TYPE} ${CASEROOT}/${CASE}/SourceMods",
        "else",
        "  cp -r ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/SourceMods .",
        "fi",
        # Shared namelists (Phase 1 step 6): the shared files plus the config's
        # own lines, after SourceMods (its ozone check reads exoplanet_mod).
        "if [ -f ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/COMPONENTS ] && [ -f ${EXOCAM}/cesm1.2.1/install_namelists.sh ]; then",
        "  sh ${EXOCAM}/cesm1.2.1/install_namelists.sh ${CONFIG_TYPE} ${CASEROOT}/${CASE}",
        "else",
        "  cp    ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/namelist_files/* .",
        "fi",
        "",
        "# -----------------------------------------------------------",
        "# STEP 3: install modified exoplanet_mod.F90 and update paths",
        "# -----------------------------------------------------------",
        *_heredoc_exoplanet_mod(exoplanet_mod_content),
        *_heredoc_overlay(spec.get('_overlay')),
        *_provenance_block(case_name, spec, spec.get('_overlay'), spec.get('_matrix_file')),
        "",
        "# Set ncdata in user_nl_cam (upsert + verify)",
        *_nl_upsert_verified_lines('ncdata', ic_path, label=case_name),
        *_build_nl_upsert_block(spec),
        *_build_albedo_block(spec, case_name),
        *_build_clm_update_block(spec, paths, label=case_name),
        *_build_docn_update_block(spec),
        "",
        "# Update solar file path in exoplanet_mod.F90",
        f"sed -i -E \"/^[[:space:]]*!/! s|exo_solar_file[[:space:]]*=[[:space:]]*'[^']*'|exo_solar_file = '{_sed_escape_replacement(solar_file)}'|\" "
        "SourceMods/src.share/exoplanet_mod.F90",
        "",
        "# -----------------------------------------------------------",
        "# STEP 4: processor counts",
        "# -----------------------------------------------------------",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ATM -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_LND -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ICE -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_OCN -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_GLC -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ROF -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_WAV -val {spec['ntasks']}",
        *_exort_threads_lines(spec),
        "",
        "# -----------------------------------------------------------",
        "# STEP 5: run length and CAM configuration",
        "# -----------------------------------------------------------",
        f"./xmlchange STOP_OPTION={spec['stop_option']}",
        f"./xmlchange STOP_N={spec['stop_n']}",
        f"./xmlchange REST_OPTION={spec['rest_option']}",
        f"./xmlchange REST_N={spec['rest_n']}",
        f"./xmlchange RESUBMIT={spec['resubmit']}",
        *([ f"./xmlchange RUN_STARTDATE={spec['run_startdate']}" ]
          if spec.get('run_startdate') else []),
        (f"./xmlchange CAM_CONFIG_OPTS="
         f"\"-nlev {nlev} -phys {phys}"
         + (f" {cloud_opts}" if cloud_opts else "")
         + f" -usr_src ${{EXORT}}/3dmodels/src.cam.{exort_pkg}\""),
        *_build_config_xml_block(cfg, config_type),
        "",
        *_build_branch_pre_setup(spec),
        "# -----------------------------------------------------------",
        "# STEP 6: cesm_setup",
        "# -----------------------------------------------------------",
        "./cesm_setup",
        *_build_run_script_block(spec),
        *_build_branch_post_setup(spec, paths),
        "",
        *_build_compile_block(7),
    ]

    with open(script_path, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    os.chmod(script_path, 0o755)
    return script_path


def generate_clone_script(case_name, spec, registry, ic_file, outdir, exoplanet_mod_content):
    """
    Write <outdir>/<case_name>_build.sh using create_clone instead of create_newcase.
    Steps 3-8 are identical to generate_shell_script; Steps 1-2 are replaced by
    create_clone + cd into the new case (SourceMods and namelists are inherited).
    """
    paths = dict(registry.get('paths', {}))
    for k in ['cesm_scripts', 'caseroot', 'rundir', 'archive', 'exocam_root', 'exort_root']:
        if k in spec.get('_paths_override', {}):
            paths[k] = spec['_paths_override'][k]

    clone_of    = spec['clone']
    clone_root  = _clone_source_root(spec, registry, spec.get('_paths_override'))
    # Only a clone whose source lives elsewhere (a sandbox case cloned from
    # production) names a second root; every other script is unchanged.
    split_root  = bool(clone_root) and clone_root != paths.get('caseroot', '')
    config_type = spec.get('config_type', '')
    exort_pkg   = spec.get('exort_pkg', '')
    nlev        = spec.get('nlev', '?')
    pstd        = compute_pstd_from_spec(spec) if config_type else None

    # solar_file: only override if explicitly set in spec — never construct a default for clones
    solar_file = spec.get('exo_solar_file', '')

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    script_path = os.path.join(outdir, f"{case_name}_build.sh")

    pstd_label = f"{pstd:.4g}bar" if pstd else "inherited"
    ic_label   = ic_file if ic_file else "inherited"

    lines = [
        "#!/bin/bash",
        f"# ExoCAM clone build script: {case_name}",
        f"# Cloned from: {clone_of}",
        f"# Generated: {now} by build.py",
        f"# VALIDATION: pstd={pstd_label} | ncdata={ic_label} | nlev={nlev} | exort={exort_pkg}",
        "#",
        "# Review this script before running.",
        "# To run:  bash " + os.path.basename(script_path),
        "# To check syntax only:  bash -n " + os.path.basename(script_path),
        "",
        "set -e   # exit on first error",
        "set -x   # print every command before executing (the log)",
        "",
        f"CASE={case_name}",
        f"CLONE_OF={clone_of}",
        f"CESM_SCRIPTS={paths.get('cesm_scripts', 'EDIT_ME')}",
        f"CASEROOT={paths.get('caseroot', 'EDIT_ME')}",
        f"EXOCAM={paths.get('exocam_root', 'EDIT_ME')}",
        f"EXORT={paths.get('exort_root', 'EDIT_ME')}",
        f"RUNDIR={paths.get('rundir', 'EDIT_ME')}",
        f"ARCHIVE={paths.get('archive', 'EDIT_ME')}",
        f"LONG_TERM={paths.get('long_term', 'EDIT_ME')}",
        *([f"CLONE_ROOT={clone_root}"] if split_root else []),
        *(_branch_var_block(spec) if spec.get('run_type') in ('branch', 'hybrid') else []),
        "",
        *_build_required_inputs_block(spec, case_name),
        "# -----------------------------------------------------------",
        "# STEP 1: create clone",
        "# -----------------------------------------------------------",
        "cd ${CESM_SCRIPTS}",
        ("./create_clone -clone ${CLONE_ROOT}/${CLONE_OF} -case ${CASEROOT}/${CASE}"
         if split_root else
         "./create_clone -clone ${CASEROOT}/${CLONE_OF} -case ${CASEROOT}/${CASE}"),
        "",
        "# -----------------------------------------------------------",
        "# STEP 2: install modified exoplanet_mod.F90 and update paths",
        "# -----------------------------------------------------------",
        "cd ${CASEROOT}/${CASE}",
        *_sandbox_dirs_block(spec),
        *_heredoc_exoplanet_mod(exoplanet_mod_content),
        *_heredoc_overlay(spec.get('_overlay')),
        *_provenance_block(case_name, spec, spec.get('_overlay'), spec.get('_matrix_file')),
        *(_build_usr_src_fix_block() if exort_pkg.endswith('*') else []),
    ]

    if ic_file:
        ic_path = resolve_ic_path(ic_file, config_type, paths)
        lines += [
            "",
            "# Set ncdata in user_nl_cam (upsert + verify)",
            *_nl_upsert_verified_lines('ncdata', ic_path, label=case_name),
        ]

    lines += [
        *_build_nl_upsert_block(spec),
        *_build_albedo_block(spec, case_name),
        *_build_clm_update_block(spec, paths, label=case_name),
        *_build_docn_update_block(spec),
    ]

    if solar_file:
        lines += [
            "",
            "# Update solar file path in exoplanet_mod.F90",
            f"sed -i -E \"/^[[:space:]]*!/! s|exo_solar_file[[:space:]]*=[[:space:]]*'[^']*'|exo_solar_file = '{_sed_escape_replacement(solar_file)}'|\" "
            "SourceMods/src.share/exoplanet_mod.F90",
        ]

    lines += [
        "",
        "# -----------------------------------------------------------",
        "# STEP 3: processor counts",
        "# -----------------------------------------------------------",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ATM -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_LND -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ICE -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_OCN -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_GLC -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_ROF -val {spec['ntasks']}",
        f"./xmlchange -file env_mach_pes.xml -id NTASKS_WAV -val {spec['ntasks']}",
        "",
        "# -----------------------------------------------------------",
        "# STEP 4: run length and CAM configuration",
        "# -----------------------------------------------------------",
        f"./xmlchange STOP_OPTION={spec['stop_option']}",
        f"./xmlchange STOP_N={spec['stop_n']}",
        f"./xmlchange REST_OPTION={spec['rest_option']}",
        f"./xmlchange REST_N={spec['rest_n']}",
        f"./xmlchange RESUBMIT={spec['resubmit']}",
        *([ f"./xmlchange RUN_STARTDATE={spec['run_startdate']}" ]
          if spec.get('run_startdate') else []),
    ]

    lines += [
        "",
        *_build_branch_pre_setup(spec),
        "# -----------------------------------------------------------",
        "# STEP 5: cesm_setup",
        "# -----------------------------------------------------------",
        "./cesm_setup",
        *_build_run_script_block(spec),
        *_build_branch_post_setup(spec, paths),
        "",
        *_build_compile_block(6),
    ]

    with open(script_path, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    os.chmod(script_path, 0o755)
    return script_path


def cmd_generate(args):
    exp_matrices_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'exp_matrices')

    if args.list:
        yamls = sorted(f for f in os.listdir(exp_matrices_dir)
                       if f.endswith('.yaml')) if os.path.isdir(exp_matrices_dir) else []
        if yamls:
            print('\n'.join(yamls))
        else:
            print(f"No .yaml files found in {exp_matrices_dir}")
        sys.exit(0)

    if not args.matrix:
        sys.exit("error: the following arguments are required: matrix")

    # Resolve every matrix path up front so a typo aborts before any work.
    matrix_paths = []
    for m in args.matrix:
        if os.path.exists(m):
            matrix_paths.append(m)
            continue
        candidate = os.path.join(exp_matrices_dir, m)
        if os.path.exists(candidate):
            matrix_paths.append(candidate)
        else:
            sys.exit(f"matrix file not found: {m}\n"
                     f"  also checked: {candidate}")

    verify_only = getattr(args, 'verify', False)

    # Package-wide tallies across all matrices for the final summary/exit code.
    grand_generated = 0
    grand_errors = 0
    grand_named = 0
    grand_verify_failed = 0
    grand_verify_warned = 0

    multi = len(matrix_paths) > 1
    for matrix_path in matrix_paths:
        if multi:
            print(f"\n=== {matrix_path} ===")
        g, e, n, vf, vw = _generate_one_matrix(
            matrix_path, args, exp_matrices_dir, verify_only)
        grand_generated += g
        grand_errors += e
        grand_named += n
        grand_verify_failed += vf
        grand_verify_warned += vw

    if verify_only:
        summary = (f"\nVerify total: {grand_named - grand_verify_failed} OK, "
                   f"{grand_verify_failed} failed of {grand_named} case(s) "
                   f"across {len(matrix_paths)} matrix file(s).")
        if grand_verify_warned:
            summary += f" {grand_verify_warned} case(s) raised warnings."
        print(summary + " No scripts generated.")
        return EXIT_FAILED if grand_verify_failed else EXIT_OK

    print(f"\nTotal: {grand_generated} script(s) generated, {grand_errors} "
          f"case(s) skipped due to errors across {len(matrix_paths)} matrix file(s).")
    # A case skipped for errors is a failure of the request, not a note —
    # exit 1 so a wrapping script sees it (same as --verify already did).
    return EXIT_FAILED if grand_errors else EXIT_OK


def _generate_one_matrix(matrix_file, args, exp_matrices_dir, verify_only):
    """Process a single experiment matrix. Returns
    (generated, errors_total, named, verify_failed, verify_warned)."""
    matrix = load_yaml(matrix_file)

    registry_path = matrix.get('config_registry')
    if not registry_path:
        sys.exit("experiment matrix must specify 'config_registry' path")
    if not os.path.exists(registry_path):
        sys.exit(f"config_registry not found: {registry_path}")
    registry = load_yaml(registry_path)

    # matrix-level path overrides
    paths_override = matrix.get('paths', {}) or {}

    # A sandbox matrix (`sandbox: <record>`, owner decision 2026-11-22) builds
    # every case in <paths.sandbox>/<record>/{cases,rundir,archive}, one tree
    # per dev record (manage_utils.record_paths). Its cases still clone from
    # wherever their source lives (_clone_source_root).
    record = matrix.get('sandbox')
    sandbox_root = (registry.get('paths', {}) or {}).get('sandbox')
    if record is not None:
        if not valid_record(record):
            sys.exit(f"sandbox: {record!r} is not a record name "
                     "(letters, digits, '.', '_' or '-'; no leading dot)")
        if not sandbox_root:
            sys.exit("the matrix names `sandbox:` but config_registry.yaml "
                     "has no paths.sandbox")
        clash = [k for k in ('caseroot', 'rundir', 'archive') if paths_override.get(k)]
        if clash:
            sys.exit("a sandbox matrix places its own cases; drop "
                     + ", ".join(f"paths.{k}" for k in clash))
        rp = record_paths(registry['paths'], record)
        paths_override = dict(paths_override,
                              **{k: rp[k] for k in ('caseroot', 'rundir', 'archive')})

    # Apply registry defaults for run fields not set in the matrix base.
    reg_defaults = registry.get('defaults', {}) or {}
    base = matrix.get('base', {})
    for key, val in reg_defaults.items():
        if key not in base:
            base[key] = val

    cases = matrix.get('cases', [])

    scripts_dir = args.scripts_dir
    if record is not None and scripts_dir == DEFAULT_SCRIPTS_DIR:
        # Its scripts and build logs live in the sandbox tree too.
        scripts_dir = os.path.join(sandbox_root, record, 'build_scripts')
    if record is None or not verify_only:
        os.makedirs(scripts_dir, exist_ok=True)

    generated = []
    errors_total = 0
    verify_failed = 0
    verify_warned = 0

    for case_def in cases:
        case_name = case_def.get('name')
        if not case_name:
            print("WARNING: case missing 'name', skipping", file=sys.stderr)
            continue

        spec = resolve_case(base, case_def)
        # This case's roots: its RT package's checkouts (registry
        # package_roots), then the matrix's paths: block on top.
        case_override = case_paths_override(registry, spec, paths_override)
        spec['_paths_override'] = case_override
        spec['_matrix_file'] = matrix_file
        spec['_matrix_dir'] = os.path.dirname(os.path.abspath(matrix_file))
        spec['_sandbox_record'] = record
        spec['_sandbox_root'] = sandbox_root
        spec['_prod_archive'] = (registry.get('paths', {}) or {}).get('archive')

        # Each side keeps its own: a sandbox tree holds only sbx_ cases.
        if record is not None and not is_sandbox_case(case_name):
            print(f"\nERROR: {case_name}\n  - a sandbox matrix (sandbox: {record}) "
                  f"builds only {SANDBOX_PREFIX}<record>_<tag> cases")
            if verify_only:
                verify_failed += 1
            else:
                errors_total += 1
            continue
        if record is None and sandbox_root and is_sandbox_case(case_name):
            print(f"  WARNING: {case_name}: a {SANDBOX_PREFIX} case in a matrix with no "
                  f"`sandbox:` record builds in the production directories; name the "
                  f"record (sandbox: <id>) to build it in {sandbox_root}/<id>/")

        # Source overlay (sandbox trials): read, render overlay_set, and check
        # the stock base wherever the starting SourceMods are readable.
        overlay, o_errors = plan_overlay(spec)
        o_stale, o_checked = _overlay_stale_errors(
            overlay, _stock_sourcemods_dir(spec, registry, case_override))
        o_errors += o_stale
        spec['_overlay'] = overlay
        o_notes = []
        if overlay:
            o_notes.append(_overlay_summary(overlay))
            if not o_checked:
                o_notes.append("overlay stale-base check deferred to build time "
                               "(stock SourceMods not readable here)")

        # Generated inputs: resolve star / ic_template into the effective
        # exo_solar_file / ncdata and the required-inputs plan. Runs only
        # once the type tags pass (it computes the total pressure); a type
        # failure is reported by verify_case/validate_case below instead.
        d_warnings, d_errors = [], []
        if not _type_errors(spec):
            d_warnings, d_errors = apply_inputs(
                spec, registry, _effective_paths(registry, case_override))

        # The config's exoplanet_mod.F90 a newcase starts from, in this case's
        # ExoCAM checkout (an `exort` case: the 2.0 one, via package_roots).
        exocam_root = (case_override.get('exocam_root')
                       or (registry.get('paths', {}) or {}).get('exocam_root', ''))
        template_base = f"{exocam_root}/cesm1.2.1/configs" if exocam_root else None
        src_config = str(spec.get('config_type', '')).replace('_ne5', '').replace('_ne16', '')
        newcase_template = (config_exoplanet_template(template_base, src_config)
                            if template_base and src_config else None)
        o_errors += _exort_v2_errors(spec, newcase_template)
        o_errors += _exort_rootdir_errors(
            spec, _effective_paths(registry, case_override).get('exort_root'))
        if spec.get('clone'):
            croot = _clone_source_root(spec, registry, case_override)
            cpl_files = ([os.path.join(croot, str(spec['clone']), 'user_nl_cpl')]
                         if croot else [])
        else:
            cpl_files = config_cpl_files(exocam_root, src_config) if exocam_root else []
        d_warnings += _orbit_ignored_warnings(spec, cpl_files)

        if verify_only:
            paths = dict(registry.get('paths', {}))
            for k in ['cesm_scripts', 'caseroot', 'rundir', 'archive', 'exocam_root', 'exort_root']:
                if k in case_override:
                    paths[k] = case_override[k]
            # Type + nc-file checks run first: they degrade gracefully on bad
            # input, whereas validate_case coerces values to float and would
            # raise on a mistyped numeric. Only run validate_case if types pass.
            v_errors, v_warnings, v_notes = verify_case(spec, registry, paths)
            if not v_errors:
                try:
                    v_errors = validate_case(spec, registry)
                except (ValueError, TypeError) as exc:
                    v_errors = [f"validation crashed (likely a bad value): {exc}"]
            v_errors = d_errors + o_errors + v_errors
            v_warnings = d_warnings + v_warnings
            v_notes = [f"generated: {it.summary} -> {it.path}"
                       for it in spec.get('_inputs') or []] + o_notes + v_notes
            if v_warnings:
                verify_warned += 1
            if v_errors:
                verify_failed += 1
                print(f"\nFAIL: {case_name}")
                for e in v_errors:
                    print(f"  - {e}")
            else:
                tags = []
                if v_warnings:
                    tags.append(f"{len(v_warnings)} warning(s)")
                if v_notes:
                    tags.append(f"{len(v_notes)} skipped")
                print(f"OK:   {case_name}" + (f"  ({', '.join(tags)})" if tags else ""))
            for w in v_warnings:
                print(f"  ! {w}")
            for n in v_notes:
                print(f"  · {n}")
            continue

        errors = d_errors + o_errors + validate_case(spec, registry)
        if errors:
            print(f"\nERROR: {case_name}")
            for e in errors:
                print(f"  - {e}")
            errors_total += 1
            continue
        for w in d_warnings:
            print(f"  WARNING: {case_name}: {w}")
        for it in spec.get('_inputs') or []:
            print(f"  generated: {case_name}: {it.summary}")
        for n in o_notes:
            print(f"  {case_name}: {n}")

        is_clone = bool(spec.get('clone'))

        # IC file: required for newcase; for clone, only if ncdata is explicitly in spec
        ic_file = None
        if not is_clone:
            ic_file, _ = find_ic_file(spec, registry)
        elif spec.get('ncdata'):
            ic_file, _ = find_ic_file(spec, registry)
        else:
            # A clone that names no ncdata keeps whatever IC the clone source's
            # user_nl_cam hardcodes. That is legitimate (a clone of a case with
            # the right IC) but it is also how exovolc_hab1_control_actest ran
            # hab1 on hab2's atmosphere: nothing is emitted, so nothing can
            # fail. Say so at generate time — this is the one silent path left.
            print(f"  WARNING: {case_name}: clone sets no 'ncdata' — the case "
                  f"will inherit the IC hardcoded in {spec.get('clone')}'s "
                  f"user_nl_cam. Set ncdata explicitly if that is not intended.")

        # find and render exoplanet_mod.F90 template into memory
        if is_clone:
            # use the source case's exoplanet_mod.F90 as the template so any
            # custom parameter baselines in the clone source are preserved
            caseroot  = _clone_source_root(spec, registry, case_override)
            clone_of  = spec.get('clone', '')
            template_path = os.path.join(
                caseroot, clone_of, 'SourceMods', 'src.share', 'exoplanet_mod.F90'
            ) if caseroot and clone_of else None
        else:
            template_path = newcase_template

        if template_path and os.path.exists(template_path):
            unmatched = _unmatched_exo_params(template_path, spec)
            if unmatched:
                print(f"  WARNING: {case_name}: {', '.join(unmatched)} not declared "
                      f"in {template_path} — the matrix setting has no effect.")
            exoplanet_mod_content = render_exoplanet_mod(template_path, spec, is_clone=is_clone)
        else:
            problem = _missing_template_error(spec, is_clone, template_path)
            if problem:
                print(f"\nERROR: {case_name}")
                print(f"  - {problem}")
                errors_total += 1
                continue
            print(f"  WARNING: {case_name}: clone source exoplanet_mod.F90 not "
                  f"readable ({template_path}); the matrix sets no exoplanet_mod "
                  f"parameters, so the clone inherits it unchanged.")
            exoplanet_mod_content = None

        if is_clone:
            script_path = generate_clone_script(
                case_name, spec, registry, ic_file, scripts_dir, exoplanet_mod_content
            )
        else:
            script_path = generate_shell_script(
                case_name, spec, registry, ic_file, scripts_dir, exoplanet_mod_content
            )
        generated.append((case_name, script_path))
        print(f"Generated: {script_path}")

    named = sum(1 for c in cases if c.get('name'))
    if verify_only:
        summary = (f"\nVerify: {named - verify_failed} OK, {verify_failed} failed "
                   f"of {named} case(s).")
        if verify_warned:
            # Warnings are questions for the user, not verdicts — they never
            # affect the exit code.
            summary += f" {verify_warned} case(s) raised warnings."
        print(summary + " No scripts generated.")
    else:
        print(f"\n{len(generated)} script(s) generated, {errors_total} "
              f"case(s) skipped due to errors.")

    return len(generated), errors_total, named, verify_failed, verify_warned


def _matrix_context(matrix_file):
    """Load a matrix and its registry the way _generate_one_matrix does.
    Returns (registry, base, cases, paths_override)."""
    matrix = load_yaml(matrix_file)
    registry_path = matrix.get('config_registry')
    if not registry_path:
        sys.exit("experiment matrix must specify 'config_registry' path")
    if not os.path.exists(registry_path):
        sys.exit(f"config_registry not found: {registry_path}")
    registry = load_yaml(registry_path)
    paths_override = matrix.get('paths', {}) or {}
    reg_defaults = registry.get('defaults', {}) or {}
    base = matrix.get('base', {})
    for key, val in reg_defaults.items():
        if key not in base:
            base[key] = val
    return registry, base, matrix.get('cases', []), paths_override


_DERIVE_ORDER = {'solar': 0, 'albedo': 1, 'ic': 2}


def cmd_prep(args):
    """Materialize the generated inputs a matrix needs (run on the HPC).

    For every selected case, resolve the generated inputs (star -> solar file ->
    albedos; ic_template -> ncdata) and check whether each product exists
    under paths.generated_inputs. Present products are left alone; missing ones
    are made under --execute, in dependency order, one engine call each, each
    written to a temporary sibling and renamed at the end, with a
    <file>.prep.yaml manifest beside it. Nothing is ever overwritten -- delete
    a product to have it remade.

    Preview (default) lists present / MISSING per product and exits 0; a
    matrix that asks for something impossible is an error either way.
    """
    outcome = Outcome()
    exp_matrices_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'exp_matrices')
    matrix_paths = []
    for m in args.matrix:
        if os.path.exists(m):
            matrix_paths.append(m)
            continue
        candidate = os.path.join(exp_matrices_dir, m)
        if not os.path.exists(candidate):
            sys.exit(f"matrix file not found: {m}\n  also checked: {candidate}")
        matrix_paths.append(candidate)

    wanted = set(args.case or [])
    prefix = (args.prefix or '').lower()
    todo = {}          # path -> (InputProduct, [case names])
    paths_for = {}     # path -> paths dict to build it with
    for matrix_path in matrix_paths:
        registry, base, cases, paths_override = _matrix_context(matrix_path)
        print(f"=== {matrix_path}")
        for case_def in cases:
            case_name = case_def.get('name')
            if not case_name:
                continue
            if wanted and case_name not in wanted:
                continue
            if prefix and not case_name.lower().startswith(prefix):
                continue
            spec = resolve_case(base, case_def)
            spec['_paths_override'] = case_paths_override(registry, spec, paths_override)
            paths = _effective_paths(registry, spec['_paths_override'])
            terrs = _type_errors(spec)
            if terrs:
                print(f"ERROR: {case_name}")
                for e in terrs:
                    print(f"  - {e}")
                outcome.fail()
                continue
            warnings, errors = apply_inputs(spec, registry, paths)
            if errors:
                print(f"ERROR: {case_name}")
                for e in errors:
                    print(f"  - {e}")
                outcome.fail()
                continue
            items = spec.get('_inputs') or []
            print(f"{case_name}: " + (f"{len(items)} input(s) to generate" if items else "nothing to generate"))
            for w in warnings:
                print(f"  ! {w}")
            for it in items:
                state = 'present' if os.path.isfile(it.path) else 'MISSING'
                print(f"  [{state:7s}] {it.kind:6s} {it.path}")
                print(f"            {it.summary}")
                if it.path not in todo:
                    todo[it.path] = (it, [])
                    paths_for[it.path] = paths
                todo[it.path][1].append(case_name)

    missing = [t for t in sorted(todo.values(), key=lambda t: (_DERIVE_ORDER[t[0].kind], t[0].path))
               if not os.path.isfile(t[0].path)]
    present = len(todo) - len(missing)
    print(f"\n{len(todo)} distinct product(s): {present} present, {len(missing)} missing.")
    if not missing:
        return outcome.exit_code()
    if not args.execute:
        print("(preview only -- rerun with --execute to make the missing products)")
        return outcome.exit_code()

    for it, users in missing:
        print(f"\ngenerating {it.kind}: {it.path}")
        print(f"  for: {', '.join(users)}")
        try:
            inputs_utils.make_product(it, paths_for[it.path], verbose=True)
            print(f"  done: {it.path}")
        except inputs_utils.InputSpecError as e:
            print(f"  ERROR: {e}")
            outcome.fail()
        except Exception as e:  # an engine crashed; report, keep going
            print(f"  ERROR: {type(e).__name__}: {e}")
            outcome.fail()
    return outcome.exit_code()


def cmd_make(args):
    import glob

    no_build = getattr(args, 'no_build', False)
    if no_build and getattr(args, 'send_it', False):
        sys.exit("ERROR: --no-build cannot be combined with --send-it "
                 "(an uncompiled case has nothing to submit).")

    scripts_dir = args.scripts_dir
    pattern = os.path.join(scripts_dir, '*_build.sh')
    all_scripts = sorted(glob.glob(pattern))

    if args.names:
        wanted = []
        for name in args.names:
            wanted.append(name if name.endswith('_build.sh') else f"{name}_build.sh")
        by_basename = {os.path.basename(s): s for s in all_scripts}
        all_scripts = []
        missing = []
        for basename in wanted:
            script_path = by_basename.get(basename)
            if script_path:
                all_scripts.append(script_path)
            else:
                missing.append(basename)
        if missing:
            sys.exit(f"Scripts not found in {scripts_dir}: {', '.join(missing)}")
    elif args.prefix:
        prefix_lower = args.prefix.lower()
        all_scripts = [s for s in all_scripts
                       if os.path.basename(s).lower().startswith(prefix_lower)]
    elif not args.all:
        if not all_scripts:
            sys.exit(f"No *_build.sh scripts found in {scripts_dir}")
        print(f"{len(all_scripts)} script(s) in {scripts_dir}:")
        for s in all_scripts:
            print(f"  {os.path.basename(s)}")
        print("\nNo NAME, --prefix, or --all given — nothing will be run. "
              "Pass --all to run every script above, or list names / use --prefix to select a subset.")
        return

    if not all_scripts:
        sys.exit(f"No matching *_build.sh scripts found in {scripts_dir}")

    if no_build:
        stale = [os.path.basename(s) for s in all_scripts
                 if 'CASEMGR_SKIP_BUILD' not in open(s).read()]
        if stale:
            sys.exit("ERROR: --no-build requires scripts with the skip-build guard; "
                     "these predate it and would compile anyway:\n  "
                     + "\n  ".join(stale)
                     + "\nRegenerate them with `build.py generate`.")

    send_it = getattr(args, 'send_it', False)
    print("Scripts to run:")
    for s in all_scripts:
        print(f"  {os.path.basename(s)}")
    if no_build:
        print("\n--no-build: cases will be created and configured but NOT compiled.")
    if send_it:
        print("\n--send-it: each case that builds is then submitted with sbatch.")
    print()

    # Preview unless --execute: it is the confirmation (no [yes/no] prompt
    # since 2026-11, the same rule as every other acting verb).
    if not args.execute:
        print("(preview only — rerun with --execute to run these scripts"
              + (" and submit each case" if send_it else "") + ")")
        return EXIT_OK
    print(f"Running {len(all_scripts)} script(s) (--execute).")

    logs_dir = os.path.join(scripts_dir, 'logs')
    os.makedirs(logs_dir, exist_ok=True)
    print(f"Logs: {logs_dir}/<case>.build.<timestamp>.log, streamed while each "
          f"script runs (tail -f to watch); <case>.build.log -> latest attempt.\n")

    passed = []
    failed = []

    run_env = dict(os.environ)
    if no_build:
        run_env['CASEMGR_SKIP_BUILD'] = '1'

    t_start = datetime.datetime.now()

    for script_path in all_scripts:
        basename = os.path.basename(script_path)
        # strip _build.sh suffix to get case name
        case_name = basename[:-len('_build.sh')]
        # Per-attempt log, streamed while the script runs; <case>.build.log
        # stays valid as a symlink to the latest attempt.
        log_path, latest = _attempt_log_path(logs_dir, f"{case_name}.build")
        label = "Creating" if no_build else "Building"
        print(f"{label}: {case_name} ... ", end='', flush=True)
        try:
            rc = _run_streaming(['bash', script_path], os.getcwd(), log_path, env=run_env)
        except OSError as e:
            print(f"FAILED to launch: {e}")
            failed.append(case_name)
            continue
        _point_latest(latest, log_path)
        if rc == 0:
            print("OK")
            passed.append(case_name)
        else:
            print(f"FAILED (see {log_path})")
            failed.append(case_name)

    t_end = datetime.datetime.now()
    elapsed = t_end - t_start
    total_seconds = int(elapsed.total_seconds())
    elapsed_str = f"{total_seconds // 3600}h {(total_seconds % 3600) // 60}m {total_seconds % 60}s"

    print(f"\n{len(passed)} passed, {len(failed)} failed.")
    print(f"Started:  {t_start.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Finished: {t_end.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Elapsed:  {elapsed_str}")
    if failed:
        for name in failed:
            print(f"  FAILED: {name}")

    if no_build and passed:
        print("\nNOTE: cases were set up but not compiled. After editing SourceMods, run:")
        print(f"  build.py rebuild {' '.join(passed[:3])}"
              f"{' ...' if len(passed) > 3 else ''} --execute")

    submit_failed = 0
    if getattr(args, 'send_it', False) and passed:
        submit_failed = _cmd_send_it(passed, scripts_dir, all_scripts)

    # Build failures and submission failures are both failures of the request.
    return EXIT_FAILED if (failed or submit_failed) else EXIT_OK


_SEND_IT_VERBS = [
    'Launching', 'Shredding', 'Hucking', 'Schussing',
    'Slaloming', 'Sending', 'Jibbing', 'Carving', 'Ripping',
]
_VERB_WIDTH = max(len(v) for v in _SEND_IT_VERBS)


def _extract_caseroot(script_path):
    """Return the CASEROOT= value from a *_build.sh script, or None."""
    with open(script_path) as f:
        for line in f:
            m = re.match(r'^CASEROOT=(.+)', line)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    return None


def _cmd_send_it(passed_cases, scripts_dir, all_scripts):
    """sbatch every passed case. Returns the number that could not be submitted."""
    script_map = {
        os.path.basename(s)[:-len('_build.sh')]: s for s in all_scripts
    }
    bar = '━' * 40
    print(f"\n  SEND IT")
    print(bar)
    submitted = 0
    not_submitted = 0
    for case_name in passed_cases:
        verb = random.choice(_SEND_IT_VERBS)
        script_path = script_map.get(case_name)
        if not script_path:
            print(f"  {'ERROR':<{_VERB_WIDTH}}  {case_name} → script not found, skipping")
            not_submitted += 1
            continue
        caseroot_base = _extract_caseroot(script_path)
        if not caseroot_base:
            print(f"  {'ERROR':<{_VERB_WIDTH}}  {case_name} → CASEROOT not found in script, skipping")
            not_submitted += 1
            continue
        caseroot = os.path.join(caseroot_base, case_name)
        ok, detail = submit_case(caseroot, case_name, verb='make --send-it')
        if not ok:
            print(f"  {'ERROR':<{_VERB_WIDTH}}  {case_name} → {detail}")
            not_submitted += 1
            continue
        print(f"  {verb:<{_VERB_WIDTH}}  {case_name} → job {detail}")
        submitted += 1
    print(bar)
    print(f"  {submitted} job{'s' if submitted != 1 else ''} submitted"
          + (f", {not_submitted} NOT submitted (see ERROR lines)." if not_submitted else "."))
    return not_submitted


def _parse_patch_pairs(items):
    """Parse ['VAR=VALUE', ...] into an ordered dict, validating against
    EXO_PARAMS and PARAM_TYPES. Exits on unknown param, bad format, or type
    mismatch -- the same type tags --verify enforces on the matrix."""
    updates = {}
    for item in (items or []):
        if '=' not in item:
            sys.exit(f"ERROR: --set requires VAR=VALUE format, got: {item!r}")
        var, _, val = item.partition('=')
        var, val = var.strip(), val.strip()
        if not var:
            sys.exit(f"ERROR: empty variable name in --set {item!r}")
        if var not in EXO_PARAMS:
            sys.exit(f"ERROR: {var!r} is not a known exoplanet_mod parameter "
                     f"(not in EXO_PARAMS).")
        type_tag = PARAM_TYPES.get(var)
        if type_tag:
            reason = _check_type(val, type_tag)
            if reason:
                sys.exit(f"ERROR: --set {var}={val!r}: {reason}")
        updates[var] = val
    if not updates:
        sys.exit("ERROR: patch requires at least one --set VAR=VALUE.")
    return updates


def cmd_patch(args):
    # Validate the flags before touching the registry, so a malformed --set
    # reports the real problem rather than a missing-caseroot error.
    updates = _parse_patch_pairs(args.set)

    paths = load_paths(args)
    caseroot = paths.get('caseroot', '')
    if not caseroot:
        sys.exit("ERROR: caseroot path not configured.")

    cases = _require_cases(discover_cases(paths), args)
    if not cases:
        return

    # Gas bars are the only EXO_PARAMS coupled to another rendered value:
    # exo_n2bar was computed at generate time as target - sum(gases). Patching a
    # gas in place leaves n2bar fixed, so total surface pressure shifts by the
    # delta. Harmless at ppm (the model self-adjusts); not at 0.1 bar. Warn with
    # the magnitude rather than refusing -- the caller decides.
    gas_touched = [g for g in updates if g in GAS_BAR_PARAMS]
    if gas_touched:
        print("  WARNING: patching gas bar param(s): " + ', '.join(gas_touched))
        print("           exo_n2bar is NOT recomputed; total surface pressure "
              "shifts by the delta.")
        print("           Safe at trace (ppm) magnitudes. For a composition "
              "change, regenerate instead.\n")

    from runmgr import _probe_status

    outcome = Outcome()
    actions, flagged = [], []
    for case in cases:
        case_dir = os.path.join(case_root(paths, 'caseroot', case), case)
        exo_path = os.path.join(case_dir, EXO_MOD_RELPATH)
        if not os.path.exists(exo_path):
            print(f"  {case}: ERROR: not found: {EXO_MOD_RELPATH}")
            outcome.fail()
            continue

        new_text, applied = patch_exoplanet_mod(exo_path, updates)
        missing = [p for p in updates if p not in applied]
        if missing:
            print(f"  {case}: ERROR: no active parameter line for: "
                  f"{', '.join(missing)}")
            outcome.fail()
            continue

        status = _probe_status(case_dir, case)
        note = ''
        if status in ('RUNNING', 'RUNNING?'):
            note = f'  <- {status}: job is live, recompiling swaps the binary mid-run'
            flagged.append(case)
        elif status in ('RESUBMITTED', 'QUEUED'):
            note = f'  <- {status}: queued; next segment picks up the new binary'
            flagged.append(case)

        changes = ', '.join(f"{p}: {o} -> {n}" for p, (o, n) in applied.items())
        print(f"  [{'patch' if args.execute else 'preview'}] {case}: {changes}{note}")
        actions.append((case, case_dir, exo_path, new_text))

    if not actions:
        return outcome.exit_code()
    if not args.execute:
        preview_hint(args.execute)
        return outcome.exit_code()

    if flagged:
        print(f"\n  {len(flagged)} case(s) have an active or queued job "
              f"(see flags above).")
    announce_batch(f"Patch exoplanet_mod.F90 and rebuild", len(actions))

    built = 0
    failed = []
    for case, case_dir, exo_path, new_text in actions:
        with open(exo_path, 'w') as f:
            f.write(new_text)
        ok, detail = rebuild_case(case_dir, case)
        print(f"  {case}: {'OK' if ok else 'ERROR'}: {detail}")
        if ok:
            built += 1
        else:
            failed.append(case)

    print(f"\n  Patched {', '.join(updates)} in {len(actions)} case(s); "
          f"{built} rebuilt.")
    if failed:
        # The F90 edit landed even where the build failed -- rerunning
        # <case>.build after fixing the cause is enough; no re-patch needed.
        print(f"  {len(failed)} build(s) FAILED: {', '.join(failed)}")
        print("  The source edit was written; rerun <case>.build once the "
              "build error is resolved.")
    print("  NOTE: experiment matrices are NOT updated -- edit the matrix "
          "`base:` block to keep future regenerates consistent.")
    outcome.fail(len(failed))
    return outcome.exit_code()


def cmd_rebuild(args):
    """
    Recompile ./<case>.build across a set of existing cases. Nothing else.

    Use this after you have hand-edited source under SourceMods across an
    ensemble — any file, anywhere in the tree — and every case needs the same
    recompile. rebuild never edits source itself: you make the edits, it
    recompiles what is already there, across a set of cases in one pass.

    Choosing between this and `patch`:

      changing exoplanet_mod.F90 parameters   -> build.py patch --set ...
          patch automates the edit for that one file (the parameters that
          change often) and rebuilds.
      any other SourceMods edit               -> edit by hand, then rebuild
          patch is deliberately limited to exoplanet_mod.F90; extending it to
          arbitrary source edits would be far more trouble than editing the
          file directly. rebuild covers that case.

    This verb compiles and stops. It never submits, never runs xmlchange, and
    never touches run/rpointer.*, because how a rebuilt case should resume is
    a separate decision it cannot make for you — so relaunching is always a
    second, explicit command:

      resume where the run left off (the common case)
          build.py rebuild --prefix grp3 --execute
          runmgr.py continue --prefix grp3 --execute
              Sets CONTINUE_RUN=TRUE and submits. rpointer.* is left alone,
              so the run picks up from its latest restart with the new binary.

      relaunch from the reference point (branch/hybrid)
          build.py rebuild --prefix grp3 --execute
          runmgr.py restart --prefix grp3 --execute
              Sets CONTINUE_RUN=FALSE and resets run/rpointer.* from
              RUN_REFCASE/RUN_REFDATE, without which a branch/hybrid case
              fails at startup on a stale pointer set.

      launch a case that has never run
          runmgr.py submit --prefix grp3 --execute
              sbatch as-is, no xmlchange. NOTE that submit runs whatever the
              XML already says: on a case whose CONTINUE_RUN is FALSE it
              relaunches from the beginning, overwriting the run you may have
              meant to continue. Use `continue` when you mean to continue.

    Both continue and restart are equally common after a rebuild, which is why
    forcing either one here would be wrong half the time. `make --send-it`
    folds building and submitting together only because a brand-new case has
    no run state to preserve; a rebuilt one does.

    Status gating (checked via CaseStatus + SLURM probe): RUNNING and
    RESUBMITTED are flagged in the preview, not blocked — the same policy as
    patch. Recompiling a queued case so its next segment picks up the new
    binary is a supported use, and safe here precisely because rebuild does
    not resubmit.

    Cases with no <case>.build are skipped before anything is touched.

    Without --execute, prints the per-case preview and exits. With it, every
    case is rebuilt without asking again (the same preview-then-execute rule
    as patch/make). Requires explicit case names or --prefix —
    no --all flag.

    A failed compile is reported per-case; the rest of the batch continues.
    """
    paths = load_paths(args)
    caseroot = paths.get('caseroot', '')
    if not caseroot:
        sys.exit("ERROR: caseroot path not configured.")

    cases = _require_cases(discover_cases(paths), args)
    if not cases:
        return

    from runmgr import _probe_status

    # Phase 1 -- preview; collect actionable cases.
    outcome = Outcome()
    actionable = []  # (case, case_dir)
    flagged = []
    for case in cases:
        case_dir = os.path.join(case_root(paths, 'caseroot', case), case)
        if not os.path.isdir(case_dir):
            print(f"  {case}: ERROR: caseroot directory not found: {case_dir}")
            outcome.fail()
            continue

        build_script = os.path.join(case_dir, f'{case}.build')
        if not os.path.isfile(build_script):
            print(f"  {case}: SKIP — not built ({case}.build not found).")
            outcome.skip()
            continue

        # Active jobs are flagged, not blocked: rebuild does not resubmit, so
        # recompiling a queued case for its next segment is safe (patch policy).
        status_label = _probe_status(case_dir, case)
        note = ''
        if status_label in ACTIVE_STATUSES:
            note = f'  <- {status_label}: job is live, recompiling swaps the binary'
            flagged.append(case)

        print(f"  {case}  [{status_label}]{note}")
        print(f"    rebuild: {build_script}")
        actionable.append((case, case_dir))

    if not args.execute:
        preview_hint(args.execute)
        return outcome.exit_code()
    if not actionable:
        print("\nNo cases to rebuild.")
        return outcome.exit_code()

    # Phase 2 -- announce the batch, then compile.
    if flagged:
        print(f"\n  {len(flagged)} case(s) have an active or queued job "
              f"(see flags above).")
    announce_batch("Rebuild", len(actionable))

    built = 0
    failed = []
    for case, case_dir in actionable:
        ok, detail = rebuild_case(case_dir, case)
        print(f"  {case}: {'OK' if ok else 'ERROR'}: {detail}")
        if ok:
            built += 1
        else:
            failed.append(case)

    print(f"\n  {built} of {len(actionable)} case(s) rebuilt.")
    if failed:
        print(f"  {len(failed)} build(s) FAILED: {', '.join(failed)}")
    if built:
        print("  NOTE: nothing was submitted. Resume with `runmgr.py continue` "
              "(CONTINUE_RUN=TRUE), or relaunch from the reference point with "
              "`runmgr.py restart`.")
        print("        See `build.py rebuild --help` for which one to use.")
    outcome.fail(len(failed))
    return outcome.exit_code()


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description='ExoCAM build script generator and runner')
    parser.add_argument('--scripts-dir', default=DEFAULT_SCRIPTS_DIR,
                        metavar='DIR',
                        help='Directory for generated scripts and logs (default: build_scripts/)')
    # Path overrides live on the top-level parser with an explicit default, the
    # same shape datamgr.py and runmgr.py use — so no subcommand has to be given
    # --caseroot / --config-registry per invocation.
    parser.add_argument('--config-registry', default=DEFAULT_CONFIG,
                        dest='config_registry', metavar='FILE',
                        help='Path to config_registry.yaml')
    parser.add_argument('--caseroot', metavar='DIR',
                        help='Override paths.caseroot from config_registry')
    sub = parser.add_subparsers(dest='command', metavar='COMMAND')
    sub.required = True

    p_gen = sub.add_parser('generate', allow_abbrev=False, help='Generate build scripts from one or more experiment matrices')
    p_gen.add_argument('matrix', nargs='*', metavar='MATRIX',
                       help='one or more experiment_matrix.yaml files')
    p_gen.add_argument('--list', action='store_true',
                       help='List available experiment matrices and exit')
    p_gen.add_argument('--verify', action='store_true',
                       help='Check matrix coherency (value types + netCDF file '
                            'existence) without generating any scripts')

    p_prep = sub.add_parser(
        'prep', allow_abbrev=False,
        help='Generate missing input files/parameters (solar file, cice albedos, ncdata); run on the HPC',
        description=cmd_prep.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_prep.add_argument('matrix', nargs='+', metavar='MATRIX',
                        help='one or more experiment_matrix.yaml files')
    p_prep.add_argument('--case', action='append', metavar='NAME',
                        help='only this case (repeatable)')
    p_prep.add_argument('--prefix', metavar='PREFIX',
                        help='only cases whose name starts with PREFIX (case-insensitive)')
    p_prep.add_argument('--execute', action='store_true',
                        help='Generate the missing products (default: preview only)')

    p_make = sub.add_parser('make', allow_abbrev=False, help='Run generated *_build.sh scripts in scripts-dir')
    p_make.add_argument('names', nargs='*', metavar='NAME',
                        help='Explicit case names or *_build.sh filenames to run')
    p_make.add_argument('--prefix', metavar='PREFIX',
                        help='Only run scripts whose filename starts with PREFIX (case-insensitive); '
                             'ignored if NAME arguments are given')
    p_make.add_argument('--all', action='store_true',
                        help='Run every *_build.sh script in scripts-dir; required if no NAME '
                             'or --prefix is given (a bare call with none of these just lists scripts)')
    p_make.add_argument('--execute', action='store_true',
                        help='Run the selected scripts. Without it, make lists what it would '
                             'run and changes nothing.')
    p_make.add_argument('--send-it', action='store_true',
                        help='Submit each successfully built case via sbatch after building '
                             '(with --execute; without it, the preview says so)')
    p_make.add_argument('--no-build', action='store_true',
                        help='Run every step of the build script EXCEPT the final <case>.build: '
                             'the case is created, configured and cesm_setup\'d but left '
                             'uncompiled, so SourceMods can be hand-edited first. Compile later '
                             'with `build.py rebuild <case> --execute`. Cannot be combined with '
                             '--send-it. Requires scripts generated on/after 2026-08-23.')

    p_patch = sub.add_parser(
        'patch', allow_abbrev=False,
        help='Edit exoplanet_mod.F90 in existing case(s) in place and rebuild')
    p_patch.add_argument('cases', nargs='*', metavar='CASE',
                         help='Explicit case names to patch')
    p_patch.add_argument('--prefix', metavar='PREFIX',
                         help='Patch all cases whose name starts with PREFIX '
                              '(case-insensitive); cannot be combined with CASE names')
    p_patch.add_argument('--set', action='append', metavar='VAR=VALUE',
                         help='exoplanet_mod parameter to set; repeatable')
    p_patch.add_argument('--execute', action='store_true',
                         help='Apply the edit and rebuild (default: preview only)')

    p_rebuild = sub.add_parser(
        'rebuild', allow_abbrev=False,
        help='Recompile existing case(s) after a hand-edit under SourceMods',
        description=cmd_rebuild.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p_rebuild.add_argument('cases', nargs='*', metavar='CASE',
                           help='Explicit case names to rebuild')
    p_rebuild.add_argument('--prefix', metavar='PREFIX',
                           help='Rebuild all cases whose name starts with PREFIX '
                                '(case-insensitive); cannot be combined with CASE names')
    p_rebuild.add_argument('--execute', action='store_true',
                           help='Actually rebuild (default: preview only)')

    args = parser.parse_args()

    dispatch = {
        'generate': cmd_generate,
        'prep':     cmd_prep,
        'make':     cmd_make,
        'patch':    cmd_patch,
        'rebuild':  cmd_rebuild,
    }
    # Every verb returns an exit code (see manage_utils EXIT_*); a verb that
    # returns None (e.g. make's bare listing) exits 0.
    sys.exit(dispatch[args.command](args) or EXIT_OK)


if __name__ == '__main__':
    main()
