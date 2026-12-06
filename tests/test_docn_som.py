#!/usr/bin/env python3
"""
Regression tests for the SOM forcing-file edit (build.py
_build_docn_update_block).

The bug these lock down (found 2026-12-05, sbx_co2c_marsaqua_on1): the edit
was a line-oriented sed, 's|<filePath>.*</filePath>|...|', but ExoCAM's
user_docn.streams.txt.som puts each tag and its value on separate lines, so
the sed never matched and som_pop_frc_file was a silent no-op. The case ran
on the template's pop_frc file.

Run:  python3 tests/test_docn_som.py
"""
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import build


# ExoCAM's cam_aqua_fv user_docn.streams.txt.som (1.x and 2.0 alike).
TEMPLATE = """      <dataSource>
         GENERIC
      </dataSource>
      <domainInfo>
         <variableNames>
            time    time
            xc      lon
            yc      lat
            area    area
            mask    mask
         </variableNames>
         <filePath>
            /exo/initial_files/cam_aqua_fv
         </filePath>
         <fileNames>
            domain.ocn.4x5_100120_aquaplanet.nc
         </fileNames>
      </domainInfo>
      <fieldInfo>
         <variableNames>
            T     t
            hblt  h
            qdp   qbot
         </variableNames>
         <filePath>
            /exo/initial_files/cam_aqua_fv
         </filePath>
         <fileNames>
            pop_frc.4x5d.090130_aquaplanet_0OHT_Earth.nc
         </fileNames>
         <offset>
            0
         </offset>
      </fieldInfo>
"""

NEW = '/sandbox/co2-condense/inputs/pop_frc.4x5d_aquaplanet_frz_10m.nc'


def run_block(lines, text):
    """Run the generated lines in a temp dir holding the stream file."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'user_docn.streams.txt.som')
        with open(path, 'w') as f:
            f.write(text)
        proc = subprocess.run(['bash', '-c', '\n'.join(lines)], cwd=d,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)
        with open(path) as f:
            out = f.read()
    return proc.returncode, proc.stdout + proc.stderr, out


class DocnSomEdit(unittest.TestCase):

    def lines(self, cfg='cam_aqua_fv', val=NEW):
        return build._build_docn_update_block(
            {'config_type': cfg, 'som_pop_frc_file': val})

    def test_multiline_template_is_rewritten(self):
        rc, log, out = run_block(self.lines(), TEMPLATE)
        self.assertEqual(rc, 0, log)
        self.assertIn('            /sandbox/co2-condense/inputs\n', out)
        self.assertIn('            pop_frc.4x5d_aquaplanet_frz_10m.nc\n', out)
        self.assertNotIn('0OHT_Earth', out)
        # the domain block keeps its own path and file
        dom = out.split('</domainInfo>')[0]
        self.assertIn('/exo/initial_files/cam_aqua_fv', dom)
        self.assertIn('domain.ocn.4x5_100120_aquaplanet.nc', dom)
        self.assertEqual(len(out.splitlines()), len(TEMPLATE.splitlines()))

    def test_unrecognized_layout_stops_the_build(self):
        bad = TEMPLATE.replace('<fieldInfo>', '<fieldinfo>')
        rc, log, _ = run_block(self.lines(), bad)
        self.assertEqual(rc, 1)
        self.assertIn('ERROR: som_pop_frc_file', log)

    def test_land_config_and_unset_key_emit_nothing(self):
        self.assertEqual(self.lines(cfg='cam_land_fv'), [])
        self.assertEqual(build._build_docn_update_block({'config_type': 'cam_aqua_fv'}), [])


if __name__ == '__main__':
    unittest.main()
