"""A missing END answer in the update routes (critique C2 / C3, 2026-12-08), with the program's own methods
(_update_firmware, _update_bootloader, _boot_send, _send_tracked, _guard) and its own Sender / BootSender over a
scripted meter.  Stubbed: the release download, the wait for page Ld, the entry to update mode, the packing questions and
the restart wait (recorded; `come_back` says what the meter reports after its restart)."""
import struct
import unittest

from meter121 import app as app_mod, releases, transfer

DATA = bytes(range(256)) * 40                          # 10240 bytes: 45 DATA packets
N = -(-len(DATA) // transfer.MAX_PAYLOAD)


class Meter:
    """Answers (seq, 0, seq + 1) into the program's sender.  stall_at: DATA from this seq on is not answered; silent:
    nothing is answered; lose_end: END is taken (installed) and the meter restarts, its answer lost; refuse_end: END is
    refused, its answer lost (the meter stays)."""

    def __init__(self, app, stall_at=None, silent=False, lose_end=False, refuse_end=False):
        self.app, self.stall_at, self.silent, self.lose_end, self.refuse_end = app, stall_at, silent, lose_end, refuse_end
        self.ends, self.installed, self.restarted = 0, False, False
        self.rx_dropped = 0
        self.state = 'connected'

    def send(self, pkt):
        if self.restarted:
            raise RuntimeError('not connected')        # link.send on a link that dropped with the restart
        ptype, seq = pkt[2], struct.unpack_from('<H', pkt, 3)[0]
        if self.silent:
            return
        if ptype == transfer.T_DATA and self.stall_at is not None and seq >= self.stall_at:
            return
        if ptype == transfer.T_END:
            self.ends += 1
            if self.refuse_end:
                return
            self.installed = True
            if self.lose_end:
                self.restarted = True
                return
        self.app._sender.answers.put((seq, 0, seq + 1))


class UpdateEnd(unittest.TestCase):
    def setUp(self):
        saved = (transfer.TIMEOUT_DATA, transfer.TIMEOUT_END, transfer.TIMEOUT_START, transfer.RTO_MIN)
        transfer.TIMEOUT_DATA = transfer.TIMEOUT_END = transfer.TIMEOUT_START = 0.02
        transfer.RTO_MIN = 0.01
        self.addCleanup(lambda: (setattr(transfer, 'TIMEOUT_DATA', saved[0]), setattr(transfer, 'TIMEOUT_END', saved[1]),
                                 setattr(transfer, 'TIMEOUT_START', saved[2]), setattr(transfer, 'RTO_MIN', saved[3])))
        old = releases.bootloader_files, releases.image
        releases.bootloader_files = lambda tag: (DATA, DATA[0x500:])
        releases.image = lambda tag: DATA
        self.addCleanup(lambda: (setattr(releases, 'bootloader_files', old[0]), setattr(releases, 'image', old[1])))

    def make(self, bl, mode, come_back=None, **meter):
        """come_back: (mode, version, bl) the meter reports during the restart wait, or None (it does not come back)."""
        a = app_mod.Companion.__new__(app_mod.Companion)
        a.update = {'state': 'idle', 'fw': ('F-1.38', 'v1.3.8'), 'bl': ('B-1.17', 'bl-v1.1.7')}
        a._picks = {}
        a.bl, a.version, a.mode, a.fw_kind, a.desk = bl, 'F-1.37', mode, 'fast', False
        a._sender = None
        a.events = []
        a.event = a.events.append
        a._wait_ld = lambda: None
        a._enter_update_mode = lambda: setattr(a, 'mode', 'bootloader')
        a.packed_fw = a.packed_bl = lambda: False
        a.waits = []

        def wait_restart(ready, failure, what, timeout=90.0, poll=None):
            a.waits.append(failure)
            if come_back is not None:
                a.mode, a.version, a.bl = come_back
            if not ready():
                raise transfer.TransferError(failure)
        a._wait_restart = wait_restart
        a.link = self.meter = Meter(a, **meter)
        return a

    # C2: first install over page Ld (EEVblog's bootloader)
    def test_first_install_stall_at_data_is_an_error(self):
        a = self.make('EEV', 'firmware', stall_at=40)
        with self.assertRaises(transfer.TransferError) as cm:
            a._update_bootloader()
        self.assertIn('no answer to packet 40', str(cm.exception))
        self.assertEqual((a.waits, self.meter.ends), ([], 0))

    def test_first_install_silent_at_start_is_an_error(self):
        a = self.make('EEV', 'firmware', silent=True)
        with self.assertRaises(transfer.TransferError) as cm:
            a._update_bootloader()
        self.assertIn('no answer to packet 0', str(cm.exception))
        self.assertEqual(a.waits, [])

    def test_first_install_lost_end_answer_restart_decides(self):
        a = self.make('EEV', 'firmware', come_back=('firmware', 'F-1.37', 'B-1.17'), lose_end=True)
        a._update_bootloader()
        self.assertTrue(self.meter.installed)
        self.assertEqual(len(a.waits), 1)
        self.assertIn('the END answer did not come', a.waits[0])
        self.assertEqual(a.update['done'], a.update['total'])

    def test_first_install_lost_end_answer_old_bootloader_reported(self):
        a = self.make('EEV', 'firmware', come_back=('firmware', 'F-1.37', 'EEV'), refuse_end=True)
        with self.assertRaises(transfer.TransferError) as cm:
            a._update_bootloader()
        self.assertIn('did not report bootloader B-1.17 (the END answer did not come: no answer to packet %d' % N,
                      str(cm.exception))

    # C3: update mode
    def test_update_mode_firmware_lost_end_answer_comes_back(self):
        a = self.make('B-1.17', 'firmware', come_back=('firmware', 'F-1.38', 'B-1.17'), lose_end=True)
        a._update_firmware()
        self.assertTrue(self.meter.installed)
        self.assertIn('the END answer did not come', a.waits[0])
        self.assertIn('then the link failed', a.waits[0])

    def test_update_mode_firmware_end_refused_does_not_come_back(self):
        a = self.make('B-1.17', 'firmware', come_back=None, refuse_end=True)
        with self.assertRaises(transfer.TransferError) as cm:
            a._update_firmware()
        self.assertIn('did not come back with F-1.38 (the END answer did not come: no answer to packet %d' % N,
                      str(cm.exception))

    def test_update_mode_bootloader_new_version_lost_end_answer(self):
        a = self.make('B-1.16', 'firmware', come_back=('firmware', 'F-1.37', 'B-1.17'), lose_end=True)
        a._update_bootloader()
        self.assertEqual(len(a.waits), 1)
        self.assertIn('the END answer did not come', a.waits[0])
        self.assertTrue(any(e.startswith('END answer missing') for e in a.events))

    def test_update_mode_bootloader_lost_end_answer_needs_the_firmware_back(self):
        """The bootloader alone reporting the new version (still in update mode) does not end the wait."""
        a = self.make('B-1.16', 'firmware', come_back=('bootloader', 'F-1.37', 'B-1.17'), lose_end=True)
        with self.assertRaises(transfer.TransferError) as cm:
            a._update_bootloader()
        self.assertIn('did not report bootloader B-1.17 (the END answer did not come', str(cm.exception))

    def test_update_mode_bootloader_unknown_before_lost_end_answer_is_an_error(self):
        """The bootloader before was never asked: a refused END cannot be told from an accepted one."""
        a = self.make(None, 'bootloader', come_back=('firmware', 'F-1.37', 'B-1.17'), lose_end=True)
        a._enter_update_mode = lambda: None
        with self.assertRaises(transfer.NoEndAnswer):
            a._update_bootloader()
        self.assertEqual(a.waits, [])

    def test_update_mode_bootloader_same_version_lost_end_answer_is_an_error(self):
        """The meter reports B-1.17 either way: a refused END cannot be told from an accepted one."""
        a = self.make('B-1.17', 'firmware', come_back=('firmware', 'F-1.37', 'B-1.17'), lose_end=True)
        with self.assertRaises(transfer.NoEndAnswer):
            a._update_bootloader()
        self.assertEqual(a.waits, [])
        self.assertFalse(any(e.startswith('END answer missing') for e in a.events))   # not reported as left to the restart

    def test_update_mode_bootloader_needs_the_firmware_back(self):
        """In update mode bl is the running bootloader: the wait is over only when a firmware reports it."""
        a = self.make('B-1.16', 'firmware', come_back=('bootloader', 'F-1.37', 'B-1.17'))
        with self.assertRaises(transfer.TransferError):
            a._update_bootloader()

    def test_own_bootloader_file_lost_end_answer_is_an_error(self):
        a = self.make('B-1.16', 'firmware', come_back=('firmware', 'F-1.37', 'B-1.16'), lose_end=True)
        a._picks = {'bootloader': {'text': 'mine.bin', 'tag': None, 'data': DATA[0x500:], 'expect': None}}
        with self.assertRaises(transfer.NoEndAnswer):
            a._update_bootloader()

    def test_sd_card_route_lost_end_answer_is_an_error(self):
        a = self.make('EEV', 'firmware', refuse_end=True)
        with self.assertRaises(transfer.NoEndAnswer):
            a._update_firmware()


if __name__ == '__main__':
    unittest.main()
