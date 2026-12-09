"""Transfers to the meter: the file transfer of the firmware's page Ld (FEATURES.md 2.10, ble/bft.s) and the update
protocol of the two-part bootloader (bootloader/DESIGN.md 6.3, bootloader/src/bl_ble.s).

Packet to the meter: B5 5B type seq(2) len(1) payload crc16(2), little-endian, CRC-16/CCITT-FALSE over type..payload.
Answer: B5 5B 81 seq(2) 03 status next(2) crc16(2).  Stop and wait: every packet is answered before the next one goes.
The transfer works only while the meter shows the SETUP page Ld ("Ld-bt"); there the meter checks length, CRC-32 and the
image header at END and writes the file as EEVBlog.bin.  Timeouts and retries are those of the sender that wrote a
firmware image to a meter over Bluetooth (155 kB in 159 to 172 s, 2026-11-04).

Packed (IMP-63): firmware F-1.32 (page Ld) and bootloader B-1.15 (update mode) take START kind | 0x80: the DATA bytes are
then pack_stream(file), pieces of PIECE raw bytes behind a header raw length u16, packed length u16: packed with zlib
(raw deflate, Z_FINISH) when that gives one final dynamic-code block shorter than the piece (the only block the
meter's inflater takes, firmware/src/sys/zinf.s), else the raw bytes with packed length 0x8000 | raw length; START keeps the size and CRC-32 of the file itself, and the meter checks them
on the unpacked bytes as for a plain transfer.  The firmware image packs to about 64 % (2026-11-09, F-1.31 image).
"""
import queue
import struct
import time
import zlib

from .frames import crc16

T_START, T_DATA, T_END, T_STATUS = 1, 2, 3, 5
T_LEAVE = 0x19                                   # leave the page Ld as a SETUP press does (firmware F-1.17, ble/bft.s)
MAX_PAYLOAD = 232
PACKED = 0x80                                    # START kind bit 7: the DATA bytes are the packed stream
PIECE = 2048                                     # raw bytes of one piece (bft.s BFT_ZRAW_MAX, bl_ble.s ZRAW_MAX)
PIECE_PACK_MAX = 2064                            # packed bytes of one piece the meter takes
FINAL_DYNAMIC = 5                                # first 3 bits of a piece the meter unpacks: BFINAL 1, BTYPE 2 (zinf.s)
RAW_PIECE = 0x8000                               # packed length flag: the piece is its raw bytes
TIMEOUT_DATA = 5.0                               # answers came within 3.5 s in every report (2026-11-06..10)
TIMEOUT_END = 120.0
RTO_MIN = 1.0                                    # shortest wait for a bootloader DATA answer (TCP's floor, RFC 6298 2.4)
RETRIES = 8
STATUS_TEXT = {0: 'accepted', 1: 'CRC wrong', 2: 'not the expected packet', 3: 'not allowed now', 4: 'size refused',
               5: 'beyond the announced size', 0x11: 'the card could not be written', 0x12: 'length or CRC-32 wrong',
               0x13: 'not an application image', 0x14: 'the copy to EEVBlog.bin failed',
               0x15: 'EEVBlog.bin read back differs', 0x16: 'the received file could not be read back',
               0x17: "the meter does not have one of EEVblog's bootloaders (already replaced?)",
               0x18: 'battery too low for the bootloader install: put in fresh batteries',
               0x19: 'the bootloader install failed (the file or a flash step)',
               0x1A: 'the packed data was damaged (nothing was kept; send the file again)'}
BOOT_STATUS_TEXT = {0: 'accepted', 1: 'CRC wrong', 2: 'not the expected packet', 3: 'not allowed now', 4: 'refused',
                    5: 'beyond the announced size', 0x12: 'length or CRC-32 of the written image wrong',
                    0x13: 'not a firmware image', 0x16: 'flash write or check failed',
                    0x17: 'the packed data was damaged (the meter stays in update mode; send it again)'}
KIND_FIRMWARE, KIND_INSTALL, KIND_BOOTLOADER = 0, 1, 2
BOOT_VERSION_INDEX = 0x80                     # STATUS index answered only by the bootloader (bl_ble.s)
TIMEOUT_START = 6.0                           # the bootloader erases the image pages before it answers START: 3.94 ms
                                              # per page at most (DS8576 Table 35), 4.8 s for the largest image


class TransferError(Exception):
    pass


class NoEndAnswer(TransferError):
    """END went out but no answer came back: either its retries were used up, or the link failed while it was sent
    again (the meter restarts half a second after it answers END, ble/bft.s and bootloader bl_ble.s, and the restart
    drops the link).  Whether END was accepted is then decided by what the meter reports after its restart."""


def pack_stream(data, piece=PIECE):
    """The packed stream of `data` (module docstring): per piece raw length u16, packed length u16, raw deflate."""
    out = bytearray()
    for p in range(0, len(data), piece):
        raw = data[p:p + piece]
        c = zlib.compressobj(9, zlib.DEFLATED, -11, 9)
        blk = c.compress(raw) + c.flush()             # Z_FINISH: the block ends in its last byte
        if _meter_takes(blk) and len(blk) < len(raw):
            out += struct.pack('<HH', len(raw), len(blk)) + blk
        else:                                         # stored, fixed or several blocks: the raw bytes (flag 0x8000)
            out += struct.pack('<HH', len(raw), RAW_PIECE | len(raw)) + raw
    return bytes(out)


def _meter_takes(blk):
    """True when the block is what the meter's inflater takes (firmware/src/sys/zinf.s): one final block with the
    dynamic code (BFINAL 1, BTYPE 2), HLIT at most 286 and HDIST at most 30 codes (zlib never writes more; another
    deflate library might, and the meter would refuse the piece)."""
    if len(blk) < 3 or blk[0] & 7 != FINAL_DYNAMIC:
        return False
    hlit = ((blk[0] >> 3) & 31) + 257
    hdist = (blk[1] & 31) + 1
    return hlit <= 286 and hdist <= 30


def _packets(stream):
    return [packet(T_DATA, n, stream[i:i + MAX_PAYLOAD]) for n, i in enumerate(range(0, len(stream), MAX_PAYLOAD))]


def new_stats():
    """What a transfer spent its time on (GitHub issue 9: a firmware took 55 minutes instead of 3 over a Mac's link):
    packets of the file, packets sent in all (with repeats), answers that did not come within the timeout and the
    seconds waited for them, answers 'CRC wrong' (the meter got a damaged packet), resynchronisations ('not the
    expected packet'), answers to an earlier packet (late or repeated), the slowest answer, the whole time."""
    return {'packets': 0, 'sends': 0, 'timeouts': 0, 'waited_s': 0.0, 'crc_wrong': 0, 'resync': 0, 'stray': 0,
            'slowest_s': 0.0, 'start_s': None, 'seconds': 0.0}


def stats_text(st, dropped=None):
    """One line for the page."""
    parts = ['%d packets in %.0f s' % (st['packets'], st['seconds'])]
    if st.get('sent') and st.get('file') and st['sent'] != st['file']:
        parts.append('packed: %d bytes sent for %d (%.0f %%)' % (st['sent'], st['file'], 100.0 * st['sent'] / st['file']))
    repeats = st['sends'] - st['packets']
    parts.append('%d sent again' % repeats if repeats > 0 else 'none sent again')
    if st['timeouts']:
        parts.append('%d answers missing (%.0f s waited for them)' % (st['timeouts'], st['waited_s']))
    if st['crc_wrong']:
        parts.append('%d packets arrived damaged' % st['crc_wrong'])
    if st['resync']:
        parts.append('%d resynchronisations' % st['resync'])
    if st['stray']:
        parts.append('%d late answers' % st['stray'])
    if st.get('start_s') is not None:
        parts.append('START answered after %.1f s' % st['start_s'])
    parts.append('slowest answer %.1f s' % st['slowest_s'])
    if dropped:
        parts.append('%d received bytes damaged' % dropped)
    return ', '.join(parts)


def packet(ptype, seq, payload=b''):
    body = struct.pack('<BHB', ptype, seq & 0xFFFF, len(payload)) + bytes(payload)
    return b'\xB5\x5B' + body + struct.pack('<H', crc16(body))


def answer(frame):
    """(seq, status, next) of a checked answer frame (frames.BFT)."""
    if frame[2] != 0x81 or frame[5] != 3:
        return None
    return struct.unpack_from('<H', frame, 3)[0], frame[6], struct.unpack_from('<H', frame, 7)[0]


class Sender:
    """Runs a transfer over `send` (bytes -> None) with the answers put into `answers` (a queue of answer tuples)."""

    HINT = ' (is "Ld-bt" still shown on the meter?)'    # added to "no answer": the page Ld must stay shown

    def __init__(self, send):
        self.send = send
        self.answers = queue.Queue()
        self.done = 0
        self.total = 0
        self.cancelled = False
        self.stats = new_stats()

    def _ask(self, pkt, seq, timeout, is_end=False):
        """Send `pkt` until the answer with `seq` comes, RETRIES times at most: (status, next).  `is_end`: the packet is
        END, whose missing answer raises NoEndAnswer; a send that fails after END went out once is the meter's restart
        (the link drops with it) and raises NoEndAnswer at once.  Every other missing answer raises TransferError."""
        st = self.stats
        sent_once = False
        for _ in range(RETRIES):
            while not self.answers.empty():
                self.answers.get_nowait()
            try:
                self.send(pkt)
            except (RuntimeError, OSError, TimeoutError) as e:
                if is_end and sent_once:
                    raise NoEndAnswer('no answer to packet %d, then the link failed (%s)' % (seq, e)) from e
                raise
            sent_once = True
            st['sends'] += 1
            sent = time.monotonic()
            end = sent + timeout
            answered = False
            while time.monotonic() < end:
                if self.cancelled:
                    raise TransferError('cancelled')
                try:
                    a_seq, status, nxt = self.answers.get(timeout=min(0.5, max(0.01, end - time.monotonic())))
                except queue.Empty:
                    continue
                if status == 1:
                    st['crc_wrong'] += 1
                    answered = True
                    break                                     # CRC wrong: send again
                if a_seq != seq:
                    st['stray'] += 1
                    continue
                st['slowest_s'] = max(st['slowest_s'], time.monotonic() - sent)
                return status, nxt
            if not answered:
                st['timeouts'] += 1
                st['waited_s'] += timeout
        raise (NoEndAnswer if is_end else TransferError)('no answer to packet %d%s' % (seq, self.HINT))

    def probe(self, timeout=1.5):
        """True when the meter answers a status request, i.e. it shows the page Ld."""
        while not self.answers.empty():
            self.answers.get_nowait()
        self.send(packet(T_STATUS, 0, b'\x00'))
        try:
            self.answers.get(timeout=timeout)
            return True
        except queue.Empty:
            return False

    def status_value(self, index, timeout=2.0):
        """Diagnosis value `index` (STATUS request, type 5; ble/bft.s .Lpk_status, indices 0..20): the "next" field of the
        answer.  The request's seq is the index, which the answer echoes."""
        status, nxt = self._ask(packet(T_STATUS, index, bytes([index])), index, timeout)
        if status:
            raise TransferError('STATUS %d: %s' % (index, STATUS_TEXT.get(status, status)))
        return nxt

    def leave(self, timeout=2.0):
        """Leave the page Ld (LEAVE request, type 0x19, firmware F-1.17 on): the meter answers status 0 and goes to the next
        SETUP page, as a SETUP press would; the readings come back."""
        status, _ = self._ask(packet(T_LEAVE, 0, b''), 0, timeout)
        if status:
            raise TransferError('leave page Ld: %s' % STATUS_TEXT.get(status, status))

    def run(self, data, kind=None, packed=False):
        """Send `data` as EEVBlog.bin, or with kind 1 as the first-install file of the two-part bootloader (firmware
        F-1.03 on: the meter writes it to flash and restarts); `packed` (firmware F-1.32 on): as the packed stream.
        Returns the number of card sessions the meter had to repeat."""
        stream = pack_stream(data) if packed else data
        pkts = _packets(stream)
        self.total, self.done = len(stream), 0
        self.stats = dict(new_stats(), packets=len(pkts) + 2, file=len(data), sent=len(stream))  # START, data, END
        t0 = time.monotonic()
        try:
            return self._run(pkts, data, kind, packed)
        finally:
            self.stats['seconds'] = time.monotonic() - t0

    def _run(self, pkts, data, kind, packed=False):
        start = struct.pack('<II', len(data), zlib.crc32(data) & 0xFFFFFFFF)
        if packed:
            start += bytes([(kind or 0) | PACKED])
        elif kind is not None:
            start += bytes([kind])
        t = time.monotonic()
        status, _ = self._ask(packet(T_START, 0, start), 0, TIMEOUT_DATA)
        self.stats['start_s'] = time.monotonic() - t
        if status:
            raise TransferError('START: %s' % STATUS_TEXT.get(status, status))
        n = 0
        while n < len(pkts):
            status, nxt = self._ask(pkts[n], n, TIMEOUT_DATA)
            if status == 2:
                self.stats['resync'] += 1
                n = nxt                                       # the meter names the packet it expects
                continue
            if status:
                raise TransferError('packet %d: %s' % (n, STATUS_TEXT.get(status, status)))
            n += 1
            self.done = min(self.total, n * MAX_PAYLOAD)
        status, info = self._ask(packet(T_END, len(pkts)), len(pkts), TIMEOUT_END, is_end=True)
        if status in (0x14, 0x15):
            raise TransferError('%s: the card holds the old EEVBlog.bin untouched or none at all; do not use the update keys,'
                                ' send the file again' % STATUS_TEXT[status])
        if status:
            raise TransferError('END: %s' % STATUS_TEXT.get(status, status))
        return info


def boot_version(sender, timeout=1.5):
    """(major, minor, patch) when the meter is in the bootloader's update mode, else None (any other answer or none;
    the firmware's page Ld refuses the index)."""
    while not sender.answers.empty():
        sender.answers.get_nowait()
    sender.send(packet(T_STATUS, 0, bytes([BOOT_VERSION_INDEX])))
    try:
        seq, status, nxt = sender.answers.get(timeout=timeout)
    except queue.Empty:
        return None
    return (nxt >> 8, (nxt >> 4) & 0xF, nxt & 0xF) if status == 0 else None


class BootSender(Sender):
    """The bootloader's update protocol: START (the meter erases, then answers), DATA with two packets in flight, END
    (the meter checks the flash and restarts half a second after its answer)."""

    HINT = ''                                     # the bootloader shows -IAP-, there is no page to keep shown

    def run(self, data, kind=KIND_FIRMWARE, version=None, packed=False):
        """`packed` (bootloader B-1.15 on): the DATA packets carry the packed stream."""
        stream = pack_stream(data) if packed else data
        pkts = _packets(stream)
        self.total, self.done = len(stream), 0
        self.stats = dict(new_stats(), packets=len(pkts) + 2, file=len(data), sent=len(stream))  # START, data, END
        t0 = time.monotonic()
        try:
            return self._run_boot(pkts, data, kind | (PACKED if packed else 0), version)
        finally:
            self.stats['seconds'] = time.monotonic() - t0

    def _run_boot(self, pkts, data, kind, version):
        st = self.stats
        start = struct.pack('<IIB', len(data), zlib.crc32(data) & 0xFFFFFFFF, kind)
        if version is not None:
            start += struct.pack('<I', version)
        t = time.monotonic()
        status, _ = self._ask(packet(T_START, 0, start), 0, TIMEOUT_START)
        st['start_s'] = time.monotonic() - t      # the erase, and any START sent again
        if status:
            raise TransferError('START: %s' % BOOT_STATUS_TEXT.get(status, status))
        acked = 0                                     # packets the meter confirmed, in order
        # the wait for a DATA answer follows the measured answer times as TCP's does (RFC 6298): average + 4 x the
        # variation, at least RTO_MIN, at most TIMEOUT_DATA; doubled after a missing answer.  Answers to packets sent
        # again are not measured (they have two send times, Karn's rule): only those from packet `resent` on
        srtt = rttvar = None
        rto = TIMEOUT_DATA
        resent = 0
        while acked < len(pkts):
            while not self.answers.empty():
                self.answers.get_nowait()
            nxt_send = acked
            inflight = 0
            stalled = False
            while acked < len(pkts) and not stalled:
                while inflight < 2 and nxt_send < len(pkts):
                    self.send(pkts[nxt_send])
                    st['sends'] += 1
                    nxt_send += 1
                    inflight += 1
                waiting = time.monotonic()
                end = waiting + rto
                got = None
                while time.monotonic() < end:
                    if self.cancelled:
                        raise TransferError('cancelled')
                    try:
                        got = self.answers.get(timeout=min(0.5, max(0.01, end - time.monotonic())))
                        break
                    except queue.Empty:
                        continue
                if got is None:
                    st['timeouts'] += 1
                    st['waited_s'] += rto
                    rto = min(TIMEOUT_DATA, 2 * rto)
                    resent = nxt_send
                    stalled = True                    # no answer: start again from the first unconfirmed packet
                    break
                took = time.monotonic() - waiting
                st['slowest_s'] = max(st['slowest_s'], took)
                seq, status, nxt = got
                if seq >= resent:
                    if srtt is None:
                        srtt, rttvar = took, took / 2
                    else:
                        rttvar = 0.75 * rttvar + 0.25 * abs(srtt - took)
                        srtt = 0.875 * srtt + 0.125 * took
                    rto = min(TIMEOUT_DATA, max(min(RTO_MIN, TIMEOUT_DATA), srtt + 4 * rttvar))
                if status == 0 and seq >= acked:
                    # the bootloader takes DATA only in order (bl_ble.s .Lp_data) and names the next packet it expects:
                    # an answer to a later packet confirms the earlier ones too (their answers were lost)
                    new = max(acked + 1, min(nxt, nxt_send))
                    inflight = max(0, inflight - (new - acked))
                    acked = new
                    self.done = min(self.total, acked * MAX_PAYLOAD)
                elif status == 0 and seq < acked:
                    st['stray'] += 1
                    inflight = max(0, inflight - 1)   # the answer to a repeated packet: its slot is free again
                elif status in (1, 2):
                    st['crc_wrong' if status == 1 else 'resync'] += 1
                    stalled = True                    # CRC wrong or out of order: resend from the expected one
                    if status == 2:
                        acked = nxt
                else:
                    raise TransferError('packet %d: %s' % (seq, BOOT_STATUS_TEXT.get(status, status)))
            if stalled:
                time.sleep(0.3)                       # let packets still in flight be answered and dropped
        status, _ = self._ask(packet(T_END, len(pkts)), len(pkts), TIMEOUT_START, is_end=True)
        if status:
            raise TransferError('END: %s' % BOOT_STATUS_TEXT.get(status, status))
        return 0
