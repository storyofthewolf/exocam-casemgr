#!/usr/bin/env python3
"""
manage_utils.py — Shared utility layer for datamgr.py and runmgr.py

Constants, path-loading, disk helpers, and case-selection primitives used by
both tools. No subcommand logic lives here.
"""

import datetime
import os
import re
import subprocess
import sys
import yaml

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ARCHIVE_MODELS = ['atm', 'cpl', 'dart', 'glc', 'ice', 'lnd', 'ocn', 'rest', 'rof', 'wav']
HIST_MODELS = [m for m in ARCHIVE_MODELS if m != 'rest']

MODEL_STEM = {
    'atm': 'cam', 'lnd': 'clm2', 'ice': 'cice', 'ocn': 'pop',
    'rof': 'mosart', 'glc': 'cism', 'wav': 'ww3', 'cpl': 'cpl',
}
AVG_HIST_DEFAULT_MODELS = ['atm', 'lnd', 'ice']

# The primary monthly history stream per component. CAM and CLM write
# `.h0.`; CICE and POP write a bare `.h.`. Averaging inputs are restricted to
# this stream so an h1/h2 stream (different variables, different cadence)
# can never be fed to ncra alongside the monthly files.
PRIMARY_HIST_STREAM = {
    'atm': 'h0', 'lnd': 'h0', 'ice': 'h', 'ocn': 'h',
    'rof': 'h0', 'glc': 'h', 'wav': 'h', 'cpl': 'hi',
}

# Probe-derived status labels that mean a SLURM job is active for the case
# right now. Produced by runmgr._probe_status; consumed by the run-control
# verbs (hard block) and the datamgr destructive verbs (block or flag). One
# definition so a new label cannot drift between the tools. QUEUED = a job is
# in the queue but the last CaseStatus event predates 'run started' (a case
# that was just submitted); without it `submit` could sbatch such a case twice.
ACTIVE_STATUSES = ('RUNNING', 'RESUBMITTED', 'QUEUED')

# Sandbox trial cases (debug, feature, sweep) are marked by name: the marker
# comes FIRST so no production --prefix can ever match a trial (a suffix such
# as <parent>__dbg01 would match --prefix <parent>). Consumers: build.py
# (source overlays and non-production model roots require it), scan.py (never
# registers one), datamgr.py (never moves one to long-term storage).
#
# Where they live: a matrix naming `sandbox: <record>` builds its cases in
# <paths.sandbox>/<record>/{cases,rundir,archive} (the sandbox tree, one per
# dev record). Older sbx_ cases stay in the production directories. Every
# verb finds a case by name in either place (case_paths).
SANDBOX_PREFIX = 'sbx_'

#: The sandbox tree mirrors the three production roots, one directory each.
SANDBOX_LAYOUT = (('caseroot', 'cases'), ('rundir', 'rundir'), ('archive', 'archive'))

#: A sandbox record name: one path component, no dots at the start.
_RECORD_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')


def is_sandbox_case(name):
    """True if a case name (or a path ending in one) marks a sandbox trial."""
    return os.path.basename(str(name).rstrip('/')).startswith(SANDBOX_PREFIX)


def valid_record(record):
    return isinstance(record, str) and bool(_RECORD_RE.match(record))


def record_paths(paths, record):
    """`paths` with caseroot/rundir/archive moved into the sandbox tree of
    `record` (<paths.sandbox>/<record>/...). Everything else is unchanged."""
    base = os.path.join(paths.get('sandbox', ''), record)
    out = dict(paths)
    for key, sub in SANDBOX_LAYOUT:
        out[key] = os.path.join(base, sub)
    out['sandbox_record'] = record
    return out


def sandbox_record_of(paths, case):
    """The record whose sandbox tree holds `case`, or None. Only sbx_ names
    are looked for, so a production case never costs a directory scan."""
    root = (paths or {}).get('sandbox', '')
    if not root or not is_sandbox_case(case) or not os.path.isdir(root):
        return None
    for record in sorted(os.listdir(root)):
        for _, sub in SANDBOX_LAYOUT:
            if os.path.isdir(os.path.join(root, record, sub, case)):
                return record
    return None


def case_paths(paths, case):
    """The paths a verb uses for `case`: its sandbox record's tree when the
    case lives in one, otherwise `paths` unchanged."""
    record = sandbox_record_of(paths, case)
    return record_paths(paths, record) if record else paths


def case_root(paths, key, case):
    """`case_paths(paths, case)[key]`, or '' when not configured."""
    return case_paths(paths, case).get(key, '') or ''


# ---------------------------------------------------------------------------
# Exit codes — one convention for every verb in build.py / runmgr.py / datamgr.py
# ---------------------------------------------------------------------------
# The terminal output is for people; the exit code is the interface for a
# wrapping script or agent. Before 2026-09-13 most verbs printed per-case
# ERROR lines and exited 0, so a caller could not tell success from partial
# or total failure. The four outcomes a caller needs to distinguish:
#
#   0  EXIT_OK       every requested case was acted on (or, in preview mode,
#                    was actionable) and nothing went wrong
#   1  EXIT_FAILED   at least one per-case error (bad case dir, xmlchange /
#                    sbatch / ncra / compile failure), or a fatal config or
#                    selection error (every sys.exit("ERROR: ...") is 1)
#   2  EXIT_USAGE    argparse's own code for bad command-line usage
#   3  EXIT_PARTIAL  nothing failed, but at least one requested case was
#                    skipped by policy — an active job hard-blocked, a case
#                    not built, nothing to do for it, a duplicate declined
#   4  EXIT_ABORTED  no longer produced: it meant a declined [yes/no] gate,
#                    and the gates were removed (2026-11). Kept reserved so
#                    a caller that checks for 4 still parses.
#
# Precedence when several apply: FAILED > ABORTED > PARTIAL > OK. An abort
# after a preview that already reported an error is still a failure — the
# caller must look at that case either way. Preview mode (no --execute) uses
# the same rule over what the preview found, so a dry run already tells a
# caller what --execute would face. Read-only verbs (check, report, xml
# --query, avg --info) exit 0 unless they cannot run at all.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3
EXIT_ABORTED = 4


class Outcome:
    """Per-invocation tally of what happened to the requested cases.

    Verbs call fail() / skip() / abort() as they go and return exit_code()
    to main(), which passes it to sys.exit. Counting rather than branching
    keeps the batch semantics: one failed case never stops the others.
    """

    def __init__(self):
        self.failed = 0
        self.skipped = 0
        self.aborted = False

    def fail(self, n=1):
        self.failed += n

    def skip(self, n=1):
        self.skipped += n

    def abort(self):
        self.aborted = True

    def exit_code(self):
        if self.failed:
            return EXIT_FAILED
        if self.aborted:
            return EXIT_ABORTED
        if self.skipped:
            return EXIT_PARTIAL
        return EXIT_OK

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(REPO_ROOT, 'config_registry.yaml')

# ---------------------------------------------------------------------------
# Paths and config
# ---------------------------------------------------------------------------


def load_paths(args):
    """Load paths from config_registry.yaml, then apply any CLI overrides."""
    paths = {}
    # `or DEFAULT_CONFIG`, not just getattr's default: an argparse flag declared
    # without a default leaves the attribute *present* and None, which getattr
    # happily returns. Falling back on a None keeps a subcommand that forgot
    # `default=DEFAULT_CONFIG` from silently loading no paths at all.
    cfg_path = getattr(args, 'config_registry', None) or DEFAULT_CONFIG
    if cfg_path and os.path.exists(cfg_path):
        with open(cfg_path) as f:
            data = yaml.safe_load(f) or {}
        paths = data.get('paths', {})

    overrides = {
        'caseroot':  getattr(args, 'caseroot',  None),
        'rundir':    getattr(args, 'rundir',    None),
        'archive':   getattr(args, 'archive',   None),
        'long_term': getattr(args, 'long_term', None),
    }
    for k, v in overrides.items():
        if v:
            paths[k] = v
    return paths


# ---------------------------------------------------------------------------
# Disk usage helpers
# ---------------------------------------------------------------------------

def dir_usage(path):
    """Return (bytes, entries) for everything under path; (0, 0) if absent.

    entries counts every file, link and directory below path, plus path
    itself: what a file-count (inode) quota charges. On Discover that quota
    (600,000 on nobackup) binds long before the space quota does, so bytes
    alone say little about where the pressure is. Symlinks are counted but
    not followed.
    """
    if not os.path.lexists(path):
        return 0, 0
    total, entries = 0, 1
    try:
        with os.scandir(path) as it:
            for entry in it:
                entries += 1
                try:
                    if entry.is_dir(follow_symlinks=False):
                        b, n = dir_usage(entry.path)
                        total += b
                        entries += n - 1      # entry itself already counted
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    except NotADirectoryError:
        return os.lstat(path).st_size, 1
    except OSError:
        pass
    return total, entries


def parse_showquota(text, filesystem=None):
    """Parse the file-count columns of NCCS `showquota` output.

    Returns {'filesystem', 'used', 'quota', 'limit'} for `filesystem`, or for
    the one named on the "$NOBACKUP is currently on <dnbNN>" line when it is
    None. Returns None if neither can be found. A row looks like

      dnb33      FILESET  3655714976  5368709120  5368709120    none |   353567   600000   610000    none
    """
    if filesystem is None:
        m = re.search(r'\$NOBACKUP is currently on <([^>]+)>', text)
        if not m:
            return None
        filesystem = m.group(1)
    for line in text.splitlines():
        if '|' not in line:
            continue
        left, right = line.split('|', 1)
        lt, rt = left.split(), right.split()
        if not lt or lt[0] != filesystem or len(rt) < 3:
            continue
        try:
            used, quota, limit = (int(rt[0]), int(rt[1]), int(rt[2]))
        except ValueError:
            continue
        return {'filesystem': filesystem, 'used': used, 'quota': quota, 'limit': limit}
    return None


def nobackup_file_quota(timeout=30):
    """File-count quota of the $NOBACKUP fileset via `showquota`, or None.

    None when showquota is not on PATH (any machine but Discover), fails,
    times out, or prints nothing parseable. Never raises.
    """
    try:
        r = subprocess.run(['showquota'], capture_output=True, text=True,
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return parse_showquota(r.stdout)


def file_quota_line(q):
    """One-line summary of a nobackup_file_quota() record."""
    used, quota, limit = q['used'], q['quota'], q['limit']
    if not quota:
        return f"File quota ({q['filesystem']}): {used:,} files, no quota set"
    return (f"File quota ({q['filesystem']}): {used:,} of {quota:,} files "
            f"({100 * used / quota:.0f}%), {quota - used:,} free; "
            f"hard limit {limit:,}")


#: Compiler outputs in a CESM bld/ tree: ~90% of its ~1,500 files, and needed
#: only for an incremental rebuild. cesm.exe, the libraries and logs stay.
BLD_OBJECT_SUFFIXES = ('.o', '.mod')


def bld_object_files(bld):
    """Paths of the .o/.mod files under a case's bld/ (EXEROOT); [] if absent."""
    found = []
    for dirpath, _, filenames in os.walk(bld):
        for f in filenames:
            if f.endswith(BLD_OBJECT_SUFFIXES):
                found.append(os.path.join(dirpath, f))
    return found


def _has_cam_h0(case, directory):
    """True if `directory` holds at least one <case>.cam.h0.*.nc file."""
    prefix = f"{case}.cam.h0."
    try:
        with os.scandir(directory) as it:
            return any(e.name.startswith(prefix) and e.name.endswith('.nc')
                       for e in it)
    except OSError:
        return False


def purgeable_bld_objects(case, paths):
    """Object files a case no longer needs, or [] when none can safely go.

    A case qualifies when all of these hold, all read from disk, so any
    session can judge it whatever launched the case:
      - it is not a sandbox (sbx_) case: those are patched and rebuilt;
      - bld/cesm.exe exists, and no object is newer than it (a newer one
        means a build is running or failed part-way);
      - the run has written output: a <case>.cam.h0 file in the archive's
        atm/hist or in the run directory.
    Removing the objects (datamgr.py clean purge-bld --objects-only) keeps
    cesm.exe, so the case still runs; only the next rebuild is a full one.
    """
    if is_sandbox_case(case):
        return []
    rundir = case_root(paths, 'rundir', case)
    if not rundir:
        return []
    bld = os.path.join(rundir, case, 'bld')
    try:
        exe_mtime = os.stat(os.path.join(bld, 'cesm.exe')).st_mtime
    except OSError:
        return []
    archive = case_root(paths, 'archive', case)
    if not ((archive and _has_cam_h0(case, os.path.join(archive, case, 'atm', 'hist')))
            or _has_cam_h0(case, os.path.join(rundir, case, 'run'))):
        return []
    objs = bld_object_files(bld)
    for f in objs:
        try:
            if os.stat(f).st_mtime > exe_mtime:
                return []
        except OSError:
            pass
    return objs


def dir_size_bytes(path):
    """Return total bytes under path, or 0 if path doesn't exist.

    Uses os.scandir so each entry's stat() is fetched once (one syscall).
    """
    if not os.path.exists(path):
        return 0
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        total += dir_size_bytes(entry.path)
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def fmt_size(nbytes):
    """Format bytes as human-readable string."""
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if nbytes < 1024:
            return f"{nbytes:.1f} {unit}"
        nbytes /= 1024
    return f"{nbytes:.1f} PB"


def list_files_with_size(directory):
    """Return (filenames, total_bytes) for files directly inside directory.

    Subdirectories are ignored. Returns ([], 0) if directory is missing.
    """
    if not os.path.isdir(directory):
        return [], 0
    files = []
    total = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        files.append(entry.name)
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    except OSError:
        return [], 0
    return files, total


def discover_cases(paths):
    """
    Return sorted list of case names that appear in at least one of
    caseroot, rundir, or archive.
    """
    names = set()
    for key in ('caseroot', 'rundir', 'archive'):
        d = paths.get(key, '')
        if d and os.path.isdir(d):
            for name in os.listdir(d):
                if os.path.isdir(os.path.join(d, name)):
                    names.add(name)
    # Sandbox trees: <paths.sandbox>/<record>/{cases,rundir,archive}/<case>.
    root = paths.get('sandbox', '')
    if root and os.path.isdir(root):
        for record in os.listdir(root):
            for _, sub in SANDBOX_LAYOUT:
                d = os.path.join(root, record, sub)
                if os.path.isdir(d):
                    names.update(n for n in os.listdir(d)
                                 if is_sandbox_case(n) and os.path.isdir(os.path.join(d, n)))
    return sorted(names)


# ---------------------------------------------------------------------------
# Hist year filtering (shared by purge-hist and retire)
# ---------------------------------------------------------------------------

_RE_HIST_YEAR = re.compile(r'\.(\d{4})-\d{2}')


def _hist_year(filename):
    """Extract model year string from hist filename, e.g. '0050' from case.cam.h0.0050-01.nc."""
    m = _RE_HIST_YEAR.search(filename)
    return m.group(1) if m else None


def select_last_monthly_hist(hist_dir, model, n_months, case=None):
    """Select the last *n_months* monthly primary-stream history files.

    The ONE history-selection rule shared by `runmgr.py check --energy` and
    `datamgr.py avg --last`, so an `avg_last{N}yr` product means the same
    inputs whichever tool wrote it. Before 2026-09-13 the two disagreed:
    check --energy took the last 12*N cam.h0 files while datamgr avg took the
    last N calendar-year labels across every file in hist/ (so a partial final
    year shortened the window and h1 streams could enter the average).

    Only `<case>.<stem>.<stream>.YYYY-MM.nc` files count (see
    PRIMARY_HIST_STREAM); avg products and other streams are excluded.
    With *case* given, only files named for that case count: a branch or
    hybrid run directory also holds the refcase's own cam.h0 (copied in with
    the restart set), and without the case name it was counted as one of the
    case's months (2026-12-02, check --fields --source run).
    Lexicographic order is chronological for CESM date stems.

    Returns (files, date_first, date_last): basenames sorted ascending, and
    the YYYY-MM stems of the first and last selected file. ([], None, None)
    if the directory is missing/unreadable or holds no matching file.
    """
    stem = MODEL_STEM.get(model, model)
    stream = PRIMARY_HIST_STREAM.get(model, 'h0')
    lead = (r'^' + re.escape(case)) if case else ''
    pat = re.compile(lead + r'\.' + re.escape(stem) + r'\.' + re.escape(stream)
                     + r'\.(\d{4}-\d{2})\.nc$')
    try:
        names = os.listdir(hist_dir)
    except OSError:
        return [], None, None
    dated = sorted((m.group(1), f) for f in names
                   for m in [pat.search(f)] if m and 'avg' not in f)
    if not dated:
        return [], None, None
    if n_months > 0:
        dated = dated[-n_months:]
    return [f for _, f in dated], dated[0][0], dated[-1][0]


def hist_info_line(model, hist_dir, files, total):
    """Format the --info summary line for one <model>/hist directory.

    The single formatter behind `datamgr.py avg --info` and `runmgr.py check
    --info`, so the two reports cannot drift. Avg and non-avg bytes are
    reported separately: the file count excludes avg files, so the size next
    to it must too. `files`/`total` are the caller's list_files_with_size()
    result for hist_dir (not re-listed here).
    """
    if not files:
        return f"  {model}/hist:    0 files"
    avg_files = [f for f in files if 'avg' in f]
    non_avg   = [f for f in files if 'avg' not in f]
    avg_bytes = 0
    for f in avg_files:
        try:
            avg_bytes += os.path.getsize(os.path.join(hist_dir, f))
        except OSError:
            pass
    avg_note = f", avg present ({fmt_size(avg_bytes)})" if avg_files else ""
    if not non_avg:
        return f"  {model}/hist:     0 files{avg_note}"
    years = sorted(y for y in (_hist_year(f) for f in non_avg) if y)
    span = f"years {years[0]}–{years[-1]}" if years else "years unknown"
    return (f"  {model}/hist:  {len(non_avg):>4} files,  {span}  "
            f"({fmt_size(total - avg_bytes)}){avg_note}")


def _hist_keep_years_filter(archive_path, models, keep_n):
    """
    Partition hist files across *models* under archive_path into keep/delete
    based on retaining the *keep_n* most recent model years.

    Returns (keep_years, per_model) where:
      keep_years : sorted list of year strings to retain
      per_model  : {model: {'dir': path, 'keep': [files], 'delete': [files]}}

    Files whose year cannot be parsed are placed in 'keep' (never deleted).
    """
    all_years = set()
    listings = {}
    for model in models:
        hist_dir = os.path.join(archive_path, model, 'hist')
        files, _ = list_files_with_size(hist_dir)
        if not files:
            continue
        listings[model] = (hist_dir, files)
        for f in files:
            y = _hist_year(f)
            if y:
                all_years.add(y)

    keep_years = sorted(all_years)[-keep_n:] if all_years and keep_n > 0 else []
    keep_set = set(keep_years)

    per_model = {}
    for model, (hist_dir, files) in listings.items():
        keep_files, delete_files = [], []
        for f in files:
            y = _hist_year(f)
            if y is None or y in keep_set:
                keep_files.append(f)
            else:
                delete_files.append(f)
        per_model[model] = {'dir': hist_dir, 'keep': keep_files, 'delete': delete_files}

    return keep_years, per_model


def restart_sets(case, paths):
    """
    Return sorted list of (date_str, path) for restart sets in
    archive/<case>/rest/, oldest first.
    """
    archive = case_root(paths, 'archive', case)
    rest_dir = os.path.join(archive, case, 'rest')
    if not os.path.isdir(rest_dir):
        return []
    sets = []
    for name in os.listdir(rest_dir):
        full = os.path.join(rest_dir, name)
        if os.path.isdir(full):
            sets.append((name, full))
    return sorted(sets, key=lambda x: x[0])


# ---------------------------------------------------------------------------
# Confirmation helper
# ---------------------------------------------------------------------------

def preview_hint(execute):
    """Print a single --execute reminder at the end of a preview run.

    Call once after a destructive verb's per-case loop. No-op when executing
    (the user already confirmed) so the hint only appears after the last
    [preview] block.
    """
    if not execute:
        print("\n  (preview only — rerun with --execute to perform these actions)")


def announce_batch(action, n):
    """Say what --execute is about to do to the whole case set, then return.

    The caller prints every per-case preview first, then calls this once
    before acting. There is no [yes/no] prompt: --execute IS the
    confirmation. The prompt was removed (2026-11) because a caller with no
    terminal -- an agent through hpc-tether, whose stdin is /dev/null -- could
    only pass it by piping `yes` in, which confirmed nothing. Every caller now
    gets the same two steps: run without --execute to preview, then rerun
    with it. `action` is a verb phrase: "<action> N case(s) (--execute)".
    """
    print(f"\n  {action} {n} case(s) (--execute).")


# ---------------------------------------------------------------------------
# Case selection helper (destructive subcommands only)
# ---------------------------------------------------------------------------

def _require_cases(all_cases, args):
    """Return cases to act on, from explicit args.cases or a --prefix filter.

    Selection is either explicit case names or a case-insensitive --prefix bulk
    filter — the two are mutually exclusive. Exits with an error if neither is
    given (there is no --all flag for destructive operations).
    """
    requested = getattr(args, 'cases', None) or []
    prefix_filter = getattr(args, 'prefix', None)

    if requested and prefix_filter:
        sys.exit("ERROR: --prefix cannot be combined with explicit case names.")
    if not requested and not prefix_filter:
        sys.exit("ERROR: specify case name(s) or --prefix. No --all flag is "
                 "provided for destructive operations — select cases explicitly.")

    if prefix_filter:
        cases = [c for c in all_cases if c.lower().startswith(prefix_filter.lower())]
        if not cases:
            print(f"No cases matching prefix '{prefix_filter}'.")
        return cases

    missing = [c for c in requested if c not in all_cases]
    if missing:
        print(f"WARNING: case(s) not found on disk: {', '.join(missing)}", file=sys.stderr)
    return [c for c in requested if c in all_cases]


# ---------------------------------------------------------------------------
# Job submission (shared by runmgr.py submit and build.py make --send-it)
# ---------------------------------------------------------------------------

# Per-case submission history, written by submit_case() into the case dir.
# One line per sbatch: "<ISO timestamp> <job_id> <verb>". CaseStatus cannot
# serve this purpose — it is inherited verbatim by clones and never records
# the SLURM job ID — and the queue forgets a job the moment it leaves, so
# without the ID the tools could only *infer* what happened to a run
# (the RUNNING? label). With it, runmgr asks sacct for SLURM's own verdict.
JOB_LOG_NAME = 'casemgr_jobs.log'


def record_job(case_dir, job_id, verb):
    """Append one submission line to <case_dir>/casemgr_jobs.log.

    Best effort: a case dir that cannot be written to must not turn a
    successful sbatch into a reported failure — the job is already queued.
    Returns True if the line was written.
    """
    try:
        with open(os.path.join(case_dir, JOB_LOG_NAME), 'a') as f:
            f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} "
                    f"{job_id} {verb}\n")
        return True
    except OSError:
        return False


def last_job(case_dir):
    """Return {'ts', 'job_id', 'verb'} for the most recent submission recorded
    in <case_dir>/casemgr_jobs.log, or None if there is no record."""
    try:
        with open(os.path.join(case_dir, JOB_LOG_NAME)) as f:
            lines = [l.split(None, 2) for l in f if l.strip()]
    except OSError:
        return None
    lines = [l for l in lines if len(l) >= 2]
    if not lines:
        return None
    ts, job_id = lines[-1][0], lines[-1][1]
    verb = lines[-1][2].strip() if len(lines[-1]) > 2 else ''
    return {'ts': ts, 'job_id': job_id, 'verb': verb}


def submit_case(case_dir, case_name, verb='submit'):
    """sbatch <case_name>.run from case_dir.

    The single submission code path. Callers handle their own status gating,
    XML edits, and output formatting; this only runs sbatch, records the job
    ID in the case's casemgr_jobs.log (see record_job), and reports the
    outcome. `verb` names the caller for the log line (submit / continue /
    restart / make --send-it).

    Returns (ok, detail):
      (True,  job_id)      on success — job_id parsed from sbatch stdout
      (False, message)     on failure — sbatch not found, nonzero exit, etc.
    """
    try:
        result = subprocess.run(
            ['sbatch', f'{case_name}.run'],
            cwd=case_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
    except FileNotFoundError:
        return False, 'sbatch not found in PATH'
    if result.returncode != 0:
        return False, f'sbatch failed: {result.stderr.strip()}'
    m = re.search(r'Submitted batch job (\d+)', result.stdout)
    job_id = m.group(1) if m else result.stdout.strip()
    record_job(case_dir, job_id, verb)
    return True, job_id
