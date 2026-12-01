#!/usr/bin/env python3
# Vibe coded by Codex
"""Read mTropolis compiled project segments and export their embedded resources."""
import argparse
import errno
from array import array
from contextlib import ExitStack
from fractions import Fraction
from functools import lru_cache
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import struct
import sys
import zlib


class FormatError(ValueError):
    pass


class NotProject(FormatError):
    pass


class Reader:
    """All reads have a containing extent. Positions are segment-relative."""
    def __init__(self, data, order, start=0, end=None):
        self.data = data
        self.order = order
        self.pos = start
        self.end = len(data) if end is None else min(end, len(data))

    def advance(self, n):
        p = self.pos
        if n < 0 or n > self.end - p:
            raise FormatError(f"need {n} bytes at 0x{p:x}, boundary 0x{self.end:x}")
        self.pos += n
        return p

    def take(self, n):
        p = self.advance(n)
        return self.data[p:self.pos]

    def fields(self, fmt):
        fmt = self.order + fmt
        return struct.unpack_from(fmt, self.data, self.advance(struct.calcsize(fmt)))

    def scalar(self, fmt):
        return self.fields(fmt)[0]

    def string(self, n):
        return self.take(n).split(b'\0', 1)[0].decode(
            'mac_roman' if self.order == '>' else 'cp1252', errors='replace')

    def rect(self):
        a, b, c, d = self.fields('4h')
        return (b, a, d, c) if self.order == '>' else (a, b, c, d)


@dataclass
class Stream:
    index: int
    name: str
    segment: int
    locations: list


@dataclass
class Record:
    pos: int
    kind: int
    revision: int
    flags: int
    size_word: int
    end: int = 0
    asset: int = 0
    info: dict = field(default_factory=dict)


KINDS = {
    0x2:'project', 0x3:'section', 0x5:'movie element', 0x6:'mToon element',
    0x7:'image element', 0x8:'graphic element', 0xa:'sound element',
    0xd:'asset catalog', 0xe:'image', 0xf:'mToon', 0x10:'movie', 0x11:'audio',
    0x15:'text element', 0x17:'global modifier count', 0x19:'project settings 19',
    0x1e:'palette', 0x1f:'text', 0x21:'subsection', 0x22:'label map',
    0x24:'AVI reference', 0x25:'AVI element', 0x27:'alias', 0x2b:'extension directory',
    0x136:'change scene', 0x140:'return', 0x1a4:'sound effect', 0x1fe:'simple motion',
    0x208:'drag motion', 0x21b:'path motion 2', 0x21c:'path motion 1', 0x226:'vector motion',
    0x26c:'scene transition', 0x276:'element transition', 0x29a:'shared scene',
    0x2bc:'if messenger', 0x2c6:'behavior', 0x2c7:'compound variable',
    0x2da:'messenger', 0x2df:'set', 0x2e4:'timer messenger', 0x2ee:'collision detection',
    0x2f8:'boundary detection', 0x302:'keyboard messenger', 0x321:'boolean variable',
    0x322:'integer variable', 0x324:'range variable', 0x326:'point variable',
    0x327:'vector variable', 0x328:'float variable', 0x329:'string variable',
    0x32a:'text style', 0x334:'graphic modifier', 0x33e:'object reference variable',
    0x384:'image effect', 0x3c0:'miniscript', 0x3ca:'cursor', 0x3e9:'stream header',
    0x3ec:'presentation settings', 0x4b0:'gradient', 0x4c4:'color table modifier',
    0x4e2:'save/restore project state', 0x4ce:'sound fade', 0x4d8:'save and restore', 0xffff:'asset data',
    0xfffffffe:'deleted modifier', 0xffffffff:'plug-in'}
ASSETS = {0xe, 0xf, 0x10, 0x11, 0x1e, 0x1f, 0x24}
TAGGED_PLUGINS = {'AVICtrl', 'Conductor', 'CursorMod', 'DlgMgrServer', 'EditCtrl', 'FileMod',
                  'Flasher', 'MPrefs', 'Motion', 'Movement', 'ObjRefP', 'OpenTitle', 'Print',
                  'Randomizer', 'ResHandler', 'Rotator', 'Sparkle', 'SysInfo', 'TextWork',
                  'Tracker', 'fade', 'hlBitmapVariable', 'hlCaptureBitmap', 'hlImportBitmap',
                  'hlPrintBitmap', 'hlSaveBitmap', 'openApp', 'panning'}
CONTROL_LAYOUTS = {'Beep': (23, 1), 'DrawBits': (23, 23), 'Gravity': (23, 23, 15),
                   'Momentum': (23, 23, 15, 15, 15, 15), 'SimpleMessenger': (23, 23),
                   'hlKeyState': ()}
KNOWN_PLUGINS = TAGGED_PLUGINS | {'DlgMgrClient', 'PointMotion', 'MIDIModf', 'MediaCue',
                                 'ListMod', 'AlphaMatic', 'hlPainter'}


class Project:
    def __init__(self, data):
        self.data = data
        self.old_plugin_sizes = False
        self.streams = []
        self.segments = []
        self.header_fields = {}
        self.names = {}
        self.issues = []
        self.catalog_end = 0
        self.catalog_pos = self.version = self.revision = self.segment_count = 0
        self.type = int.from_bytes(data[:2], 'little')
        self.order = '>' if self.type == 0 else '<'
        platform_ok = self.type in (0, 1, 8)
        if not platform_ok:
            self.order = '>' if data[2:6] == struct.pack('>I', 0xaa55a5a5) else '<'
        magic_ok = data[2:6] == struct.pack(self.order+'I', 0xaa55a5a5)
        if not (platform_ok and magic_ok):
            # A broken identifier can be recovered from two independently bounded records.
            if len(data) < 56 or not (platform_ok or magic_ok):
                raise NotProject('unrecognized mTropolis project signature')
            header, = struct.unpack_from(self.order+'I', data, 10)
            if not 14 <= header <= len(data)-20:
                raise NotProject('unrecognized project header offset')
            kind, rev, _, size, _, cat = struct.unpack_from(self.order+'IHIIHI', data, header)
            if (kind, rev, size) != (1002, 0, 20) or not header+20 <= cat <= len(data)-22:
                raise NotProject('unrecognized project header')
            kind, rev, _, size, streams = struct.unpack_from(self.order+'IHIIH', data, cat)
            if kind != 1000 or rev not in (2, 3) or not streams or cat+22+size > len(data):
                raise NotProject('unrecognized project catalog')
            if not platform_ok:
                self.type = 0 if self.order == '>' else 1
            self.issues.append('damaged startup identifier, confirmed by project header and catalog')
        if len(data) < 10:
            raise NotProject('insufficient bytes to confirm a compiled project')
        self.header_pos = 14
        if len(data) >= 14:
            pointer, = struct.unpack_from(self.order+'I', data, 10)
            signature = struct.pack(self.order+'IH', 1002, 0)
            if pointer >= 14 and data[pointer:pointer+6] == signature:
                self.header_pos = pointer
            elif data[14:20] == signature:
                self.issues.append('damaged project header pointer, using the fixed header position')
            elif pointer != 14 or (len(data) >= 40 and data[34:38] != struct.pack(self.order+'I', 1000)):
                raise NotProject('project signature is unconfirmed by the header or catalog')
        try:
            self.read_catalog()
        except FormatError as exc:
            self.issues.append(f'project catalog: {exc}')

    def read_catalog(self):
        r = Reader(self.data, self.order, 6)
        self.version, header = r.fields('II')
        if self.version not in (0, 0x02000000):
            self.issues.append(f'unrecognized format version 0x{self.version:x}')
        r.advance(self.header_pos - r.pos)
        kind, rev, flags, size, reserved, self.catalog_pos = r.fields('IHIIHI')
        self.header_fields.update(header_pointer=header, type=kind, revision=rev, flags=flags,
                                  size=size, private=reserved, catalog_pointer=self.catalog_pos)
        if (kind, rev, size) != (1002, 0, 20):
            self.issues.append('damaged project header')
        catalog_tag = struct.pack(self.order+'I', 1000)
        if self.data[self.catalog_pos:self.catalog_pos+4] != catalog_tag and self.data[r.pos:r.pos+4] == catalog_tag:
            self.issues.append('damaged catalog pointer, using the adjacent catalog')
            self.catalog_pos = r.pos
        r.advance(self.catalog_pos - r.pos)
        kind, self.revision, flags, size, n, u, v, self.segment_count = r.fields('IHIIHHHH')
        self.header_fields.update(catalog_flags=flags, directory_bytes=size, catalog_private=u,
                                  directory_version=v)
        if kind != 1000 or self.revision not in (2, 3):
            raise FormatError(f'unsupported catalog type/revision {kind}/{self.revision}')
        for i in range(n):
            name = r.string(24)
            seg = r.scalar('H')
            if self.revision == 3:
                mp, mn, wp, wn = r.fields('4I')
                loc = [('>', mp, mn), ('<', wp, wn)]
            else:
                p, nbytes = r.fields('II')
                loc = [(self.order, p, nbytes)]
            self.streams.append(Stream(i+1, name, seg, loc))
        if r.scalar('I') != 1:
            self.issues.append('unexpected segment table prefix')
        for _ in range(self.segment_count):
            sid = r.scalar('I')
            label = r.string(r.scalar('H'))
            path = r.string(r.scalar('H'))
            self.segments.append(dict(id=sid, label=label, path=path))
        self.catalog_end = r.pos
        if self.catalog_end != self.catalog_pos+22+size:
            self.issues.append('catalog table lengths disagree with catalog size')

    def read_record(self, r):
        start = r.pos
        typ, rev, flags, size = r.fields('IHII')
        o = Record(start, typ, rev, flags, size)
        info = o.info
        mac = r.order == '>'
        if typ == 0xd and rev in (2, 3, 4):
            info['private'] = r.take(4).hex()
            count = r.scalar('I')
            for i in range(1, count+1):
                fl, n, zero, stream, pos = r.fields('IHHII')
                kind, fl2 = r.fields('II') if rev >= 3 else (None, None)
                self.names[i] = dict(name=r.string(n), flags=fl, stream=stream,
                                     pos=pos, type=kind, flags2=fl2, private=zero)
            info['entries'] = count
        elif typ == 0x22 and rev == 0:
            count, next_id = r.fields('II')
            for _ in range(count):
                n, group, flags = r.fields('III')
                r.advance(n)
                pending = r.scalar('I')
                while pending:
                    n, is_group, idx, unknown, flags = r.fields('5I')
                    r.advance(n)
                    pending -= 1
                    if is_group:
                        pending += r.scalar('I')
        elif typ in ASSETS:
            info['prefix_private'] = r.take(4).hex()
            o.asset = r.scalar('I')
            info['asset_flags'] = r.scalar('I')
            if typ == 0xe and rev in (1, 2):
                info['platform_data'] = r.take(44 if mac else 10).hex()
                info['rect'] = r.rect()
                info['dpi_x'], info['dpi_y'], info['depth'] = r.fields('IIH')
                stride_bytes = r.take(2)
                stride_order = 'big' if mac else 'little'
                if not mac:
                    left, _, right, _ = info['rect']
                    dib_stride = ((right-left)*info['depth']+31)//32*4
                    if (int.from_bytes(stride_bytes, 'little') != dib_stride
                            and int.from_bytes(stride_bytes, 'big') == dib_stride):
                        stride_order = 'big'
                info['stride'] = int.from_bytes(stride_bytes, stride_order)
                info['stride_byte_order'] = stride_order
                info['plane_word'], info['plane_size'], info['plane_aux'] = r.fields('III')
                info['rect2'] = r.rect()
                info['offset'], info['length'] = r.fields('II')
            elif typ == 0x11 and rev == 2:
                info['sound_header'] = r.take(16).hex()
                if mac:
                    info['rate_prefix'] = r.take(4).hex()
                    info['rate'] = r.scalar('H')
                    info['format_private'] = r.take(5).hex()
                    info['bits'], info['encoding'], info['channels'] = r.fields('BBB')
                    info['coded_duration'] = list(r.take(4))
                    info['sound_private'] = r.take(20).hex()
                    info['rate_copy'] = r.scalar('H')
                else:
                    info['rate'], info['bits'] = r.fields('HB')
                    info['format_private'] = r.take(3).hex()
                    info['encoding'], info['channels'] = r.fields('BB')
                    info['coded_duration'] = list(r.take(4))
                    info['sound_private'] = r.take(18).hex()
                    info['rate_copy'] = r.scalar('H')
                    info['rate_suffix'] = r.scalar('H')
                cue_bytes, cues = r.fields('IH')
                info['cue_private'] = r.take(4).hex()
                info['offset'], info['length'] = r.fields('II')
                if cues * 14 > cue_bytes:
                    raise FormatError('invalid cue table size')
                info['cues'] = [r.fields('HIII') for _ in range(cues)]
                info['cue_extra'] = (r.pos, cue_bytes-14*cues)
                r.advance(cue_bytes-14*cues)
                info['cue_bytes'] = cue_bytes
                # Some writers subtract the cue table twice from the PCM locator.
                excess = size - (r.pos - start) - info['length']
                if cue_bytes and excess == cue_bytes:
                    info['coded_offset'], info['coded_length'] = info['offset'], info['length']
                    info['offset'] -= excess
                    info['length'] += excess
            elif typ == 0xf and rev == 1:
                info['platform_data'] = r.take(84 if mac else 50).hex()
                info['offset'], info['length'], reserved, magic, version = r.fields('IIIIH')
                if magic != 0x546f6f6e:
                    raise FormatError('invalid mToon signature')
                info['toon_reserved'] = reserved
                info['version_private'] = r.take(4).hex()
                enc = info['encoding_flags'] = r.scalar('I')
                info['rect'] = r.rect()
                count = r.scalar('H')
                info['toon_private'] = r.take(6).hex()
                info['dpi'] = r.fields('II')
                info['depth'], info['codec'] = r.fields('HI')
                info['codec_private'] = r.take(8).hex()
                codec_size = r.scalar('I')
                info['registration'] = r.fields('hh')
                info['version'] = version
                frames = info['frames'] = []
                for i in range(count):
                    prefix = r.take(4).hex()
                    rect = r.rect()
                    offset, reserved, length, flags1, key, platform, flags2 = r.fields('IHI4B')
                    rect2 = r.rect()
                    dpi = r.fields('II')
                    depth, plane_word, stride = r.fields('HIH')
                    platform_data = r.take(4 if mac else 2).hex()
                    decoded = r.scalar('I')
                    frames.append(dict(rect=rect, rect2=rect2, offset=offset, length=length,
                                       key=key, depth=depth, stride=stride, decoded=decoded, dpi=dpi,
                                       prefix=prefix, reserved=reserved, flags1=flags1, platform=platform,
                                       flags2=flags2, plane_word=plane_word, platform_data=platform_data))
                info['codec_data'] = (r.pos, codec_size)
                r.advance(codec_size)
                if enc & 0x20000000:
                    tag, block_size, count = r.fields('III')
                    if tag != 1:
                        raise FormatError('invalid mToon range table')
                    info['range_table_size'] = block_size
                    ranges = info['ranges'] = []
                    for i in range(count):
                        a, b, n, unused = r.fields('IIBB')
                        ranges.append((a, b, r.string(n), unused))
            elif typ == 0x1e and rev == 0:
                info['platform_data'] = r.take(20 if mac else 14).hex()
                if mac:
                    info['clut_header'] = r.fields('IHH')
                info['offset'] = r.pos
                info['length'] = 2048 if mac else 1024
                r.advance(info['length'])
            elif typ in (0x10, 0x24) and (rev == 0 or (typ == 0x10 and mac and rev == 1)):
                n = r.scalar('H')
                if typ == 0x24:
                    info['platform_data'] = r.take(64).hex()
                    length = 0
                else:
                    info['platform_data'] = r.take(66 if mac else 32).hex()
                    length = r.scalar('I')
                    info['movie_private'] = r.take(12).hex()
                    info['moov'] = r.scalar('I')
                    if mac:
                        info['platform_suffix'] = r.take(4 * rev).hex()
                        tail = 0
                    else:
                        tail = r.scalar('I')
                        info['platform_suffix'] = r.take(8).hex()
                info['external'] = r.string(n)
                info['offset'], info['length'] = r.pos, length
                if length > r.end-r.pos:
                    info['truncated_inline'] = True
                    r.pos = r.end
                    o.end = r.end
                    return o
                r.advance(length)
                if typ == 0x10:
                    info['tail'] = (r.pos, tail)
                    if tail > r.end-r.pos:
                        info['truncated_trailer'] = True
                        r.pos = r.end
                    else:
                        r.advance(tail)
            elif typ == 0x1f and (rev == 3 or (rev == 2 and not mac)):
                info['platform_data'] = r.take(44 if mac else 10).hex()
                info['rect'] = r.rect()
                info['dpi_x'], info['dpi_y'], info['plane_word'] = r.fields('IIH')
                info['stride'] = int.from_bytes(r.take(2), 'big')
                info['plane_aux'] = r.scalar('I')
                bitmap_size = info['bitmap_bytes'] = r.scalar('I')
                info['text_private'] = r.take(20).hex()
                string_len = info['string_bytes'] = r.scalar('I')
                info['text_aux'] = r.take(8).hex()
                align = r.scalar('H')
                bitmap = r.scalar('H') if rev >= 3 else 0
                info['bitmap'] = bool(bitmap & 1)
                info['alignment'] = align
                info['representation'] = bitmap
                info['offset'] = r.pos
                info['length'] = bitmap_size if bitmap & 1 else string_len
                if info['length'] > r.end-r.pos:
                    info['truncated_inline'] = True
                    r.pos = r.end
                else:
                    r.advance(info['length'])
                if mac and not bitmap & 1 and not info.get('truncated_inline'):
                    info['spans'] = [r.fields('HHI HBBH3H') for _ in range(r.scalar('H'))]
            else:
                raise FormatError(f'unsupported asset 0x{typ:x} revision {rev}')
        elif typ == 0xffffffff and rev in (1001, 2001):
            info['plugin'] = r.string(16)
            info['guid'] = r.scalar('I')
            info['private_header'] = r.take(6).hex()
            info['plugin_revision'] = r.scalar('H')
            info['editor_id'] = r.scalar('I')
            info['editor_point'] = r.fields('hh')
            n = r.scalar('H')
            if rev == 2001:
                info['extra'] = r.scalar('I')
            info['name'] = r.string(n)
            info['offset'] = r.pos
            old = not mac and self.old_plugin_sizes
            info['length'] = size - (56 if rev == 2001 else 52) - n*(256 if old else 1)
            if rev == 2001 and info['plugin'] in ('DlgMgrClient', 'DlgMgrServer', 'AVICtrl'):
                info['length'] += 2
            r.advance(info['length'])
            if rev == 1001 and info['plugin_revision'] == 0 and info['plugin'] in CONTROL_LAYOUTS:
                body = Reader(r.data, r.order, info['offset'], r.pos)
                try:
                    values = [typed(body, tag) for tag in CONTROL_LAYOUTS[info['plugin']]]
                except FormatError:
                    pass  # An unrecognized payload remains available as native extension data.
                else:
                    if body.pos == body.end:
                        info['control_values'] = values
        elif typ in KINDS:
            r.advance(size-14)
            if typ == 0x6 and rev in (2, 3):
                info['asset_id'], info['rate_x100000'] = Reader(r.data, r.order, start+52, r.pos).fields('II')
            elif typ == 0x4c4 and size >= 54:
                info['palette_id'] = Reader(r.data, r.order, r.pos-4, r.pos).scalar('I')
        else:
            raise FormatError(f'unrecognized record type 0x{typ:x}, revision {rev}')
        o.end = r.pos
        return o


@dataclass
class Run:
    stream: Stream
    order: str
    start: int
    length: int
    records: list
    error: str = ''


def walk(project, stream, data, order, offset, length, old):
    r = Reader(data, order, offset, offset+length)
    run = Run(stream, order, offset, length, [])
    project.old_plugin_sizes = old
    try:
        while r.pos < r.end:
            start = r.pos
            try:
                run.records.append(project.read_record(r))
            except FormatError as exc:
                raise FormatError(f'at 0x{start:x}: {exc}') from exc
        if r.pos != offset+length or offset+length > len(data):
            raise FormatError('stream extends beyond end of segment')
    except FormatError as exc:
        run.error = str(exc)
    return run


def scan(project, segments):
    choices = []
    verified = set()
    missing = Counter()
    for stream in project.streams:
        if stream.segment not in segments:
            if any(n for _, _, n in stream.locations):
                missing[stream.segment] += 1
            continue
        data = segments[stream.segment]
        visited = set()
        for order, off, n in stream.locations:
            if not n or (off, n) in visited:
                continue
            visited.add((off, n))
            if project.type == 8 and stream.name.lower() == 'assetstream':
                order = '<'
            first = walk(project, stream, data, order, off, n, False)
            if not project.version and order == '<' and (first.error or
                    any(o.kind == 0xffffffff and o.info['name'] for o in first.records)):
                second = walk(project, stream, data, order, off, n, True)
                if bool(first.error) != bool(second.error):
                    verified.add(bool(first.error))
                choices.append((first, second))
            else:
                choices.append((first,))
    runs = []
    for choice in choices:
        run = choice[0]
        if len(choice) == 2:
            other = choice[1]
            if run.error and not other.error:
                run = other
            elif bool(run.error) == bool(other.error):
                if len(verified) == 1:
                    run = choice[int(next(iter(verified)))]
                else:
                    common = 0
                    for a, b in zip(run.records, other.records):
                        if a.end != b.end:
                            break
                        common += 1
                    if common < max(len(run.records), len(other.records)):
                        run.records = run.records[:common]
                        run.error = 'ambiguous legacy plug-in extent'
        if run.error:
            project.issues.append(f'stream {run.stream.index}: {run.error}')
            # Only seek to catalogued positions. Verify type, identity and bounds.
            known = {o.pos for o in run.records}
            for aid, entry in project.names.items():
                p = entry['pos']
                if (entry['stream'] & 0xfffffff != run.stream.index or entry['flags'] & 1 or
                        p in known or not run.start <= p < run.start+run.length):
                    continue
                r = Reader(segments[run.stream.segment], run.order, p, run.start+run.length)
                try:
                    if r.scalar('I') not in ASSETS:
                        continue
                    r.pos = p
                    o = project.read_record(r)
                except FormatError:
                    continue
                if o.asset == aid:
                    run.records.append(o)
                    known.add(p)
        runs.append(run)
    return runs, missing


def png_chunk(kind, payload):
    return (struct.pack('>I', len(payload)) + kind + payload +
            struct.pack('>I', zlib.crc32(payload, zlib.crc32(kind))))


def png_head(w, h, depth, palette):
    if w < 1 or h < 1:
        raise FormatError('empty image rectangle')
    typ = 3 if palette else 2
    head = b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, depth, typ, 0, 0, 0))
    return head + (png_chunk(b'PLTE', palette) if palette else b'')


def pack_rows(raw, stride):
    return zlib.compress(b''.join(b'\0'+raw[p:p+stride] for p in range(0, len(raw), stride)), 4)


def default_palette(v2):
    levels = range(255, -1, -51)
    colors = [bytes((r, g, b) if v2 else (b, g, r)) for r in levels for g in levels for b in levels][:-1]
    for channel in range(4):
        for i in range(1, 15):
            if i % 3:
                colors.append(bytes((255-i*17 if channel in (j, 3) else 0) for j in range(3)))
    colors.append(bytes(3))
    if v2:
        colors[0], colors[-1] = bytes(3), bytes([255])*3
    return b''.join(colors)


def palette_rgb(data, order):
    if order == '>':
        return b''.join(bytes((r>>8, g>>8, b>>8)) for _, r, g, b in struct.iter_unpack('>4H', data))
    return b''.join(data[i:i+3] for i in range(0, len(data), 4))


@lru_cache(maxsize=1)
def rgb555():
    expand = [(x << 3) | (x >> 2) for x in range(32)]
    colors = [bytes((expand[(v>>10)&31], expand[(v>>5)&31], expand[v&31])) for v in range(32768)]
    return colors + colors


def words(raw, order):
    a = array('H')
    a.frombytes(raw)
    if (order == '<') != (sys.byteorder == 'little'):
        a.byteswap()
    return a


def pixels(raw, w, h, depth, stride, order):
    row_len = (w*depth+7)//8
    if w <= 0 or h <= 0 or stride < row_len or len(raw) != stride*h:
        raise FormatError('pixel extent disagrees with rectangle and row stride')
    rows = range(h-1, -1, -1) if order == '<' else range(h)
    packed = b''.join(raw[y*stride:y*stride+row_len] for y in rows)
    if depth in (1, 2, 4, 8):
        return packed, row_len
    if depth == 16:
        return b''.join(map(rgb555().__getitem__, words(packed, order))), w*3
    if depth == 32:
        rgb = bytearray(w*h*3)
        channels = (2, 1, 0) if order == '<' else (1, 2, 3)
        for dst, src in enumerate(channels):
            rgb[dst::3] = packed[src::4]
        return bytes(rgb), w*3
    raise FormatError(f'unsupported pixel depth {depth}')


def image_file(i, raw, order, palette, text_mask=False):
    l, t, r, b = i['rect']
    w, h = r-l, b-t
    depth = 1 if text_mask else i['depth']
    stride = i['stride'] if text_mask or order == '<' else ((w*depth+31)//32)*4
    size = stride*h
    if depth <= 8 and not text_mask and order == '<' and i['plane_size'] == size and len(raw) == size+1024:
        table = raw[size:]
        palette = b''.join(table[n:n+3][::-1] for n in range(0, 1024, 4))
        raw = raw[:size]
    if depth == 1:
        palette = b'\xff\xff\xff\x00\x00\x00'
    packed, pitch = pixels(raw, w, h, depth, stride, order)
    head = png_head(w, h, min(depth, 8), palette[:3*(1<<depth)] if depth <= 8 else None)
    return head + png_chunk(b'IDAT', pack_rows(packed, pitch)) + png_chunk(b'IEND', b'')


def decode_rle(raw, depth, order, prev, full_size):
    if len(raw) < 20:
        raise FormatError('truncated mToon RLE header')
    tag, version, w, h, size = struct.unpack_from('>5I', raw)
    if (version, depth) not in ((0x01000001, 8), (0x01000002, 16)) or tag not in (0x524c4520, 1):
        raise FormatError('unsupported mToon RLE header')
    if size not in (len(raw), len(raw)-20):
        raise FormatError('RLE length disagrees with frame descriptor')
    unit = depth//8
    if not w or not h or w > full_size[0] or h > full_size[1] or (len(raw)-20) % unit:
        raise FormatError('invalid mToon RLE dimensions or coefficient extent')
    if tag == 1 and (prev is None or prev[1:] != (w, h)):
        raise FormatError('delta frame has no matching reference surface')
    canvas = bytearray(prev[0]) if tag == 1 else bytearray(w*h*unit)
    data = raw[20:]
    codes = data if unit == 1 else words(data, order)
    mask = 1 << (depth-1)
    p = x = y = 0
    while p < len(codes) and y < h:
        c = codes[p]
        p += 1
        k = (y*w+x)*unit
        if c == 0:
            if p >= len(codes):
                raise FormatError('missing RLE skip distance')
            count = codes[p]
            p += 1
            if count & mask:
                y += count-mask
                x = 0
                continue
        elif c & mask:
            count = c-mask
            if p+count > len(codes) or x+count > w:
                raise FormatError('mToon literal exceeds frame')
            canvas[k:k+count*unit] = data[p*unit:(p+count)*unit]
            p += count
        else:
            count = c
            if p >= len(codes) or x+c > w:
                raise FormatError('mToon run exceeds frame')
            canvas[k:k+c*unit] = data[p*unit:(p+1)*unit]*c
            p += 1
            # A full-length repeat can be flushed a second time with count zero.
            if c == mask-1 and p+2 <= len(codes) and codes[p] == 0 and codes[p+1] == codes[p-1]:
                p += 2
        x += count
        if x > w:
            raise FormatError('mToon skip exceeds row')
        if x == w:
            x = 0
            y += 1
    # A literal count of zero consumes one coefficient and emits no pixels.
    while p < len(codes) and codes[p] == mask:
        p += 1
    if (p != len(codes) or y != h) and (data or size):
        raise FormatError('mToon pixel and coefficient extents disagree')
    return canvas, w, h


def animation(i, raw, order, palette, rate):
    l, t, r, b = i['rect']
    w, h = r-l, b-t
    depth = i['depth']
    if w*h > 32_000_000 or min(w, h) <= 0 or depth not in (8, 16, 32):
        raise FormatError('unsupported mToon canvas')
    if i['codec'] not in (0, 0x2e524c45):
        raise FormatError(f'unsupported mToon codec {i["codec"]:#x}')
    step = 1 if depth == 8 else 3
    frames = i['frames']
    if not frames:
        raise FormatError('mToon has no frames')
    out = bytearray(png_head(w, h, 8, palette if depth == 8 else None))
    multi = len(frames) > 1
    if multi:
        out += png_chunk(b'acTL', struct.pack('>II', len(frames), 0))
    delay = Fraction(100000, rate) if rate else Fraction(1, 15)
    delay = delay.limit_denominator(min(65535, max(1, int(65535 / delay))))
    seq = 0
    prev = None
    last_canvas = None
    for n, f in enumerate(frames):
        x, y, right, bottom = f['rect']
        fw, fh = right-x, bottom-y
        off, length = f['offset'], f['length']
        if off+length > len(raw):
            raise FormatError(f'missing mToon frame {n+1}')
        part = raw[off:off+length]
        canvas = bytearray(w*h*step)
        if length:
            if i['codec']:
                prev = decode_rle(part, depth, order, prev, (w, h))
                part, fw, fh = prev
                pitch = fw*(depth//8)
                if (fw, fh) == (w, h):
                    x, y = l, t
            else:
                pitch = f['stride']
            if min(x-l, y-t, fw, fh) < 0 or x+fw>r or y+fh>b:
                raise FormatError('mToon frame extends outside canvas')
            frame, row = pixels(part, fw, fh, depth, pitch, order)
            for j in range(fh):
                pos = ((y-t+j)*w+x-l)*step
                canvas[pos:pos+row] = frame[j*row:(j+1)*row]
        elif i['encoding_flags'] & 0x80 and last_canvas is not None:
            canvas = last_canvas
        last_canvas = canvas
        if multi:
            out += png_chunk(b'fcTL', struct.pack('>IIIIIHHBB', seq, w, h, 0, 0,
                             min(delay.numerator, 65535), delay.denominator, 0, 0))
            seq += 1
        packed = pack_rows(canvas, w*step)
        if n == 0:
            out += png_chunk(b'IDAT', packed)
        else:
            out += png_chunk(b'fdAT', struct.pack('>I', seq)+packed)
            seq += 1
    return bytes(out) + png_chunk(b'IEND', b'')


def wave_file(i, raw, order):
    rate, bits, channels = (i[k] for k in ('rate', 'bits', 'channels'))
    if i['encoding'] or bits not in (8, 16, 24, 32) or not channels or not rate:
        raise FormatError('unsupported sound encoding or sample format')
    align = channels*(bits//8)
    if order == '>' and bits > 8:
        width = bits//8
        raw = b''.join(raw[p:p+width][::-1] for p in range(0, len(raw), width))
    def chunk(name, data):
        return name+struct.pack('<I', len(data))+data+bytes(len(data)%2)
    body = b'WAVE'+chunk(b'fmt ', struct.pack('<HHIIHH', 1, channels, rate, rate*align, align, bits))
    if i['cues']:
        # RIFF offsets count sample frames. Archive cue positions count frames.
        entries = b''.join(struct.pack('<II4sIII', n, pos, b'data', 0, 0, pos)
                           for n, (_, _, pos, _) in enumerate(i['cues'], 1))
        body += chunk(b'cue ', struct.pack('<I', len(i['cues']))+entries)
    body += chunk(b'data', raw)
    return b'RIFF'+struct.pack('<I', len(body))+body


def movie_file(raw, offset, moov):
    out = bytearray(raw)
    p = moov-offset
    if p < 0 or p+8 > len(raw) or raw[p+4:p+8] != b'moov':
        raise FormatError('missing declared QuickTime moov atom')
    def atoms(p, end, level):
        while p < end:
            if p+8 > end:
                raise FormatError('truncated QuickTime atom header')
            size, tag = struct.unpack_from('>I4s', raw, p)
            head = 8
            if size == 1:
                if p+16 > end:
                    raise FormatError('truncated extended QuickTime atom')
                size, = struct.unpack_from('>Q', raw, p+8)
                head = 16
            if size == 0:
                size = end-p
            if size < head or p+size > end:
                raise FormatError(f'invalid QuickTime {tag!r} size')
            q = p+head
            if level < 5 and tag == (b'moov', b'trak', b'mdia', b'minf', b'stbl')[level]:
                atoms(q, p+size, level+1)
            elif level == 5 and tag in (b'stco', b'co64'):
                fmt, width = ('>I', 4) if tag == b'stco' else ('>Q', 8)
                if q+8 > p+size:
                    raise FormatError('truncated QuickTime chunk table')
                count, = struct.unpack_from('>I', raw, q+4)
                q += 8
                if q+count*width > p+size:
                    raise FormatError('invalid QuickTime chunk count')
                for j in range(q, q+count*width, width):
                    value, = struct.unpack_from(fmt, raw, j)
                    if not offset <= value < offset+len(raw):
                        raise FormatError('QuickTime chunk offset outside movie')
                    struct.pack_into(fmt, out, j, value-offset)
            p += size
    atoms(0, len(raw), 0)
    return bytes(out)


def safe_name(name):
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', '_', name).strip(' .')
    return name.encode('utf-8')[:110].decode('utf-8', 'ignore').rstrip(' .')


class Output:
    def __init__(self, directory):
        self.directory = Path(directory)

    @staticmethod
    def publish(tmp, dest):
        try:
            os.link(tmp, dest)
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM, errno.EACCES):
                raise
            # Filesystems without hard links can reserve a name exclusively before rename.
            with dest.open('xb'):
                pass
            try:
                os.replace(tmp, dest)
            except OSError:
                dest.unlink()
                raise

    def write(self, stem, ext, data):
        if not self.directory.is_dir():
            missing = []
            ancestor = self.directory
            while not ancestor.exists():
                missing.append(ancestor)
                ancestor = ancestor.parent
            for path in reversed(missing):
                try:
                    path.mkdir(mode=0o775)
                except FileExistsError:
                    if not path.is_dir():
                        raise
                else:
                    path.chmod(path.stat().st_mode | 0o750)
        base = safe_name(stem) or 'resource'
        fd, path = tempfile.mkstemp(dir=self.directory, prefix='.extract-')
        tmp = Path(path)
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            tmp.chmod(0o664)
            suffix = 1
            while True:
                name = base + ('' if suffix == 1 else f'~{suffix}') + ext
                dest = self.directory / name
                try:
                    self.publish(tmp, dest)
                    return name
                except FileExistsError:
                    # Never replace a pre-existing file. Reuse byte-identical resources.
                    if not dest.is_symlink() and dest.is_file() and dest.stat().st_size == len(data):
                        with dest.open('rb') as check:
                            if check.read() == data:
                                return name
                    suffix += 1
        finally:
            tmp.unlink(missing_ok=True)


def gaps(start, end, extents):
    p = start
    for a, b in sorted(extents):
        a, b = max(start, a), min(end, b)
        if a >= b:
            continue
        if a > p:
            yield p, a
        p = max(p, b)
    if p < end:
        yield p, end


def digest(data):
    return hashlib.sha256(data).hexdigest()


def slice_bytes(data, start, size):
    if start < 0 or size < 0 or start+size > len(data):
        raise FormatError(f'payload [0x{start:x}, 0x{start+size:x}) outside segment')
    return data[start:start+size]


def tagged(r):
    """MOM persistence values have a 16-bit tag and a type-dependent body."""
    tag = r.scalar('H')
    result = dict(tag=tag)
    fmt = {1:'i', 9:'3i', 10:'point', 11:'2i', 15:'real', 20:'H', 23:'event',
           0x64:'II', 0x6c:'color'}.get(tag)
    if fmt:
        read_layout(r, 'value:'+fmt, result)
    elif tag == 0x66:
        capacity, n = r.fields('II')
        result.update(capacity=capacity, value=r.string(n))
    elif tag == 0x73:
        guid, n = r.fields('II')
        at = r.pos
        result.update(guid=guid, value=r.string(n), data_range=(at, n))
    elif tag not in (0, 0x6e):
        raise FormatError(f'unknown persistence value {tag:#x}')
    return result


def typed(r, expected):
    at = r.pos
    obj = tagged(r)
    if obj['tag'] != expected:
        raise FormatError(f'expected persistence type {expected:#x} at 0x{at:x}')
    return obj['value']


def counted(r):
    n = typed(r, 1)
    if n < 0:
        raise FormatError('negative persistence array length')
    return n


def plugin_fields(o, data, order):
    i = dict(o.info)
    k = i['plugin']
    r = Reader(data, '>' if k == 'DlgMgrClient' else order, i['offset'], o.end)
    if r.pos == r.end or 'control_values' in i:
        return i
    if o.revision == 2001 and k != 'openApp':
        i['private_revision'] = r.scalar('H')
    if k in ('AlphaMatic', 'hlPainter'):
        i['pictures'] = plug_graphics(o, data, order, i)
        return i
    if k == 'DlgMgrClient' and i.get('private_revision') == 5:
        i['events'] = [typed(r, 23) for _ in range(3)]
        i['destination'] = typed(r, 0x64)
        i['options'] = typed(r, 1)
        tracks = i['tracks'] = []
        for _ in range(counted(r)):
            fields = [typed(r, 1) for _ in range(30)]
            track = dict(settings=fields)
            if fields[29]:
                track['sound_fields'] = [typed(r, 1), typed(r, 1)]
                track['sound_name'] = r.string(counted(r))
            track['frames'] = [typed(r, 1) for _ in range(counted(r))]
            track['phonemes'] = [(typed(r, 1), r.string(counted(r))) for _ in range(counted(r))]
            tracks.append(track)
        i['end_values'] = [tagged(r) for _ in range(5)]
    elif k == 'PointMotion' and i.get('private_revision') == 1:
        i['motion'] = [tagged(r) for _ in range(8)]
        i['message_flag'] = r.scalar('H')
        i['message'] = [tagged(r) for _ in range(4)]
    elif k == 'MIDIModf':
        i['execute'], i['terminate'] = typed(r, 23), typed(r, 23)
        i['embedded'] = r.scalar('B')
        if i['embedded']:
            if r.scalar('B'):
                n = int.from_bytes(r.take(4), 'big')
                i['midi'] = [r.advance(n), n]
            i['loop'], i['override_tempo'], i['volume'] = r.fields('3B')
            i['tempo_fades'] = [tagged(r) for _ in range(3)]
        else:
            i['channel'], i['note'], i['velocity'], i['program'] = r.fields('4B')
            i['duration'] = tagged(r)
    elif k == 'ListMod':
        i['contents'] = tagged(r)
        persistent = i['plugin_revision'] == 1
        if i['plugin_revision'] in (3, 5):
            persistent = typed(r, 20) != 0
        if persistent:
            n = counted(r)
            at = r.pos
            try:
                i['values'] = [tagged(r) for _ in range(n)]
            except FormatError:
                if i['plugin_revision'] != 3 or i['contents'].get('value') != (6, 0) or r.end-at != 36*n:
                    raise
                r.pos = at
                i['legacy_object_descriptors'] = [r.fields('9I') for _ in range(n)]
    elif k == 'MediaCue':
        i['enable'], i['disable'], i['send'] = (typed(r, 23) for _ in range(3))
        i['message_flags'] = typed(r, 1)
        i['recipient_type'], i['recipient'], i['recipient_group'] = r.fields('HII')
        i['with'], i['at'], i['timing'] = (tagged(r) for _ in range(3))
    elif k in TAGGED_PLUGINS:
        values = i['values'] = []
        while r.pos < r.end:
            values.append(tagged(r))
    if r.pos != r.end:
        i['private_remainder'] = [r.pos, r.end-r.pos]
    return i


def plug_graphics(o, data, order, fields=None):
    i = o.info
    r = Reader(data, order, i['offset'], i['offset']+i['length'])
    if not i['length']:
        return []
    pictures = []
    if o.revision == 2001 and i['plugin'] == 'AlphaMatic' and i['plugin_revision'] == 1:
        rev = r.scalar('H')
        if rev != 1:
            raise FormatError(f'AlphaMatic private revision {rev}')
        events = [typed(r, 23), typed(r, 23)]
        strength = typed(r, 1)
        depth = typed(r, 1)
        count = typed(r, 1)
        if depth != 16 or count < 0:
            raise FormatError('unsupported AlphaMatic sprite layout')
        for n in range(count):
            w, h = typed(r, 10)
            if min(w, h) <= 0:
                raise FormatError('invalid AlphaMatic dimensions')
            size = w*h*4
            at = r.advance(size)
            name = i['name'] or 'AlphaMatic'
            stem = f'sprite-{i["guid"]:08x}-{n+1:03d} - {name}'
            pictures.append((stem, name, 'alpha sprite', at, size, w, h))
        tail = [typed(r, 0x6c), typed(r, 0xf), typed(r, 1)]
        if fields is not None:
            fields.update(events=events, strength=strength, depth=depth, settings=tail)
    elif o.revision == 2001 and i['plugin'] == 'hlPainter' and i['plugin_revision'] == 2:
        if r.scalar('H') != 2:
            raise FormatError('unsupported Painter private revision')
        settings = [typed(r, t) for t in (23, 23, 0x64, 1, 1, 20, 0x6c, 20, 0x6c, 20)]
        raw_settings = r.take(4)
        if fields is not None:
            fields.update(settings=settings, raw_settings=raw_settings.hex(), hotspots=[])
        for _ in range(counted(r)):
            brush_id, hot_x, hot_y = r.fields('Hhh')
            at = r.advance(32)
            name = r.string(32)
            if fields is not None:
                fields['hotspots'].append((brush_id, hot_x, hot_y))
            stem = f'brush-{brush_id:05d} - {name}'
            pictures.append((stem, name, 'brush', at, 32, 16, 16))
    else:
        raise FormatError(f'unsupported {i["plugin"]} revision {i["plugin_revision"]}')
    if r.pos != r.end:
        raise FormatError(f'{i["plugin"]} private size mismatch')
    return pictures


def export_plug_images(o, data, run, output, by_file, seen):
    for stem, name, kind, at, size, w, h in plug_graphics(o, data, run.order):
        raw = data[at:at+size]
        key = (stem, kind, digest(raw), w, h)
        if key not in seen:
            if kind == 'brush':
                rows = words(raw, run.order)
                bits = struct.pack('>16H', *rows)
                packed = pack_rows(bits, 2)
                head = png_head(16, 16, 1, b'\xff\xff\xff\0\0\0')
            else:
                rgb = rgb555()
                rgba = bytearray(w*h*4)
                rgba[3::4] = raw[1::4]
                color = bytearray(w*h*2)
                color[0::2], color[1::2] = raw[2::4], raw[3::4]
                triples = b''.join(map(rgb.__getitem__, words(color, '>')))
                for channel in range(3):
                    rgba[channel::4] = triples[channel::3]
                packed = pack_rows(rgba, w*4)
                head = b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
            result = head + png_chunk(b'IDAT', packed) + png_chunk(b'IEND', b'')
            fn = seen[key] = output.write(stem, '.png', result)
            by_file.setdefault(fn, dict(file=fn, asset=None, name=name, kind=kind, size=len(result),
                                       width=w, height=h, sources=[], sha256=digest(result)))
        by_file[seen[key]]['sources'].append(dict(segment=run.stream.segment, stream=run.stream.index,
                                                  record=o.pos, offset=at, length=size))


def read_media(project, segments, runs, output, report):
    palettes = {}
    active = defaultdict(set)
    rates = defaultdict(set)
    pool_ranges = defaultdict(list)
    damaged_streams = defaultdict(list)
    for run in runs:
        data = segments[run.stream.segment]
        if run.error:
            damaged_streams[run.stream.segment].append((run.start, run.start+run.length))
        for o in run.records:
            i = o.info
            if o.kind == 0xffff:
                pool_ranges[run.stream.segment].append((o.pos+14, o.end))
            elif o.kind == 0x1e:
                block = data[i['offset']:i['offset']+i['length']]
                palettes[(run.order, o.asset)] = palette_rgb(block, run.order)
            elif 'palette_id' in i:
                active[(run.order, run.stream.index)].add(i['palette_id'])
            elif 'rate_x100000' in i and i['rate_x100000']:
                rates[(run.order, i['asset_id'])].add(i['rate_x100000'])
    built_in = default_palette(bool(project.version))
    seen = {}
    by_file = {}
    defined = set()
    for run in runs:
        seg, sid, order = run.stream.segment, run.stream.index, run.order
        data = segments[seg]
        choices = active[order, sid]
        palette_id = next(iter(choices)) if len(choices) == 1 else None
        palette = palettes.get((order, palette_id), built_in)
        pools = pool_ranges[seg]
        for o in run.records:
            i = o.info
            name = project.names.get(o.asset, {}).get('name', '')
            stem = f'{o.asset:05d}' + (' - '+name if name else '')
            kind = KINDS[o.kind]
            if o.kind in ASSETS:
                defined.add(o.asset)
            if o.kind == 0xffffffff and i['plugin'] in ('AlphaMatic', 'hlPainter'):
                try:
                    export_plug_images(o, data, run, output, by_file, seen)
                except FormatError as exc:
                    project.issues.append(f'{i["plugin"]} at 0x{o.pos:x}: {exc}')
                else:
                    continue
                kind = 'extension data'
            elif (o.kind == 0xffffffff and i['plugin'] not in KNOWN_PLUGINS and i['length']
                  and 'control_values' not in i):
                kind = 'extension data'
                project.issues.append(f'undecoded extension {i["plugin"]} at 0x{o.pos:x}: retained native bytes')
            if kind == 'extension data':
                start, n, name = i['offset'], i['length'], i['name'] or i['plugin']
                stem = f'extension-{i["guid"]:08x} - {name}'
            elif o.kind == 0xffffffff and i['plugin'] == 'MIDIModf':
                h = i['offset'] + (2 if o.revision == 2001 else 0)
                end = i['offset']+i['length']
                if h+22 > end or not data[h+20] or not data[h+21]:
                    continue
                kind, name = 'MIDI', i['name']
                stem = f'midi-{i["guid"]:08x}' + (' - '+name if name else '')
                if h+26 > end:
                    project.issues.append(f'stream {sid}: truncated MIDI length')
                    continue
                n = int.from_bytes(data[h+22:h+26], 'big')
                if h+26+n > end:
                    project.issues.append(f'stream {sid}: MIDI exceeds plug-in data')
                    continue
                start = h+26
            elif o.kind in ASSETS:
                start, n = i['offset'], i['length']
                if o.kind in (0x10, 0x24) and not n:
                    report['references'].append(dict(stream=sid, asset=o.asset, name=name,
                                                     path=i['external'], kind=kind))
                    continue
            else:
                if o.kind == 0xffffffff and i['plugin'] == 'AVICtrl':
                    try:
                        a = Reader(data, order, i['offset'], i['offset']+i['length'])
                        a.advance(22)
                        if a.scalar('H') == 0x66:
                            _, nref = a.fields('II')
                            report['references'].append(dict(stream=sid, asset=None, name=i['name'],
                                                             path=a.string(nref), kind='AVI control'))
                    except FormatError as exc:
                        project.issues.append(f'AVI control at 0x{o.pos:x}: {exc}')
                continue
            source = dict(segment=seg, stream=sid, record=o.pos, offset=start, length=n)
            if i.get('truncated_trailer'):
                project.issues.append(f'{kind} at 0x{o.pos:x}: truncated movie trailer')
            pooled = o.kind in (0xe, 0xf, 0x11)
            if pooled and n and pools:
                if not any(a <= start and start+n <= b for a, b in pools) and not any(
                        a <= start and start+n <= b for a, b in damaged_streams[seg]):
                    project.issues.append(f'{kind} at 0x{o.pos:x}: payload outside indexed asset pools')
                    continue
            try:
                if i.get('truncated_inline'):
                    raise FormatError('truncated inline payload')
                raw = slice_bytes(data, start, n)
            except FormatError as exc:
                project.issues.append(f'{kind} at 0x{o.pos:x}: {exc}')
                available_end = len(data) if pooled else min(len(data), run.start+run.length)
                if 0 <= start < available_end:
                    raw = data[start:min(start+n, available_end)]
                    source.update(length=len(raw), declared_length=n)
                    ext = '.partial'
                    if o.kind == 0x11 and i['channels'] and i['bits'] in (8, 16, 24, 32):
                        align = i['channels']*(i['bits']//8)
                        if len(raw) >= align and not i['encoding'] and i['rate']:
                            count = len(raw)//align*align
                            raw = wave_file(dict(i, cues=[c for c in i['cues'] if c[2]<count//align]), raw[:count], order)
                            ext = '.partial.wav'
                    elif o.kind == 0xf:
                        frames = []
                        for fr in i['frames']:
                            if fr['offset']+fr['length'] > len(raw):
                                break
                            frames.append(fr)
                        if frames:
                            try:
                                speeds = rates[order, o.asset]
                                rate = next(iter(speeds)) if len(speeds) == 1 else 0
                                raw = animation(dict(i, frames=frames), raw, order, palette, rate)
                                ext = '.partial.png'
                            except FormatError:
                                pass
                    elif o.kind == 0x1f and not i['bitmap']:
                        ext = '.partial.txt'
                    fn = output.write(stem, ext, raw)
                    by_file[fn] = dict(file=fn, size=len(raw), name=name, kind=kind,
                                       asset=o.asset, sources=[source], partial=True, sha256=digest(raw))
                continue
            details = {}
            key = (stem, kind, digest(raw), order)
            if o.kind in (0xe, 0x1f):
                key += (tuple(i['rect']), i.get('stride'), i.get('bitmap'), i.get('depth'),
                        palette if i.get('depth') in (2, 4, 8) else None)
            elif o.kind == 0x11:
                key += (i['rate'], i['bits'], i['channels'], i['encoding'], tuple(i['cues']))
            elif o.kind == 0xf:
                key += (tuple(i['rect']), i['depth'], i['codec'], i['encoding_flags'],
                        tuple((f['rect'], f['offset'], f['length'], f['stride']) for f in i['frames']),
                        palette if i['depth'] == 8 else None)
            elif o.kind == 0x10:
                key += (start, i['moov'])
            if key in seen:
                by_file[seen[key]]['sources'].append(source)
                continue
            try:
                if kind == 'MIDI':
                    result, ext = raw, '.mid'
                elif kind == 'extension data':
                    result, ext = raw, '.bin'
                    details['native'] = True
                elif o.kind == 0xe or (o.kind == 0x1f and i['bitmap']):
                    result = image_file(i, raw, order, palette, o.kind == 0x1f)
                    ext = '.png'
                    l, t, r, b = i['rect']
                    details.update(width=r-l, height=b-t, depth=i.get('depth', 1))
                elif o.kind == 0xf:
                    rate_set = rates[order, o.asset]
                    rate = next(iter(rate_set)) if len(rate_set) == 1 else 0
                    result, ext = animation(i, raw, order, palette, rate), '.png'
                    l, t, r, b = i['rect']
                    details.update(width=r-l, height=b-t, frames=len(i['frames']), depth=i['depth'],
                                   rate=rate/100000 if rate else 15)
                elif o.kind == 0x1f:
                    result, ext = raw, '.txt'
                elif o.kind == 0x1e:
                    pal = palette_rgb(raw, order)
                    result = (png_head(16, 16, 8, pal) + png_chunk(b'IDAT', pack_rows(bytes(range(256)), 16))
                              + png_chunk(b'IEND', b''))
                    ext = '.png'
                elif o.kind == 0x11:
                    result, ext = wave_file(i, raw, order), '.wav'
                    details.update(rate=i['rate'], channels=i['channels'], bits=i['bits'])
                else:
                    result, ext = movie_file(raw, start, i['moov']), '.mov'
            except FormatError as exc:
                project.issues.append(f'{kind} {o.asset} at 0x{o.pos:x}: {exc}, retained native bytes')
                result, ext = raw, '.bin'
                details['native'] = True
                # An unsupported codec also needs its frame table and codec description.
                if o.kind == 0xf:
                    result = data[o.pos:o.end] + raw
                    ext = '.mtoon'
            fn = output.write(stem, ext, result)
            if fn not in by_file:
                by_file[fn] = dict(file=fn, asset=o.asset or None, name=name, kind=kind,
                                   size=len(result), sha256=digest(result), sources=[], **details)
            by_file[fn]['sources'].append(source)
            seen[key] = fn
    report['files'] = list(by_file.values())
    report['catalog_only'] = [dict(asset=n, **v) for n, v in project.names.items()
                              if not v['flags'] & 1 and n not in defined]


# Layouts after the typical modifier header. @field gives the length of a string.
MESSAGE = 'reserved:H destination:I private:10s with_value:value'
STRINGS = 'source_length:B string_length:B source:@source_length string:@string_length'
MOD_LAYOUT = {
    0x136: 'scene_flags:I when:event section:I subsection:I scene:I',
    0x140: 'when:event reserved:H',
    0x1a4: 'reserved:4s when:event stop:event options:I private:4s asset_id:I trailing:4s',
    0x1fe: 'when:event stop:event motion:H direction:H steps:H delay_x4800:I private:4s',
    0x226: 'enable:event disable:event vector:value reserved:H source_length:B string_length:B source:@source_length',
    0x26c: 'enable:event disable:event transition:H direction:H reserved:H steps:H duration:I trailing:2s',
    0x276: 'enable:event disable:event reveal:H transition:H reserved:H options:H steps:H rate:H',
    0x29a: 'reserved:4s when:event section:I subsection:I scene:I',
    0x2bc: ('message_flags:I when:event send:event '+MESSAGE+' private2:8s expression_length:H '+
            STRINGS+' expression:@expression_length'),
    0x2da: 'message_flags:I when_id:I send:event '+MESSAGE+' when_info:I '+STRINGS,
    0x2df: ('reserved:4s when_id:I source_value:value target_value:value when_info:I private:B '
            'ns:B nt:B nss:B nts:B extra:B source:@ns target:@nt source_string:@nss target_string:@nts'),
    0x2e4: ('timer_flags:I when:event send:event stop:event '+MESSAGE+
            ' hours:B minutes:B seconds:B hundredths:B private2:18s '+STRINGS),
    0x2ee: 'message_flags:I enable:event disable:event send:event '+MESSAGE+' '+STRINGS,
    0x2f8: 'message_flags:H enable:event disable:event send:event '+MESSAGE+' '+STRINGS,
    0x302: 'message_flags:I reserved:H keys:H key:B private2:7s send:event '+MESSAGE+' '+STRINGS,
    0x321: 'value:B reserved:B',
    0x322: 'reserved:4s value:i',
    0x324: 'reserved:4s min:i max:i',
    0x326: 'reserved:4s value:point',
    0x327: 'reserved:4s angle:real magnitude:real',
    0x328: 'reserved:4s value:real',
    0x329: 'length:I reserved:4s value:@length',
    0x32a: ('reserved:4s mac_font:H style:B extra:B points:H foreground:color background:color '
            'alignment:H private:H apply:event remove:event family_length:H family:@family_length'),
    0x33e: 'reserved:I when:event',
    0x384: 'effect_flags:I effect:H apply:event remove:event bevel:H tone:H reserved:2s',
    0x3c0: 'when:event private:12s',
    0x4c4: 'apply:event options:I private:4s palette_id:I',
    0x4ce: 'private:4s enable:event disable:event volume:H duration:4s trailing:18s',
    0x4d8: ('private:4s save:event restore:event value:value private2:8s np:B nf:B nv:B ns:B '
            'variable:@nv string:@ns path:@np filename:@nf'),
    0x4e2: ('options:I save:event restore:event variable:value file_value:value private2:4s nv:B ns:B nf:B '
            'nfs:B nd:B private:B variable_name:@nv variable_string:@ns file_variable:@nf '
            'file_string:@nfs default_name:@nd'),
}
STRUCT_LAYOUT = {
    3: 'flags:I private:H section:H segment:I',
    0x21: 'flags:I section:H',
    7: 'flags:I layer:H section:H rect:rect rect2:rect asset_id:I stream:I private:4s',
    8: 'flags:I layer:H section:H rect:rect rect2:rect stream:I private:4s',
    6: ('flags:I layer:H animation_flags:I private:4s section:H rect:rect rect2:rect '
        'asset_id:I rate_x100000:I stream:I trailing:4s'),
    5: ('flags:I layer:H private:44s section:H extra:2s rect:rect rect2:rect asset_id:I '
        'rate:I volume:H animation_flags:I private2:8s stream:I trailing:4s'),
    0xa: 'flags:I sound_flags:I private:4s right_volume:H left_volume:H balance:h asset_id:I trailing:8s',
}
STRUCT_LAYOUT[0x25] = STRUCT_LAYOUT[5]


def platform_real(r):
    if r.order == '<':
        v = r.scalar('d')
        return v if abs(v) <= sys.float_info.max else str(v)
    # Preserve the 80-bit extended representation even outside binary64 range.
    exp, fraction = r.fields('HQ')
    return dict(sign=int(bool(exp & 0x8000)), exponent=exp & 0x7fff, significand=hex(fraction))


def value_union(r):
    tag = r.scalar('H')
    end = r.pos + 44
    val = dict(type=tag)
    fmt = {1:'i', 0x10:'point', 0x11:'2i', 0x15:'real', 0x1a:'B', 0x1c:'II', 0x1d:'II'}.get(tag)
    if fmt:
        read_layout(r, 'data:'+fmt, val)
    r.advance(end-r.pos)
    return val


def read_layout(r, layout, fields):
    for spec in layout.split():
        name, fmt = spec.split(':')
        if fmt == 'rect':
            v = r.rect()
        elif fmt == 'point':
            a, b = r.fields('hh')
            v = [a, b] if r.order == '<' else [b, a]
        elif fmt == 'event':
            v = r.fields('II')
        elif fmt == 'color':
            v = r.fields('4B' if r.order == '<' else '3H')
        elif fmt == 'real':
            v = platform_real(r)
        elif fmt == 'value':
            v = value_union(r)
        elif fmt.startswith('@'):
            v = r.string(fields[fmt[1:]])
        elif fmt.endswith('s'):
            v = r.take(int(fmt[:-1])).hex()
        else:
            v = r.fields(fmt)
            if len(v) == 1:
                v = v[0]
        fields[name] = v


def program(r):
    marker, size, count, nrefs, nattrs = r.fields('5I')
    p = r.advance(size)
    ins = Reader(r.data, r.order, p, p+size)
    code = []
    for _ in range(count):
        op, flags, n = ins.fields('HHH')
        a = ins.advance(n-6)
        operand = Reader(r.data, r.order, a, ins.pos)
        item = dict(opcode=op, flags=flags, offset=a-6, length=n)
        if op in (0xd8, 0x135, 0x192):
            item['argument'] = operand.scalar('I')
        elif op == 0x898:
            item['event'] = operand.fields('II')
        elif op == 0x7d3:
            item['branch'] = operand.fields('Iii')
        elif op == 0x193:
            length = operand.scalar('H')
            item['text'] = operand.string(length)
            if operand.end-operand.pos == 1:
                item['terminator'] = operand.scalar('B')
        elif op == 0x3ea:
            item['function_index'], item['argument_count'] = operand.fields('II')
        elif op == 0x138:
            item['operation'] = 'join call arguments'
        elif op == 0x191:
            tag = item['type'] = operand.scalar('H')
            fmt = {0x15:'real', 0x1a:'B', 0x1d:'II', 0x1f9:'I', 0x1fa:'I'}.get(tag)
            if fmt:
                read_layout(operand, 'value:'+fmt, item)
            if operand.end-a == 48:
                item['union_padding'] = [operand.pos, operand.end-operand.pos]
                operand.pos = operand.end
        if operand.pos < operand.end:
            item['operand_tail'] = [operand.pos, operand.end-operand.pos]
        code.append(item)
    refs = []
    for _ in range(nrefs):
        guid, n, extra = r.fields('IBB')
        refs.append((guid, r.string(n), extra))
    attrs = []
    for _ in range(nattrs):
        n, extra = r.fields('BB')
        attrs.append((r.string(n), extra))
    for item in code:
        if 'function_index' in item and item['function_index'] < len(attrs):
            item['function'] = attrs[item['function_index']][0]
    return dict(marker=marker, instructions=code, instruction_tail=size-(ins.pos-p), references=refs, attributes=attrs)


def object_fields(o, data, order):
    """Decode the contents of a bounded record for the optional manifest."""
    t, v = o.kind, o.revision
    if t == 0xffffffff:
        return plugin_fields(o, data, order)
    if t == 0x10 and o.info.get('tail', (0, 0))[1]:
        d = dict(o.info)
        start, n = d['tail']
        r = Reader(data, order, start, start+n)
        if r.end-r.pos >= 12:
            a, b, name_bytes = r.fields('III')
            if name_bytes == r.end-r.pos:
                d['movie_annotation'] = dict(first=a, second=b, text=r.string(name_bytes))
        return d
    if t in ASSETS or t in (13, 0xffff):
        return o.info
    r = Reader(data, order, o.pos+14, o.end)
    d = dict(o.info)
    if t == 2:
        read_layout(r, 'guid:I flags:I length:H name:@length', d)
    elif t in STRUCT_LAYOUT or t == 0x15:
        read_layout(r, 'guid:I length:H', d)
        if t == 0x15:
            layout = ('flags:I layer:H section:H '+('private:2s ' if order == '<' else '')+
                      'rect:rect rect2:rect asset_id:I trailing:'+('8s' if order == '<' else '30s'))
        else:
            layout = STRUCT_LAYOUT[t]
        read_layout(r, layout+' name:@length', d)
    elif t == 0x2b and v == 1:
        count = r.scalar('H')
        d['slots'] = (r.end-r.pos)//84
        lst = d['extensions'] = []
        for _ in range(count):
            category = r.scalar('B')
            ident = r.string(17)
            version = r.scalar('H')
            lst.append(dict(category=category, identifier=ident, revision=version, title=r.string(32),
                            kit=r.string(16), publisher=r.string(16)))
        d['unused_slots'] = d['slots']-count
        r.advance(r.end-r.pos)
    elif t == 0x3e9:
        d['name'] = r.string(16)
        read_layout(r, 'project_id:2s private:4s trailing:H', d)
    elif t == 0x3ec:
        read_layout(r, 'private:H dimensions:point depth:H mode:H', d)
    elif t == 0x19:
        d['word'] = r.scalar('H')
    elif t == 0x17:
        read_layout(r, 'modifiers:H private:4s', d)
    elif t == 0x22:
        groups, d['next_id'] = r.fields('II')
        d['groups'] = []
        for _ in range(groups):
            n, gid, flags = r.fields('III')
            name = r.string(n)
            pending = [r.scalar('I')]
            nodes = []
            while pending:
                if not pending[-1]:
                    pending.pop()
                    continue
                pending[-1] -= 1
                n, group, lid, private, flags2 = r.fields('5I')
                nodes.append((len(pending), lid, group, flags2, private, r.string(n)))
                if group:
                    pending.append(r.scalar('I'))
            d['groups'].append(dict(id=gid, name=name, flags=flags, labels=nodes))
    elif t == 0x27:
        read_layout(r, 'alias:H private:I private2:I', d)
        if v <= 2:
            d['length'] = r.scalar('H')
        read_layout(r, 'editor:point', d)
        if v >= 2:
            d['guid'] = r.scalar('I')
        if v >= 4:
            d['extra'] = r.scalar('I')
        else:
            d['name'] = r.string(d['length'])
    elif t in (0x2c6, 0x2c7):
        read_layout(r, 'private:H guid:I flags2:I unknown:H editor_id:I editor:point length:H children:H', d)
        if v >= 2:
            d['extra'] = r.scalar('I')
        d['name'] = r.string(d['length'])
        if t == 0x2c6:
            read_layout(r, 'behavior_flags:I enable:event disable:event trailing:2s', d)
        else:
            read_layout(r, 'trailing:4s', d)
    elif 0x100 <= t < 0x800 and v >= 1000:
        read_layout(r, 'guid:I private:6s editor_id:I editor:point name_length:H', d)
        if v >= 2000:
            d['extra'] = r.scalar('I')
        d['name'] = r.string(d['name_length'])
        if t in MOD_LAYOUT:
            read_layout(r, MOD_LAYOUT[t], d)
        if t in (0x2bc, 0x3c0):
            d['program'] = program(r)
        elif t == 0x208:
            read_layout(r, 'enable:event disable:event', d)
            read_layout(r, ('flags:2s' if order == '>' else 'flags:4s')+' margins:rect extra2:H', d)
        elif t in (0x21b, 0x21c):
            read_layout(r, 'motion_flags:I enable:event disable:event extra2:H count:H private2:4s duration_x10000000:I private3:8s', d)
            pts = d['points'] = []
            for _ in range(d['count']):
                pt = {}
                read_layout(r, 'point:point frame:I frame_flags:I', pt)
                if t == 0x21b:
                    read_layout(r, 'message_flags:I send:event '+MESSAGE+' '+STRINGS, pt)
                pts.append(pt)
        elif t == 0x334:
            read_layout(r, 'extra2:H apply:event remove:event extra3:H ink:H shape:H', d)
            read_layout(r, 'pattern:'+('6s' if order == '>' else '4s')+
                        ' background:color foreground:color border:H border_color:color shadow:H shadow_color:color '
                        'private2:'+('26s' if order == '>' else '22s')+' points:H private3:8s', d)
            d['polygon'] = [r.fields('hh') for _ in range(d['points'])]
    if r.pos < r.end:
        d['remaining'] = [r.pos, r.end-r.pos]
    return d


def analyze(project, segments, runs, output, full):
    report = dict(platform={1:'Windows', 0:'Macintosh', 8:'cross-platform'}[project.type],
                  version='2.x' if project.version == 0x02000000 else '1.x',
                  catalog_revision=project.revision, catalog_end=project.catalog_end,
                  streams=len(project.streams), segments=project.segments,
                  entries=len(project.names), references=[], issues=project.issues,
                  segment_coverage={}, stream_records=[], pieces=[])
    for seg, data in segments.items():
        ranges = []
        blocks = [(o.info['offset'], o.info['offset']+o.info['length'])
                  for run in runs if run.stream.segment == seg for o in run.records
                  if o.kind in (14, 15, 17)]
        if seg == 1 and project.catalog_end:
            ranges.append((0, project.catalog_end, 'catalog'))
        record_bytes = 0
        pool_bytes = pool_unclaimed = 0
        for run in runs:
            if run.stream.segment != seg:
                continue
            sid = run.stream.index
            rec = run.records
            record_bytes += sum(o.end-o.pos for o in rec)
            ranges.append((run.start, min(len(data), run.start+run.length),
                           f'stream-{sid:04d}-' + ('win' if run.order == '<' else 'mac')))
            for o in rec:
                if o.kind == 0xffff:
                    pool_bytes += o.end-o.pos-14
                    for a, b in gaps(o.pos+14, o.end, blocks):
                        pool_unclaimed += b-a
                if full:
                    try:
                        decoded = object_fields(o, data, run.order)
                    except FormatError as exc:
                        decoded = dict(o.info, field_decode_error=str(exc))
                    report['stream_records'].append(dict(segment=seg, stream=sid, offset=o.pos,
                           length=o.end-o.pos, type=hex(o.kind), revision=o.revision, flags=o.flags,
                           size_word=o.size_word, asset=o.asset or None, fields=decoded))
        covered = [(a, b) for a, b, _ in ranges]
        unclaimed = list(gaps(0, len(data), covered))
        report['segment_coverage'][seg] = dict(bytes=len(data), sha256=digest(data),
              unindexed_bytes=sum(b-a for a, b in unclaimed), record_bytes=record_bytes,
              pool_bytes=pool_bytes, unassigned_pool_bytes=pool_unclaimed)
        if full:
            ranges += [(a, b, f'extent-{a:08x}') for a, b in unclaimed]
            pos = 0
            for a, b, label in sorted(ranges):
                a = max(pos, a)
                if a >= b:
                    continue
                # Split overlapping catalog views into disjoint physical ranges for reconstruction.
                with memoryview(data)[a:b] as part:
                    fn = output.write(f'segment-{seg:03d}-{label}', '.bin', part)
                    report['pieces'].append(dict(segment=seg, offset=a, length=b-a, file=fn, sha256=digest(part)))
                pos = b
    return report


def extract(path, directory, full=False, extra=None):
    with ExitStack() as stack:
        def mapping(path):
            f = stack.enter_context(Path(path).open('rb'))
            if not os.fstat(f.fileno()).st_size:
                return b''
            return stack.enter_context(mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ))
        data = mapping(path)
        project = Project(data)
        segments = {1: data}
        for seg, file in (extra or {}).items():
            if not 2 <= seg <= project.segment_count:
                raise FormatError(f'segment {seg} outside catalog')
            segments[seg] = mapping(file)
        output = Output(directory)
        runs, missing = scan(project, segments)
        report = analyze(project, segments, runs, output, full)
        report['missing_segments'] = dict(missing)
        read_media(project, segments, runs, output, report)
        if full:
            report['project_header'] = project.header_fields
            report['catalog'] = project.names
            report['stream_catalog'] = [vars(s) for s in project.streams]
            output.write('manifest', '.json', json.dumps(report, ensure_ascii=True, indent=2).encode()+b'\n')
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputFile', type=Path)
    parser.add_argument('outputDir', type=Path)
    parser.add_argument('--all', action='store_true', help='also save a byte-exact partition and a JSON manifest')
    parser.add_argument('--segment', metavar='N=FILE', action='append', default=[],
                        help='supply another physical segment by its 1-based catalog number (repeatable)')
    args = parser.parse_args()
    extras = {}
    for spec in args.segment:
        num, sep, file = spec.partition('=')
        if not sep or not num.isdecimal() or int(num) in extras:
            parser.error('--segment requires a unique N=FILE')
        extras[int(num)] = file
    try:
        r = extract(args.inputFile, args.outputDir, args.all, extras)
    except (FormatError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    for msg in r['issues']:
        print(msg, file=sys.stderr)
    for num, count in r['missing_segments'].items():
        print(f'Segment {num} unavailable ({count} streams).', file=sys.stderr)
    print(f'{len(r["files"])} resource files extracted.')
    return 2 if r['issues'] or r['missing_segments'] else 0


if __name__ == '__main__':
    sys.exit(main())
