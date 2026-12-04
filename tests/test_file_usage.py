#!/usr/bin/env python3
"""
File-count reporting and object-only bld purges.

The constraint these serve (2026-12-03): Discover's nobackup fileset has a
600,000-file quota that binds long before its space quota. It was hit at
609,919 files, about half of them .o/.mod files in rundir/<case>/bld/. So:

- `dir_usage` counts entries (files + directories: what the quota charges)
  alongside bytes, and `datamgr.py report --files` prints those counts.
- `parse_showquota` reads the file-count columns of NCCS `showquota`, for
  the quota line `report` prints where showquota exists.
- `purge-bld --objects-only` (alias of `--logs-only`) removes .o/.mod and
  keeps cesm.exe, which lives in bld/ (the case's EXEROOT), so the case
  still runs.

Run:  python3 -m unittest tests.test_file_usage
"""
import os
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from utils.manage_utils import dir_usage, parse_showquota

# Verbatim shape of `showquota` on Discover, 2026-12-03 (rows trimmed).
SHOWQUOTA = """\
Quota info for <etwolf>.    $NOBACKUP is currently on <dnb33>.

                         Block Limits                          |     File Limits
Filesystem type             KB       quota       limit   grace |    files    quota    limit   grace
---------------------------------------------------------------+------------------------------------
dhome      USR          847888     1024000     1228800    none |     6657        0        0    none
dnb33      FILESET  3655714976  5368709120  5368709120    none |   353567   600000   610000    none
---------------------------------------------------------------+------------------------------------
Project quotas:                                                |
---------------                                                |
/discover/nobackup/projects/cmip6                              |
dnb07      FILESET 1423293014880 1814194186240 1814194186240    none |  2506103  3500000  3500000    none
"""


def _touch(path, size=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(b'x' * size)


class DirUsage(unittest.TestCase):
    def test_counts_files_and_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, 'bld')
            _touch(os.path.join(root, 'atm', 'obj', 'a.o'), 10)
            _touch(os.path.join(root, 'atm', 'obj', 'a.mod'), 5)
            _touch(os.path.join(root, 'cesm.exe'), 100)
            # root, atm, obj = 3 dirs; 3 files
            self.assertEqual(dir_usage(root), (115, 6))

    def test_absent_is_zero(self):
        self.assertEqual(dir_usage('/nonexistent/casemgr/path'), (0, 0))

    def test_symlink_counted_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, 'target')
            _touch(os.path.join(target, 'big'), 1000)
            root = os.path.join(d, 'root')
            os.makedirs(root)
            os.symlink(target, os.path.join(root, 'link'))
            self.assertEqual(dir_usage(root), (0, 2))


class ParseShowquota(unittest.TestCase):
    def test_nobackup_fileset(self):
        self.assertEqual(parse_showquota(SHOWQUOTA),
                         {'filesystem': 'dnb33', 'used': 353567,
                          'quota': 600000, 'limit': 610000})

    def test_named_filesystem(self):
        q = parse_showquota(SHOWQUOTA, filesystem='dnb07')
        self.assertEqual((q['used'], q['quota']), (2506103, 3500000))

    def test_unparseable(self):
        self.assertIsNone(parse_showquota('showquota: no such user'))
        self.assertIsNone(parse_showquota(SHOWQUOTA, filesystem='dnb99'))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.caseroot = os.path.join(d, 'caseroot')
        self.archive = os.path.join(d, 'archive')
        self.rundir = os.path.join(d, 'rundir')
        self.usage = os.path.join(d, 'usage.yaml')
        self.bld = os.path.join(self.rundir, 'mycase', 'bld')
        _touch(os.path.join(self.caseroot, 'mycase', 'CaseStatus'))
        _touch(os.path.join(self.bld, 'atm', 'obj', 'a.o'), 10)
        _touch(os.path.join(self.bld, 'lib', 'include', 'b.mod'), 10)
        _touch(os.path.join(self.bld, 'atm.bldlog.1'), 10)
        _touch(os.path.join(self.bld, 'cesm.exe'), 10)
        _touch(os.path.join(self.archive, 'mycase', 'atm', 'hist', 'mycase.cam.h0.0001-01.nc'), 10)
        self.bin = os.path.join(d, 'bin')
        os.makedirs(self.bin)

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_showquota(self):
        sq = os.path.join(self.bin, 'showquota')
        with open(sq, 'w') as f:
            f.write("#!/bin/sh\n/bin/cat <<'EOF'\n" + SHOWQUOTA + "EOF\n")
        os.chmod(sq, os.stat(sq).st_mode | stat.S_IEXEC)

    def run_cli(self, *argv):
        env = dict(os.environ)
        env['PATH'] = self.bin + os.pathsep + os.path.dirname(sys.executable)
        cmd = [sys.executable, os.path.join(REPO, 'datamgr.py'),
               '--caseroot', self.caseroot, '--archive', self.archive,
               '--rundir', self.rundir] + list(argv)
        p = subprocess.run(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        return p.returncode, p.stdout

    def _row(self, out, label):
        return next(l for l in out.splitlines() if l.startswith(label)).split()

    def test_report_files_counts(self):
        code, out = self.run_cli('report', 'mycase', '--files', '--usage-yaml', self.usage)
        self.assertEqual(code, 0, out)
        # casedir: dir + CaseStatus = 2; bld: bld, atm, obj, lib, include + 4 files = 9;
        # run: absent; hist: hist dir + 1 file = 2 (logs/rest absent)
        self.assertEqual(self._row(out, 'mycase'), ['mycase', '2', '9', '0', '2', '0', '0', '13'])
        self.assertNotIn('File quota', out)       # no showquota on PATH

    def test_report_bytes_unchanged(self):
        code, out = self.run_cli('report', 'mycase', '--usage-yaml', self.usage)
        self.assertEqual(code, 0, out)
        self.assertIn('CASEDIR', out)
        self.assertNotIn('9', self._row(out, 'mycase'))

    def test_full_scan_snapshot_keeps_both(self):
        self._fake_showquota()
        code, out = self.run_cli('report', '--usage-yaml', self.usage)
        self.assertEqual(code, 0, out)
        with open(self.usage) as f:
            rec = yaml.safe_load(f)['cases']['mycase']
        self.assertEqual((rec['bld_bytes'], rec['bld_files']), (40, 9))
        self.assertIn('File quota (dnb33): 353,567 of 600,000 files (59%), '
                      '246,433 free; hard limit 610,000', out)
        self.assertIn('The cases above hold 13 of them', out)

    def test_cached_old_snapshot_files_dash(self):
        with open(self.usage, 'w') as f:
            yaml.safe_dump({'generated': 'x', 'cases': {'old': {
                'casedir_bytes': 1, 'bld_bytes': 1, 'run_bytes': 1,
                'hist_bytes': 1, 'logs_bytes': 1, 'rest_bytes': 1}}}, f)
        code, out = self.run_cli('report', '--cached', '--files', '--usage-yaml', self.usage)
        self.assertEqual(code, 0, out)
        self.assertEqual(self._row(out, 'old'), ['old'] + ['-'] * 7)

    def test_objects_only_keeps_exe(self):
        code, out = self.run_cli('clean', 'purge-bld', 'mycase', '--objects-only', '--execute')
        self.assertEqual(code, 0, out)
        self.assertIn('removed 2 object files', out)
        self.assertTrue(os.path.exists(os.path.join(self.bld, 'cesm.exe')))
        self.assertTrue(os.path.exists(os.path.join(self.bld, 'atm.bldlog.1')))
        self.assertFalse(os.path.exists(os.path.join(self.bld, 'atm', 'obj', 'a.o')))

    def test_full_purge_preview_names_exe(self):
        code, out = self.run_cli('clean', 'purge-bld', 'mycase')
        self.assertEqual(code, 0, out)
        self.assertIn('cesm.exe included', out)


class CheckReminder(unittest.TestCase):
    """`runmgr.py check` names cases whose build objects can go."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.caseroot = os.path.join(d, 'caseroot')
        self.archive = os.path.join(d, 'archive')
        self.rundir = os.path.join(d, 'rundir')
        self.bin = os.path.join(d, 'bin')
        os.makedirs(self.bin)

    def tearDown(self):
        self.tmp.cleanup()

    def make_case(self, case, objects=True, exe=True, h0='archive'):
        _touch(os.path.join(self.caseroot, case, 'CaseStatus'))
        bld = os.path.join(self.rundir, case, 'bld')
        if objects:
            _touch(os.path.join(bld, 'atm', 'obj', 'a.o'))
            _touch(os.path.join(bld, 'lib', 'include', 'b.mod'))
        _touch(os.path.join(bld, 'atm.bldlog.1'))
        if exe:
            _touch(os.path.join(bld, 'cesm.exe'))
            # the executable is linked after its objects
            t = os.path.getmtime(os.path.join(bld, 'atm.bldlog.1')) + 10
            os.utime(os.path.join(bld, 'cesm.exe'), (t, t))
        name = f'{case}.cam.h0.0001-01.nc'
        if h0 == 'archive':
            _touch(os.path.join(self.archive, case, 'atm', 'hist', name))
        elif h0 == 'run':
            _touch(os.path.join(self.rundir, case, 'run', name))
        return bld

    def run_check(self, *argv):
        env = dict(os.environ)
        env['PATH'] = self.bin + os.pathsep + os.path.dirname(sys.executable)
        cmd = [sys.executable, os.path.join(REPO, 'runmgr.py'),
               '--caseroot', self.caseroot, '--archive', self.archive,
               '--rundir', self.rundir, 'check'] + list(argv)
        p = subprocess.run(cmd, cwd=REPO, env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True)
        return p.returncode, p.stdout

    def test_names_case_with_output_and_objects(self):
        self.make_case('done1')
        self.make_case('done2', h0='run')
        code, out = self.run_check('done1', 'done2')
        self.assertEqual(code, 0, out)
        self.assertIn('Build objects: 2 checked cases have output and still hold 4 ', out)
        self.assertIn('purge-bld done1 done2 --objects-only', out)
        self.assertNotIn('File quota', out)          # no showquota on PATH

    def test_silent_when_nothing_qualifies(self):
        self.make_case('noout', h0=None)             # not run yet
        self.make_case('noexe', exe=False)           # build failed
        self.make_case('purged', objects=False)      # already stripped
        self.make_case('sbx_trial')                  # sandbox: rebuilt often
        code, out = self.run_check('noout', 'noexe', 'purged', 'sbx_trial')
        self.assertEqual(code, 0, out)
        self.assertNotIn('Build objects', out)

    def test_object_newer_than_exe_is_skipped(self):
        bld = self.make_case('rebuilding')
        obj = os.path.join(bld, 'atm', 'obj', 'a.o')
        t = os.path.getmtime(os.path.join(bld, 'cesm.exe')) + 10
        os.utime(obj, (t, t))
        code, out = self.run_check('rebuilding')
        self.assertNotIn('Build objects', out)

    def test_quota_line_when_showquota_exists(self):
        self.make_case('done1')
        sq = os.path.join(self.bin, 'showquota')
        with open(sq, 'w') as f:
            f.write("#!/bin/sh\n/bin/cat <<'EOF'\n" + SHOWQUOTA + "EOF\n")
        os.chmod(sq, os.stat(sq).st_mode | stat.S_IEXEC)
        code, out = self.run_check('done1')
        self.assertEqual(code, 0, out)
        self.assertIn('Build objects: 1 checked case has output', out)
        self.assertIn('File quota (dnb33): 353,567 of 600,000 files', out)


if __name__ == '__main__':
    unittest.main()
