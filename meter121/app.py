"""The companion program: meter link, decoded readings, session, local server, window.

    python -m meter121 [--port 8221] [--browser | --no-open]

The window is a native one (pywebview: WebKit on macOS, Edge WebView2 on Windows) where the system has a web view, else
the default browser; closing the window ends the program.  Recordings go to <Documents>/121GW unless --folder says
otherwise.
"""
import argparse
import collections
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
import webbrowser
from contextlib import contextmanager

from . import card, clock, clocktest, derived, diag, display, eventlog, frames, install, keys, module_ops, paths, record, releases, report, transfer
from . import settings as meter_settings
from .link import MeterLink
from . import server
from .server import serve

TITLE = '121GW Companion'


def config_path():
    """The program's settings file (JSON) in the user's configuration folder."""
    return os.path.join(paths.config_dir(), 'settings.json')


def event_log_path():
    """The event log file (eventlog.py) next to the settings file (so a test that moves the settings moves it too)."""
    return os.path.join(os.path.dirname(config_path()), 'events.log')


def load_settings():
    try:
        with open(config_path(), encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


_SAVE_LOCK = threading.Lock()                     # one writer of settings.json(.part) at a time: requests run on threads


def save_settings(d):
    p = config_path()
    with _SAVE_LOCK:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + '.part', 'w', encoding='utf-8') as f:
            json.dump(d, f, indent=1)
        os.replace(p + '.part', p)


DESK_STALE = 4.0                                 # seconds without a status frame before the meter is asked for page Ld
DESK_PERIOD = 1.0                                # seconds between looks of the desk watcher
DESK_PROBE_TIMEOUT = 1.5                         # seconds the page Ld has to answer a status request
KEY_ECHO_WAIT = 1.0                              # seconds to wait for the echo of a key frame
BL_VIA_FIRMWARE = (1, 4, 9)                      # firmware that installs a bootloader over the link itself (F-1.49)
LEAVE_CANCEL_WAIT = 3.0                          # extra seconds Leave waits for a stopped card operation to give the link back
LINK_WAIT = 2.5                                  # seconds a command waits for the link while the desk watcher's page check has it
SETTINGS_WAIT = 120.0                            # seconds a settings command waits for one already running (a read on the old
                                                 # BLE112 module goes in small pieces and can take tens of seconds)
TRACE_UI = os.environ.get('COMPANION_LOG') == '1'     # the page and the window report pointer events (diagnosis)
UPDATE_ACTIVE = ('downloading', 'waiting_ld', 'restarting', 'sending')      # update states that own the link
NAME_MAX = 40                                    # characters of a chosen file's name kept for the display
RELEASE_RECHECK = 1800.0                         # seconds between release checks while connected
RESTART_POLL = 1.0                               # seconds between update-mode probes on a link kept through the restart
VERSION_WAIT = 2.0                               # seconds to wait for the answer to a version request
VERSION_RETRY = 10.0                             # seconds between requests while the link is not ready
VERSION_TRIES = 3                                # version requests answered by the echo alone until the firmware counts as v2.05
EVENTS_KEEP = 300                                # events kept for the diagnosis report
BL_ASK_TRIES = 3                                 # bootloader questions (key code 0x92) until an answer counts as none
DAILY = 86400.0                                  # update check "daily": seconds between two release checks
HUNT_MIN_VERSION = (1, 1, 6)                     # firmware F-1.16: EEPROM 0x020 bit 4, the SETUP page HUnt (ble/bftset.s accepts 0..31)
CLAMP_MIN_VERSION = (1, 3, 5)                    # firmware F-1.35: EEPROM 0x020 bits 7..5, the SETUP page CLP (issue 39)
ADAPT_MIN_VERSION = (1, 2, 5)                    # firmware F-1.25: the reading rate for this power-on, settings in pages (IMP-55)
QUIET_MIN_VERSION = (1, 2, 4)                    # firmware F-1.24: the buzzer's third value qUiEt (ble/bftset.s accepts 0..2)
USER_CONT_MIN_VERSION = (1, 3, 3)                # firmware F-1.33: continuity codes 16, 17, settings 0x02D (two-byte) and 0x02F (IMP-64)
XDIAG_MIN_VERSION = (1, 1, 5)                    # firmware F-1.15: key codes 0x93 / 0x94 / 0x95 and STATUS 40..48 (ble/xdiag.s)
XDIAG_TRIES = 3                                  # tries of a key frame of the extended diagnosis / of the counters request
XDIAG_WAIT = 2.0                                 # seconds to wait for the answer to each try
XDIAG_STATUS_FIRST, XDIAG_STATUS_COUNT = 40, 9   # page Ld STATUS indices of the nine values (ble/bft.s bft_diag_tab)
CAREFUL_MIN_VERSION = (1, 1, 9)                  # firmware F-1.19: key codes 0x97 / 0x98, LIST max, CHUNK len (IMP-50)
CAREFUL_MTU = 23                                 # the old BLE112 module negotiates only the minimum (the BGM220S: 247)
L2_MIN_VERSION = (1, 3, 1)                       # firmware F-1.31: link 2 (IMP-62, key codes 0xA8 and 0xAA..0xB2)
PACKED_MIN_VERSION = (1, 3, 2)                   # firmware F-1.32: READZ and packed page Ld transfers (IMP-63)
PACKED_MIN_BOOTLOADER = (1, 1, 5)                # bootloader B-1.15: packed transfers in update mode (IMP-63)
PACE_TICKS = (30, 25, 20, 17, 14, 12, 10, 8, 7)  # link 2 block pace in TIM2 ticks (firmware l2_pace_tab; key 0xAA + index)
PACE_START = 2                                   # 20 ticks, 5 blocks a second (about 100 bytes/s; the worst link seen carried
                                                 # 7.5 indications a second of up to 20 bytes)
PACE_WINDOW = 10.0                               # seconds of one judgement of the pace
PACE_UP_CLEAN = 3                                # windows without a lost block before one step faster
PACE_DOWN = 2                                    # steps slower at a lost block or a stalled link (as TCP: down fast, up slowly)
HB_SEND = 5.0                                    # IMP-56: the byte 0xFE ("still here") when nothing was written for this long
HB_ON, HB_OFF = b'\xFE', b'\xFD'                 # the meter's watch: on (kept alive by any byte) / off before a disconnect
ALIVE_GAP = 8.0                                  # seconds without a byte from the meter (outside page Ld) before asking it
OFFLINE_AFTER = 60.0                             # seconds the link may stay down before "the meter is offline" (3 x 20 s)

MCLOCK_MIN_VERSION = (1, 1, 7)                   # firmware F-1.17: key code 0x96 / frame FA, STATUS 49..55 (sys/msical.s)
LEAVE_MIN_VERSION = (1, 1, 7)                    # firmware F-1.17: the page Ld request LEAVE (type 0x19, ble/bft.s)
API_MIN_VERSION = (1, 3, 3)                      # firmware F-1.33: the meter API on every screen: WHERE 0x1B, SHOW 0x1C, the
                                                 # settings GET / PUT outside page Ld (ble/bfapi.s, IMP-65)
STALL_MIN_VERSION = (1, 3, 9)                    # firmware F-1.39: STATUS 56, card read stalls ended with CMD12 (sd/diskio.s)
REGS_MIN_VERSION = (1, 4, 0)                     # firmware F-1.40: STATUS 57..69, the registers of the last read stall (D3)
DIPS_MIN_VERSION = (1, 4, 2)                     # firmware F-1.42: STATUS 70..107, supply dips during card reads, writes and idle time (D5 / D5b)
RWAIT_MIN_VERSION = (1, 4, 5)                    # firmware F-1.45: STATUS 116, read blocks without an end in 250 ms (D8b)
C13_MIN_VERSION = (1, 4, 4)                      # firmware F-1.44: STATUS 108..115, the CMD13 polling of the last read stall (D8)
ITEM_LD = 39                                     # set_item of the SETUP page Ld (set/menu.s)
SHOW_WAIT = 3.0                                  # seconds for the answer to WHERE / SHOW (sent twice at most)
LD_OPEN_WAIT = 5.0                               # seconds for page Ld to answer the status request after SHOW 39
MCLOCK_STATUS_FIRST, MCLOCK_STATUS_COUNT = 49, 7 # page Ld STATUS indices of the clock measurement

# the program's own settings (SETTINGS view), stored in settings.json; the meter's SETUP settings are on the meter
PREF_DEFAULTS = {'recordings_folder': None,      # None: <Documents>/121GW
                 'card_sync_folder': None,       # None: <recordings folder>/card
                 'ntp_server': clock.DEFAULT_SERVER,
                 'clock_on_connect': False,      # set the meter's clock from the time server after each connection
                 'update_check': 'connect',      # 'connect' (at each connection and every 30 min), 'daily', 'never'
                 'csv_format': 'comma',          # recordings: 'comma' = , and decimal point; 'semicolon' = ; and decimal comma
                 'log_trigger': 'all',           # recordings: which readings become rows, one of record.LOG_MODES (issue 40)
                 'log_interval': None,           # the interval (s) and the change threshold (counts) the user typed; None: the
                 'log_change': None,             # meter's from the last settings read ('log_from_meter'), else 1 s and 10
                 'theme': 'system',              # the page's colours: 'dark', 'light', or 'system' (follows the system's light/dark choice; default, owner 2026-11-07)
                 'digits': 'lcd',                # the reading's style: 'lcd' seven-segment (default), 'plain' font in fixed cells, 'plain0' as plain with a slashed zero (GitHub issue 55)
                 'reading_color_dark': 'auto',   # the LCD panel's colour in the dark theme: 'auto' (the theme's own) or '#rrggbb' (GitHub issue 57)
                 'reading_color_light': 'auto',  # the same in the light theme: one per theme, so that no colour vanishes with a theme change
                 'diag_log': False,              # the COMPANION_LOG=1 diagnosis, from the next start
                 'ext_diag': False,              # the meter counts link errors inside (F-1.15 on) and the report shows them
                 'offline_window': True}         # the window "meter is offline" after OFFLINE_AFTER (issue 23: Josh asked for off)
UPDATE_CHECKS = ('connect', 'daily', 'never')
THEMES = ('dark', 'light', 'system')
DIGITS = ('lcd', 'plain', 'plain0')
READING_COLOR_KEYS = ('reading_color_dark', 'reading_color_light')


def color_value(v):
    """A reading colour as stored: 'auto' or '#rrggbb' in lower case; None for anything else."""
    if isinstance(v, str) and (v == 'auto' or re.fullmatch('#[0-9a-fA-F]{6}', v)):
        return v.lower()
    return None
CSV_FORMATS = {'comma': (',', '.'), 'semicolon': (';', ',')}


def _missed_text(missed):
    """The end of an update's failure message: why the restart decided (a missing END answer), or nothing."""
    return '' if missed is None else ' (the END answer did not come: %s)' % missed


class Companion:
    def __init__(self, folder=None):
        """folder: the recordings folder given on the command line (--folder); it then overrides the setting."""
        self.settings = load_settings()
        # one change of the settings at a time, from reading the dictionary to publishing the stored result: requests
        # run on threads (server.py), and a write built from an older copy would undo a newer change
        self._prefs_lock = threading.RLock()
        self._pref_changes = collections.Counter()         # per setting: changes and resets so far
        for k in READING_COLOR_KEYS:                       # a hand-edited value is stored cleaned at the next save
            if k in self.settings:
                self.settings[k] = color_value(self.settings[k]) or PREF_DEFAULTS[k]
        self.events = collections.deque(maxlen=EVENTS_KEEP)    # (time, text) for the diagnosis report (report.py)
        # the same events in a file, so a closed program or a failed update leaves them behind (eventlog.py, issue 23);
        # a failed write is noted in memory only
        self.eventlog = eventlog.EventLog(event_log_path(), report.app_version(),
                                          on_error=lambda text: self.events.append((time.time(), text)))
        self.folder_forced = folder is not None
        self.folder = folder if folder is not None else self._pref_folder()
        self.clock = {'server': self.settings.get('ntp_server') or clock.DEFAULT_SERVER, 'last': None, 'auto': ''}
        self._clock_echo = None
        self.session = record.Session()
        # firmware of the connected meter (FEATURES.md 2.11 stage 3): 'unknown' until asked; 'fast' with version;
        # 'other' = the meter echoed the request without a version frame (v2.05 or the like-v2.05 build)
        self.fw_kind, self.version = 'unknown', None
        # bootloader (bootloader/DESIGN.md): 'EEV' = EEVblog's, 'B-A.BC' = the two-part bootloader, None = not known
        # (firmware older than F-1.03 does not answer the question); mode 'bootloader' = the meter is in its update mode
        self.bl, self.mode = None, 'unknown'
        self._echo = self._ver = self._blver = None
        self._asked = threading.Event()
        # firmware update (FEATURES.md 2.11 stage 4): state none / available / downloading / waiting_ld / sending / done /
        # error; 'later' hides the notice until the next connection
        # 'fw' / 'bl': (meter text, release tag) of a newer firmware / bootloader, or None; 'what' of a running update
        # 'picked': the label of a version or file the user chose (METER view) instead of the newest release; 'companion':
        # {'text', 'tag', 'url'} of a newer release of this program, or None
        self.update = {'state': 'none', 'fw': None, 'bl': None, 'checked': None, 'latest': [], 'check_error': '',
                       'what': None, 'step': '', 'later': False, 'done': 0,
                       'total': 0, 'message': '', 'picked': '', 'companion': None}
        self.staged = None                               # a file of the user's own, checked: {'kind', 'name', 'data', 'size', 'sha256'}
        self._picks = {}                                 # the chosen version / file of the running update, by kind
        self._sender = None
        self._cancel = False
        self.last_transfer = None                        # statistics of the last firmware / bootloader transfer
        # desk mode: the meter shows the SETUP page Ld (status frames stop, the page answers transfer requests); the
        # exclusive use of the link by one operation (probe, diagnosis, card, settings) is the lock
        self.desk = False
        self._frame_t = 0.0                              # time of the last status frame
        self._key_echo = None
        self._bft_lock = threading.Lock()
        self._bft_what = ''
        self._ops_sender = None
        self._ext_answers = queue.Queue(maxsize=64)      # answer frames of type 0x82 (card.py, settings.py)
        self._card_client = None
        self._card_gate = threading.Lock()               # makes "no operation running" and "start one" one step
        # derived values (derived.py); options survive restarts in settings.json under 'derived'
        try:
            self.derived = derived.Derived(self.settings.get('derived'))
        except ValueError:
            self.derived = derived.Derived()
        self.diag = {'values': [], 'text': ''}
        # extended link diagnosis (meter F-1.15 on): xdiag_on = the meter was told to count in this connection; the frame
        # F9 of the last counters request; xdiag = the result the report shows (xdiag_collect)
        self.xdiag_on = False
        self._xdiag_frame = None
        self._xdiag_evt = threading.Event()
        self._mclock_frame = None
        self._mclock_evt = threading.Event()
        self._follow_evt = threading.Event()              # FB 01 FA, the answer to key code 0xBD (module_ops)
        self.modpage = module_ops.ModulePage(self)
        self.l2c = {'on': False}                         # link 2 of this connection (IMP-62): on, pace index, clean windows
        self._readz_probe = None                         # READZ support found by asking when the version is unknown
        self.xdiag = {'state': 'not read'}
        # the clock test (firmware F-1.55 on, clocktest.py): the page shows the running notice while busy and the
        # verdict and the saved file once done_job reaches job
        self.clocktest_st = {'busy': False, 'steps': 0, 'elapsed': 0.0, 'verdict': '', 'findings': [], 'file': '',
                             'name': '', 'error': None, 'job': 0, 'done_job': 0}
        self._hb_quiet = False                           # IMP-56: no heartbeat bytes (a disconnect by the user is under way)
        self._hb_run = True                              # the heartbeat thread works (tests drive _hb_step themselves)
        self.hb = {'sent': 0, 'probes': 0, 'dead': 0}    # heartbeat bytes sent, probes made, links found dead
        self._alive = (0.0, -1)                          # (time, rx_bytes) of the last byte seen from the meter
        self._lost_since = None                          # the link is down since (while the program wants it)
        self.offline = False                             # the meter has been unreachable for OFFLINE_AFTER
        self._st_n, self._st_first, self._st_last = 0, None, None   # status frames of this connection (frames per second)
        self.card_st = {'files': [], 'listed': False, 'free_bytes': None, 'total_bytes': None, 'busy': False, 'op': '', 'progress': 0.0,
                        'sync': {'folder': self.settings.get('card_sync_folder'), 'last': None, 'copied': 0},
                        'error': None, 'result': '', 'job': 0, 'done_job': 0}
        self.settings_st = {'items': [], 'error': None}
        self._settings_gate = threading.Lock()           # one settings command at a time (issue 37)
        self.link = MeterLink(self._frame, self._state)
        threading.Thread(target=self._ask_version, name='version', daemon=True).start()
        threading.Thread(target=self._watch_desk, name='desk', daemon=True).start()
        threading.Thread(target=self._pace_loop, name='pace', daemon=True).start()
        threading.Thread(target=self._hb_loop, name='heartbeat', daemon=True).start()
        threading.Thread(target=self._recheck_releases, name='releases', daemon=True).start()

    def _frame(self, kind, frame, t):
        if kind == frames.STATUS:
            r = display.decode(frame, t)
            self.derived.feed(r)
            self.session.add(r, self.derived.verdict())      # the verdict of this reading is the log trigger's
            self._st_n, self._st_first, self._st_last = self._st_n + 1, (t if self._st_first is None else self._st_first), t
            if self.desk:
                self.event('page Ld left (status frames again)')
            self._frame_t, self.desk = t, False          # status frames are sent only while page Ld is not shown
        elif kind == frames.VERSION:
            self._ver = frames.version_text(frame)
        elif kind == frames.BL_VERSION:
            self._blver = frames.bl_version_text(frame)
        elif kind == frames.XDIAG:
            self._xdiag_frame = frame
            self._xdiag_evt.set()
        elif kind == frames.MCLOCK:
            self._mclock_frame = frame
            self._mclock_evt.set()
        elif kind == frames.FOLLOW:
            self._follow_evt.set()
        elif kind == frames.KEY_ECHO:
            self._key_echo = frame
            if frame == frames.VERSION_REQUEST:
                self._echo = t
        elif kind == frames.CLOCK_ECHO:
            self._clock_echo = frame
        elif kind == frames.BFT:
            if frame[2] == card.T_ANSWER:                # answers of the card and settings requests
                try:
                    self._ext_answers.put_nowait(frame)
                except queue.Full:
                    pass
                return
            a = transfer.answer(frame)
            if a is not None:
                for sender in (self._sender, self._ops_sender):
                    if sender is not None:
                        sender.answers.put(a)

    def event(self, text):
        """One line of the event log (the diagnosis report anonymises it), kept in memory and in the event log file."""
        t = time.time()
        self.events.append((t, text))
        self.eventlog.write(t, text)

    def _state(self, state, detail):
        self.event('link %s%s' % (state, (': ' + detail) if detail else ''))
        self.desk = False                                # a new connection or none: the page is not known any more
        self._frame_t = 0.0
        self.xdiag_on = False                            # the counting is told again at each connection
        self.l2c = {'on': False}                          # link 2 is asked for again at each connection
        self._readz_probe = None                         # READZ support found by asking (card.Card, version unknown)
        self._st_n, self._st_first, self._st_last = 0, None, None
        if state == 'connected':
            self.fw_kind, self.version, self.mode = 'unknown', None, 'unknown'
            self.modpage.connection_new(self.link.device[0] if self.link.device else None)
            if self.update['state'] in ('none', 'available', 'done', 'error'):
                self.update.update(state='none', later=False, message='')
            self._asked.set()

    def _ask_version(self):
        """After each connection: what runs on the meter.  The firmware answers the version request with its echo and,
        the fast build, a version frame (then the bootloader question, F-1.03 on); the bootloader's update mode answers
        only its own status request.  Nothing at all: the link was not ready (page Ld shown or an SD access running):
        ask again later."""
        while True:
            self._asked.wait()
            echo_only = 0                                # answers with the echo but without a version frame
            ld_noted = False
            while self.link.state == 'connected' and self.mode == 'unknown':
                if self.desk:                            # page Ld: every byte goes to the transfer, the meter cannot
                    if not ld_noted:                     # answer a version question there (issue 30): ask once it
                        self.event('page Ld shown: the version is asked when the meter leaves it')   # leaves the page
                        ld_noted = True
                    time.sleep(1.0)
                    continue
                self._echo = self._ver = self._blver = None
                try:
                    self.link.send(frames.VERSION_REQUEST)
                except (RuntimeError, OSError, TimeoutError):
                    break
                end = time.time() + VERSION_WAIT
                while time.time() < end and self._ver is None:
                    time.sleep(0.05)
                self.event('version question: %s' % ('answer %s' % self._ver if self._ver is not None else
                                                     'echo only' if self._echo is not None else 'no answer'))
                if self._ver is not None or self._echo is not None:
                    if self.link.l2.locked:              # blocks of link 2, kept from an earlier connection (link.py)
                        self.event('link 2 blocks from an earlier connection: decoded')
                    else:
                        self.link.l2_expected = False    # plain answers: no decoder in front (it holds bytes back)
                if self._ver is not None:
                    self.fw_kind, self.version = 'fast', self._ver
                    self.bl = self._ask_bootloader()
                    self.mode = 'firmware'
                    self._xdiag_connect()
                    self._link2_connect()
                    self._check_release()
                    self._clock_on_connect()
                elif self._echo is not None:
                    echo_only += 1
                    if echo_only < VERSION_TRIES:       # the version frame may have been lost (GitHub issue 9: F-1.12
                        continue                         # was shown as v2.05): ask again before deciding "v2.05"
                    self.fw_kind, self.mode = 'other', 'firmware'
                    self._clock_on_connect()
                else:
                    v = self._boot_probe()
                    self.event('update-mode probe: %s' % ('bootloader %d.%d.%d' % v if v is not None else 'no answer'))
                    if v is not None:
                        self.link.l2_expected = False    # the bootloader answers plain
                        self.bl, self.mode = releases.bootloader_text(v), 'bootloader'
                        self._check_release()
                    else:
                        time.sleep(VERSION_RETRY)
            self._asked.clear()

    # ------------------------------------------------------------------ extended link diagnosis (meter F-1.15 on)
    def _xdiag_supported(self):
        """True when the connected meter runs the fast firmware F-1.15 or newer: only that firmware knows the key codes
        0x93 / 0x94 / 0x95 and STATUS 40..48.  Older firmware gets none of them."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= XDIAG_MIN_VERSION

    def _hunt_supported(self):
        """True when the connected meter runs F-1.16 or newer: only that firmware takes bit 4 of the setting id 0x020 (the
        capacitance anti-hunting, row HUnt); older firmware refuses the value."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= HUNT_MIN_VERSION

    def _clamp_supported(self):
        """True when the connected meter runs F-1.35 or newer: only that firmware takes bits 7..5 of the setting id 0x020
        (the current clamp ratio, row CLP, GitHub issue 39); older firmware refuses the value."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= CLAMP_MIN_VERSION

    def _link_adapt_supported(self):
        """True when the connected meter runs F-1.25 or newer: the reading rate for this power-on (key codes 0x99..0x9C)
        and the settings in pages (GET start max), IMP-55, GitHub issue 30."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= ADAPT_MIN_VERSION

    def _meter_key(self):
        dev = self.link.device
        return dev[0] if dev else None

    # ------------------------------------------------------------------ link 2 (old BLE112 module, firmware F-1.31 on)
    def l2_supported(self):
        """True on an old BLE112 link (MTU 23, careful_wanted) with firmware F-1.31 or newer (link 2, IMP-62)."""
        v = releases.version_of_meter(self.version)
        return self.careful_wanted() and v is not None and v >= L2_MIN_VERSION

    def link2_note(self):
        """A note for an old BLE112 module whose firmware has no link 2 (the readings come plain and may be lost)."""
        if self.link.state == 'connected' and self.careful_wanted() and not self.l2_supported():
            return ('this meter\'s old Bluetooth module damages and loses readings; firmware F-1.31 or newer sends them '
                    'protected and faster (link 2): update the firmware')
        return None

    def _link2_connect(self):
        """After the version question, on an old BLE112 link with F-1.31 or newer: the block pace saved for this meter
        (else PACE_START), then key code 0xA8: from its echo on the meter sends link 2 blocks (frames.Link2 decodes them;
        firmware ble/link2.s).  Each step waits for its echo."""
        if not self.l2_supported():
            if self.module_kind() == 'own' and self.link.l2.locked:
                self._link2_end()
            return
        idx = self._pace_saved()
        idx = PACE_START if idx is None else idx
        try:
            with self._ops('link 2', need_desk=False, wait=LINK_WAIT):
                if self.desk:
                    raise RuntimeError('page Ld owns the link')
                if not self._key_with_echo(0xAA + idx):
                    self.event('link 2: no echo of the pace key after %d tries' % XDIAG_TRIES)
                    return
                self.link.l2_expected = True             # from the 0xA8 echo on the meter sends blocks
                got = self._l2_request()
                if got is None:
                    self.link.l2_expected = False
                    self.event('link 2: no echo of 0xA8 and no blocks')
                    return
                if got == 'blocks':
                    self.event('link 2: no echo of 0xA8, but blocks arrive: the meter sends link 2')
        except (RuntimeError, OSError, TimeoutError) as e:
            self.event('link 2: the meter was not told (%s)' % e)
            return
        self.l2c = {'on': True, 'pace': idx, 'clean': 0, 'win': None}
        self.event('link 2 on: readings in blocks with repair bytes, %.1f blocks a second' % (
            1.0 / (PACE_TICKS[idx] * frames.L2_TICK_S)))

    def _link2_end(self):
        """The meter still sends link 2 blocks from an earlier connection, but this module needs none: 0xFD ends them
        (ble/link2.s l2_off) and the readings come plain."""
        try:
            with self._ops('link 2 off', need_desk=False, wait=LINK_WAIT):
                if self.desk:                            # page Ld takes every byte: 0xFD would not end the blocks
                    return
                seen, end = self.link.plain_status, time.time() + 3.0
                self.link.send(HB_OFF)
                while time.time() < end and self.link.plain_status == seen:
                    time.sleep(0.05)
                if self.link.plain_status != seen:
                    self.link.l2_expected = False
                    self.event('link 2 of an earlier connection ended')
                else:
                    self.event('link 2 of an earlier connection: no plain reading after 0xFD')
        except (RuntimeError, OSError, TimeoutError) as e:
            self.event('link 2 of an earlier connection not ended: %s' % e)

    def _new_sender(self):
        """The sender for page Ld; with our module firmware several packets are on the way at a time
        (transfer.Sender._run_ahead)."""
        ahead = self.module_kind() == 'own' and self.link.stats.fast_write
        return transfer.Sender(self.link.send, (lambda pkt: self.link.send(pkt, confirm=False)) if ahead else None)

    def _pace_saved(self):
        """The pace index saved for this meter (settings 'link_paces' by its Bluetooth address), measured by this version
        of the program; None if none (after an update every meter starts at PACE_START again)."""
        if self.settings.get('link_paces_by') != report.app_version():
            return None
        v = (self.settings.get('link_paces') or {}).get(self._meter_key())
        return v if isinstance(v, int) and 0 <= v < len(PACE_TICKS) else None

    def _pace_save(self, idx):
        key = self._meter_key()
        if key is None:
            return
        with self._prefs_lock:                             # change and store as one step
            if self.settings.get('link_paces_by') != report.app_version():
                self.settings['link_paces'] = {}
            paces = dict(self.settings.get('link_paces') or {})
            paces[key] = idx
            self.settings['link_paces'] = paces
            self.settings['link_paces_by'] = report.app_version()
            for old in ('link_rates', 'link_rates_by'):   # the reading rates of 1.2.36 / 1.2.37 (no longer used)
                self.settings.pop(old, None)
            self._save_live()

    def _pace_change(self, idx, why):
        """Set the block pace index idx (clamped), tell the meter, save it for this meter."""
        c = self.l2c
        idx = max(0, min(len(PACE_TICKS) - 1, idx))
        if idx == c['pace']:
            return
        with self._ops('link 2 pace', need_desk=False, wait=0.0):
            if not self._key_with_echo(0xAA + idx):
                raise RuntimeError('the meter did not echo the pace')
        c['pace'], c['clean'] = idx, 0
        self._pace_save(idx)
        self.event('link 2: %.1f blocks a second (%s)' % (1.0 / (PACE_TICKS[idx] * frames.L2_TICK_S), why))

    def _pace_fail(self, why):
        """A stalled link: a slower pace saved at once, so the reconnection starts there."""
        c = self.l2c
        if not c.get('on'):
            return
        idx = max(0, c['pace'] - PACE_DOWN)
        c['pace'], c['want'] = idx, None                 # a pace wanted from a download is overruled by the stall
        self._pace_save(idx)
        self.event('link 2: %s; %.1f blocks a second saved for the next connection' % (
            why, 1.0 / (PACE_TICKS[idx] * frames.L2_TICK_S)))

    def _pace_loop(self):
        while True:
            time.sleep(1.0)
            try:
                self._pace_step(time.time())
            except (RuntimeError, OSError, TimeoutError) as e:
                self.event('link 2 pace: %s' % e)

    def _pace_step(self, now):
        """Every PACE_WINDOW seconds (link 2 on): a lost block -> PACE_DOWN steps slower; PACE_UP_CLEAN clean windows ->
        one step faster; readings but no blocks -> the meter left link 2 (a restart, a wake): asked again.
        P8: on page Ld (firmware F-1.32 on: its answers come in TEXT blocks) a key cannot reach the meter, so a window
        with blocks is judged into c['want'] (a loss: PACE_DOWN below the pace in use, saved at once; PACE_UP_CLEAN clean
        windows: one step above it, saved only once sent); a window without blocks (no answer queued) is not judged.
        Off page Ld and with no card job running, the wanted pace is sent first."""
        c, L = self.l2c, self.link
        if not c.get('on'):
            return
        ld_judged = self.desk and self.packed_fw()       # F-1.32 on: page Ld answers in TEXT blocks
        if L.state != 'connected' or (self.desk and not ld_judged) or self._update_active() or self.mode != 'firmware':
            c['win'] = None
            return
        want = c.get('want')
        if not self.desk and want is not None and not self.card_st['busy']:
            try:
                if want != c['pace']:
                    self._pace_change(want, 'judged during a card transfer')
                c['want'], c['want_err'] = None, None
            except (RuntimeError, OSError, TimeoutError) as e:
                if c.get('want_err') != str(e):          # want kept for the next step; the same failure noted once
                    c['want_err'] = str(e)
                    self.event('link 2 pace: %s (tried again)' % e)
        s = L.l2.stats
        cur = (now, s['lost'], s['blocks'], self._st_n, self.desk)
        if c['win'] is None or c['win'][4] != self.desk:
            c['win'] = cur                               # a new window when the page Ld comes or goes
            return
        t0, lost0, blocks0, st0, _ = c['win']
        if now - t0 < PACE_WINDOW:
            return
        c['win'] = cur
        if self.desk:
            lost = s['lost'] - lost0
            if s['blocks'] == blocks0 and not lost:
                return                                   # no answer was sent in this window: nothing to judge
            if lost:
                want = max(0, c['pace'] - PACE_DOWN)
                c['want'], c['clean'] = want, 0
                self._pace_save(want)
                self.event('link 2: %d blocks lost in %.0f s on page Ld; %.1f blocks a second after it' % (
                    lost, PACE_WINDOW, 1.0 / (PACE_TICKS[want] * frames.L2_TICK_S)))
                return
            c['clean'] += 1
            if c['clean'] >= PACE_UP_CLEAN and c.get('want') is None and c['pace'] < len(PACE_TICKS) - 1:
                c['want'] = c['pace'] + 1
            return
        if s['blocks'] == blocks0 and self._st_n > st0:
            with self._ops('link 2', need_desk=False, wait=0.0):
                if not (self._key_with_echo(0xAA + c['pace']) and self._l2_request()):
                    raise RuntimeError('the meter did not echo link 2')
            self.event('link 2 set again (the meter had left it)')
            return
        lost = s['lost'] - lost0
        if lost:
            self._pace_change(c['pace'] - PACE_DOWN, '%d blocks lost in %.0f s' % (lost, PACE_WINDOW))
            return
        c['clean'] += 1
        if c['clean'] >= PACE_UP_CLEAN and c['pace'] < len(PACE_TICKS) - 1:
            self._pace_change(c['pace'] + 1, 'no block lost for %.0f s' % (PACE_UP_CLEAN * PACE_WINDOW))

    def _quiet_supported(self):
        """True when the connected meter runs F-1.24 or newer: only that firmware takes the buzzer's third value qUiEt
        (the key beeps silent, the measurement beeps sounding; GitHub issue 28)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= QUIET_MIN_VERSION

    def _user_cont_supported(self):
        """True when the connected meter runs F-1.33 or newer: only that firmware has the continuity codes 16 DNUSr and
        17 UPUSr with the user threshold (two-byte setting 0x02D) and hysteresis (0x02F) (IMP-64)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= USER_CONT_MIN_VERSION

    def _xdiag_connect(self):
        """After the version and bootloader questions of a connection: switch the meter's counting on when the setting
        is on and the firmware knows it."""
        if not self.settings.get('ext_diag'):
            return
        if not self._xdiag_supported():
            self.event('extended diagnosis: not switched on, the meter has %s (F-1.15 or newer needed)' % (self.version or 'v2.05'))
            return
        self._xdiag_switch(True)

    def _xdiag_switch(self, on):
        """Send key code 0x93 (on, counters cleared) or 0x94 (off) and wait for its echo, up to XDIAG_TRIES times.
        Returns True when the meter echoed it.  Never sent to firmware older than F-1.15, and not while the page Ld owns
        the link (no key arrives there)."""
        what = 'extended diagnosis ' + ('on' if on else 'off')
        if not self._xdiag_supported():
            self.event('%s: not sent, the meter has %s' % (what, self.version or 'v2.05'))
            return False
        frame = frames.XDIAG_ON_REQUEST if on else frames.XDIAG_OFF_REQUEST
        try:
            with self._ops(what, need_desk=False, wait=LINK_WAIT):
                if self.desk:
                    raise RuntimeError('page Ld owns the link')
                for _ in range(XDIAG_TRIES):
                    self._key_echo = None
                    self.link.send(frame)
                    end = time.time() + XDIAG_WAIT
                    while time.time() < end and self._key_echo != frame:
                        time.sleep(0.02)
                    if self._key_echo == frame:
                        self.xdiag_on = on
                        self.event('%s: confirmed' % what)
                        return True
        except (RuntimeError, OSError, TimeoutError) as e:
            self.event('%s: not done (%s)' % (what, e))
            return False
        self.event('%s: no echo after %d tries' % (what, XDIAG_TRIES))
        return False

    def xdiag_collect(self):
        """The meter's nine counters for the report (setting ext_diag on, firmware F-1.15 or newer): on the page Ld the
        STATUS values 40..48, else the counters request 0x95 (up to XDIAG_TRIES tries of XDIAG_WAIT seconds each).
        The result is kept in self.xdiag: {'state': 'off' | 'unsupported' | 'values' | 'error', 'values', 'source',
        'counting', 'text'}."""
        res = {'state': 'off', 'text': 'off (SETTINGS: Extended diagnosis)'}
        if self.settings.get('ext_diag'):
            if self.link.state != 'connected':
                res = {'state': 'error', 'text': 'not connected to a meter'}
            elif not self._xdiag_supported():
                res = {'state': 'unsupported',
                       'text': 'not supported by this firmware (%s; F-1.15 or newer needed)' % (self.version or 'v2.05')}
            else:
                res = self._xdiag_read()
                if self._mclock_supported():
                    res['clock'] = self._mclock_read()
        self.xdiag = res
        return res

    def _leave_supported(self):
        """True when the meter (last version answer of this connection, F-1.17 or newer) takes the LEAVE request.  The
        version is asked before the page Ld is shown, so it is known while the page owns the link."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= LEAVE_MIN_VERSION

    def where(self):
        """The meter API's WHERE (F-1.33 on): dial position, function, SETUP page (set_item), edit state and flags."""
        if not self._api_supported():
            raise RuntimeError('this firmware (%s) has no meter API (F-1.33 or newer needed)' % (self.version or 'unknown'))
        with self._ops('where', need_desk=False, wait=LINK_WAIT) as (_, client):
            return dict(self._where(client), ok=True)

    def show_page(self, item):
        """The meter API's SHOW (F-1.33 on): the meter goes to SETUP page `item` (set_item 0..12, 20..48) with the
        steps of SETUP presses; answers the meter's status (0 shown, 3 not now, 0x22 not reachable here) and WHERE."""
        if not isinstance(item, int) or isinstance(item, bool) or not (0 <= item <= 12 or 20 <= item <= 48):
            raise ValueError('the page must be a SETUP item 0..12 or 20..48')
        if not self._api_supported():
            raise RuntimeError('this firmware (%s) has no meter API (F-1.33 or newer needed)' % (self.version or 'unknown'))
        with self._ops('show page', need_desk=False, wait=LINK_WAIT) as (_, client):
            try:
                st, _, _ = client.request(card.T_SHOW, bytes([item]), timeout=SHOW_WAIT, retries=2,
                                          answer=card.ANSWER_HEAD)
            except card.CardError as e:
                raise RuntimeError('no answer to SHOW: %s' % e) from e
            where = self._where(client)
        self.event('page %d asked for (SHOW: status %d), the meter shows page %d' % (item, st, where['item']))
        if st != 0:
            why = self._show_refusal(where) if st == 3 else 'the page does not exist in this function'
            raise RuntimeError('the meter did not show page %d: %s' % (item, why or 'status %d' % st))
        return dict(where, ok=True)

    def _leave_possible(self):
        """True when LEAVE is sent: the meter takes it (F-1.17 on), or its version is not known because the program
        connected while page Ld was shown (the version is asked only once the meter leaves the page, issue 30): then
        LEAVE is tried, and a firmware without it gives no answer."""
        return self._leave_supported() or (self.desk and self.version is None and self.fw_kind == 'unknown')

    def leave_ld(self):
        """Leave the page Ld from here (keys do not reach the meter while the page owns the link)."""
        old = ('this firmware (%s) cannot be told to leave the page Ld: press SETUP on the meter (F-1.17 or newer '
               'needed)' % (self.version or 'unknown'))
        if not self._leave_possible():
            raise RuntimeError(old if self.desk else 'page Ld is not shown')
        wait = LINK_WAIT
        if self.card_st['busy']:                         # a card operation that keeps retrying holds the link (GitHub
            self.card_cancel()                           # issue 9: "the link is busy: list"): stop it first; it ends
            wait = LINK_WAIT + LEAVE_CANCEL_WAIT         # at its next half-second check of the answers
            self.event('leave page Ld: the running card operation (%s) is stopped' % self.card_st['op'])
        unknown = not self._leave_supported()
        stopped = wait > LINK_WAIT
        try:
            with self._ops('leave page Ld', need_desk=False, wait=wait) as (sender, _):
                if not self.desk and stopped:            # the stopped operation had shown page Ld itself and has
                    self.event('page Ld left: the stopped card operation showed the page before again')
                    return {'ok': True}                  # shown the page before again (_ops, _close_ld)
                if not self.desk:
                    raise RuntimeError('page Ld is not shown')
                sender.leave()
        except transfer.TransferError as e:
            if unknown:                                  # version not known: a firmware before F-1.17 does not answer
                raise RuntimeError(old) from e
            raise
        self.event('page Ld left by the program (LEAVE request)')
        return {'ok': True}

    def _l2_block_time(self):
        """Seconds of one link-2 block at the current pace, 0 without link 2: card.Client waits at least twice the
        blocks of the answer it asks for, plus a second (card.Client.l2_wait)."""
        c = self.l2c
        if not c.get('on'):
            return 0.0
        return PACE_TICKS[c['pace']] * frames.L2_TICK_S

    def packed_fw(self):
        """True when the firmware packs card reads (READZ) and takes packed page Ld transfers (F-1.32 on, IMP-63)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= PACKED_MIN_VERSION

    def _packed_card(self):
        """READZ for card reads: True from F-1.32; None while the version is not known (page Ld already shown at the
        connection: card.Card asks once), then what that found for this connection; False otherwise."""
        if self.packed_fw():
            return True
        if self.version is None and self.fw_kind != 'other':
            return self._readz_probe
        return False

    def packed_bl(self):
        """True when the two-part bootloader takes packed transfers in its update mode (B-1.15 on, IMP-63)."""
        v = releases.version_of_bootloader(self.bl)
        return v is not None and v >= PACKED_MIN_BOOTLOADER

    def small_pieces(self):
        """True when card and settings answers come in small, adaptive pieces: every old BLE112 link (careful_wanted),
        link 2 on or off.  Link 2 repairs damaged bytes inside a block, but a block the PC's Bluetooth loses is gone,
        and with it the whole answer: a 232-byte piece needs 16 blocks in a row (GitHub issue 49, a USB dongle that lost
        a fifth of them: every download failed at chunk 0).  The adaptive pieces halve after a lost one and grow again
        after good ones, so a good link still gets large pieces.  Never with our module firmware."""
        return self.careful_wanted()

    def module_kind(self):
        """The Bluetooth module of this connection: 'new' (BGM220S, MTU 247), 'old' (BLE112 with its original firmware:
        MTU 23), 'own' (BLE112 with our firmware: link.OWN_SERVICE), None when the Bluetooth
        backend gives no MTU."""
        st = self.link.stats
        if st.own_module:
            return 'own'
        if st.mtu is None:
            return None
        if st.mtu != CAREFUL_MTU:
            return 'new'
        return 'old'

    def ahead_bytes(self):
        """Bytes of an answer that are here when the next card piece is asked for (card.Card): AHEAD_HELD when our
        module offers an MTU over 23, as it does only at 115200 and only with the hold of a request until the meter is
        quiet (ble-module src/att.c, src/uart.c); AHEAD_BYTES with our module otherwise; 0 = no early requests."""
        st = self.link.stats
        if self.module_kind() != 'own':
            return 0
        return card.AHEAD_HELD if st.mtu is not None and st.mtu > CAREFUL_MTU else card.AHEAD_BYTES

    def _careful_fw(self):
        """The meter's firmware knows careful mode (F-1.19 on)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= CAREFUL_MIN_VERSION

    def careful_wanted(self):
        """True when the link is to a BLE112 module with its original firmware and the meter knows careful mode."""
        return self.module_kind() == 'old' and self._careful_fw()

    def _hb_loop(self):
        """IMP-56 (owner design 2026-11-08, GitHub issue 23): every second, outside every lock (the link test holds the
        link for a minute, the heartbeat must not wait for it).  While connected and not on page Ld or in the bootloader:
        the byte 0xFE when nothing was written for HB_SEND (any byte keeps the meter's watch alive; firmware before
        F-1.26 ignores it); when no byte came from the meter for ALIVE_GAP outside page Ld, the version question
        (3 tries); no answer: the link is dead, connect again.  While the link is down and wanted: after OFFLINE_AFTER
        the meter is offline (the page shows a window)."""
        while True:
            time.sleep(1.0)
            if not self._hb_run:
                continue
            try:
                self._hb_step(time.time())
            except (RuntimeError, OSError, TimeoutError) as e:
                self.event('heartbeat: %s' % e)
            except Exception as e:                       # noqa: BLE001 - a bug must not end the heartbeat for good
                self.event('heartbeat: %s: %s' % (type(e).__name__, e))

    def _hb_step(self, now):
        L = self.link
        if L.state != 'connected':
            if L.state == 'idle' or not L.want:
                self._lost_since, self.offline = None, False
            elif self._lost_since is None:
                self._lost_since = now
            elif not self.offline and now - self._lost_since >= OFFLINE_AFTER:
                self.offline = True
                self.event('the meter is offline: no connection for %.0f s' % (now - self._lost_since))
            return
        self._lost_since, self.offline = None, False
        if self._alive[1] != L.rx_bytes:
            self._alive = (now, L.rx_bytes)
        quiet = (self._hb_quiet or self.desk or self.mode == 'bootloader' or self.update['state'] == 'restarting')
        if not quiet and now - L.last_write >= HB_SEND:
            L.send(HB_ON, timeout=2.0)
            self.hb['sent'] += 1
        if (quiet or self.mode != 'firmware' or self._update_active()
                or now - self._alive[0] < ALIVE_GAP):
            return
        try:
            with self._ops('alive check', need_desk=False, wait=0.0):
                self.hb['probes'] += 1
                answered = self._key_with_echo(0x90)
        except RuntimeError:                             # the link is busy (page Ld probe, a transfer): next second
            return
        if answered or L.rx_bytes != self._alive[1]:
            self._alive = (time.time(), L.rx_bytes)
            return
        self.hb['dead'] += 1
        self.event('the meter did not answer for %.0f s (3 questions): connecting again' % (time.time() - self._alive[0]))
        self._pace_fail('the link stalled')              # a stalled link counts against the pace (issue 30)
        self._alive = (time.time(), L.rx_bytes)
        try:                                             # P7: a meter with F-1.31 .. F-1.40 stuck after a second 0xA8 sends
            L.send(HB_OFF, timeout=1.0)                  # nothing until 0xFD (l2_off); it reaches the meter while the
        except (RuntimeError, OSError, TimeoutError):    # link still takes writes
            pass
        L.connect(L.device[0] if L.device else L.address)   # ends the dead connection, searches the same meter again

    def disconnect_clean(self):
        """Disconnect by the user: the heartbeat stops, the meter's watch is switched off with one 0xFD (at most 1 s,
        errors ignored: a dead link must not hold up the disconnect), then the link is closed."""
        self._hb_quiet = True
        if self.link.state == 'connected':
            try:
                self.link.send(HB_OFF, timeout=1.0)
            except (RuntimeError, OSError, TimeoutError):
                pass
        self.link.disconnect()

    def _key_with_echo(self, code):
        """Send the key frame of `code` until the meter echoes it (XDIAG_TRIES tries of XDIAG_WAIT); True when echoed.
        The caller holds the link (_ops)."""
        frame = frames.key_frame(code)
        for _ in range(XDIAG_TRIES):
            self._key_echo = None
            self.link.send(frame)
            end = time.time() + XDIAG_WAIT
            while time.time() < end and self._key_echo != frame:
                time.sleep(0.02)
            if self._key_echo == frame:
                return True
        return False

    def _l2_request(self):
        """Key code 0xA8 (link 2 on): 'echo' when the meter echoed it, 'blocks' when link 2 blocks came without the echo,
        None when neither.  The caller holds the link (_ops).
        P7 (2026-12-13, a meter with F-1.40): a second 0xA8 while the meter's link 2 already runs stopped every
        transmission of F-1.31 .. F-1.40 until 0xFD (ble/link2.s l2_request).  So 0xA8 is sent again only when, since the
        last send, no link 2 block came, the decoder is not locked, and a plain status frame came (the meter's link 2
        is off while it sends those); after XDIAG_WAIT with nothing at all it is not sent again either (the alive
        check deals with a silent link)."""
        frame = frames.key_frame(0xA8)
        L = self.link
        first = L.l2.stats['blocks']
        for _ in range(XDIAG_TRIES):
            self._key_echo = None
            blocks0, plain0 = L.l2.stats['blocks'], L.plain_status
            L.send(frame)
            end = time.time() + XDIAG_WAIT
            while time.time() < end and self._key_echo != frame:
                time.sleep(0.02)
            if self._key_echo == frame:
                return 'echo'
            if L.l2.locked or L.l2.stats['blocks'] != blocks0:
                return 'blocks'                          # link 2 runs, its echo was lost: no second 0xA8
            if L.plain_status == plain0:
                return None                              # no answer at all: not sent again
        return 'blocks' if L.l2.stats['blocks'] != first else None

    def _mclock_supported(self):
        """True when the connected meter runs F-1.17 or newer: only that firmware measures its clock (key code 0x96,
        frame FA, STATUS 49..55)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= MCLOCK_MIN_VERSION

    def _mclock_read(self):
        """The meter's clock measurement for the report: on the page Ld the STATUS values 49..55, else the request
        0x96 (answered with FA whether or not the counting is on), up to XDIAG_TRIES tries of XDIAG_WAIT seconds.
        Returns the values (frames.mclock_values) with 'source', or {'text': why not}."""
        try:
            if self.desk:
                with self._ops('clock measurement', wait=LINK_WAIT) as (sender, _):
                    v = [sender.status_value(i) for i in range(MCLOCK_STATUS_FIRST, MCLOCK_STATUS_FIRST + MCLOCK_STATUS_COUNT)]
                c = frames.mclock_from_status(v)
                c['source'] = 'page Ld STATUS %d..%d' % (MCLOCK_STATUS_FIRST, MCLOCK_STATUS_FIRST + MCLOCK_STATUS_COUNT - 1)
                return c
            with self._ops('clock measurement', need_desk=False, wait=LINK_WAIT):
                if self.desk:
                    raise RuntimeError('page Ld owns the link')
                for _ in range(XDIAG_TRIES):
                    self._mclock_frame = None
                    self._mclock_evt.clear()
                    self.link.send(frames.MCLOCK_REQUEST)
                    if self._mclock_evt.wait(XDIAG_WAIT) and self._mclock_frame is not None:
                        c = frames.mclock_values(self._mclock_frame)
                        c['source'] = 'frame FA'
                        return c
            return {'text': 'no answer to the clock request after %d tries of %.0f s' % (XDIAG_TRIES, XDIAG_WAIT)}
        except (RuntimeError, OSError, TimeoutError, transfer.TransferError) as e:
            return {'text': 'not read: %s' % e}

    def _xdiag_read(self):
        counting = self.xdiag_on
        try:
            if self.desk:
                with self._ops('extended diagnosis', wait=LINK_WAIT) as (sender, _):
                    values = [sender.status_value(i) for i in range(XDIAG_STATUS_FIRST, XDIAG_STATUS_FIRST + XDIAG_STATUS_COUNT)]
                return {'state': 'values', 'values': values, 'source': 'page Ld STATUS %d..%d' % (
                    XDIAG_STATUS_FIRST, XDIAG_STATUS_FIRST + XDIAG_STATUS_COUNT - 1), 'counting': counting}
            with self._ops('extended diagnosis', need_desk=False, wait=LINK_WAIT):
                if self.desk:
                    raise RuntimeError('page Ld owns the link')
                for _ in range(XDIAG_TRIES):
                    self._xdiag_frame = None
                    self._xdiag_evt.clear()
                    self.link.send(frames.XDIAG_REQUEST)
                    if self._xdiag_evt.wait(XDIAG_WAIT) and self._xdiag_frame is not None:
                        return {'state': 'values', 'values': frames.xdiag_values(self._xdiag_frame), 'source': 'frame F9',
                                'counting': counting}
            return {'state': 'error', 'text': 'no answer to the counters request after %d tries of %.0f s (the meter counts '
                    'only after it was told to; or the link was not ready)' % (XDIAG_TRIES, XDIAG_WAIT)}
        except (RuntimeError, OSError, TimeoutError, transfer.TransferError) as e:
            return {'state': 'error', 'text': 'not read: %s' % e}

    def _xdiag_apply(self, on):
        """The setting was changed while connected: tell the meter (on: 0x93 clears and starts the counting; off: 0x94)."""
        if self.link.state != 'connected' or self.mode != 'firmware':
            return
        self._xdiag_switch(on)

    def _xdiag_note(self):
        """One line for the SETTINGS view under the setting."""
        if not self.settings.get('ext_diag'):
            return ''
        if self.link.state != 'connected' or self.mode == 'unknown':
            return 'starts when a meter is connected'
        if not self._xdiag_supported():
            return 'not supported by this firmware (%s): F-1.15 or newer needed' % (self.version or 'v2.05')
        return 'the meter is counting' if self.xdiag_on else 'switched on at the next connection (or when the link is free)'

    def _clock_on_connect(self):
        """Setting clock_on_connect: the meter's clock from the time server once per connection (the result or the
        reason it failed goes to clock.auto for the page)."""
        if not self.settings.get('clock_on_connect'):
            return
        try:
            r = self.sync_time(None)
            self.clock['auto'] = 'set on connect to ' + r['set_to']
        except (RuntimeError, ValueError, OSError, clock.ClockError) as e:
            self.clock['auto'] = 'not set on connect: %s' % e

    def _ask_bootloader(self, tries=BL_ASK_TRIES):
        """'EEV', 'B-A.BC', or None when the firmware does not answer key code 0x92 (older than F-1.03).  Asked up to
        `tries` times: one lost answer showed "B-—" for the whole connection, and an update then took the card route
        of EEVblog's bootloader on a meter that may have the two-part one (GitHub issue 10)."""
        for _ in range(tries):
            self._blver = None
            try:
                self.link.send(frames.BL_VERSION_REQUEST)
            except (RuntimeError, OSError, TimeoutError):
                return None
            end = time.time() + VERSION_WAIT
            while time.time() < end and self._blver is None:
                time.sleep(0.05)
            self.event('bootloader question: %s' % (self._blver or 'no answer'))
            if self._blver is not None:
                return self._blver
        return None

    def _boot_probe(self):
        """(A, B, C) when the bootloader's update mode answers its status request, else None."""
        if not self._bft_lock.acquire(blocking=False):  # a card or settings operation has the link: ask again later
            return None
        own = self._sender is None
        if own:
            self._sender = transfer.Sender(self.link.send)
        try:
            return transfer.boot_version(self._sender)
        except (RuntimeError, OSError, TimeoutError):
            return None
        finally:
            if own:
                self._sender = None
            self._bft_lock.release()

    def _recheck_releases(self):
        """Look for newer releases again every RELEASE_RECHECK seconds while a meter is connected."""
        while True:
            time.sleep(RELEASE_RECHECK)
            if self.link.state == 'connected' and self.mode != 'unknown':
                self._check_release()

    def _check_release(self):
        """Offer what is newer than the meter has: the fast firmware (a meter in the bootloader's update mode is offered
        the latest firmware), the two-part bootloader (first install on a meter with EEVblog's bootloader needs
        firmware F-1.03 or newer: the firmware writes it)."""
        if self.update['state'] not in ('none', 'available'):
            return
        policy = self.settings.get('update_check', 'connect')
        if policy == 'never':
            self.update.update(state='none', fw=None, bl=None, checked=None, latest=[], companion=None,
                               check_error='update check off (SETTINGS)')
            return
        last = self.settings.get('release_checked_at')
        if policy == 'daily' and isinstance(last, (int, float)) and time.time() - last < DAILY:
            return
        fw = bl = None
        latest, problems = [], []
        try:
            ver, tag = releases.latest()
            latest.append(tag)
            cur = releases.version_of_meter(self.version)
            if self.mode == 'bootloader' or (cur is not None and ver > cur):
                fw = (releases.meter_text(ver), tag)
        except (OSError, ValueError, releases.ReleaseError) as e:
            problems.append('firmware releases: %s' % e)    # offline or none published: nothing offered
        try:
            bver, btag = releases.latest_bootloader()
            latest.append(btag)
            have = releases.version_of_bootloader(self.bl)
            if have is not None and bver > have:
                bl = (releases.bootloader_text(bver), btag)
            elif self.bl == 'EEV':
                bl = (releases.bootloader_text(bver), btag)
        except (OSError, ValueError, releases.ReleaseError) as e:
            problems.append('bootloader releases: %s' % e)
        newer = None
        try:                                            # a newer release of this program (tag companion-vA.B.C); a failure here
            cver, ctag = releases.latest_companion()    # is the same fetch as above, already reported
            have = releases.version_of_companion(report.app_version())
            if have is not None and cver > have:
                newer = {'text': releases.companion_text(cver), 'tag': ctag, 'url': releases.page_url(ctag)}
        except (OSError, ValueError, releases.ReleaseError):
            pass
        state = 'available' if fw or bl else 'none'
        # checked / latest / check_error: what the UI shows for 'none' (up to date, or why nothing could be checked)
        self.update.update(state=state, fw=fw, bl=bl, checked=time.time(), latest=latest, check_error='; '.join(problems),
                           companion=newer)
        if not problems:
            with self._prefs_lock:
                self.settings['release_checked_at'] = time.time()
                self._save_live()

    # ------------------------------------------------------------------ updates
    def _run_update(self, what):
        """what: 'firmware', 'bootloader' or 'both'.  With EEVblog's bootloader the firmware goes first (the first
        install needs F-1.03 on the meter); with the two-part bootloader the bootloader goes first (DESIGN.md 5)."""
        u = self.update
        fw, bl = (self._picks.get('firmware') or {}).get('text'), (self._picks.get('bootloader') or {}).get('text')
        u['picked'] = fw or bl or ''                     # what the user chose (METER view), else the newest release is installed
        self.event('update %s started (firmware %s, bootloader %s)%s' % (
            what, fw or (u['fw'][0] if u['fw'] else '-'), bl or (u['bl'][0] if u['bl'] else '-'),
            ' chosen by the user' if self._picks else ''))
        try:
            steps = ['firmware', 'bootloader'] if what == 'both' else [what]
            if what == 'both' and self.bl != 'EEV':
                steps.reverse()
            for step in steps:
                if step == 'firmware':
                    self._update_firmware()
                else:
                    self._update_bootloader()
            u.update(state='done', step='', message=u.get('message', ''))
            self.event('update done')
            if self.link.state == 'connected' and self.mode == 'firmware':
                self._xdiag_connect()                    # the reconnection after the update asked while the update still
                                                         # owned the link, so the switch was refused (GitHub issue 9)
                self._link2_connect()                    # the same for link 2
        except (OSError, ValueError, RuntimeError, releases.ReleaseError, transfer.TransferError) as e:
            u.update(state='error', message=str(e))
            self.event('update stopped: %s' % e)
        except Exception as e:                           # noqa: BLE001 - a bug must reach the page, not leave the
            u.update(state='error', message='%s: %s' % (type(e).__name__, e))   # notice at "restarting" for ever
            self.event('update stopped by an error of the program: %s: %s' % (type(e).__name__, e))
        finally:
            self._sender, self._cancel = None, False
            self._picks = {}

    def _update_firmware(self):
        u = self.update
        pick = self._picks.get('firmware')
        if pick is None:
            if not u['fw']:
                return
            pick = {'text': u['fw'][0], 'tag': u['fw'][1], 'data': None, 'expect': u['fw'][0]}
        text = pick['text']
        u.update(state='downloading', what='firmware', step=text,
                 message='getting %s from the releases' % text if pick['data'] is None else 'checking %s' % text)
        data = pick['data'] if pick['data'] is not None else releases.image(pick['tag'])
        if self.bl is None and self.mode == 'firmware' and self.fw_kind == 'fast' and not self.desk:
            self.bl = self._ask_bootloader()             # not known yet: the route depends on it (issue 10)
        if self.mode == 'bootloader' or releases.version_of_bootloader(self.bl):
            if len(data) > install.BL_FW_MAX:            # the bootloader would refuse it at START, after the restart
                raise transfer.TransferError('%s has %d bytes; the two-part bootloader takes firmware images of at most %d '
                                             'bytes' % (text, len(data), install.BL_FW_MAX))
            self._enter_update_mode()
            # a missing END answer is left to the restart: START erased the firmware mark (bootloader bl_ble.s), so the
            # meter comes back with a firmware only when END was accepted
            missed = self._boot_send(data, transfer.KIND_FIRMWARE, None, text)
            if missed is not None:
                self._end_missed(missed)
            expect = pick['expect']                      # None: a file of the user's own, whose version is not known
            self._wait_restart(lambda: self.mode == 'firmware' and (expect is None or self.version == expect),
                               'the meter did not come back with %s%s' % (text, _missed_text(missed)), 'it starts %s' % text,
                               poll=self._version_kept_link)
            u.update(message='')
        else:
            self._sender = self._new_sender()
            self._wait_ld()
            packed = self.packed_fw()
            self._send_tracked(lambda: self._sender.run(data, packed=packed), len(data), text)
            u.update(message='%s is on the SD card. To install: switch the meter off, hold HOLD and MEM while '
                             'switching it on, then press SETUP.' % text)

    def _update_bootloader(self):
        u = self.update
        pick = self._picks.get('bootloader')
        if pick is None:
            if not u['bl']:
                return
            pick = {'text': u['bl'][0], 'tag': u['bl'][1], 'data': None, 'expect': u['bl'][0]}
        text = pick['text']
        u.update(state='downloading', what='bootloader', step=text,
                 message='getting %s from the releases' % text if pick['data'] is None else 'checking %s' % text)
        first, boot = (releases.bootloader_files(pick['tag']) if pick['data'] is None else (None, pick['data']))
        fw = releases.version_of_meter(self.version)
        # F-1.49 and newer write a release's bootloader into the free slot themselves (firmware ble/bft.s bft_install,
        # owner 2026-12-23): over the open link at the module's speed, without the bootloader's update mode (B-1.18
        # and older listen at 19200 only).  A file of your own (no install file) still goes through update mode
        via_firmware = self.bl == 'EEV' or (first is not None and fw is not None and fw >= BL_VIA_FIRMWARE)
        if via_firmware:
            if first is None:                            # install.plan refuses it earlier; never reached with a checked plan
                raise transfer.TransferError('a bootloader file of your own is not sent to EEVblog\'s bootloader')
            if self.bl == 'EEV' and (fw is None or fw < (1, 0, 3)):
                raise transfer.TransferError('the first bootloader install needs firmware F-1.03 or newer on the meter: '
                                             'update the firmware first')
            self._sender = self._new_sender()
            self._wait_ld()
            packed = self.packed_fw()
            try:
                self._send_tracked(lambda: self._sender.run(first, kind=transfer.KIND_INSTALL, packed=packed), len(first),
                                   text)
                missed = None
            except transfer.NoEndAnswer as e:
                # only a missing END answer is left to the restart (F-1.03 as first built could restart before its END
                # answer went out, 2026-11-04): the meter reports EEVblog's bootloader until the install was done.  A
                # missing answer to START or DATA is an error: the meter never got END and wrote nothing
                missed = self._end_missed(e)
        else:
            before = self.bl
            # the version word of START goes into the bootloader mark: a release's, or the one given with an own file
            # (_plan); never 0 (B-0.00).  Checked before update mode, so a refusal leaves the meter as it was
            ver = releases.bootloader_mark(pick['expect'])
            if ver is None:
                raise transfer.TransferError('no version for the bootloader mark: nothing sent')
            self._enter_update_mode()
            missed = self._boot_send(boot, transfer.KIND_BOOTLOADER, releases.mark_word(ver), text)
            # a bootloader transfer leaves the firmware mark: after a refused END the old bootloader starts the old
            # firmware too.  Only an expected version other than the one before (known) tells an accepted END from a
            # refused one
            if missed is not None:
                if pick['expect'] is None or before is None or pick['expect'] == before:
                    raise missed
                self._end_missed(missed)
        expect = pick['expect']
        # mode 'firmware' too: in update mode self.bl is the running bootloader already, which a reinstall of the same
        # version would match before any restart; mode 'firmware' comes only from a running firmware's version answer
        self._wait_restart(lambda: self.mode == 'firmware' and (self.bl == expect if expect else True),
                           ('the meter did not report bootloader %s' % text if expect else
                            'the meter did not restart into its firmware') + _missed_text(missed),
                           'it starts bootloader %s' % text, poll=self._version_kept_link)
        u.update(message='')

    def _wait_ld(self):
        self.update.update(state='waiting_ld', message='')
        while not self._sender.probe():
            if self._cancel:
                raise transfer.TransferError('cancelled')
            time.sleep(1.0)

    def _enter_update_mode(self):
        """Restart the meter into the bootloader's update mode (key code 0x91) unless it is there already."""
        if self.mode == 'bootloader':
            return
        self.l2c = {'on': False}                         # the bootloader answers plain (a kept link keeps its decoder)
        self.link.l2_expected = False
        try:
            self.link.send(frames.UPDATE_MODE_REQUEST)
        except Exception:                               # noqa: BLE001 - the meter restarts at once: the write's
            pass                                        # confirmation can be lost with the link (bleak: disconnected)
        # GitHub issue 23: the bootloader waits only 30 s for the first packet, so while the meter restarts the link
        # searches with short pauses and without the held-by-the-system check (link.py quick_retry)
        self.link.quick_retry = True
        try:
            self._wait_restart(lambda: self.mode == 'bootloader', 'the meter did not come back in its update mode',
                               'into its update mode', poll=self._probe_kept_link)
        finally:
            self.link.quick_retry = False

    def _probe_kept_link(self):
        """While the link survives the restart into update mode (the older BLE112 module keeps its connection through
        the meter's reset; GitHub issue 21: the link dropped only when the bootloader gave up after 30 s): ask the
        bootloader's status on the same connection.  The firmware answers that request with a refusal (page Ld) or not
        at all, so only the bootloader's answer sets the mode."""
        v = self._boot_probe()
        if v is not None:
            self.event('update-mode probe on the kept link: bootloader %d.%d.%d' % v)
            self.bl, self.mode = releases.bootloader_text(v), 'bootloader'

    def _version_kept_link(self):
        """After an update over a link that survived the restarts (GitHub issue 21): ask the version and the bootloader
        on the same connection.  Until the new firmware runs nothing answers the version request (the bootloader skips
        every byte that does not start one of its packets, bootloader/src/bl_ble.s), so the old state stays."""
        self._ver = None
        try:
            self.link.send(frames.VERSION_REQUEST)
        except (RuntimeError, OSError, TimeoutError):
            return
        end = time.time() + VERSION_WAIT
        while time.time() < end and self._ver is None:
            time.sleep(0.05)
        if self._ver is None:
            return
        self.event('version question on the kept link: answer %s' % self._ver)
        self.fw_kind, self.version = 'fast', self._ver
        self.bl = self._ask_bootloader()
        self.mode = 'firmware'

    def _wait_restart(self, ready, failure, what, timeout=90.0, poll=None):
        """The meter restarts: wait for the link to drop, the link reconnects by itself, then for `ready()` after the
        version questions.  `poll`, called every RESTART_POLL seconds while the link is still up, can find the meter's
        new state on a connection that survived the restart.  `what` says where it restarts to (the page shows "the
        meter restarts: <what>")."""
        self.update.update(state='restarting', message=what)
        end = time.time() + timeout
        next_poll = time.time() + RESTART_POLL
        while time.time() < end and self.link.state == 'connected' and not ready():
            if poll is not None and time.time() >= next_poll:
                poll()
                next_poll = time.time() + RESTART_POLL
            time.sleep(0.2)
        while time.time() < end and not ready():
            if self._cancel:
                raise transfer.TransferError('cancelled')
            time.sleep(0.2)
        if not ready():
            raise transfer.TransferError(failure)

    def _boot_send(self, data, kind, version, text):
        """Send `data` to the bootloader in update mode.  Returns None, or the NoEndAnswer when END went out and its
        answer did not come (the caller decides by the meter's report after the restart); other errors are raised."""
        ahead = self.module_kind() == 'own' and self.link.stats.fast_write    # as _new_sender: our module firmware
        self._sender = transfer.BootSender(self.link.send, (lambda pkt: self.link.send(pkt, confirm=False)) if ahead
                                           else None)
        packed = self.packed_bl()
        try:
            self._send_tracked(lambda: self._sender.run(data, kind, version, packed=packed), len(data), text)
        except transfer.NoEndAnswer as e:
            return e
        return None

    def _end_missed(self, e):
        """A transfer whose END answer did not come, left to the restart: progress full, the sender done (as
        _send_tracked after a transfer that ended well); the transfer record keeps the missing answer.  Returns `e`."""
        total = self._sender.total if self._sender is not None else 0
        if total:
            self.update.update(done=total, total=total)
        self._sender = None
        self.event('END answer missing: the meter\'s report after the restart decides (%s)' % e)
        return e

    def _send_tracked(self, job, total, text):
        u = self.update
        u.update(state='sending', done=0, total=total, step=text)
        box = {}
        sender, dropped0 = self._sender, self.link.rx_dropped
        th = threading.Thread(target=lambda: box.setdefault('r', self._guard(job)), daemon=True)
        th.start()
        while th.is_alive():
            u.update(done=sender.done, total=sender.total or total)   # packed: the bytes of the stream sent
            time.sleep(0.2)
        dropped = max(0, self.link.rx_dropped - dropped0)
        self.last_transfer = dict(sender.stats, what=text, rx_dropped=dropped, ok=not isinstance(box.get('r'), Exception),
                                  text=transfer.stats_text(sender.stats, dropped), at=time.time())
        self.event('transfer of %s: %s' % (text, self.last_transfer['text']))
        if isinstance(box.get('r'), Exception):
            raise box['r']
        u.update(done=sender.total or total, total=sender.total or total)
        self._sender = None

    @staticmethod
    def _guard(job):
        try:
            return job()
        except (OSError, RuntimeError, transfer.TransferError) as e:
            return e

    # ------------------------------------------------------------------ a version or a file of the user's choice (issue 25)
    def _meter_facts(self):
        """What install.make_plan needs to know of the meter."""
        v = releases.version_of_meter(self.version) if self.fw_kind == 'fast' else None
        return {'fw': v, 'bl': self.bl, 'mode': self.mode, 'connected': self.link.state == 'connected'}

    @staticmethod
    def _kind(name):
        if name not in ('firmware', 'bootloader'):
            raise ValueError('kind: firmware or bootloader')
        return name

    @staticmethod
    def _published(kind):
        try:
            return releases.list_releases()[kind]
        except (OSError, ValueError, releases.ReleaseError) as e:
            raise RuntimeError('the release list could not be read: %s' % e) from e

    def release_list(self):
        """Every published release of the firmware and of the bootloader, newest first, each with how it compares to what
        the meter has and whether it would be refused (the chooser of the METER view)."""
        rel = {k: self._published(k) for k in ('firmware', 'bootloader')}
        facts, out = self._meter_facts(), {}
        for kind, lst in rel.items():
            newest = lst[0]['version'] if lst else None
            out[kind] = [{'tag': e['tag'], 'text': e['text'], 'published': e['published'],
                          **{k: v for k, v in install.make_plan(kind, facts, release=e, newest=newest).items()
                             if k in ('relation', 'refusal', 'needs_confirm', 'needs_meter')}} for e in lst]
        return {'ok': True, 'firmware': out['firmware'], 'bootloader': out['bootloader'],
                'meter': {'firmware': self.version if self.fw_kind == 'fast' else None, 'bootloader': self.bl, 'mode': self.mode}}

    def stage_file(self, kind, name, data):
        """Check a file of the user's own and keep it for install; the file is never sent unless it passes the same
        checks as a release image (releases.check_image / check_bootloader_image).  `kind` '' or 'auto': the file says
        what it is, because the two checks exclude each other (a bootloader's reset vector lies below 0x08006000, a
        firmware image is larger than the bootloader area and has no vector table of the two-part bootloader); a file
        that passes neither is refused with both reasons.  Returns the summary the page shows."""
        self.staged = None
        if kind in (None, '', 'auto'):
            kind = self._kind_of_file(name, data)
        self._kind(kind)
        name = ''.join(ch for ch in os.path.basename(str(name).replace('\\', '/')) if ch.isprintable())[:NAME_MAX] or 'file'
        if not data:
            raise ValueError('%s: the file is empty' % name)
        if len(data) > server.UPLOAD_MAX:
            raise ValueError('%s: %d bytes; at most %d' % (name, len(data), server.UPLOAD_MAX))
        bad = releases.check_image(data) if kind == 'firmware' else releases.check_bootloader_image(data)
        if bad and kind == 'bootloader' and releases.check_install(data) is None:
            bad = ('this is a first-install file (starter and bootloader); only the bootloader image (blimage.bin) of a '
                   'release can be sent, and only to a meter that has the two-part bootloader already')
        if bad:
            raise ValueError('%s is not accepted as a %s: %s' % (name, kind, bad))
        self.staged = {'kind': kind, 'name': name, 'data': bytes(data), 'size': len(data),
                       'sha256': hashlib.sha256(data).hexdigest()}
        self.event('file chosen for %s: %d bytes, SHA-256 %s' % (kind, len(data), self.staged['sha256'][:16]))
        return {'ok': True, 'staged': self._staged_summary()}

    def _kind_of_file(self, name, data):
        """'firmware' or 'bootloader' for a file of the user's own; ValueError with the reasons when it is neither."""
        name = os.path.basename(str(name).replace('\\', '/')) or 'the file'
        if not data:
            raise ValueError('%s: the file is empty' % name)
        fw_bad, bl_bad = releases.check_image(data), releases.check_bootloader_image(data)
        if fw_bad is None:
            return 'firmware'
        if bl_bad is None:
            return 'bootloader'
        if releases.check_install(data) is None:
            raise ValueError('%s is a first-install file (starter and bootloader); only the bootloader image '
                             '(blimage.bin) of a release can be sent, and only to a meter that has the two-part '
                             'bootloader already' % name)
        raise ValueError('%s is neither a 121GW firmware nor a two-part bootloader image, nothing is sent.  As firmware: '
                         '%s.  As bootloader: %s' % (name, fw_bad, bl_bad))

    def _staged_summary(self):
        s = self.staged
        return {k: s[k] for k in ('kind', 'name', 'size', 'sha256')} if s else None

    def _plan(self, c):
        """(plan, pick) for the command's choice: {'kind', 'tag'} a release or {'kind', 'staged': True} the checked file."""
        if c.get('staged') and not c.get('kind') and self.staged:   # the checked file says what it is
            c = dict(c, kind=self.staged['kind'])
        kind = self._kind(c.get('kind'))
        facts = self._meter_facts()
        if c.get('staged'):
            s = self.staged
            if s is None or s['kind'] != kind:
                raise ValueError('no checked %s file chosen' % kind)
            plan = install.make_plan(kind, facts, custom={'name': s['name'], 'size': s['size'], 'sha256': s['sha256']})
            expect = None
            if kind == 'bootloader':                     # the version word of START goes into the bootloader mark the
                v = releases.bootloader_mark(c.get('bl_version'))    # firmware reports (B-A.BC); a file of
                if v is None:                            # one's own does not carry it in a form that can be read, so
                    plan = dict(plan, refusal=plan['refusal'] or  # it is given with the file, never 0 (B-0.00)
                                'give the version of this bootloader file (B-A.BC, not B-0.00; its make prints BL_VERSION)')
                else:
                    expect = releases.bootloader_text(v)
            return plan, {'text': expect or s['name'], 'tag': None, 'data': s['data'], 'expect': expect}
        tag = c.get('tag')
        lst = self._published(kind)
        found = [e for e in lst if e['tag'] == tag]
        if not found:
            raise ValueError('no release %s' % tag)
        plan = install.make_plan(kind, facts, release=found[0], newest=lst[0]['version'])
        return plan, {'text': found[0]['text'], 'tag': tag, 'data': None, 'expect': found[0]['text']}

    def install_plan(self, c):
        """What installing the choice would mean: the plan with its warnings (nothing is sent)."""
        plan, _ = self._plan(c)
        return {'ok': True, 'plan': plan}

    def install_chosen(self, c):
        """Install a release or the checked file: through the update's own transfer (_run_update).  A refused plan is an
        error; a downgrade or a file of the user's own is sent only when `confirm` is the word the page makes the user type."""
        plan, pick = self._plan(c)
        if plan.get('needs_meter'):
            raise RuntimeError('not connected to a meter')
        if plan['refusal']:
            raise ValueError('not installed: %s' % plan['refusal'])
        if plan['needs_confirm'] and c.get('confirm') != install.CONFIRM_WORD:
            raise ValueError('not installed: %s needs the confirmation (type %s)' % (plan['label'], install.CONFIRM_WORD))
        kind, u = plan['kind'], self.update
        if u['state'] in UPDATE_ACTIVE:
            raise RuntimeError('an update is running')
        if self.link.state != 'connected' or self.mode == 'unknown':
            raise RuntimeError('not connected to a meter')
        if self.card_st['busy']:
            raise RuntimeError('a card operation is running: %s' % self.card_st['op'])
        if not self._bft_lock.acquire(timeout=3.0):
            raise RuntimeError('the link is busy: %s; try again' % self._bft_what)
        try:
            self._cancel = False
            self._picks = {kind: pick}
            u.update(later=False, state='downloading')
            self.event('install chosen: %s %s (%s%s)' % (kind, plan['label'], plan['relation'],
                                                         ', confirmed' if plan['needs_confirm'] else ''))
            threading.Thread(target=self._run_update, args=(kind,), name='update', daemon=True).start()
        finally:
            self._bft_lock.release()
        return {'ok': True}

    def open_release_page(self):
        """Open the page of the newer release of this program in the browser (only the address the release check found)."""
        n = self.update.get('companion')
        if not n:
            raise ValueError('no newer release of this program is known')
        try:
            webbrowser.open(n['url'])
        except Exception:                                # noqa: BLE001 - no browser: the page shows the address
            pass
        return {'ok': True, 'url': n['url']}

    # ------------------------------------------------------------------ link use outside the update: keys, desk, card
    def _update_active(self):
        return self.update['state'] in UPDATE_ACTIVE

    def _lock_reason(self):
        """Why the file-transfer operations (diagnosis, card, settings) cannot run now, or None."""
        if self.link.state != 'connected':
            return 'not connected to a meter'
        if self._update_active():
            return 'a firmware or bootloader update is running'
        if self.card_st['busy']:
            return 'a card operation is running: %s' % self.card_st['op']
        if not self.desk and not self._api_supported():
            return 'show the SETUP page Ld on the meter (Bluetooth on, logging off)'
        return None

    def _api_supported(self):
        """True when the meter (F-1.33 or newer, fast firmware) takes the meter API on every screen: WHERE, SHOW and the
        settings GET / PUT outside page Ld (ble/bfapi.s), so the program can open page Ld itself."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= API_MIN_VERSION

    def _clocktest_supported(self):
        """True when the meter (F-1.55 or newer, fast firmware) runs the clock test (IMP-77, rtc/clktest.s)."""
        v = releases.version_of_meter(self.version)
        return self.fw_kind == 'fast' and v is not None and v >= clocktest.MIN_VERSION

    def clock_test_start(self):
        """Start the clock test in a thread; the page follows state.clocktest.  RuntimeError when the meter cannot run
        it or a test already runs."""
        st = self.clocktest_st
        if not self._clocktest_supported():
            raise RuntimeError('the clock test needs firmware F-1.55 or newer (this meter: %s); update the firmware '
                               'first' % (self.version or 'unknown'))
        if st['busy']:
            raise RuntimeError('the clock test is already running')
        if self.link.state != 'connected':
            raise RuntimeError('not connected to a meter')
        st['job'] += 1
        job_no = st['job']
        st.update(busy=True, steps=0, elapsed=0.0, verdict='', findings=[], file='', name='', error=None)
        threading.Thread(target=self._clock_test_run, args=(job_no,), name='clocktest', daemon=True).start()
        return {'ok': True, 'job': job_no}

    def _clock_test_run(self, job_no):
        st = self.clocktest_st
        samples, result, error = [], None, None
        t0 = time.monotonic()
        try:
            with self._ops('clock test', need_desk=False, wait=LINK_WAIT) as (_, client):
                try:
                    s, _, _ = client.request(clocktest.T_CLKTEST, clocktest.START, timeout=SHOW_WAIT, retries=2,
                                             answer=card.ANSWER_HEAD)
                except card.CardError as e:
                    raise RuntimeError('the meter did not answer the start of the clock test (%s)' % e) from e
                if s == clocktest.ST_NOTNOW:
                    raise RuntimeError('the meter cannot run the clock test now: stop logging first (or leave calibration mode, or wait '
                                       'for its restart)')
                if s != 0:
                    raise RuntimeError('the meter refused the clock test (status %d)' % s)
                self.event('clock test started')
                while True:
                    now = time.monotonic()
                    st['elapsed'] = now - t0
                    if now - t0 > clocktest.APP_LIMIT_S:
                        raise RuntimeError('the meter did not finish the clock test within %d s' % clocktest.APP_LIMIT_S)
                    try:
                        s, field, data = client.request(clocktest.T_CLKRESULT, timeout=SHOW_WAIT, retries=2,
                                                        answer=card.ANSWER_HEAD + clocktest.RESULT_MAX)
                    except card.CardError as e:
                        raise RuntimeError('the meter stopped answering during the clock test (%s)' % e) from e
                    if s == clocktest.ST_BUSY:
                        samples.append((time.monotonic(), field))
                        st['steps'] = field
                    elif s == clocktest.ST_DONE:
                        result = clocktest.decode(data)
                        break
                    else:
                        raise RuntimeError('the meter answered the clock test result with status %d' % s)
                    time.sleep(clocktest.POLL_S)
        except (RuntimeError, ValueError, OSError) as e:
            error = str(e)
        except Exception as e:                           # noqa: BLE001 - a bug must reach the page, not die in the thread
            error = 'internal error: %r' % (e,)
        try:
            path = self._clock_test_save(result, samples, error)
            st['file'], st['name'] = path, os.path.basename(path)
        except OSError as e:
            error = (error + '; ' if error else '') + 'the log could not be saved (%s)' % e
        if result is not None:
            st['verdict'], st['findings'] = clocktest.verdict(result)
        st['error'] = error
        self.event('clock test: %s' % (('failed: ' + error) if error else st['verdict']))
        st['busy'] = False
        st['done_job'] = job_no

    def _clock_test_save(self, result, samples, error):
        """Write the clock test log into the recordings folder; returns its path."""
        now = time.time()
        out = ['121GW Companion clock test',
               'written      %s' % time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)),
               'companion    %s' % report.app_version(),
               'system       %s' % report.system_text(),
               'firmware     %s (%s)' % (self.version or '-', self.fw_kind),
               '']
        if error:
            out.append('error        %s' % error)
        if result is not None:
            out.extend(clocktest.log_lines(result, samples, frames.MCLOCK_STATUS))
        elif samples:
            out.append('program      %d steps counted by the meter before the end' % samples[-1][1])
        os.makedirs(self.folder, exist_ok=True)
        path = os.path.join(self.folder, time.strftime('121GW-clocktest-%Y-%m-%d_%H-%M-%S.txt', time.localtime(now)))
        with open(path, 'w', encoding='utf-8') as f:
            f.write(report.anonymise('\n'.join(out) + '\n'))
        return path

    def _where(self, client):
        """The meter's WHERE answer: {'dial', 'mode', 'item', 'edit', 'flags'} (ble/bfapi.s); RuntimeError without one."""
        try:
            st, _, data = client.request(card.T_WHERE, timeout=SHOW_WAIT, retries=2, answer=card.ANSWER_HEAD + 5)
        except card.CardError as e:
            raise RuntimeError('the meter did not say which page it shows (%s)' % e) from e
        if st != 0 or len(data) < 5:
            raise RuntimeError('the meter did not say which page it shows (status %d)' % st)
        return {'dial': data[0], 'mode': data[1], 'item': data[2], 'edit': data[3], 'flags': data[4]}

    @staticmethod
    def _show_refusal(where):
        """Why the meter refuses SHOW, from its WHERE answer (the refusals of ble/bfapi.s api_request)."""
        f = where['flags']
        for bit, text in ((6, 'it restarts for an install'), (3, 'it is in calibration mode'), (1, 'it is logging'),
                          (2, 'it shows the MEM view'), (5, 'it was just switched on (wait 2 s)')):
            if f >> bit & 1:
                return text
        if where['edit']:
            return 'a SETUP page is being changed on it'
        return None

    def _open_ld(self, sender, client):
        """Show page Ld for an operation (meter API SHOW 39): returns the page shown before (to show again afterwards),
        or None when page Ld was already shown.  RuntimeError with the meter's reason when it cannot show the page."""
        where = self._where(client)
        if where['flags'] & 1:                           # page Ld owns the link already
            self.desk = True
            return None
        try:
            st, _, _ = client.request(card.T_SHOW, bytes([ITEM_LD]), timeout=SHOW_WAIT, retries=2,
                                      answer=card.ANSWER_HEAD)
        except card.CardError as e:
            try:                                         # the answer lost, not the request: the page can be Ld now
                now = self._where(client)
            except RuntimeError:
                now = None
            if now is not None and now['flags'] & 1:
                self.desk = True
                self._close_ld(client, where['item'])
            raise RuntimeError('the meter did not answer the request to show page Ld (%s)' % e) from e
        if st != 0:
            why = self._show_refusal(where)
            raise RuntimeError('the meter cannot show page Ld now%s' % ((': ' + why) if why else
                                                                        ' (status %d)' % st))
        end = time.time() + LD_OPEN_WAIT
        while time.time() < end:
            if sender.probe():
                self.desk = True
                self._plain_on_ld()
                self.event('page Ld shown by the program (SHOW, page %d before)' % where['item'])
                return where['item']
        self._close_ld(client, where['item'])
        raise RuntimeError('the meter did not answer on page Ld after the request to show it')

    def _close_ld(self, client, item):
        """After an operation for which the program showed page Ld: the page shown before again (SHOW item), so the
        readings come again; a failure is only noted (the page can still be left with LEAVE or SETUP).  `client` is the
        operation's own page client (_ops), which card_cancel does not reach."""
        try:
            st, _, _ = client.request(card.T_SHOW, bytes([item]), timeout=SHOW_WAIT, retries=2, answer=card.ANSWER_HEAD)
            self.event('page %d shown again by the program (SHOW: status %d)' % (item, st))
            if st == 0:
                self.desk = False                        # the meter left page Ld (its readings come again)
        except card.CardError as e:
            self.event('page %d not shown again: %s' % (item, e))

    @contextmanager
    def _ops(self, what, need_desk=True, wait=0.0):
        """Exclusive use of the link for one operation of the file-transfer protocol (the meter takes one request at a
        time): yields (Sender for the 0x81 answers, card.Client for the 0x82 answers).  RuntimeError when the link is
        not connected, an update has it, another operation still runs after `wait` seconds, or (need_desk) the page Ld
        is not shown and the meter cannot be told to show it.  With the meter API (F-1.33 on) a need_desk operation
        shows page Ld itself (SHOW 39) and afterwards the page shown before.  Commands of the user wait LINK_WAIT,
        because the desk watcher's page check holds the link for up to DESK_PROBE_TIMEOUT every DESK_PERIOD while no
        status frames come; the watcher itself does not wait."""
        if self.link.state != 'connected':
            raise RuntimeError('not connected to a meter')
        if self._update_active():
            raise RuntimeError('a firmware or bootloader update is running')
        if need_desk and not self.desk and not self._api_supported():
            raise RuntimeError('show the SETUP page Ld on the meter first (Bluetooth on, logging off)')
        if not self._bft_lock.acquire(timeout=wait):
            raise RuntimeError('the link is busy: %s' % (self._bft_what or 'another operation'))
        if need_desk and not self.desk and not self._api_supported():   # the page was left while this command waited
            self._bft_lock.release()
            raise RuntimeError('show the SETUP page Ld on the meter first (Bluetooth on, logging off)')
        self._bft_what = what
        sender = self._ops_sender = self._new_sender()
        client = card.Client(self.link.send, self._ext_answers)
        client.block_time = self._l2_block_time()
        client.received = lambda: self.link.rx_bytes
        client.damage = self.link.l2_damage                          # E1h: early resend of a damaged careful piece; the
        pager = card.Client(self.link.send, self._ext_answers)     # SHOW / WHERE around the operation: not cancelled
        pager.block_time = client.block_time                         # by card_cancel (it reaches _card_client only)
                                                                     # pager keeps damage None (E1h, runs off page Ld)
        self._card_client = client
        while not self._ext_answers.empty():
            self._ext_answers.get_nowait()
        back = None
        try:
            if need_desk and not self.desk:
                back = self._open_ld(sender, pager)
            yield sender, client
        finally:
            self._card_client = None
            if back is not None and back != ITEM_LD:
                self._close_ld(pager, back)
            self._ops_sender = self._card_client = None
            self._bft_what = ''
            self._bft_lock.release()

    def _plain_on_ld(self):
        """Page Ld answered: when the decoder has not locked on link-2 blocks, the meter sends plain bytes, so the bytes
        stop passing the decoder (it holds up to 39 bytes back for L2_IDLE_FLUSH while it hunts).  Link 2, when switched
        on later, sets l2_expected again (_link2_connect)."""
        if self.link.l2_expected and not self.link.l2.locked and not self.l2c.get('on'):
            self.link.l2_expected = False

    def _watch_desk(self):
        """Desk mode: while the meter shows page Ld it sends no status frames and answers the transfer's status request
        (transfer.Sender.probe).  So: no status frame for DESK_STALE seconds on a connected meter that has the transfer
        (the fast firmware, or one not asked yet) -> ask; an answer means desk.  Any status frame ends desk (_frame).
        Not asked while an update or another operation uses the link, nor for v2.05 firmware (no transfer there) or
        the bootloader's update mode."""
        while True:
            time.sleep(DESK_PERIOD)
            if (self.link.state != 'connected' or self._update_active() or self.mode == 'bootloader'
                    or self.fw_kind == 'other' or time.time() - self._frame_t < DESK_STALE):
                continue
            try:
                with self._ops('page check', need_desk=False) as (sender, _):
                    was, self.desk = self.desk, sender.probe(DESK_PROBE_TIMEOUT)
                if self.desk and not was:
                    self.event('page Ld shown')
                    self._plain_on_ld()
            except RuntimeError:
                continue                                 # the link is in use: desk stays as it is
            except (OSError, TimeoutError):
                self.desk = False

    def press_key(self, name, long=False):
        """Send the F4 key frame of a key of the meter (keys.py) and wait for its echo.  Refused while page Ld owns the
        link (no key arrives there), while an update or a card operation uses it, and in the bootloader's update mode."""
        frame = keys.frame(name, long)                   # ValueError for an unknown name
        if self.link.state != 'connected':
            raise RuntimeError('not connected to a meter')
        if self.mode == 'bootloader':
            raise RuntimeError('the meter is in its update mode: no keys')
        if self.desk:
            raise RuntimeError('page Ld owns the link: leave it on the meter before using the keys')
        if self.card_st['busy']:
            raise RuntimeError('a card operation is running: %s' % self.card_st['op'])
        with self._ops('key', need_desk=False, wait=LINK_WAIT):
            if self.desk:                                # found while the command waited for the link
                raise RuntimeError('page Ld owns the link: leave it on the meter before using the keys')
            self._key_echo = None
            self.link.send(frame)
            end = time.time() + KEY_ECHO_WAIT
            while time.time() < end and self._key_echo != frame:
                time.sleep(0.02)
        if self._key_echo != frame:
            raise RuntimeError('the meter did not confirm the key (page Ld shown, an SD access running, or the link '
                               'is not ready); try again')
        return {'ok': True, 'key': str(name).upper(), 'long': bool(long)}

    def diag_read(self):
        """STATUS values of the file transfer with their readable text (diag.py); needs page Ld.  Values 0..20 every
        firmware with the transfer has; 21..25 (F-1.11 on) are read until the meter refuses one (older firmware)."""
        try:
            with self._ops('diagnosis', wait=LINK_WAIT) as (sender, _):
                values = [sender.status_value(i) for i in range(diag.BASE_COUNT)]
                for i in range(diag.BASE_COUNT, diag.COUNT):
                    try:
                        values.append(sender.status_value(i))
                    except transfer.TransferError:
                        break                           # a firmware before F-1.11: the values end here
                v = releases.version_of_meter(self.version)
                fast = self.fw_kind == 'fast' and v is not None
                stalls = sender.status_value(diag.STALL_INDEX) if fast and v >= STALL_MIN_VERSION else None
                regs = ([sender.status_value(diag.REGS_INDEX + i) for i in range(diag.REGS_COUNT)]
                        if fast and v >= REGS_MIN_VERSION else None)
                dips = ([sender.status_value(diag.DIPS_INDEX + i) for i in range(diag.DIPS_COUNT)]
                        if fast and v >= DIPS_MIN_VERSION else None)
                c13 = ([sender.status_value(diag.C13_INDEX + i) for i in range(diag.C13_COUNT)]
                       if fast and v >= C13_MIN_VERSION else None)
                rwait = sender.status_value(diag.RWAIT_INDEX) if fast and v >= RWAIT_MIN_VERSION else None
        except transfer.TransferError as e:
            raise RuntimeError(str(e)) from e
        self.diag = {'values': values, 'stalls': stalls, 'regs': regs, 'dips': dips, 'c13': c13, 'rwait': rwait,
                     'text': diag.explain(values, stalls, regs, dips, c13, rwait)}
        return {'ok': True, 'diag': self.diag}

    # ------------------------------------------------------------------ settings of the meter (settings.py)
    def settings_get(self):
        """Read the settings.  The page asks by itself (page opened, page Ld shown, after a write), so two reads can
        meet: a read that finds another running waits for it and answers with its result instead of failing with "the
        link is busy" (GitHub issue 37)."""
        if self._settings_gate.acquire(blocking=False):
            try:
                return self._settings_op(lambda m: m.get_all())
            finally:
                self._settings_gate.release()
        if not self._settings_gate.acquire(timeout=SETTINGS_WAIT):
            raise RuntimeError('the settings are still being read or written; try again')
        self._settings_gate.release()
        if self.settings_st['error']:
            raise RuntimeError(self.settings_st['error'])
        return {'ok': True, 'items': self.settings_st['items']}

    def settings_put(self, setting_id, value):
        meter_settings.check(setting_id, value)          # range check before the link is touched
        if not self._settings_gate.acquire(timeout=SETTINGS_WAIT):   # a running read or write finishes first
            raise RuntimeError('the settings are still being read or written; try again')
        try:
            return self._settings_op(lambda m: m.put(setting_id, value))
        finally:
            self._settings_gate.release()

    def _settings_op(self, job):
        try:
            # F-1.33 on: GET / PUT on every screen (ble/bfapi.s), so the settings need no page Ld
            with self._ops('settings', need_desk=not self._api_supported(), wait=LINK_WAIT) as (_, client):
                sm = meter_settings.Settings(client, hunt=self._hunt_supported(), clamp=self._clamp_supported(),
                                             quiet=self._quiet_supported(),
                                             paged=self.small_pieces() and self._link_adapt_supported(),
                                             user_cont=self._user_cont_supported())
                items = job(sm)
        except (RuntimeError, ValueError, OSError) as e:
            self.settings_st['error'] = str(e)
            raise
        self.settings_st.update(items=items, error=None)
        self._remember_log(sm.log_interval, next((i['value'] for i in items if i['code'] == 'Ch'), None))
        return {'ok': True, 'items': items}

    def _remember_log(self, interval, change):
        """Keep the meter's logging interval In and change threshold Ch (None: not in the answer, the old value stays) in
        settings.json: they are the start values of the trigger fields on the LOG view (GitHub issue 40)."""
        mem = self._log_mem()
        for k, v in (('interval', interval), ('change', change)):
            if v is not None:
                mem[k] = v
        with self._prefs_lock:                             # no reset or other change in between
            if mem != self._log_mem():
                self.settings['log_from_meter'] = mem
                self._save_live()

    def _log_mem(self):
        """{'interval', 'change'}: the meter's values of the last settings read (None: never read), as a copy."""
        mem = self.settings.get('log_from_meter')
        mem = mem if isinstance(mem, dict) else {}
        return {k: mem.get(k) for k in ('interval', 'change')}

    @staticmethod
    def _log_int(v, lo, hi):
        return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None

    def log_values(self):
        """(interval, change) of the log trigger fields: the user's value, else the meter's from the last settings read,
        else 1 s and 10 (a hand-edited file with another kind of value counts as no value)."""
        mem = self._log_mem()
        out = []
        for user, key, lo, hi, default in (('log_interval', 'interval', 0, record.LOG_INTERVAL_MAX, 1),
                                           ('log_change', 'change', 1, record.LOG_CHANGE_MAX, 10)):
            vals = (self._log_int(self.settings.get(user), lo, hi), self._log_int(mem.get(key), lo, hi))
            out.append(next((v for v in vals if v is not None), default))
        return tuple(out)

    def log_rule(self):
        """(mode, interval, change) for Session.start_recording."""
        mode = self.settings.get('log_trigger')
        return (mode if mode in record.LOG_MODES else PREF_DEFAULTS['log_trigger'],) + self.log_values()

    # ------------------------------------------------------------------ SD card (card.py); one operation at a time, in a thread
    def _card_start(self, op, job, check=None):
        """Run job(card.Card, progress) in a thread; the page follows state.card.  `check` runs first (ValueError and
        RuntimeError reach the caller).  Returns at once."""
        st = self.card_st
        with self._card_gate:
            reason = self._lock_reason()
            if reason:
                raise RuntimeError(reason)
            if check:
                check()
            st['job'] += 1
            job_no = st['job']                           # the page waits for done_job to reach it (a short job can end
            st.update(busy=True, op=op, progress=0.0, error=None, result='')   # between two of its polls)

        def progress(done, total):
            st['progress'] = done / total if total else 1.0

        def run():
            try:
                with self._ops(op, wait=LINK_WAIT) as (_, client):
                    c = card.Card(client, careful=self.small_pieces(), packed=self._packed_card(),
                                  ahead=self.module_kind() == 'own', ahead_bytes=self.ahead_bytes() or card.AHEAD_BYTES)
                    st['result'] = job(c, progress)
                    if self.version is None and self.fw_kind != 'other':
                        self._readz_probe = c.packed         # found by asking (page Ld shown at the connection)
                st['progress'] = 1.0
            except (RuntimeError, ValueError, OSError, transfer.TransferError) as e:
                st['error'] = str(e)
            except Exception as e:                       # noqa: BLE001 - a bug must reach the page, not die in the thread
                st['error'] = 'internal error: %r' % (e,)
            finally:
                self.event('card %s: %s' % (op, ('failed: ' + st['error']) if st['error'] else 'done'))
                st['busy'], st['op'] = False, ''
                st['done_job'] = job_no

        # the lock is taken by run() itself; busy is set above so no second operation starts between the two
        threading.Thread(target=run, name='card', daemon=True).start()
        return {'ok': True, 'job': job_no}

    @staticmethod
    def _folder_arg(value, default):
        """Absolute folder path from a command parameter (text, ~ allowed); `default` when none was given."""
        if value is not None and not isinstance(value, str):
            raise ValueError('the folder must be text')
        return os.path.abspath(os.path.expanduser(value or default))

    def card_cancel(self):
        """Stop the running card operation at its next packet (a started local file is removed)."""
        if self._card_client is not None:
            self._card_client.cancelled = True
        return {'ok': True}

    def card_list(self):
        def job(c, progress):
            self.card_st['files'] = c.list()
            self.card_st['listed'] = True                 # a listing has arrived (the page tells empty from unknown)
            return '%d files' % len(self.card_st['files'])
        return self._card_start('list', job)

    def card_info(self):
        def job(c, progress):
            self.card_st.update(c.info())
            return 'card information'
        return self._card_start('info', job)

    def card_refresh(self):
        """The file list and then the card's space in one job: two separate requests sent together would meet a
        running job, and the second one would be refused ("a card operation is running")."""
        def job(c, progress):
            self.card_st['files'] = c.list()
            self.card_st['listed'] = True                 # a listing has arrived (the page tells empty from unknown)
            self.card_st.update(c.info())
            return '%d files, card information' % len(self.card_st['files'])
        return self._card_start('list', job)

    def card_download(self, name, dest):
        card.check_local_name(name)
        if isinstance(dest, str) and not dest.strip():
            raise ValueError('the folder is empty: type a folder, or leave it out for the card folder')
        # no folder given: the set card folder, else "card" in the recordings folder, as a sync uses
        folder = self._folder_arg(dest, self.card_st['sync']['folder'] or os.path.join(self.folder, 'card'))

        def job(c, progress):
            size = next((f['size'] for f in self.card_st['files'] if f['name'] == name), None)
            return c.download(name, folder, size, progress)
        return self._card_start('download', job)

    def card_delete(self, name):
        def check():
            card.check_name(name)
            if card.is_protected(name):
                raise card.CardError('%s is protected: the meter needs it' % name, card.ST_PROTECTED)

        def job(c, progress):
            c.delete(name)
            self.card_st['files'] = c.list()             # the page shows the folder as it is now
            self.card_st['listed'] = True
            return 'deleted %s' % name
        return self._card_start('delete', job, check)

    def card_format(self, confirm):
        """Format the meter's card (exFAT); `confirm` must be the word FORMAT the user typed."""
        def check():
            if confirm != 'FORMAT':
                raise ValueError('type FORMAT to confirm')

        def job(c, progress):
            c.format()
            self.card_st['files'] = c.list()
            self.card_st['listed'] = True                 # a listing has arrived (the page tells empty from unknown)
            self.card_st.update(c.info())
            return 'the card is formatted'
        return self._card_start('format', job, check)

    def card_sync(self, folder, tag=None):
        """Copy the card's new files to `folder` (None: the set card folder).  `tag`: a text the page made up for this
        sync; it is listed in card.sync.tags once the sync ended well."""
        if tag is not None and not (isinstance(tag, str) and 0 < len(tag) <= 64):
            raise ValueError('tag: a text of 1 to 64 characters')
        if isinstance(folder, str) and not folder.strip():
            raise ValueError('the folder is empty: type a folder, or leave it out for the card folder')
        given = folder is not None
        folder = self._folder_arg(folder, self.card_st['sync']['folder'] or os.path.join(self.folder, 'card'))
        at_start = self._pref_changes['card_sync_folder']

        def job(c, progress):
            r = c.sync(folder, progress)
            with self._prefs_lock:                         # no reset between storing and publishing the folder
                # a folder given for this sync becomes the setting, unless the setting was changed or reset while the
                # files were copied: then the newer choice stays; the file is written before the dictionary
                newer = self._pref_changes['card_sync_folder'] != at_start
                if given and not newer and self.settings.get('card_sync_folder') != folder:
                    save_settings(dict(self.settings, card_sync_folder=folder))
                    self.settings['card_sync_folder'] = folder
                # 'folder' is the set folder (None: "card" in the recordings folder); it changes only with a given folder,
                # an untouched sync leaves it as it is; 'to' is where this copy went, 'tags' the tags of
                # all syncs with a given folder that ended well in this run: by its own tag a page knows that the folder
                # it sent was taken, whatever other pages synced and however often the program was restarted (job
                # numbers start again at 0); a failed sync never gets here
                tags = self.card_st['sync'].get('tags', []) + ([tag] if given and tag else [])
                keep = folder if given and not newer else self.card_st['sync']['folder']
                self.card_st['sync'] = {'folder': keep, 'to': folder, 'last': time.strftime('%Y-%m-%d %H:%M:%S'),
                                        'copied': r['copied'], 'tags': tags}
            return '%d copied, %d unchanged%s' % (r['copied'], r['unchanged'],
                                                  (', skipped: ' + ', '.join(r['skipped'])) if r['skipped'] else '')
        return self._card_start('sync', job)

    def sync_time(self, server):
        """Set the meter's clock from NTP: query, wait for the next whole second, send the frame for that second,
        wait for the meter's echo.  Returns a summary for the page."""
        given = bool(server and server.strip())
        at_start = self._pref_changes['ntp_server']
        server = (server or self.clock['server']).strip()
        if not server:
            raise ValueError('no NTP server given')
        if self.link.state != 'connected':
            raise RuntimeError('not connected to a meter')
        now, offset, delay = clock.ntp_time(server)
        target = int(now) + 1                              # the next whole second of the server's time
        time.sleep(max(0.0, target - (time.time() + offset)))
        frame = clock.clock_frame(target)
        self._clock_echo = None
        self.link.send(frame)
        end = time.time() + 2.0
        while time.time() < end and self._clock_echo != frame:
            time.sleep(0.02)
        if self._clock_echo != frame:
            raise RuntimeError('the meter did not confirm the time (no echo); try again')
        note = '' if self.fw_kind == 'fast' else ' (v2.05 firmware takes the time only once per Bluetooth session)'
        with self._prefs_lock:                             # compare, store and publish as one step: no reset between
            # a server given for this sync becomes the setting, unless the setting changed (or was reset) during the
            # sync; an automatic sync never writes its server back
            newer = self._pref_changes['ntp_server'] != at_start
            keep = self.clock['server'] if newer or not given else server
            if given and not newer and server != self.clock['server']:
                save_settings(dict(self.settings, ntp_server=server))
                self.settings['ntp_server'] = server
            self.clock = {'server': keep, 'last': {'time': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(target)),
                                                     'offset': offset, 'delay': delay, 'note': note}}
        return {'ok': True, 'set_to': self.clock['last']['time'], 'server': server, 'offset': offset, 'note': note}

    RECORDINGS_MAX = 50              # newest files listed on the LOG view
    RECORDINGS_EVERY = 2.0           # seconds between two looks at the folder (the page polls state() far more often)

    def recordings(self):
        """The CSV files in the recordings folder, newest first: [{'name', 'size' (bytes), 'date' 'YYYY-MM-DD', 'time'
        'HH:MM'}], at most RECORDINGS_MAX; [] while the folder does not exist.  Looked up at most every
        RECORDINGS_EVERY seconds."""
        now = time.time()
        cache = getattr(self, '_rec_cache', None)
        if cache and now - cache[0] < self.RECORDINGS_EVERY:
            return cache[1]
        out = []
        try:
            with os.scandir(self.folder) as it:
                for e in it:
                    if e.is_file() and e.name.lower().endswith('.csv'):
                        st = e.stat()
                        out.append((st.st_mtime, e.name, st.st_size))
        except OSError:
            out = []
        out.sort(reverse=True)
        lst = [{'name': n, 'size': s, 'date': time.strftime('%Y-%m-%d', time.localtime(m)),
                'time': time.strftime('%H:%M', time.localtime(m))} for m, n, s in out[:self.RECORDINGS_MAX]]
        self._rec_cache = (now, lst)
        return lst

    # ------------------------------------------------------------------ the program's settings (SETTINGS view)
    def _pref_folder(self):
        return self.settings.get('recordings_folder') or documents_folder()

    def prefs(self):
        """The settings as they apply now, plus what the page needs to explain them."""
        p = {k: self.settings.get(k, d) for k, d in PREF_DEFAULTS.items()}
        p['recordings_folder'] = self.folder
        if p['theme'] not in THEMES:                       # a hand-edited settings.json: the default, as the page would show it
            p['theme'] = PREF_DEFAULTS['theme']
        if p['digits'] not in DIGITS:
            p['digits'] = PREF_DEFAULTS['digits']
        for k in READING_COLOR_KEYS:
            p[k] = color_value(p[k]) or PREF_DEFAULTS[k]
        p['offline_window'] = p['offline_window'] is not False   # only an explicit false switches the window off
        p['log_trigger'] = self.log_rule()[0]
        p['log_interval'], p['log_change'] = self.log_values()
        p['log_from_meter'] = {k: self._log_int(v, 0, 999) for k, v in self._log_mem().items()}
        p['card_sync_folder'] = self.card_st['sync']['folder'] or os.path.join(self.folder, 'card')
        p['ntp_server'] = self.clock['server']
        p.update(folder_forced=self.folder_forced, diag_log_active=TRACE_UI, file=config_path(),
                 ext_diag_note=self._xdiag_note())
        return p

    @staticmethod
    def _folder_value(v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError('a folder is needed')
        return os.path.abspath(os.path.expanduser(v.strip()))

    def _save_live(self):
        """Store the settings in use, after any change of them that is under way."""
        with self._prefs_lock:
            save_settings(self.settings)

    def set_pref(self, key, value):
        """Change one setting: checked, stored, then applied (diag_log from the next start); a failed write applies
        nothing."""
        with self._prefs_lock:
            return self._set_pref(key, value)

    def _set_pref(self, key, value):
        apply = None                                       # what changes in use, once the setting is stored
        if key == 'reading_color':                         # a preset or Auto: both themes in one write (issue 57)
            pair = value if isinstance(value, dict) else {}
            got = {k: color_value(pair.get(k[len('reading_color_'):])) for k in READING_COLOR_KEYS}
            if set(pair) != {'dark', 'light'} or None in got.values():
                raise ValueError('reading_color: {"dark": auto or #rrggbb, "light": auto or #rrggbb}')
            save_settings(dict(self.settings, **got))     # stored first: a failed write changes nothing in use
            self.settings.update(got)
            self._pref_changes.update(list(got))
            return {'ok': True, 'prefs': self.prefs()}
        if key not in PREF_DEFAULTS:
            raise ValueError('unknown setting %r' % (key,))
        if key == 'recordings_folder':
            if self.folder_forced:
                raise ValueError('the recordings folder was given on the command line (--folder)')
            if self.session.snapshot()['recording']:
                raise RuntimeError('a recording is running: stop it first')
            value = self._folder_value(value)

            def apply():
                self.folder, self._rec_cache = value, None
        elif key == 'card_sync_folder':
            value = self._folder_value(value)

            def apply():
                self.card_st['sync']['folder'] = value
        elif key == 'ntp_server':
            value = value.strip() if isinstance(value, str) else ''
            if not value or len(value) > 253 or any(ch.isspace() for ch in value):
                raise ValueError('a time server name or address is needed')

            def apply():
                self.clock['server'] = value
        elif key in ('clock_on_connect', 'diag_log', 'ext_diag', 'offline_window'):
            if not isinstance(value, bool):
                raise ValueError('%s: true or false' % key)
        elif key == 'update_check':
            if value not in UPDATE_CHECKS:
                raise ValueError('update_check: one of %s' % ', '.join(UPDATE_CHECKS))
        elif key == 'csv_format':
            if value not in CSV_FORMATS:
                raise ValueError('csv_format: one of %s' % ', '.join(CSV_FORMATS))
        elif key in ('log_trigger', 'log_interval', 'log_change'):
            if self.session.snapshot()['recording']:
                raise RuntimeError('a recording is running: stop it first')
            if key == 'log_trigger':
                if value not in record.LOG_MODES:
                    raise ValueError('log_trigger: one of %s' % ', '.join(record.LOG_MODES))
            else:
                lo, hi = (0, record.LOG_INTERVAL_MAX) if key == 'log_interval' else (1, record.LOG_CHANGE_MAX)
                if self._log_int(value, lo, hi) is None:
                    raise ValueError('%s: a whole number %d..%d' % (key, lo, hi))
        elif key == 'theme':
            if value not in THEMES:
                raise ValueError('theme: one of %s' % ', '.join(THEMES))
        elif key == 'digits':
            if value not in DIGITS:
                raise ValueError('digits: one of %s' % ', '.join(DIGITS))
        elif key in READING_COLOR_KEYS:
            value = color_value(value)
            if value is None:
                raise ValueError('%s: auto or #rrggbb' % key)
        save_settings(dict(self.settings, **{key: value}))   # stored first: a failed write changes nothing in use
        self.settings[key] = value
        self._pref_changes[key] += 1                       # only a stored change: a sync started before it keeps off it
        if apply:
            apply()
        if key == 'ext_diag' and self.link.state == 'connected' and self.mode == 'firmware':
            threading.Thread(target=self._xdiag_apply, args=(value,), name='xdiag', daemon=True).start()
        if key == 'update_check' and self.link.state == 'connected' and self.mode != 'unknown':
            if value == 'never' or self.update['state'] in ('none', 'available'):
                self.update.update(state='none', check_error='', checked=None)
                threading.Thread(target=self._check_release, name='releases-now', daemon=True).start()
        return {'ok': True, 'prefs': self.prefs()}

    def reset_prefs(self):
        """Every setting of the program back to its default (the meter's own settings are not touched)."""
        if self.session.snapshot()['recording']:
            raise RuntimeError('a recording is running: stop it first')
        with self._prefs_lock:                             # stored first, then used, all under the lock
            gone = [k for k in list(PREF_DEFAULTS) + ['derived', 'release_checked_at'] if k in self.settings]
            save_settings({k: v for k, v in self.settings.items() if k not in gone})   # a failed write keeps all
            for k in gone:                                 # only these keys: a kept one changed meanwhile stays
                self.settings.pop(k, None)
            self._pref_changes.update(list(PREF_DEFAULTS))     # a stored reset: a sync started before it keeps off it
            if not self.folder_forced:
                self.folder, self._rec_cache = self._pref_folder(), None
            self.card_st['sync']['folder'] = None
            self.clock['server'] = clock.DEFAULT_SERVER
            self.derived = derived.Derived()
            return {'ok': True, 'prefs': self.prefs()}

    def state(self, since=None):
        L = self.link
        return {'now': time.time(),
                'link': {'state': L.state, 'detail': L.detail, 'device': L.device, 'found': L.found,
                         'rx_bytes': L.rx_bytes, 'rx_dropped': L.rx_dropped},
                'meter': {'firmware': self.fw_kind, 'version': self.version, 'bootloader': self.bl, 'mode': self.mode,
                          'xdiag': self.xdiag_on, 'module': self.module_kind(),
                          'module_version': self.link.stats.module_version},
                'update': dict(self.update),
                'companion': {'version': report.app_version(), 'newer': self.update.get('companion')},
                'staged': self._staged_summary(),
                'last_transfer': self.last_transfer,
                'clock': self.clock,
                'clocktest': dict(self.clocktest_st, findings=list(self.clocktest_st['findings']),
                                  supported=self._clocktest_supported()),
                'session': self.session.snapshot(since),
                'folder': self.folder,
                'recordings': self.recordings(),
                'derived': self.derived.snapshot(),
                'desk': self.desk,
                'can_leave_ld': bool(self.desk and self._leave_possible()),
                'meter_api': self._api_supported(),          # F-1.33 on: card and settings without showing page Ld by hand
                'diag': dict(self.diag),
                'offline': self.offline,
                'link2': ({'blocks_per_s': round(1.0 / (PACE_TICKS[self.l2c['pace']] * frames.L2_TICK_S), 1),
                           'stats': dict(self.link.l2.stats)} if self.l2c.get('on') else None),
                'link2_note': self.link2_note(),
                'trace_ui': TRACE_UI,
                'card': dict(self.card_st, files=list(self.card_st['files']), locked_reason=self._lock_reason()),
                'settings': dict(self.settings_st, locked_reason=self._lock_reason()),
                'module_page': self.modpage.snapshot(),
                'prefs': self.prefs()}

    def command(self, c):
        if 'ui_event' in c:                             # COMPANION_LOG=1: the page reports a pointer event (diagnosis)
            return {'ok': True}
        if 'connect' in c:
            self._hb_quiet = False
            self.link.connect(c['connect'])
            return {'ok': True}
        if 'disconnect' in c:
            self.disconnect_clean()
            return {'ok': True}
        if 'record' in c:
            if c['record']:
                sep, dec = CSV_FORMATS.get(self.settings.get('csv_format'), CSV_FORMATS['comma'])
                return {'ok': True, 'path': self.session.start_recording(self.folder, sep, dec, self.log_rule())}
            return {'ok': True, 'path': self.session.stop_recording()}
        if 'export_trend' in c:                         # written by the program: the web view saves no downloads (issue 43)
            path, n = self.session.export_trend(self.folder)
            return {'ok': True, 'path': path, 'points': n}
        if 'reset_stats' in c:
            self.session.reset_stats()
            return {'ok': True}
        if 'sync_time' in c:
            try:
                return self.sync_time(c.get('server'))
            except clock.ClockError as e:
                raise RuntimeError(str(e)) from e
        if 'update_later' in c:
            self.update['later'] = True
            return {'ok': True}
        if 'module_read' in c:
            return self.modpage.read()
        if 'module_settings' in c:
            m = c['module_settings']
            if not isinstance(m, dict):
                raise ValueError('module_settings needs power, speed and name')
            return self.modpage.settings(m.get('power'), m.get('speed'), m.get('name'))
        if 'module_backup' in c:
            return self.modpage.backup(c.get('folder'))
        if 'module_install' in c:
            if c.get('confirm') != 'MODULE':
                raise ValueError('type MODULE to confirm')
            return self.modpage.install()
        if 'leave_ld' in c:
            try:
                return self.leave_ld()
            except transfer.TransferError as e:
                raise RuntimeError(str(e)) from e
        if 'where' in c:
            return self.where()
        if 'show_page' in c:
            return self.show_page(c['show_page'])
        if 'update_now' in c:
            what = c['update_now'] if c['update_now'] in ('firmware', 'bootloader', 'both') else 'both'
            u = self.update
            if u['state'] not in ('available', 'error') or not (u['fw'] or u['bl']):
                raise ValueError('no update to install')
            if self.link.state != 'connected':
                raise RuntimeError('not connected to a meter')
            if self.card_st['busy']:
                raise RuntimeError('a card operation is running: %s' % self.card_st['op'])
            if not self._bft_lock.acquire(timeout=3.0):         # a page check or settings operation has the link
                raise RuntimeError('the link is busy: %s; try again' % self._bft_what)
            try:
                self._cancel = False
                u['later'] = False
                u['state'] = 'downloading'                        # the update owns the link from here (_update_active)
                threading.Thread(target=self._run_update, args=(what,), name='update', daemon=True).start()
            finally:
                self._bft_lock.release()
            return {'ok': True}
        if 'release_list' in c:
            return self.release_list()
        if 'install_plan' in c:
            return self.install_plan(c['install_plan'] if isinstance(c['install_plan'], dict) else c)
        if 'install_chosen' in c:
            return self.install_chosen(c['install_chosen'] if isinstance(c['install_chosen'], dict) else c)
        if 'staged_clear' in c:
            self.staged = None
            return {'ok': True}
        if 'open_release_page' in c:
            return self.open_release_page()
        if 'update_cancel' in c:
            self._cancel = True
            if self._sender is not None:
                self._sender.cancelled = True
            return {'ok': True}
        if 'key' in c:
            return self.press_key(c['key'], bool(c.get('long')))
        if 'card_cancel' in c:
            return self.card_cancel()
        if 'card_list' in c:
            return self.card_list()
        if 'card_info' in c:
            return self.card_info()
        if 'card_refresh' in c:
            return self.card_refresh()
        if 'card_download' in c:
            return self.card_download(self._arg(c, 'card_download', 'name'), self._arg(c, 'card_download', 'dest'))
        if 'card_delete' in c:
            return self.card_delete(self._arg(c, 'card_delete', 'name'))
        if 'card_format' in c:
            return self.card_format(self._arg(c, 'card_format', 'confirm'))
        if 'card_sync' in c:
            return self.card_sync(self._arg(c, 'card_sync', 'folder'), self._arg(c, 'card_sync', 'tag'))
        if 'settings_get' in c:
            return self.settings_get()
        if 'settings_put' in c:
            return self.settings_put(self._arg(c, 'settings_put', 'id'), self._arg(c, 'settings_put', 'value'))
        if 'diag_read' in c:
            return self.diag_read()
        if 'prefs_set' in c:
            return self.set_pref(self._arg(c, 'prefs_set', 'key'), self._arg(c, 'prefs_set', 'value'))
        if 'prefs_reset' in c:
            return self.reset_prefs()
        if 'clock_test' in c:
            return self.clock_test_start()
        if 'save_report' in c:
            path = report.save(self, self.folder)
            return {'ok': True, 'path': path, 'name': os.path.basename(path)}
        if 'set_derived' in c:
            opts = c['set_derived'] if isinstance(c['set_derived'], dict) else \
                {k: c[k] for k in ('loop_range', 'pt_type', 'limit') if k in c}
            with self._prefs_lock:                         # no reset between the options and their storing
                new = self.derived.checked_options(opts)
                save_settings(dict(self.settings, derived=new))   # stored first: readings that arrive meanwhile, and
                self.settings['derived'] = self.derived.use_options(new)   # a failed write, still see the old ones
            return {'ok': True, 'derived': self.derived.snapshot()}
        raise ValueError('unknown command')

    @staticmethod
    def _arg(c, command, name):
        """Parameter `name` of a command given either inside the command's object or beside it."""
        v = c[command]
        return v.get(name) if isinstance(v, dict) else c.get(name)


def documents_folder():
    return paths.documents_dir()


def _activate_mac(win):
    """Make the program the active application and its window the key window once the window is shown (macOS).

    A program that was not started from the Dock or the Finder (a terminal, a script) is not activated by macOS: its
    window stays inactive, and a click on an inactive window only activates it, so the first clicks on a button did
    nothing (2026-11-05: Connect needed up to four clicks; the update notice's button did not answer until the user had
    switched to another program and back; the cause of that one was the page, see index.html setText).  AppKit is called
    on the main thread (the shown event comes on another one)."""
    try:
        import AppKit
        app = AppKit.NSApplication.sharedApplication()

        def front():
            if hasattr(app, 'activate'):                 # macOS 14 and later
                app.activate()
            else:
                app.activateIgnoringOtherApps_(True)
            if getattr(win, 'native', None) is not None:
                win.native.makeKeyAndOrderFront_(None)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(front)
    except Exception:
        pass                                            # not fatal: the window works, it is only not in front


def _trace_clicks():
    """COMPANION_LOG=1: every mouse press that reaches pywebview's web view (webview.platforms.cocoa
    BrowserView.WebKitHost) is written to the log with the window's key / main state and whether the program is
    active; the page reports its own pointer events (ui_event), so a lost click shows where it was lost (macOS)."""
    try:
        import AppKit
        from webview.platforms.cocoa import BrowserView
        down = BrowserView.WebKitHost.mouseDown_

        def mouseDown_(self, event):
            w = self.window()
            print('%.3f native mouseDown key=%s main=%s active=%s' % (
                time.time(), bool(w and w.isKeyWindow()), bool(w and w.isMainWindow()),
                bool(AppKit.NSApplication.sharedApplication().isActive())), file=sys.stderr, flush=True)
            return down(self, event)
        BrowserView.WebKitHost.mouseDown_ = mouseDown_
    except Exception:
        pass                                            # diagnosis only


def open_window(url):
    """Native window; False when none can be made (the browser is used then)."""
    if sys.platform.startswith('linux'):
        return False
    try:
        import webview
        win = webview.create_window(TITLE, url, width=1180, height=760, min_size=(860, 560), background_color='#0c0c0b')
        if sys.platform == 'darwin':
            if TRACE_UI:
                _trace_clicks()
            win.events.shown += lambda: _activate_mac(win)
        webview.start(gui='edgechromium' if sys.platform == 'win32' else None)
        return True
    except Exception:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=TITLE)
    ap.add_argument('--port', type=int, default=8221)
    ap.add_argument('--port-tries', type=int, default=20)
    ap.add_argument('--folder', default=None, help='folder for recordings (default: the SETTINGS view, else <Documents>/121GW)')
    ap.add_argument('--browser', action='store_true', help='use the default browser instead of a window')
    ap.add_argument('--no-open', action='store_true', help='open nothing (scripted use)')
    a = ap.parse_args(argv)
    app = Companion(a.folder)
    if app.settings.get('diag_log') is True:             # SETTINGS: diagnostic logging (as COMPANION_LOG=1)
        global TRACE_UI
        TRACE_UI = True
        server.LOG_COMMANDS = True
    err = None
    for port in range(a.port, a.port + a.port_tries):
        try:
            serve(app, port)
            break
        except OSError as e:
            err = e
    else:
        raise SystemExit('no free port from %d: %s' % (a.port, err))
    url = 'http://127.0.0.1:%d/' % port
    print('%s: %s' % (TITLE, url), flush=True)
    if a.no_open:
        while True:
            time.sleep(3600)
    if a.browser or not open_window(url):
        threading.Timer(0.3, webbrowser.open, (url,)).start()
        while True:
            time.sleep(3600)
    app.disconnect_clean()
