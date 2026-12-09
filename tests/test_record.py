"""Recording rows reach the file at once (critique C8, 2026-12-08): a killed program loses no row, and a failed write
ends the recording without leaving Session.add (the link's thread)."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from meter121 import record

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READING = {'t': 1765200000.0, 'value': 1.5, 'text': '1.500', 'unit': 'V', 'mode_name': 'DCV'}

CHILD = r'''
import os, sys, time
sys.path.insert(0, sys.argv[1])
from meter121 import record
s = record.Session()
s.start_recording(sys.argv[2])
for i in range(int(sys.argv[3])):
    s.add({'t': time.time(), 'value': 1.0 + i, 'text': '%.3f' % (1.0 + i), 'unit': 'V', 'mode_name': 'DCV'})
os._exit(0)                                            # as a crash or a kill: no flush, no stop_recording
'''


class Flush(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_rows_on_disk_after_a_kill(self):
        for n in (0, 1, 3):
            folder = os.path.join(self.tmp, str(n))
            subprocess.run([sys.executable, '-c', CHILD, ROOT, folder, str(n)], check=True)
            (name,) = os.listdir(folder)
            with open(os.path.join(folder, name), encoding='utf-8') as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 1 + n, n)
            self.assertTrue(lines[0].startswith('time,mode,display'))

    def test_failed_write_ends_the_recording(self):
        s = record.Session()
        s.start_recording(self.tmp)
        s.add(dict(READING))

        class Broken:
            def flush(self):
                raise OSError(28, 'No space left on device')

            def close(self):
                pass
        real = s._file
        s._file = Broken()
        s.add(dict(READING, t=READING['t'] + 1))           # must not raise
        real.close()
        snap = s.snapshot()
        self.assertFalse(snap['recording'])
        self.assertEqual(snap['rec_rows'], 1)
        self.assertIn('No space left on device', snap['rec_error'])
        s.add(dict(READING, t=READING['t'] + 2))           # no recording: nothing written, no error
        s.start_recording(self.tmp)
        self.assertIsNone(s.snapshot()['rec_error'])
        s.stop_recording()


if __name__ == '__main__':
    unittest.main()
