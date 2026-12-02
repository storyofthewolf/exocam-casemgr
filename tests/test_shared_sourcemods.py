#!/usr/bin/env python3
"""
Tests for the ExoCAM 2.0 shared SourceMods layout (EXOCAM2_PLAN.md, Phase 1).

On ExoCAM's refactor branch the FV configs keep only their own files under
configs/<cfg>/SourceMods/; the rest live once in cesm1.2.1/SourceMods/, and
configs/<cfg>/COMPONENTS lists which src.* directories a case receives
(cesm1.2.1/install_sourcemods.sh assembles them). A 1.x checkout, and the
SE/circumbinary configs, have no COMPONENTS file and are copied whole.

What these lock down: a newcase script installs through install_sourcemods.sh
when COMPONENTS exists and falls back to the old cp -r otherwise, before the
exoplanet_mod.F90 heredoc; the generate-time overlay stale-base check finds a
stock file in the shared tree, but only for a component the config installs.

Run:  python3 tests/test_shared_sourcemods.py
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import build

with open(os.path.join(REPO, 'config_registry.yaml')) as f:
    REGISTRY = yaml.safe_load(f)

STOCK = "module m\nend module m\n"


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


def render(config_type):
    spec = {'config_type': config_type, 'exort_pkg': 'n68equiv', 'nlev': 40,
            'mach': 'discover', 'stop_option': 'ndays', 'stop_n': 5,
            'rest_option': 'ndays', 'rest_n': 5, 'resubmit': 0, 'ntasks': 126}
    ic_file, _ = build.find_ic_file(spec, REGISTRY)
    with tempfile.TemporaryDirectory() as d:
        path = build.generate_shell_script('case_x', spec, REGISTRY, ic_file, d,
                                           'module x\nend module x\n')
        with open(path) as f:
            return f.read()


class NewcaseInstall(unittest.TestCase):
    def test_installs_through_script_when_components_exists(self):
        s = render('cam_aqua_fv')
        self.assertIn('if [ -f ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/COMPONENTS ]; then', s)
        self.assertIn('sh ${EXOCAM}/cesm1.2.1/install_sourcemods.sh ${CONFIG_TYPE} '
                      '${CASEROOT}/${CASE}/SourceMods', s)

    def test_falls_back_to_whole_copy(self):
        s = render('cam_aqua_fv')
        self.assertIn('  cp -r ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/SourceMods .', s)

    def test_install_precedes_exoplanet_mod(self):
        s = render('cam_land_fv')
        self.assertLess(s.index('install_sourcemods.sh'), s.index('EXOPLANET_MOD_EOF'))

    def test_namelists_through_installer(self):
        # Phase 1 step 6: shared namelists + the config's lines, after SourceMods
        # (the installer's ozone check reads the case's exoplanet_mod.F90).
        s = render('cam_land_fv')
        self.assertIn('  sh ${EXOCAM}/cesm1.2.1/install_namelists.sh ${CONFIG_TYPE} '
                      '${CASEROOT}/${CASE}', s)
        self.assertIn('  cp    ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/namelist_files/* .', s)
        self.assertLess(s.index('install_sourcemods.sh'), s.index('install_namelists.sh'))
        self.assertLess(s.index('install_namelists.sh'), s.index('EXOPLANET_MOD_EOF'))

    def test_namelists_fallback_runs_without_installer(self):
        # A 1.x tree (no install_namelists.sh) takes the plain copy, run for real.
        s = render('cam_aqua_fv')
        block = s[s.index('if [ -f ${EXOCAM}/cesm1.2.1/configs/${CONFIG_TYPE}/COMPONENTS ] && '):]
        block = block[:block.index('\nfi\n') + 4]
        with tempfile.TemporaryDirectory() as d:
            nl = os.path.join(d, 'ExoCAM', 'cesm1.2.1', 'configs', 'cam_aqua_fv')
            write(os.path.join(nl, 'COMPONENTS'), 'cam\n')
            write(os.path.join(nl, 'namelist_files', 'user_nl_cam'), 'nsplit = 32\n')
            case = os.path.join(d, 'case')
            os.makedirs(case)
            env = dict(os.environ, EXOCAM=os.path.join(d, 'ExoCAM'), CONFIG_TYPE='cam_aqua_fv')
            subprocess.run(['bash', '-ec', block], cwd=case, env=env, check=True)
            with open(os.path.join(case, 'user_nl_cam')) as f:
                self.assertEqual(f.read(), 'nsplit = 32\n')


class StockFileInSharedTree(unittest.TestCase):
    """_overlay_stale_errors against configs/<cfg>/SourceMods of a 2.0 tree."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, 'cesm1.2.1')
        write(os.path.join(root, 'SourceMods', 'src.cam', 'shared.F90'), STOCK)
        write(os.path.join(root, 'SourceMods', 'src.clm', 'landonly.F90'), STOCK)
        cfg = os.path.join(root, 'configs', 'cam_aqua_fv')
        write(os.path.join(cfg, 'COMPONENTS'), '# comment line\ncam share\n')
        write(os.path.join(cfg, 'SourceMods', 'src.share', 'exoplanet_mod.F90'), STOCK + '!own\n')
        self.sm = os.path.join(cfg, 'SourceMods')

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def check(self, rel, stock_md5):
        return build._overlay_stale_errors({'files': [{'rel': rel, 'stock_md5': stock_md5}]}, self.sm)

    def test_shared_file_matches(self):
        self.assertEqual(self.check('src.cam/shared.F90', md5(STOCK)), ([], True))

    def test_shared_file_stale(self):
        errs, checked = self.check('src.cam/shared.F90', '0' * 32)
        self.assertTrue(checked)
        self.assertIn('stale base', errs[0])

    def test_shared_file_is_not_new(self):
        errs, _ = self.check('src.cam/shared.F90', None)
        self.assertIn('new to SourceMods', errs[0])

    def test_config_own_file(self):
        self.assertEqual(self.check('src.share/exoplanet_mod.F90', md5(STOCK + '!own\n')), ([], True))

    def test_component_not_installed_is_missing(self):
        errs, _ = self.check('src.clm/landonly.F90', md5(STOCK))
        self.assertIn('stock file missing', errs[0])

    def test_old_layout_unchanged(self):
        os.remove(os.path.join(os.path.dirname(self.sm), 'COMPONENTS'))
        errs, _ = self.check('src.cam/shared.F90', md5(STOCK))
        self.assertIn('stock file missing', errs[0])


# Stands in for ExoCAM's install_sourcemods.sh: copies the shared exoplanet_mod
# and appends the config's values file, or fails on a config named 'bad'.
FAKE_INSTALLER = """#!/bin/sh
set -eu
root=$(cd "$(dirname "$0")" && pwd)
[ "$1" = bad ] && { echo "ERROR: bad sets exo_bogus, declared 0 times" >&2; exit 1; }
mkdir -p "$2/src.share"
cat "$root/SourceMods/src.share/exoplanet_mod.F90" "$root/configs/$1/exoplanet_values" \\
  > "$2/src.share/exoplanet_mod.F90"
"""


class ExoplanetTemplate(unittest.TestCase):
    """config_exoplanet_template: one shared exoplanet_mod.F90 plus a config's
    exoplanet_values (Phase 1 step 5), assembled by ExoCAM's own installer."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        root = os.path.join(self.tmp, 'cesm1.2.1')
        self.configs = os.path.join(root, 'configs')
        write(os.path.join(root, 'install_sourcemods.sh'), FAKE_INSTALLER)
        write(os.path.join(root, 'SourceMods', 'src.share', 'exoplanet_mod.F90'), STOCK)
        for cfg in ('cam_land_fv', 'bad'):
            write(os.path.join(self.configs, cfg, 'COMPONENTS'), 'cam share\n')
            write(os.path.join(self.configs, cfg, 'exoplanet_values'), f'!{cfg} values\n')
        build._ASSEMBLED_TEMPLATES.clear()

    def tearDown(self):
        build._ASSEMBLED_TEMPLATES.clear()
        shutil.rmtree(self.tmp)

    def test_assembled_by_installer(self):
        path = build.config_exoplanet_template(self.configs, 'cam_land_fv')
        with open(path) as f:
            self.assertEqual(f.read(), STOCK + '!cam_land_fv values\n')

    def test_assembled_once_per_config(self):
        a = build.config_exoplanet_template(self.configs, 'cam_land_fv')
        self.assertEqual(build.config_exoplanet_template(self.configs, 'cam_land_fv'), a)

    def test_installer_failure_stops_generate(self):
        with self.assertRaises(SystemExit) as cm:
            build.config_exoplanet_template(self.configs, 'bad')
        self.assertIn('exo_bogus', str(cm.exception))

    def test_config_own_file_wins(self):
        own = os.path.join(self.configs, 'cam_land_fv', 'SourceMods', 'src.share',
                           'exoplanet_mod.F90')
        write(own, STOCK + '!own\n')
        self.assertEqual(build.config_exoplanet_template(self.configs, 'cam_land_fv'), own)

    def test_1x_config_path_unchanged(self):
        # no COMPONENTS: the old per-config path, missing or not, for the caller
        os.remove(os.path.join(self.configs, 'cam_land_fv', 'COMPONENTS'))
        self.assertEqual(build.config_exoplanet_template(self.configs, 'cam_land_fv'),
                         os.path.join(self.configs, 'cam_land_fv', 'SourceMods',
                                      'src.share', 'exoplanet_mod.F90'))


class OrbitWarning(unittest.TestCase):
    """orb_iyear >= 0 (cam_mixed_fv: 2000) makes exo_eccen/obliq/mvelp inert."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cesm = os.path.join(self.tmp, 'cesm1.2.1')
        write(os.path.join(cesm, 'namelist_files', 'user_nl_cpl'), "orb_mode = 'fixed_year'\n")
        write(os.path.join(cesm, 'configs', 'cam_mixed_fv', 'namelist_files', 'user_nl_cpl'),
              "!orb_iyear = -1\norb_iyear = 2000\n")
        write(os.path.join(cesm, 'configs', 'cam_aqua_fv', 'namelist_files', 'user_nl_cpl'),
              "orb_iyear = -1\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def warn(self, config, **spec):
        return build._orbit_ignored_warnings(spec, build.config_cpl_files(self.tmp, config))

    def test_mixed_obliquity_warns(self):
        w = self.warn('cam_mixed_fv', exo_obliq=60.0)
        self.assertEqual(len(w), 1)
        self.assertIn('exo_obliq has no effect', w[0])
        self.assertIn('orb_iyear = 2000', w[0])

    def test_mixed_without_orbit_params_quiet(self):
        self.assertEqual(self.warn('cam_mixed_fv', exo_co2bar=0.0004), [])

    def test_exoplanet_orbit_quiet(self):
        self.assertEqual(self.warn('cam_aqua_fv', exo_obliq=60.0, exo_eccen=0.1), [])

    def test_no_orb_iyear_quiet(self):
        self.assertEqual(self.warn('cam_land_fv', exo_obliq=60.0), [])

    def test_shared_layer_read(self):
        write(os.path.join(self.tmp, 'cesm1.2.1', 'namelist_files', 'user_nl_cpl'), "orb_iyear = 1950\n")
        self.assertIn('orb_iyear = 1950', self.warn('cam_land_fv', exo_mvelp=90.0)[0])


if __name__ == '__main__':
    unittest.main()
