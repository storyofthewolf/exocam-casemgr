#!/usr/bin/env python3
"""
Hybrid aqua/mixed runs must read the reference case's slab ocean (2026-11-26).

CESM's docn reads docn.r only on continue/branch runs. ExoCAM's
src.docn/docn_comp_mod.F90 adds `force_restart` so a hybrid reads it too, but
the stock cam_aqua_fv / cam_mixed_fv user_nl_docn ships
`force_restart = .false.`. The v10 aqua respins (hybrid newcases) therefore
restarted SOM from the forcing file's Earth SST: global TS ~290 K in month 1
against parents at 322-374 K.

Locks down: a hybrid script sets force_restart = .true. in a user_nl_docn
that carries the key (and the edit works on a real file); a user_nl_docn
without the key, or no user_nl_docn, is left alone; startup and branch emit
nothing.

Run:  python3 tests/test_hybrid_docn_restart.py
"""
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import build

USER_NL_DOCN = """! comment
force_restart = .false.
decomp = '1d'
"""


def spec(run_type, config_type='cam_aqua_fv'):
    s = {'config_type': config_type, 'run_type': run_type}
    if run_type in ('hybrid', 'branch'):
        s.update(run_refcase='ref', run_refdate='0093-01-01')
    return s


def run_lines(lines, files):
    with tempfile.TemporaryDirectory() as d:
        for name, text in files.items():
            with open(os.path.join(d, name), 'w') as f:
                f.write(text)
        sed = 'sed -i -E' if sys.platform != 'darwin' else "sed -i '' -E"
        script = 'set -e\n' + '\n'.join(l.replace('sed -i -E', sed) for l in lines)
        r = subprocess.run(['bash', '-c', script], cwd=d, capture_output=True, text=True)
        out = {}
        for name in os.listdir(d):
            with open(os.path.join(d, name)) as f:
                out[name] = f.read()
        return r, out


class Hybrid(unittest.TestCase):
    def test_sets_force_restart_true(self):
        r, out = run_lines(build._build_nl_upsert_block(spec('hybrid')),
                           {'user_nl_docn': USER_NL_DOCN})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = out['user_nl_docn']
        self.assertIn('force_restart = .true.', text)
        self.assertNotIn('.false.', text)
        self.assertEqual(text.count('force_restart'), 1)
        self.assertIn("decomp = '1d'", text)

    def test_mixed_too(self):
        r, out = run_lines(build._build_nl_upsert_block(spec('hybrid', 'cam_mixed_fv')),
                           {'user_nl_docn': USER_NL_DOCN})
        self.assertIn('force_restart = .true.', out['user_nl_docn'])

    def test_no_key_left_alone(self):
        r, out = run_lines(build._build_nl_upsert_block(spec('hybrid')),
                           {'user_nl_docn': "decomp = '1d'\n"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out['user_nl_docn'], "decomp = '1d'\n")

    def test_no_file_is_fine(self):
        r, out = run_lines(build._build_nl_upsert_block(spec('hybrid', 'cam_land_fv')), {})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out, {})


class OtherRunTypes(unittest.TestCase):
    def test_startup_and_branch_emit_nothing(self):
        for rt in ('startup', 'branch'):
            self.assertNotIn('force_restart',
                             '\n'.join(build._build_nl_upsert_block(spec(rt))), rt)


if __name__ == '__main__':
    unittest.main()
