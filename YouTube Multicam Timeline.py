#!/usr/bin/env python3
"""Build a synced, colour-managed editing timeline from one folder of footage.

Run from Workspace > Scripts inside DaVinci Resolve (macOS or Windows).
Needs FFmpeg (ffprobe + ffmpeg). Source files are never modified.
See README.md for installation, settings and known limitations.
"""
from __future__ import annotations
from array import array
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
import json
import hashlib
import heapq
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
import filecmp
import math
import operator
import re
import shutil
import subprocess
import sys
import traceback
import xml.etree.ElementTree as ET

VERSION = '1.0.3'  # https://github.com/cuttingclockwork/davinci-auto-setup

# ---------------------------------------------------------------------------
# SETTINGS: the only part most people need to change.
# ---------------------------------------------------------------------------

# 'YouTube'          = 16:9 timeline with landscape clips only, one track per camera.
# 'Reels'            = 9:16 timeline with portrait clips, plus landscape clips cropped to fill.
# 'YouTube Multicam' = 16:9, one multicam clip per shoot (switch cameras while editing); Resolve 21.1+.
# 'Reels Multicam'   = 9:16, one multicam clip per shoot, landscape angles cropped to fill; Resolve 21.1+.
WORKFLOW = 'YouTube Multicam'

# Colour profile per camera. Key: (part of) the camera name exactly as the
# report lists it under CAMERAS. Value: the exact name from Resolve's
# Clip Attributes > Input Color Space list. Cameras that store their colour
# space in metadata (Sony with its XML file, iPhone HLG/Apple Log, BRAW, many
# cinema cameras) are detected automatically and need no entry here.
CAMERA_PROFILES = {
    # 'Panasonic': 'Panasonic V-Gamut/V-Log',
    # 'Canon EOS R6': 'Canon Cinema Gamut/Canon Log 3',
    # 'DJI': 'DJI D-Gamut/D-Log',
}

# Which camera you hear. Empty = automatic: where cameras recorded at the same
# time, the script measures their sound and keeps the cleanest one audible
# (least background noise and echo, no distortion, not muffled). A separate audio
# recorder in the folder always goes first (unless its recording is broken). Fill in (part
# of) a camera name to always prefer that camera, e.g. 'Sony' or 'Audio recorder'.
PREFERRED_AUDIO_CAMERA = ''

# YouTube and Reels timelines (not multicam): which camera's picture you see; it goes on
# the top video track. Empty = automatic:
# the sync-reference camera (the dedicated camera that recorded the most). Fill in
# (part of) a camera name as the report lists it, e.g. 'Sony'. Phones go at the bottom.
MAIN_CAMERA = ''

# Timeline frame rate, e.g. 25 or 29.97. None = the lowest source frame rate.
TIMELINE_FPS = None

# How far apart camera clocks may be (hours) and still be matched by sound.
# Larger values find cameras set to the wrong time zone, but take longer.
CLOCK_TOLERANCE_HOURS = 3

# Folder that contains ffmpeg and ffprobe, if the script cannot find them itself.
FFMPEG_FOLDER = ''

# Multicam only: a pause longer than this (hours) between recordings starts a
# new shoot, which gets its own multicam clip.
SHOOT_GAP_HOURS = 3

# The project library (Project Manager > Project Libraries) the new project must
# go into, e.g. 'YouTube projects'. Empty = the library that is open. When set,
# the script stops before it saves or creates anything if another library is
# open, so a project never lands in the wrong place (a client's library, or one
# in a work folder that syncs to the cloud).
PROJECT_LIBRARY = ''

# ---------------------------------------------------------------------------

FORMATS = {'YouTube': ('3840', '2160'), 'Reels': ('1080', '1920'),
           'YouTube Multicam': ('3840', '2160'), 'Reels Multicam': ('1080', '1920')}
WIDTH, HEIGHT = FORMATS[WORKFLOW]
VERTICAL = WORKFLOW.startswith('Reels')
MULTICAM = WORKFLOW.endswith('Multicam')

VIDEO_SUFFIXES = {'.mov', '.mp4', '.mxf', '.m4v', '.mts', '.m2ts', '.avi', '.mkv', '.webm', '.mpg', '.mpeg', '.3gp', '.braw', '.r3d'}
AUDIO_SUFFIXES = {'.wav', '.aif', '.aiff', '.flac', '.m4a', '.mp3'}
SAMPLE_RATE = 400
ENVELOPE_HZ = 10
MAX_CLOCK_ERROR_SECONDS = CLOCK_TOLERANCE_HOURS * 3600
PRIOR_DRIFT_SECONDS = 10.0   # how far a camera clock may drift between shoot days
SYNC_DAY_GAP_HOURS = 3       # a pause this long starts a new day for the sync
MIN_MATCH_SCORE = 0.55
MIN_WIDE_SCORE = .60         # the search over all positions, with loudness only
# Another position counts as a rival as soon as its loudness and its waveform both pass the checks
# that would be enough to place a clip there. How much better the chosen position fits says nothing:
# the same music sounds different in a room with echo. A rival is a reason to doubt, never a reason
# to move a clip away from its best sound match.
RIVAL_SECONDS = 3.0
OWN_CLOCK_SECONDS = 5.0      # the report says so when a rival lies this close to the camera's own clock
# The waveform check looks this far to both sides of a position, so it can move a position by this much.
FINE_SECONDS = 1.0
# Positions this far apart leave no gap between them for that check.
PEAK_SECONDS = FINE_SECONDS
# A camera that stores whole seconds is never more than this off from one clip to the next. So far
# refine_reference_clips can still move one clip of the reference camera beside another one that it is
# lined up with, also when that goes through several clips in between.
REFERENCE_SHIFT_SECONDS = 1.2
# Two clips of the reference camera that are not lined up with each other can each shift that far, in opposite directions.
REFERENCE_APART_SECONDS = 2 * REFERENCE_SHIFT_SECONDS
# Bounded rival check: inspect the strongest competing clock clusters with 1 kHz waveform checks.
# Keeps analysis fast even on all-day shoots with repetitive machine noise.
RIVAL_CLUSTERS = 8
WAVEFORM_CHECKS = 15
# A rival of one clip puts the whole day in doubt, unless the day itself is proven very well: then
# only that clip (see only_loose_clips). That takes at least this many other clips confirmed by
# waveform beside at least this many reference clips, with no two rivals agreeing on the same other clock.
DAY_PROOF_CLIPS = 10
DAY_PROOF_REFERENCES = 3
SAME_CLOCK_SECONDS = 2.0     # the other places of two clips this close to each other point at the same clock
MIN_MATCH_OVERLAP = 35
# The waveform check needs this much shared sound (seconds). To put a clip somewhere more is asked (see
# audio_overlap_floor); from here on a place does count as a reason to doubt.
MIN_WAVEFORM_OVERLAP = 3.0
WAVEFORM_SCORE = .20         # from this score on the waveform confirms a position
SUPPORTED_TIMELINE_RATES = (23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0)
# Variable-frame-rate phones report averages such as 29.87; snap those to 29.97.
RATE_SNAP_TOLERANCE = .015
# Sound quality check: another camera's sound only takes over when it scores
# clearly better, so near-equal tracks never flip on a measuring detail.
QUALITY_MARGIN_DB = 4.0
# A separate recorder is there on purpose: it always goes first, unless the recording
# itself is broken (audible clipping, or hardly any voice in it).
RECORDER_MIN_CONTRAST_DB = 20.0
RECORDER_MAX_CLIPPED = .001
# Phones (and some cameras) suppress noise between words, which makes the pauses almost
# silent and the voice-to-background contrast look far better than the microphone is.
# Measured 10 Nov 2026: an iPhone 16 Pro selfie camera at 59.5 dB against 34.6 dB for a
# Røde Wireless PRO on the speaker's chest. Above this cap, contrast no longer counts.
CONTRAST_CAP_DB = 45.0
QUALITY_WINDOWS = 6
QUALITY_WINDOW_SECONDS = 15
QUALITY_RATE = 16000
# A track counts as silent below this level, or this far below its own voice: a microphone that
# was off, or a wireless link that dropped out. Room noise under a voice sits well above it.
SILENT_DB = -80.0
SILENT_BELOW_VOICE_DB = 50.0
# Digital silence: softer than a microphone that is on. It says nothing about how loud the background noise is.
NO_SIGNAL_DB = -85.0
LEVEL_SECONDS = .25
# Sound worth hearing: less than 20 dB under a track's own voice, or 8 dB above its background,
# and never below -60 dBFS. CLEAR_ABOVE_NOISE_DB is stricter, for a moment the better track only
# recorded background noise: more room noise must not open the other microphone.
HEARD_BELOW_VOICE_DB = 20.0
HEARD_ABOVE_NOISE_DB = 8.0
CLEAR_ABOVE_NOISE_DB = 12.0
NOTHING_TO_HEAR_DB = -60.0
# Sound that never rises above its own background (room tone, hiss, an engine) proves no voice. Below
# STEADY_QUIET_DB it never mutes a clear moment on another track; above it, it can also be somebody who
# talks without a pause, so then the other track has to be this much louder.
STEADY_QUIET_DB = -35.0
STEADY_LOUDER_DB = 6.0
# Steady means: for at least this many blocks (3 seconds) within this many dB. Speech goes up and down more than that.
STEADY_BLOCKS = 12
STEADY_RANGE_DB = 6.0
# One channel counts as a leak of the other one only when this many blocks (2 seconds) with sound can prove it.
LEAK_BLOCKS = 8
# A channel that nowhere rises this far above its own background holds nothing but even noise. Hiss stays within
# 1 dB per quarter of a second. A sound that lifts the level less than this can't be told from noise by loudness.
EVEN_NOISE_DB = 2.0
CONFIRMED_SYNC = ('sound reference', 'audio match', 'waveform match', 'spectral match', 'audio clock anchor', 'recorder match')
RECORDER_MAX_HOURS = 6
DRIFT_MIN_SECONDS = 240   # shorter overlaps can't drift a frame apart with ordinary clocks
PHONE_MAKES = {'apple', 'samsung', 'google', 'xiaomi', 'oneplus', 'huawei', 'oppo',
               'vivo', 'motorola', 'nothing', 'honor', 'realme', 'sony mobile'}

IS_WINDOWS = sys.platform.startswith('win')
IS_MAC = sys.platform == 'darwin'


def app_folder(kind):
    """Per-user cache and log folders that exist on every platform."""
    if IS_WINDOWS:
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        return local / 'Resolve Timeline Scripts' / ('Cache' if kind == 'cache' else 'Logs')
    if IS_MAC:
        return Path.home() / 'Library' / ('Caches' if kind == 'cache' else 'Logs') / 'Resolve Timeline Scripts'
    base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
    return base / 'resolve-timeline-scripts' / kind


# Shared behaviour is intentionally identical in both menu scripts; only
# WORKFLOW differs. The cache holds sound analysis only, never video.
CACHE_ROOT = app_folder('cache') / 'audio-v2'
REPORT_ROOT = app_folder('logs')
RECOVERABLE = (OSError, ValueError, TypeError, KeyError, OverflowError, RuntimeError, subprocess.SubprocessError)


class Note(str):
    """A line for the report, together with the version of it that can be posted in public.

    The public version starts from nothing: a value only comes through when it is a number, a line
    the script wrote itself, or a camera or clip that has a code. Anything else becomes '…', such
    as a folder, a project library or the words of an error from Windows or macOS.
    """

    def __new__(cls, template, *values):
        if isinstance(template, Note) and not values:
            return template
        self = super().__new__(cls, template % values if values else template)
        self.template, self.values = str(template), values
        return self

    def public(self, codes):
        return self.template % tuple(public(value, codes) for value in self.values) if self.values else self.template


note = Note


def public(value, codes):
    """The part of a value that may be posted. codes: {camera, path or file name: its code}."""
    if isinstance(value, BaseException):
        value = value.args[0] if value.args else ''
        return value.public(codes) if isinstance(value, Note) else '…'
    if isinstance(value, Note):
        return value.public(codes)
    if isinstance(value, (int, float, date)):
        return value
    return codes.get(str(value), '…')


def shown(private, public_text):
    """A piece of text that reads differently in the public version."""
    result = Note(str(private))
    result.template = public_text
    return result


def say(*parts):
    """Resolve's console on Windows may not accept every character in a file name."""
    try:
        print(*parts)
    except UnicodeEncodeError:
        print(*(str(p).encode('ascii', 'replace').decode() for p in parts))


def run(command, timeout, text=False):
    options = {'capture_output': True, 'timeout': timeout}
    if text:
        options.update(text=True, encoding='utf-8', errors='replace')
    if IS_WINDOWS:
        # Without this every ffmpeg call flashes a console window.
        options['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    return subprocess.run(command, **options)


def path_key(path):
    """Windows paths compare case-insensitively; Resolve may report another case."""
    return os.path.normcase(str(Path(path).resolve()))


def clean(value):
    return ' '.join(str(value or '').replace('\x00', ' ').split())


def number(value, default=0.0):
    try:
        result = float(Fraction(str(value).strip()))
        return result if math.isfinite(result) else default
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        return default


def cached_audio(command, path, timeout):
    """Reuse only matching file/decoder signatures; damaged caches are disposable."""
    cache_file = None
    try:
        stat = Path(path).stat()
        decoder = Path(command[0]).stat()
        signature = [str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns,
                     stat.st_ctime_ns, decoder.st_size, decoder.st_mtime_ns, command]
        key = hashlib.sha256(json.dumps(signature).encode()).hexdigest()
        cache_file = CACHE_ROOT / (key + '.bin')
        if cache_file.is_file():
            raw = cache_file.read_bytes()
            if raw[:4] == b'RTA2' and len(raw) >= 36:
                payload = raw[36:]
                if hashlib.sha256(payload).digest() == raw[4:36]:
                    return payload
    except OSError:
        pass
    result = run(command, timeout)
    need(result.returncode == 0, 'Cannot read audio: %s', path)
    payload = result.stdout
    if cache_file and len(payload) <= 8 * 1024 * 1024:
        temporary = None
        try:
            CACHE_ROOT.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=CACHE_ROOT, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(b'RTA2' + hashlib.sha256(payload).digest() + payload)
            temporary.replace(cache_file)
        except OSError:
            pass
        finally:
            if temporary and temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass
    return payload


def trim_audio_cache():
    """Bound this disposable, shared cache to 256 MiB."""
    try:
        files = sorted(((p.stat().st_mtime, p.stat().st_size, p)
                        for p in CACHE_ROOT.glob('*.bin')), reverse=True)
        total = 0
        for _, size, path in files:
            total += size
            if total > 256 * 1024 * 1024:
                path.unlink()
    except OSError:
        pass


def inspect_sources(paths, ffprobe):
    def one(path):
        try:
            return inspect(Path(path), ffprobe)
        except RECOVERABLE as error:
            return None, note('Unreadable: %s', error)
    rows, excluded = [], []
    # Disk reads are bounded; Resolve API calls stay on the main thread.
    with ThreadPoolExecutor(max_workers=4) as workers:
        for path, (row, reason) in zip(paths, workers.map(one, paths)):
            if row:
                rows.append(row)
            else:
                excluded.append({'file': str(path), 'reason': reason})
    return rows, excluded


def allocate_tracks(rows, fps, warnings=None):
    """Preserve simultaneous clips, even from cameras with identical names.

    Video, top to bottom: the main camera (MAIN_CAMERA, else the sync reference), other
    cameras, phones. Audio: best-sounding camera on A1, then the others by sound quality.
    """
    ends = defaultdict(list)
    info = {}
    recorders = {row['camera'] for row in rows if row.get('recorder')}
    for row in rows:
        camera = info.setdefault(row['camera'], {'phone': False, 'reference': False,
                                                 'duration': 0.0, 'rank': len(rows)})
        camera['phone'] = camera['phone'] or row['is_phone']
        camera['reference'] = camera['reference'] or row['reference_audio']
        camera['duration'] += row['duration']
        camera['rank'] = min(camera['rank'], row.get('audio_rank', len(rows)))
    for row in sorted(rows, key=lambda r: (r['sort_time'], r['path'])):
        camera = row['camera']
        start = round(row['sort_time'] * fps)
        duration = max(1, math.ceil(row['duration'] * fps - 1e-6)) + 1  # protect relative frame rounding
        lane = next((i for i, end in enumerate(ends[camera]) if end <= start), len(ends[camera]))
        if lane == len(ends[camera]):
            ends[camera].append(start + duration)
        else:
            ends[camera][lane] = start + duration
        row['lane'] = (camera, lane)
    wanted = MAIN_CAMERA.strip().lower()
    video_cameras = [camera for camera in ends if camera not in recorders]
    main = max((c for c in video_cameras if wanted and wanted in c.lower()),
               key=lambda c: info[c]['duration'], default=None)
    if wanted and main is None and warnings is not None:
        warnings.append(note('MAIN_CAMERA "%s" matches no camera with picture; the sync reference is on top.', MAIN_CAMERA))
    def video_order(camera):
        c = info[camera]
        if main:
            rank = 0 if camera == main else 3 if c['phone'] else 1 if c['reference'] else 2
        else:
            rank = 3 if c['phone'] else 0 if c['reference'] else 2
        return (rank, -c['duration'], camera)
    def audio_order(camera):
        c = info[camera]
        return (c['rank'], -c['duration'], camera)
    # Higher V numbers are visually above lower V numbers; A1 is the top audio track.
    video_lanes = [(camera, lane) for camera in sorted(ends, key=video_order)
                   for lane in range(len(ends[camera])) if camera not in recorders]
    audio_lanes = [(camera, lane) for camera in sorted(ends, key=audio_order)
                   for lane in range(len(ends[camera]))]
    indices = {lane: len(video_lanes) - i for i, lane in enumerate(video_lanes)}
    audio_indices = {lane: i + 1 for i, lane in enumerate(audio_lanes)}
    for row in rows:
        row['track_index'] = indices.get(row['lane'])
        row['audio_track_index'] = audio_indices[row['lane']]
        row['lane_label'] = lane_label(*row['lane'])
    return {indices[(camera, lane)]: lane_label(camera, lane) for camera, lane in reversed(video_lanes)}


def lane_label(camera, lane):
    return note('%s — overlap %d', camera, lane + 1) if lane else camera


def timeline_items_index(timeline, media_type, indices):
    items = {}
    for index in indices:
        for item in timeline.GetItemListInTrack(media_type, index) or []:
            if item is None:
                continue
            media = item.GetMediaPoolItem()
            if media:
                items[(index, round(item.GetStart()), path_key(media.GetClipProperty('File Path')))] = item
    return items


def import_sources(pool, rows, excluded, spares=None):
    """Retry only missing files; one unsupported codec must not lose the batch.

    spares(row): the proxies that can take the place of a file Resolve can't use.
    """
    imported = {}
    def collect(clips):
        for clip in clips or []:
            if clip:
                path = clip.GetClipProperty('File Path')
                if path:
                    imported[path_key(path)] = clip
    def fetch(row):
        if row['key'] not in imported:
            try:
                collect(pool.ImportMedia([row['path']]))
            except RuntimeError:
                pass
    def problem_with(row):
        """Why Resolve can't use this file, or None after noting what Resolve says about it."""
        clip = imported.get(row['key'])
        if not clip or clip.GetClipProperty('Online Status') == 'Offline':
            return note('Resolve could not import this video (codec or file problem).')
        frames = number(clip.GetClipProperty('Frames'))
        rate = number(clip.GetClipProperty('FPS'))
        if frames <= 0 or rate <= 0:
            return note('Resolve reports no usable video frames or frame rate.')
        row.update(frames=int(frames), fps=rate, duration=frames / rate)
        return None
    for first in range(0, len(rows), 50):
        batch = rows[first:first + 50]
        try:
            collect(pool.ImportMedia([r['path'] for r in batch]))
        except RuntimeError:
            pass
        for row in batch:
            fetch(row)
    accepted = []
    for row in rows:
        problem = problem_with(row)
        if problem is None:
            accepted.append(row)
            continue
        for proxy in spares(row) if spares else []:
            fetch(proxy)
            if problem_with(proxy) is None:
                accepted.append(proxy)
                problem = note('%s Its proxy is used instead.', problem)
                break
        excluded.append({'file': row['path'], 'reason': problem})
    return accepted, imported


LAST_REPORT = None


def report_lines(report):
    """The readable report, without the closing lines about files. Every line is a Note."""
    lines, every = [], 10 ** 6
    def add(template='', *values):
        lines.append(note(template, *values))
    add('%s timeline: run report (script version %s)', note(WORKFLOW), note(VERSION))
    add('Result: Stopped; see the error below.' if report.get('status') == 'failed' else 'Result: Timeline created.')
    add('Project: %s', note(report.get('project', 'Not created')))   # a name this script made
    add('Video clips placed: %d', report.get('selected', 0))
    add('Files skipped: %d', len(report.get('excluded', [])))
    add('Non-video/helper files ignored: %d', report.get('ignored_nonvideo_files', 0))
    add()
    if report.get('timeline_fps'):
        add('Timeline frame rate: %g fps (sources: %s)', report['timeline_fps'],
            note(', '.join('%g' % r for r in report.get('source_frame_rates', []))))
        add()
    if report.get('error'):
        add('ERROR')
        lines.append(report['error'])
        add()
    if report.get('top_video') and not MULTICAM:
        add('Picture on top: %s (set MAIN_CAMERA at the top of the script to choose another).', report['top_video'])
        add()
    if report.get('cameras'):
        add('CAMERAS')
        for camera in report['cameras']:
            add('%s: %d clip(s)%s', camera['camera'], camera['clips'],
                note(', sync reference' if camera['reference_audio'] else ''))
            add('  Colour: %s', camera['colour'])
        add()
    if report.get('multicams'):
        add('MULTICAMS (one per shoot; switch cameras in the multicam viewer)')
        for m in report['multicams']:
            checked = m.get('verified_clips')
            add('%s: %d clip(s)%s; angles: %s', m['name'], m['clips'], note(', contents not checked') if checked is None else
                note(', all found back inside') if checked == m['clips'] else note(', %d found back inside', checked),
                name_some(m['angles'], every))
        add('Picture comes from the multicam (track V1); the sound under it is placed per camera, '
            'best camera audible.')
        add('To see all cameras: choose Multicam in the source viewer menu (bottom left of the viewer). '
            'A black angle means that camera was not recording at that moment.')
        if report.get('clip_colours'):
            add('Clip colour per camera: %s.', name_some([note('%s = %s', camera, note(colour)) for camera, colour
                                                          in report['clip_colours'].items()], every))
        if report.get('colour_groups'):
            add('Colour groups, one per camera: %s. Clips that sit '
                'on V1 directly are already in them. To add the clips inside the multicam: on the Edit page '
                'select a multicam clip › Clip › Open in Timeline, go to the Color page; Clips › Clip Color › that '
                'camera\'s colour; select all; right-click › Groups › Assign to Group › the group with that '
                'colour in its name. Grade each camera once on the Group Post-Clip layer, then set the '
                'filter back to All Clips.', name_some(report['colour_groups'], every))
        add()
    if report.get('audio_summary'):
        add('AUDIO')
        lines.extend(report['audio_summary'])
        add()
    excluded = report.get('excluded', [])
    add('SKIPPED FILES')
    for item in excluded:
        add('%s\n  Reason: %s', item['file'], item['reason'])
    if not excluded:
        add('None.')
    add()
    add('PLEASE CHECK')
    lines.extend(report.get('warnings') or [])
    if excluded:
        add('%d file(s) are not on the timeline: see SKIPPED FILES above.', len(excluded))
    elif not report.get('warnings'):
        add('Nothing.')
    return lines


def file_name(path):
    """The name at the end of a path from Windows or macOS, on whichever of the two this runs."""
    return re.split(r'[\\/]', str(path))[-1]


def public_model(text):
    """A brand or model as the file stores it. Anybody can write anything in that field: what looks
    like a folder, an address or a serial number stays out, and then so does the rest of the field."""
    text = clean(text)
    def digits(word):
        return sum(c.isdigit() for c in word)
    private = (len(text) > 60 or re.search(r'[\\/@#:]|\d{5}', text)
               # Serial, Ser. No., SN, S.N., S. N., S-N, S. No.
               or re.search(r'(?<![a-z])(serial|ser[\W_]+n|s[\W_]*n[or]?(?![a-z]))', text.lower())
               or any(len(word) >= 8 and digits(word) >= 6 for word in text.split())
               or any(len(word) >= 8 and digits(word) >= 4 for word in re.findall(r'[A-Za-z0-9]+', text)))   # AB12CD34
    return 'unknown model' if private or not text else text


def shareable_text(report):
    """The same report to post in public, built from what may be in it instead of by taking names out.

    Cameras and clips get a code; original file names stay in the private report only so private
    or client names inside file names can never leak into a public issue.
    """
    codes, models, names = {}, [], defaultdict(list)
    media, excluded = report.get('inspected', []), report.get('excluded', [])
    for entry in media:
        if entry['camera'] not in codes:
            codes[entry['camera']] = 'Camera %d' % (len(models) + 1)
            models.append(public_model(entry.get('model')))
    files = list(dict.fromkeys([entry['file'] for entry in media] + [item['file'] for item in excluded]))
    for number_, file in enumerate(files, 1):
        codes[file] = 'Clip %d' % number_
        names[file_name(file)].append(codes[file])
    for name, found in names.items():
        codes.setdefault(name, ' or '.join(found))   # two files with one name
    left_out = 'A line that may name something private was left out here; it is in your own report.'
    text = '\n'.join(line.public(codes) if isinstance(line, Note) else left_out for line in report_lines(report))
    text += '\n\nCAMERA CODES\n' + ('\n'.join('Camera %d = %s [camera %d]' % (i, model, i) for i, model in enumerate(models, 1))
                                    or 'None.')
    return ('To share: cameras and clips have codes in this version, and the script leaves out the file names, folders, '
            'serial numbers and project libraries it knows of.\nCamera models are what the files say. Read the report '
            'before you post it.\n\n'
            + text + '\n')


def save_report(report):
    """Persistent evidence also when a later critical validation fails."""
    global LAST_REPORT
    LAST_REPORT = report
    try:
        REPORT_ROOT.mkdir(parents=True, exist_ok=True)
        name = re.sub(r'[<>:"/\\|?*]', '_', report.get('project', 'Timeline'))
        path = REPORT_ROOT / (name + ' ' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.json')
        report['report_path'] = str(path)
        text_path = path.with_suffix('.txt')
        report['text_report_path'] = str(text_path)
        share_path = path.with_name(path.stem + ' (to share).txt')
        report['shareable_report_path'] = str(share_path)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
        text = '\n'.join(report_lines(report)) + '\n'
        share_path.write_text(shareable_text(report), encoding='utf-8')
        text_path.write_text(text + '\nDetailed report: %s\nThis report and the detailed one name your folders and '
                             'camera serial numbers. Asking for help in public? Use this version: %s\n'
                             % (path, share_path), encoding='utf-8')
    except OSError as error:
        report['report_write_error'] = str(error)
    say('Result:', report.get('status'), '; clips:', report.get('selected', 0),
        '; skipped:', len(report.get('excluded', [])),
        '; to check:', len(report.get('warnings', [])))
    say('Report:', report.get('report_path', 'Could not be saved'))
    if 'report_write_error' in report:
        say(json.dumps(report, indent=2, ensure_ascii=False))
    return report


def need(value, message, *values):
    """Stop with this message, unless there is a value. `values` fill in the message."""
    if not value:
        raise RuntimeError(note(message, *values))
    return value


def message_of(error):
    """The text of an error; still a Note when this script wrote it."""
    return error.args[0] if error.args and isinstance(error.args[0], Note) else str(error)


def model_name(row):
    """Brand and model as the camera stored them, without what looks like a folder or a serial number."""
    if row.get('recorder'):
        return 'audio recorder'
    make, model = row.get('make', ''), row.get('camera_model', '')
    return public_model(model if model.lower().startswith(make.lower()) else make + ' ' + model)


def moment_of(place):
    """The moment of a place that was found in a clip: 'after' seconds from where that clip starts now, so it moves
    along with the clip."""
    return place['clip']['sort_time'] + place['after']


def rival_places(row, shift=lambda clip: 0.0):
    """The other places of a clip or recorder ('places') that are rivals: (those that the waveform confirms, those that could
    not be read). Of the second kind only the loudness is known, so the waveform could still have moved them.
    Each one is measured from the position itself, in whole milliseconds: joined with a place in between first, a
    repeated sound could hide them. shift: the seconds that a clip is still going to move."""
    position = row['sort_time'] + shift(row)
    return tuple([place for place in (row.get('places') or {}).get(kind, [])
                  if round(abs(moment_of(place) + shift(place['clip']) - position), 3) >= least]
                 for kind, least in (('found', RIVAL_SECONDS), ('unread', RIVAL_SECONDS - FINE_SECONDS)))


def seconds_to_other_place(row):
    """How much later the other place lies that fits this clip as well, where both are now. None: there is none to name."""
    return moment_of(row['elsewhere']) - row['sort_time'] if row.get('elsewhere') else None


def clip_checks(rows, spans, timeline, fps, warnings):
    """Warnings about one moment in one clip, now that its place on the timeline is known.

    spans: (real start, real end, timeline frame of the real start).
    """
    def moment(row, seconds):
        time_ = row['sort_time'] + seconds
        for start, end, frame in spans:
            if start - 1 <= time_ <= end + 1:
                return note(' at %s', timeline_code(timeline, frame + round((min(max(time_, start), end) - start) * fps), fps))
        return note('')
    late, doubtful = [], []
    for row in rows:
        if row['sync_method'] == 'uncertain clock':
            other = seconds_to_other_place(row)
            where = note('%s%s%s', row['name'], moment(row, 0.0), note('') if not other else
                         note(' (or %.1f s %s)', abs(other), note('later' if other > 0 else 'earlier')))
            clock = row.get('clock')
            if clock and not clock['anchor'].get('ambiguous'):   # this clip only, see doubt_clips
                proof = [reference for path, reference in clock['proof'].items() if path not in clock['loose']]
                warnings.append(note('Perhaps matched with the wrong take, so check the sync by eye: %s, for example because a sound repeats. '
                                     'This clip stays audible and mutes nothing. The rest of %s on %s keeps its sync: the waveform of %d '
                                     'other clips confirms one clock, beside %d clips of the reference camera.', where, clock_name(clock),
                                     clock['day'], len(proof), len(set(proof))))
            else:
                doubtful.append(where)
        warnings.extend(note('%s%s %s.', row['name'], moment(row, seconds), text) for seconds, text in row.get('checks', []))
        if abs(row.get('sound_lead') or 0.0) >= .5 / fps:
            late.append(note('%s%s (%+.2f s)', row['name'], moment(row, 0.0), row['sound_lead']))
    if doubtful:
        warnings.append(note('Perhaps matched with the wrong take, so check the sync by eye: %s. These clips stay audible and '
                             'mute nothing.', name_some(doubtful, 10)))
    if late:
        warnings.append(note('Sound and picture do not start together in these files. The sync allows for it, but check them by '
                             'eye: %s.', name_some(late, 10)))


def placement_problem(item, record, frames, first=None, rate=None, fps=None):
    """What is wrong with a placed clip compared with what was asked, or None."""
    if abs(item.GetStart() - record) > 1:
        return note('starts %d frames off', abs(item.GetStart() - record))
    if frames - (item.GetEnd() - item.GetStart()) > 1:
        return note('is %d frames too short', frames - (item.GetEnd() - item.GetStart()))
    offset = item.GetLeftOffset(True) if first is not None and callable(getattr(item, 'GetLeftOffset', None)) else None
    if isinstance(offset, (int, float)) and abs(offset - first * fps / rate) > max(1.0, fps / rate) + .01:
        return note('shows another part of the clip')
    return None


def sound_frames(row, fps):
    """How many timeline frames the sound of a clip has to fill. When the file itself says that its
    sound track stops before the picture, that is where it ends."""
    return math.floor(min(row['duration'], row.get('sound_end') or row['duration']) * fps + 1e-6)


def multicam_contents(resolve, timeline):
    """What the multicam clips on this timeline really hold.

    Returns {multicam name: [(angle name, clip name, start, duration, seconds skipped at its start,
    (path, name) of the file it shows, whether it is switched on)]}, with None for what the file doesn't
    give. They count for the picture itself: the clip around it can be longer than the video in it, and
    can have another name. The API can't look inside a multicam, but an FCPXML export of the timeline
    lists it. None when this Resolve version can't export it, the file can't be read or there is no room
    for it; that is no error.
    """
    kind = getattr(resolve, 'EXPORT_FCPXML_1_10', None)
    if kind is None or not callable(getattr(timeline, 'Export', None)):
        return None
    def seconds(value):
        return None if value is None else number(str(value).rstrip('s'), None)
    folder = None
    try:
        folder = tempfile.mkdtemp(prefix='multicam-check-')
        target = Path(folder) / 'timeline.fcpxml'
        if not timeline.Export(str(target), kind):
            return None
        root = ET.parse(target / 'Info.fcpxml' if target.is_dir() else target).getroot()
        assets = {asset.get('id'): asset for asset in root.iter('asset')}
        found = defaultdict(list)
        for media in root.iter('media'):
            for angle in media.iter('mc-angle'):
                for clip in angle:
                    picture = clip.find('.//video')
                    # The reference camera's sound is repeated in every angle; only clips with a picture count.
                    if clip.tag != 'asset-clip' and (clip.tag == 'gap' or picture is None):
                        continue
                    begin, duration = seconds(clip.get('start')), seconds(clip.get('duration'))
                    place, shown = seconds(clip.get('offset')) or 0.0, begin
                    if picture is not None:
                        # On the clip's own clock the video starts at `at` and shows its asset from `shown` on.
                        at, shown, length = (seconds(picture.get(key)) for key in ('offset', 'start', 'duration'))
                        if None in (begin, duration, at, shown, length):
                            shown = duration = None
                        else:
                            first = max(begin, at)
                            place, shown = place + first - begin, shown + first - at
                            duration = max(0.0, min(begin + duration, at + length) - first)
                    asset = assets.get((clip if picture is None else picture).get('ref'))
                    own, length = (None if asset is None else seconds(asset.get(key)) for key in ('start', 'duration'))
                    if None not in (own, length, shown, duration):   # nothing can be shown after the end of the file itself
                        duration = max(0.0, min(duration, own + length - shown))
                    switched_on = all(part is None or part.get('enabled', '1') != '0' for part in (clip, picture))
                    found[media.get('name')].append((angle.get('name'), clip.get('name'), place, duration,
                                                     None if shown is None or own is None else shown - own,
                                                     asset_file(asset), switched_on))
        return dict(found) or None
    except (ET.ParseError, OSError, RuntimeError, TypeError, AttributeError):
        return None
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)   # the script's own temporary folder


def asset_file(asset):
    """(path, name) of the file behind an asset in an FCPXML file; None for what it doesn't say."""
    from urllib.parse import unquote
    if asset is None:
        return None, None
    media = asset.findall('media-rep')
    source = next((m for m in media if m.get('kind') == 'original-media'), media[0] if media else asset).get('src') or ''
    if not source.startswith('file:'):
        return None, asset.get('name')
    path = unquote(re.sub(r'^file:(//(localhost(?=/))?(?=/))?', '', source))   # file:///a, file://localhost/a and file://server/a
    return re.sub(r'^/(?=[A-Za-z]:)', '', path), asset.get('name')   # /C:/a is C:/a


def shown_file(shows, row, everyone):
    """Which of these rows the file inside a multicam belongs to, or None when that can't be told.
    shows: (path, name) from asset_file; row: the clip that should be there."""
    import unicodedata   # macOS and Resolve can write é in two ways
    path, name = shows
    def matches(shown, ours):
        """The rows with exactly this path or name; only when there are none, those that differ in capitals."""
        pairs = [(unicodedata.normalize('NFC', str(ours(r))), r) for r in everyone]
        shown = unicodedata.normalize('NFC', str(shown))
        return [r for own, r in pairs if own == shown] or [r for own, r in pairs if own.casefold() == shown.casefold()]
    if path:
        found = matches(path_key(path), lambda r: path_key(r['path']))
    else:   # only a name: enough when no other clip has it
        found = matches(name, lambda r: file_name(r['path'])) if name else []
    if len({r['path'] for r in found}) != 1:   # a.mov and A.mov can be two files
        return None
    return row if any(r is row for r in found) else found[0]


def check_multicams(resolve, timeline, asked, multicams, fps, warnings):
    """Compare every multicam with what was asked. asked: {name: [(row, angle name, start in seconds, clip name)]}."""
    contents = multicam_contents(resolve, timeline)
    everyone = [row for clips in asked.values() for row, *_ in clips]
    for entry in multicams:
        entry['verified_clips'] = None
        if contents is None or entry['name'] not in contents:
            continue
        left, missing, wrong, partly, unknown = list(contents[entry['name']]), [], [], [], []
        for row, angle, start, name in asked[entry['name']]:
            frame = 1 / min(fps, row.get('fps') or fps)
            # Resolve 21.2.2 writes "Angle 1 · Sony" for the angle that this script called "1 · Sony".
            place = next((c for c in left if c[0] in (angle, 'Angle ' + angle) and c[1] == name and abs(c[2] - start) <= 1.5 * frame), None)
            if not place:
                missing.append(row['name'])
                continue
            left.remove(place)
            _, _, _, duration, skipped, shows, switched_on = place
            shown = shown_file(shows, row, everyone)
            if not switched_on:
                wrong.append(note('%s (switched off)', row['name']))
            elif shown is not None and shown is not row:
                wrong.append(note('%s (shows %s)', row['name'], shown['path'] if shown['name'] == row['name'] else shown['name']))
            # Resolve rounds a clip with another frame rate down to whole frames: up to two are normal.
            elif skipped is not None and abs(skipped) > 2 * frame + .001:
                partly.append(note('%s (starts %.2f s into the clip)', row['name'], skipped))
            elif duration is not None and row['duration'] - duration > 2 * frame + .001:
                partly.append(note('%s (%.2f of %.2f s)', row['name'], duration, row['duration']))
            elif skipped is None or duration is None or shown is None:
                unknown.append(row['name'])
        # None: "contents not checked". One clip without proof is enough for that.
        entry['verified_clips'] = None if unknown else len(asked[entry['name']]) - len(missing) - len(wrong) - len(partly)
        if unknown:
            warnings.append(note('%s: contents not checked, because the export of Resolve does not say which file, or which part of '
                                 'it, is inside the multicam for these clips: %s.', entry['name'], name_some(unknown, 10)))
        if wrong:
            warnings.append(note('%s: these clips are in their place inside the multicam, but do not show their own picture: %s. '
                                 'Check it with Clip › Open in Timeline.', entry['name'], name_some(wrong, 10)))
        if missing:
            warnings.append(note('%s: not found at its place inside the multicam: %s. Check it with Clip › Open in Timeline.',
                                 entry['name'], name_some(missing, 10)))
        if partly:
            warnings.append(note('%s: only a part of these clips is inside the multicam: %s. Check it with Clip › Open in '
                                 'Timeline.', entry['name'], name_some(partly, 10)))


def library_name(pm):
    """The open project library, or '' when Resolve doesn't say."""
    # Resolve 21.2.1 and newer: project libraries; older versions: databases. Resolve
    # gives None for a function it doesn't know.
    current = getattr(pm, 'GetCurrentProjectLibrary', None)
    if not callable(current):
        current = getattr(pm, 'GetCurrentDatabase', None)
    try:
        info = current() if callable(current) else None
    except Exception:   # an error from Resolve: not readable, so not checked
        info = None
    return str(info.get('ProjectLibraryName') or info.get('DbName') or '').strip() if isinstance(info, dict) else ''


def project_identity(pm, project):
    """Library, name and Resolve's own ID: enough to notice that another project was opened meanwhile."""
    unique = getattr(project, 'GetUniqueId', None)
    return library_name(pm), project.GetName(), unique() if callable(unique) else None


def need_same_project(pm, identity):
    """Right before anything is saved or made: checking the footage takes minutes, and Resolve
    saves and creates in whatever project and library are open at that moment."""
    problem = library_problem(pm)
    need(problem is None, problem)
    project = pm.GetCurrentProject()
    need(project and project_identity(pm, project) == identity,
         'Another project or project library was opened while the footage was being checked. Nothing was changed. '
         'Open the project you want to start from and run the script again.')


def untitled_problem(project):
    """Why an untitled project can't be left behind, or None when it is certainly empty.

    A script can't save a project without a name, and making the new project closes it.
    An answer Resolve doesn't give (None) counts as work that could get lost.
    """
    pool = project.GetMediaPool()
    root = pool.GetRootFolder() if pool else None
    found = (project.GetTimelineCount(), root.GetClipList() if root else None, root.GetSubFolderList() if root else None)
    if all(answer is not None and not answer for answer in found):
        return None
    return note('This project has no name yet and may hold work (a timeline, a clip or a bin), and a script cannot save '
                'it for you. Save it first (File › Save Project), then run the script again. Nothing was changed.')


def save_new_project(pm, name):
    """Save only the project this script made; you may have opened another one meanwhile."""
    project = pm.GetCurrentProject()
    need(project and project.GetName() == name,
         'Another project was opened before the timeline was finished. Open the project "%s" to see how far it got, '
         'or run the script again and leave Resolve alone until the report opens.', note(name))
    need(pm.SaveProject(), 'Could not save the project.')


def library_problem(pm):
    """Why the new project must not go into the open project library, or None. Checked only when
    PROJECT_LIBRARY is set. Reads, never switches: switching closes the open project."""
    wanted = str(PROJECT_LIBRARY or '').strip()
    if not wanted:
        return None
    name = library_name(pm)
    if not name:
        return note('Could not read which project library is open, so PROJECT_LIBRARY (%r) could not be checked. '
                    'Nothing was changed.', wanted)
    if name != wanted:
        return note('The open project library is %r, but PROJECT_LIBRARY asks for %r. Open %r in the Project Manager '
                    '(Project Libraries) and run the script again. Nothing was changed.', name, wanted, wanted)
    return None


def script_folders():
    """Resolve's own script folders, so ffmpeg and ffprobe can simply sit next to the scripts."""
    folders = []
    here = globals().get('__file__')
    if here:
        folders.append(Path(here).resolve().parent)
    if IS_WINDOWS:
        # Resolve's scripting README: the per-user folder has 'Support', the all-users folder has not.
        user = Path(os.environ.get('APPDATA') or Path.home() / 'AppData' / 'Roaming')
        everyone = Path(os.environ.get('ProgramData') or r'C:\ProgramData')
        folders += [user / 'Blackmagic Design' / 'DaVinci Resolve' / 'Support' / 'Fusion' / 'Scripts' / 'Utility',
                    everyone / 'Blackmagic Design' / 'DaVinci Resolve' / 'Fusion' / 'Scripts' / 'Utility']
    else:
        folders += [base / 'Library' / 'Application Support' / 'Blackmagic Design' / 'DaVinci Resolve' / 'Fusion'
                    / 'Scripts' / 'Utility' for base in (Path.home(), Path('/'))]
    return folders


def binaries():
    exe = '.exe' if IS_WINDOWS else ''
    if FFMPEG_FOLDER:
        # An explicit folder is a deliberate choice: use both tools from there, or say what is wrong with it.
        folder = Path(FFMPEG_FOLDER).expanduser()
        found = tuple(str(folder / (name + exe)) for name in ('ffprobe', 'ffmpeg'))
        for path in found:
            problem = tool_problem(path)
            if problem:
                raise RuntimeError(note('%s (FFMPEG_FOLDER at the top of this script): %s', path, problem))
        return found
    folders = []
    if IS_WINDOWS:
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        folders += [local / 'Microsoft' / 'WinGet' / 'Links',
                    Path(os.environ.get('ProgramData') or r'C:\ProgramData') / 'chocolatey' / 'bin',
                    Path.home() / 'scoop' / 'shims',
                    Path(os.environ.get('ProgramFiles') or r'C:\Program Files') / 'ffmpeg' / 'bin',
                    Path(r'C:\ffmpeg\bin')]
        # A winget install that is not on PATH yet (Resolve started before the install).
        folders += sorted((local / 'Microsoft' / 'WinGet' / 'Packages').glob('*FFmpeg*/*/bin'))
    else:
        folders += [Path('/opt/homebrew/bin'), Path('/usr/local/bin'), Path('/usr/bin'), Path.home() / 'bin']
    folders += script_folders()

    def locate(name):
        """First copy that actually starts; a broken old install doesn't hide a working one further on."""
        candidates = [shutil.which(name)] + [str(f / (name + exe)) for f in folders]
        problems = []
        for path in dict.fromkeys(c for c in candidates if c and Path(c).is_file()):
            problem = tool_problem(path)
            if not problem:
                return path
            problems.append('%s: %s' % (path, problem))
        if problems:
            raise RuntimeError(note('%s was found but does not start. %s', note(name), ' '.join(problems)))
        raise RuntimeError(note('%s not found. Install FFmpeg (see README), put ffmpeg and ffprobe in the same '
                                'folder as this script, or set FFMPEG_FOLDER at the top of this script.', note(name)))
    return locate('ffprobe'), locate('ffmpeg')


def tool_problem(path):
    """None when the tool starts; otherwise a short reason the user can act on."""
    if not Path(path).is_file():
        return 'not found'
    if not IS_WINDOWS and not os.access(path, os.X_OK):
        return 'not allowed to run (no execute permission).'
    try:
        if run([path, '-version'], 15).returncode == 0:
            return None
        reason = 'it stopped with an error.'
    except subprocess.TimeoutExpired:
        reason = 'it did not respond.'
    except (OSError, subprocess.SubprocessError) as error:
        reason = str(error).rstrip('.') + '.'
    if IS_MAC:
        reason += (' If macOS showed "Not Opened" for a copy you downloaded yourself, click Done (not Move to Bin). Then open System Settings > '
                   'Privacy & Security, scroll down, click "Open Anyway" and run the script again. You may need to '
                   'do this once for ffprobe and once for ffmpeg.')
    return reason


def parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    value = re.sub(r'([+-]\d{2})(\d{2})$', r'\1:\2', value.replace('Z', '+00:00'))
    try:
        date = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # Camera-local metadata without an offset cannot safely be compared to UTC.
    # An empty camera clock often reads 1970; such a time is no recording time.
    if date.tzinfo is None or date.astimezone(timezone.utc).year < 1971:
        return None
    return date.astimezone(timezone.utc).timestamp()


def source_frame_rate(stream):
    """Use a nominal delivery rate, including slow/VFR/high-speed recordings."""
    rates = [number(stream.get(key)) for key in ('r_frame_rate', 'avg_frame_rate')]
    rates = [r for r in rates if 0 < r <= 1000]
    if not rates:
        frames, duration = number(stream.get('nb_frames')), number(stream.get('duration'))
        rates = [frames / duration] if frames > 0 and duration > 0 else [25.0]
    # A bogus very high r_frame_rate is common with variable frame rate video.
    rate = rates[1] if len(rates) > 1 and rates[0] > rates[1] * 1.5 else rates[0]
    nearest = min(SUPPORTED_TIMELINE_RATES, key=lambda option: abs(option - rate))
    if abs(nearest - rate) / nearest < RATE_SNAP_TOLERANCE:
        return nearest
    slower = [r for r in SUPPORTED_TIMELINE_RATES if r <= rate]
    return max(slower) if slower else min(SUPPORTED_TIMELINE_RATES)


def timeline_frame_rate(rows):
    if TIMELINE_FPS:
        chosen = min(SUPPORTED_TIMELINE_RATES, key=lambda option: abs(option - float(TIMELINE_FPS)))
        need(abs(chosen - float(TIMELINE_FPS)) < .01,
             'TIMELINE_FPS must be one of: %s', ', '.join('%g' % r for r in SUPPORTED_TIMELINE_RATES))
        return chosen
    return min(row['source_fps'] for row in rows)


def frame_rate_warnings(rows, fps):
    """Name source rates that cannot divide evenly into the timeline rate."""
    counts = defaultdict(int)
    def off(rate):
        """How far a rate is from a whole number of times the timeline rate."""
        times = max(1, round(rate / fps))
        return abs(rate / fps / times - 1)
    for row in rows:
        if off(row['source_fps']) < .0002:
            continue  # same rate, or 50 -> 25 / 59.94 -> 29.97: every 2nd frame, smooth
        counts[row['source_fps']] += 1
    def effect(rate):
        # 24 against 23.976, 30 against 29.97 and 60 against 59.94: 0.1% apart.
        return note('one frame in about 1000 skipped or repeated, which is hard to see'
                    if off(rate) < .002 else
                    'slight judder (frames are skipped or repeated)')
    return [note('%d clip(s) recorded at %g fps play on a %g fps timeline with %s. Record all cameras at the same '
                 'frame rate, or set TIMELINE_FPS at the top of the script.', n, rate, fps, effect(rate))
            for rate, n in sorted(counts.items())]


def monitor_format(fps):
    need(fps in SUPPORTED_TIMELINE_RATES, 'Unknown monitor frame rate: %s', fps)
    return 'HD 1080p ' + format(fps, 'g')


def managed_color_settings():
    return {'colorScienceMode': 'davinciYRGBColorManagedv2',
            'isAutoColorManage': '0',
            'rcmPresetMode': 'Custom',
            'separateColorSpaceAndGamma': '0',
            'colorSpaceTimeline': 'DaVinci WG/Intermediate',
            'colorSpaceOutput': 'Rec.709 Gamma 2.4',
            'inputDRT': 'DaVinci',
            'outputDRT': 'DaVinci',
            # Without this the output DRT dims and desaturates clips that are already
            # Rec.709 (75% grey 191 -> 159, measured); log and HLG clips don't change.
            'useInverseDRT': '1'}


def sony_sidecar(path, recorded, frames):
    """Use a nearby Sony XML only when it describes this exact recording."""
    name = path.stem + 'M01.XML'
    candidates = [path.with_name(name), path.parent.parent / name,
                  path.parent.parent.parent / name]
    candidates = [variant for xml in candidates for variant in
                  (xml, xml.with_suffix('.xml'), xml.with_name(path.stem + 'm01.xml'))]
    for xml in dict.fromkeys(candidates):
        if not xml.is_file():
            continue
        try:
            root = ET.parse(xml).getroot()
            sony = {x.get('name'): x.get('value') for x in root.iter()
                    if x.tag.split('}')[-1] == 'Item'}
            for x in root.iter():
                tag = x.tag.split('}')[-1]
                if tag == 'CreationDate':
                    sony['CreationDate'] = x.get('value')
                elif tag == 'Duration':
                    sony['Duration'] = x.get('value')
                elif tag == 'Device':
                    sony['manufacturer'] = x.get('manufacturer')
                    sony['model'] = x.get('modelName')
                    sony['serial'] = x.get('serialNo')
            if (sony.get('manufacturer') or '').lower() != 'sony':
                continue
            xml_time = parse_time(sony.get('CreationDate'))
            if recorded is not None and xml_time is not None and abs(recorded - xml_time) > 2:
                continue
            if frames and sony.get('Duration') and abs(frames - int(sony['Duration'])) > 1:
                continue
            return sony
        except (ET.ParseError, ValueError, OSError):
            continue
    return {}


def recording_app(tags, is_iphone):
    if not is_iphone:
        return ''
    software = str(tags.get('com.apple.quicktime.software') or tags.get('software') or '').strip()
    if 'blackmagic' in software.lower() or 'com.blackmagic-design.camera.dateRecorded' in tags:
        return 'Blackmagic Camera'
    if re.fullmatch(r'\d+(?:\.\d+)*', software):
        return 'iPhone Camera'
    return software or 'iPhone unknown app'


def strip_make(model, make):
    if make and model.lower().startswith(make.lower()):
        return model[len(make):].strip(' -_')
    return model


# Folders that cameras make themselves; they say nothing about which camera it was.
CARD_FOLDERS = re.compile(r'(private|m4root|clip|clips|sub|general|dcim|avchd|bdmv|stream|avf_info|xdroot|xavc|contents|'
                          r'video|videos|movie|movies|proxy|proxies|(?!\d+$)\d{3}\w{5})$', re.I)


def camera_folder(path):
    """The folder somebody made for a clip, without the folders cameras make on a card."""
    for folder in Path(path).parents:
        if folder.name and not CARD_FOLDERS.match(folder.name):
            return folder
    return Path(path).parent


def named_camera(folder):
    """'a' for a folder called A, Cam A or A-cam, '2' for Camera 2; None for any other name. A bare
    number says nothing: that can be a scene or a day."""
    name = re.sub(r'[ ._-]+', '', folder.name).casefold()
    short = re.sub(r'^cam(era)?|cam(era)?$', '', name)
    if short != name and re.fullmatch(r'[a-z]|\d{1,2}', short):
        return short
    return name if re.fullmatch(r'[a-h]', name) else None


def identify_camera(path, stream, tags, sony, rate):
    """Name a camera from its metadata. Returns (label, make, model, is_phone).

    Unknown cameras are grouped by folder and recording format, so two
    untagged cameras in one shoot do not merge into one track or sync group.
    """
    lens = clean(tags.get('com.blackmagic-design.camera.lensType'))
    make = clean(tags.get('com.apple.quicktime.make') or tags.get('make')
                 or tags.get('com.android.manufacturer') or tags.get('manufacturer'))
    model = clean(tags.get('com.apple.quicktime.model') or tags.get('model')
                  or tags.get('com.android.model'))
    brand = clean(tags.get('major_brand')).upper()
    if 'iphone' in ' '.join((make, model, lens)).lower():
        found = re.search(r'iPhone(?:\s+\d+)?(?:\s+(?:Pro(?:\s+Max)?|Plus|mini))?', ' '.join((model, lens, make)), re.I)
        label = found.group(0) if found else 'iPhone'
        return label, 'Apple', label, True
    if sony or brand.startswith('XAVC') or 'sony' in make.lower():
        name = clean(sony.get('model')) or strip_make(model, 'Sony')
        label = 'Sony' + (' ' + name if name else '')
        if name and sony.get('serial') and sony['serial'] not in ('4294967295', '0'):
            label += ' #' + sony['serial']
        return label, 'Sony', name, False
    if not make:
        haystack = ' '.join((clean(stream.get('tags', {}).get('handler_name')),
                             clean(tags.get('encoder')), clean(tags.get('firmware')))).lower()
        hints = (('gopro', 'GoPro'), ('dji', 'DJI'), ('insta360', 'Insta360'), ('canon', 'Canon'),
                 ('panasonic', 'Panasonic'), ('fujifilm', 'Fujifilm'), ('nikon', 'Nikon'))
        make = next((name for key, name in hints if key in haystack), '')
        if not make and brand == 'CAEP':
            make = 'Canon'
        if not make and any(k.startswith('com.blackmagic-design.camera.') for k in tags):
            make = 'Blackmagic Design'
    if make.islower():
        make = make.capitalize()
    model = strip_make(model, make)
    if make or model:
        label = ' '.join(x for x in (make, model) if x)
        phone = make.lower() in PHONE_MAKES or 'com.android.version' in tags
        return label, make, model, phone
    label = 'Camera (%s, %s %sx%s %gp)' % (camera_folder(path).name or 'top folder', stream.get('codec_name', 'video'),
                                         stream.get('width', '?'), stream.get('height', '?'), rate)
    return label, '', '', False


def inspect_audio_file(path, data):
    """A recorder or wireless mic file: sound only, and usually no recording time at all."""
    audio = any(s.get('codec_type') == 'audio' for s in data.get('streams', []))
    duration = number(data.get('format', {}).get('duration'))
    if not audio or path.suffix.lower() not in AUDIO_SUFFIXES or duration <= 0:
        return None, note('no video picture')
    return {'recorder': True, 'name': path.name, 'path': str(path.resolve()), 'key': path_key(path),
            'camera': 'Audio recorder (%s)' % (camera_folder(path).name or 'top folder'), 'make': '', 'camera_model': '',
            'camera_folder': camera_folder(path).name or 'top folder',
            'is_phone': False, 'audio': True, 'duration': duration, 'capture_app': '', 'timestamp': 0.0,
            'timestamp_source': 'none', 'source_fps': None}, None


def inspect(path, ffprobe):
    command = [ffprobe, '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)]
    result = run(command, 90, text=True)
    need(result.returncode == 0, 'Cannot analyse media: %s', path)
    data = json.loads(result.stdout)
    stream = next((s for s in data.get('streams', []) if s.get('codec_type') == 'video' and not s.get('disposition', {}).get('attached_pic')), None)
    if stream is None:
        return inspect_audio_file(path, data)
    rotation = next((s.get('rotation') for s in stream.get('side_data_list', []) if 'rotation' in s), stream.get('tags', {}).get('rotate', 0))
    w, h = int(number(stream.get('width'))), int(number(stream.get('height')))
    need(w > 0 and h > 0, 'No usable picture size: %s', path)
    aspect = number(str(stream.get('sample_aspect_ratio', '1:1')).replace(':', '/'), 1.0)
    w = round(w * (aspect if aspect > 0 else 1.0))
    if round(number(rotation)) % 180 == 90:
        w, h = h, w
    if w == h:
        return None, note('square video')
    if not VERTICAL and w < h:
        return None, note('portrait video (the Reels scripts use these)')
    sound = next((s for s in data.get('streams', []) if s.get('codec_type') == 'audio'), {})
    lead = note_sound_start(path.resolve(), stream, sound, data.get('format', {}))
    tags = dict(stream.get('tags') or {})
    tags.update(data.get('format', {}).get('tags') or {})
    recorded = None
    for key in ('com.blackmagic-design.camera.dateRecorded', 'com.apple.quicktime.creationdate', 'creation_time'):
        recorded = parse_time(tags.get(key))
        if recorded is not None:
            break
    sony = sony_sidecar(path, recorded, int(number(stream.get('nb_frames'))))
    rate = source_frame_rate(stream)
    camera, make, camera_model, is_phone = identify_camera(path, stream, tags, sony, rate)
    # XML contains Sony's local wall time. The MP4 UTC field is preferred because
    # it can be compared directly to other cameras' UTC creation time.
    if recorded is None and sony:
        recorded = parse_time(sony.get('CreationDate'))
    timestamp_source = 'metadata'
    if recorded is None:
        recorded = path.stat().st_mtime
        timestamp_source = 'file modification time (not verified capture time)'
    profile = None
    if sony:
        gamma = (sony.get('CaptureGammaEquation') or '').lower()
        gamut = (sony.get('CaptureColorPrimaries') or '').lower()
        if 's-log3' in gamma and 's-gamut3-cine' in gamut:
            profile = 'S-Gamut3.Cine/S-Log3'
        elif 's-log3' in gamma and 's-gamut3' in gamut:
            profile = 'S-Gamut3/S-Log3'
    duration = number(stream.get('duration')) or number(data.get('format', {}).get('duration'))
    if duration <= 0:
        frames, fallback = number(stream.get('nb_frames')), number(stream.get('avg_frame_rate')) or number(stream.get('r_frame_rate'))
        duration = frames / fallback if frames > 0 and fallback > 0 else 0
    need(duration > 0, 'No usable video duration: %s', path)
    # Trust the recorded transfer characteristic, not a folder name such as
    # "Phone with LUT": a stock phone camera can record HLG/Dolby Vision.
    primaries, transfer = stream.get('color_primaries'), stream.get('color_transfer')
    if profile is None and primaries == 'bt2020' and transfer == 'arib-std-b67':
        profile = 'Rec.2100 HLG (Scene)'
    elif profile is None and primaries == 'bt2020' and transfer == 'smpte2084':
        profile = 'Rec.2100 ST2084'
    # Many log cameras still tag their stream as Rec.709, so this is weak evidence.
    tagged_709 = primaries == 'bt709' and transfer == 'bt709'
    raw_rate = number(stream.get('r_frame_rate')) or number(stream.get('avg_frame_rate'))
    rate_warning = ''
    if raw_rate <= 0:
        rate_warning = note('Frame rate missing; a safe timeline rate was derived or 25 fps used.')
    elif raw_rate < 23.9 or raw_rate > 60.1:
        rate_warning = note('Unusual source frame rate %g fps; placed on a supported timeline rate without changing playback '
                            'speed.', raw_rate)
    return {'rate_warning': rate_warning, 'name': path.name, 'path': str(path.resolve()), 'key': path_key(path),
            'camera': camera, 'make': make, 'camera_model': camera_model, 'is_phone': is_phone,
            'camera_folder': '' if make or camera_model else camera_folder(path).name or 'top folder',
            'capture_app': recording_app(tags, camera.startswith('iPhone')),
            'apple_core_media': 'Core Media Video' in str(stream.get('tags', {}).get('handler_name', '')),
            'timestamp': recorded, 'timestamp_source': timestamp_source, 'duration': duration, 'sound_lead': lead,
            'sound_end': lead + number(sound['duration']) if number(sound.get('duration')) > 0 else None,
            'audio': any(s.get('codec_type') == 'audio' for s in data.get('streams', [])),
            'profile': profile, 'tagged_709': tagged_709, 'sony_metadata': sony,
            'source_fps': rate, 'orientation': 'landscape' if w > h else 'portrait'}, None


def same_folder_and_day(row, rows):
    parent = Path(row['path']).parent
    day = datetime.fromtimestamp(row['timestamp'], timezone.utc).date()
    return [other for other in rows if other is not row
            and Path(other['path']).parent == parent
            and datetime.fromtimestamp(other['timestamp'], timezone.utc).date() == day]


def reconcile_missing_camera_metadata(rows):
    """Use unambiguous, same-day sibling recordings when one file lost tags.

    A missing Sony XML or a Core Media export must not become a new camera
    whose audio can never overlap recordings from its real camera.
    """
    warnings = []
    for row in rows:
        # Brand known, model lost (e.g. Sony MP4 without its XML).
        if not row['make'] or row['camera'] != row['make']:
            continue
        verified = [o for o in same_folder_and_day(row, rows)
                    if o['make'] == row['make'] and o['camera'] != o['make']]
        models = {other['camera'] for other in verified}
        if len(models) != 1:
            continue
        row['camera'] = models.pop()
        row['camera_model'] = verified[0]['camera_model']
        warnings.append(note('Camera model for %s taken from recordings in the same folder on the same day.', row['name']))
    for row in rows:
        if (row['make'] or not row.get('apple_core_media')
                or row.get('timestamp_source', 'metadata') != 'metadata'):
            continue
        verified = [o for o in same_folder_and_day(row, rows) if o['camera'].startswith('iPhone')]
        cameras = {other['camera'] for other in verified}
        if len(cameras) != 1:
            continue
        row.update(camera=cameras.pop(), make='Apple', is_phone=True,
                   camera_model=verified[0]['camera_model'])
        apps = {other['capture_app'] for other in verified}
        if len(apps) == 1:
            row['capture_app'] = apps.pop()
        warnings.append(note('Camera model for %s taken from Core Media recordings in the same folder on the same day.', row['name']))
    return warnings


def heard_together(first, second, ffmpeg, budget):
    """Whether two groups of clips recorded the same sound, so two cameras ran at once.

    One matching pair is no proof: on 406 pairs of real clips from one phone (sanding, sawing) two
    matched by chance, with a waveform score of 0.22 and 0.28, and real matches start at 0.33. Two
    pairs must therefore agree on the same clock difference. budget: [comparisons left].
    """
    options = sorted(((min(a['duration'], b['duration']), a['path'], b['path'], a, b) for a in first for b in second
                      if a['audio'] and b['audio'] and min(a['duration'], b['duration']) >= 4
                      and abs(a['timestamp'] - b['timestamp']) <= MAX_CLOCK_ERROR_SECONDS), reverse=True, key=lambda o: o[:3])
    differences = []
    for shortest, _, _, a, b in options[:12]:
        if budget[0] <= 0:
            break
        budget[0] -= 1
        try:
            coarse = [[(x + y) / 2 for x, y in zip(e[::2], e[1::2])] for e in (envelope(a['path'], ffmpeg), envelope(b['path'], ffmpeg))]
            match = match_envelopes(coarse[0], coarse[1], audio_overlap_floor(shortest), hz=5)
            fine = match and match[0] >= MIN_WIDE_SCORE and precise_audio_position(a, b, b['timestamp'] - match[1], ffmpeg)
        except RECOVERABLE:
            continue
        if fine:
            difference = fine[1] - a['timestamp']
            if any(abs(difference - d) <= 2 for d in differences):
                return True
            differences.append(difference)
    return False


def separate_equal_cameras(rows, ffmpeg, warnings):
    """Keep two cameras of the same model apart when their files carry no serial number.

    One name used to mean one camera, one clock and one angle. Clips of the same model in different
    folders are two cameras when the folders name them (Camera A, Camera B), when two clips overlap
    in time, or when two pairs of clips recorded the same sound. Folders that name a camera come
    first, so that a folder with loose clips can't join them. Without a sign of two cameras the
    clips stay one camera, for example one phone with a folder per scene: a camera wrongly split in
    two would be synced to itself, which is worse than a wrongly shared clock. The report mentions
    it whenever the clips can have been recorded at the same time.
    """
    models = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if ' #' not in row['camera']:
            models[row['camera']][camera_folder(row['path'])].append(row)
    def clocked(*clips):
        return all(clip.get('timestamp_source', 'metadata') == 'metadata' for clip in clips)
    def apart(a, b):
        """Seconds between two recordings, by the clocks of their cameras; below 0 they overlap."""
        return max(a['timestamp'], b['timestamp']) - min(a['timestamp'] + a['duration'], b['timestamp'] + b['duration'])
    def overlap(first, second):
        return any(apart(a, b) < -2 and (a['name'], round(a['duration'], 2)) != (b['name'], round(b['duration'], 2))
                   for a in first for b in second if clocked(a, b))
    def possible(first, second):
        """The clips that can have run at the same time, if one clock is as wrong as the sync allows for."""
        return [clip for a in first for b in second if not clocked(a, b) or apart(a, b) <= MAX_CLOCK_ERROR_SECONDS
                for clip in (a, b)]
    for model, folders in sorted(models.items()):
        if len(folders) < 2:
            continue
        label = shown(model, model_name(next(iter(folders.values()))[0]))
        units, proof, budget = [], set(), [60]
        for folder in sorted(folders, key=lambda f: (named_camera(f) is None, str(f))):
            clips, fitting = folders[folder], []
            for unit in units:
                known = [clip for f in unit for clip in folders[f]]
                names = {named_camera(f) for f in unit + [folder]}
                if None not in names and len(names) > 1:
                    continue
                if overlap(clips, known):
                    proof.add('were recorded at the same time')
                elif heard_together(clips, known, ffmpeg, budget):
                    proof.add('hold the same sound')
                else:
                    fitting.append((min(apart(a, b) for a in clips for b in known), len(fitting), unit))
            if fitting:
                min(fitting)[2].append(folder)   # nearest in time
            else:
                units.append([folder])
        if len(units) > 1:
            tops = [unit[0].name for unit in units]
            for unit in units:
                name = unit[0].name if tops.count(unit[0].name) == 1 else unit[0].parent.name + '/' + unit[0].name
                for folder in unit:
                    for row in folders[folder]:
                        row.update(camera='%s (%s)' % (model, name), camera_folder=name)
            if proof:
                warnings.append(note('%s: clips in the folders %s %s, so they count as %d cameras. Was it one camera (with the '
                                     'same music twice, for example)? Put its clips in one folder.',
                                     label, name_some(note('"%s"', f.name) for f in sorted(folders, key=str)),
                                     note(' and '.join(sorted(proof))), len(units)))
        for unit in units:
            if len({named_camera(f) for f in unit} - {None}) == 1 and all(named_camera(f) for f in unit):
                continue   # Day 1/Camera A and Day 2/Camera A: the folders say it is one camera
            unsure = {clip['path']: clip['name'] for i, f in enumerate(unit) for g in unit[i + 1:]
                      for clip in possible(folders[f], folders[g])}
            if not unsure:
                continue
            loose = [f for f in unit if not named_camera(f)]
            advice = (note('Name the folders Camera A and Camera B, and run the script again.') if len(loose) == len(unit) else
                      note('Move the clips in %s to the folder of the camera that made them, and run the script again.',
                           name_some(note('"%s"', f.name) for f in loose)))
            warnings.append(note('%s: the clips in the folders %s count as one camera, because nothing proves that there were '
                                 'two (%s). Did you use two cameras of this model? %s',
                                 label, name_some(note('"%s"', f.name) for f in unit), name_some(unsure.values()), advice))


# Files whose sound does not start with the picture: {path: (seconds the sound starts after the
# picture, seconds the file starts before the picture)}. Filled by inspect(). FFmpeg hands over
# sound from its first sample on; every measurement below counts from the first picture.
SOUND_START = {}
MIN_SOUND_LEAD = .001   # the files themselves store it in milliseconds; clip_checks decides what to report


def note_sound_start(path, picture, sound, container):
    """Remember a sound track that starts at another moment than the picture. Returns the difference."""
    video, audio = number(picture.get('start_time'), None), number(sound.get('start_time'), None)
    SOUND_START.pop(str(path), None)
    if video is None or audio is None:
        return 0.0
    lead = round(audio - video, 6)   # FFprobe gives microseconds; 1.001 - 1.000 is just below .001 in floating point
    if abs(lead) < MIN_SOUND_LEAD:
        return 0.0
    first = number(container.get('start_time'), None)
    SOUND_START[str(path)] = (lead, max(0.0, video - (min(video, audio) if first is None else first)))
    return lead


def from_picture_start(values, path, rate, empty=0.0):
    """Shift measured values, `rate` per second, so that the first one belongs to the first picture."""
    lead = SOUND_START.get(str(path), (0.0,))[0]
    count = round(abs(lead) * rate)
    if lead <= 0:
        return values[count:]
    silence = [empty] * count
    return (array('f', silence) if isinstance(values, array) else silence) + values


def envelope(path, ffmpeg, seconds_limit=1800):
    """Loudness, ENVELOPE_HZ values per second, of sound up to 200 Hz."""
    command = [ffmpeg, '-v', 'error', '-i', str(path), '-map', '0:a:0', '-vn',
               '-ac', '1', '-ar', str(SAMPLE_RATE), '-t', str(seconds_limit), '-f', 'f32le', '-']
    raw = cached_audio(command, path, max(120, seconds_limit // 3))
    samples = array('f')
    samples.frombytes(raw[:len(raw) // 4 * 4])
    samples = array('f', (x if math.isfinite(x) else 0.0 for x in samples))
    samples = from_picture_start(samples, path, SAMPLE_RATE)
    stride = SAMPLE_RATE // ENVELOPE_HZ
    out = []
    for i in range(0, len(samples) - stride + 1, stride):
        rms = sum(float(x) * float(x) for x in samples[i:i + stride]) / stride
        out.append(math.log1p(rms * 10000))
    return out


def fft(values, inverse=False):
    """Small dependency-free radix-2 FFT used for audio envelope correlation."""
    a = [complex(x) for x in values]
    n = len(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    width = 2
    while width <= n:
        angle = (2 if inverse else -2) * math.pi / width
        step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, width):
            omega = 1 + 0j
            half = width // 2
            for j in range(start, start + half):
                top = a[j]
                bottom = a[j + half] * omega
                a[j], a[j + half] = top + bottom, top - bottom
                omega *= step
        width *= 2
    if inverse:
        return [x / n for x in a]
    return a


def match_envelopes(a, b, min_overlap=MIN_MATCH_OVERLAP, hz=ENVELOPE_HZ,
                    expected_lag=None, lag_tolerance=None, others=None):
    """Return (Pearson score, lag seconds, overlap seconds); lag indexes a against b.

    others: a list that receives every other position that scores MIN_WIDE_SCORE or more, best first, each
    at least PEAK_SECONDS away from every better one. A repeated sound, such as two takes to the same
    music, fits more than once. None is left out here: a better score doesn't mean that the waveform fits.
    """
    if len(a) < min_overlap * hz or len(b) < min_overlap * hz:
        return None
    if expected_lag is not None:
        lags = range(math.ceil((expected_lag - lag_tolerance) * hz),
                     math.floor((expected_lag + lag_tolerance) * hz) + 1)
        if len(lags) * min(len(a), len(b)) <= 4_000_000:
            return local_match(a, b, lags, min_overlap, hz, others)
    n = 1 << (len(a) + len(b) - 2).bit_length()
    fa = fft(a + [0] * (n - len(a)))
    fb = fft(list(reversed(b)) + [0] * (n - len(b)))
    conv = fft([x * y for x, y in zip(fa, fb)], True)
    def sums(x):
        s, q = [0.0], [0.0]
        for v in x:
            s.append(s[-1] + v)
            q.append(q[-1] + v * v)
        return s, q
    sa, qa = sums(a)
    sb, qb = sums(b)
    best, good = None, []
    for ix in range(len(a) + len(b) - 1):
        lag = ix - len(b) + 1
        if expected_lag is not None and abs(lag / hz - expected_lag) > lag_tolerance:
            continue
        ai, az = max(0, lag), min(len(a), lag + len(b))
        bi, bz = ai - lag, az - lag
        count = az - ai
        if count < min_overlap * hz:
            continue
        suma, sumb = sa[az] - sa[ai], sb[bz] - sb[bi]
        va = qa[az] - qa[ai] - suma * suma / count
        vb = qb[bz] - qb[bi] - sumb * sumb / count
        if va <= .01 or vb <= .01:
            continue
        score = (conv[ix].real - suma * sumb / count) / math.sqrt(va * vb)
        if best is None or score > best[0]:
            best = (score, lag / hz, count / hz)
        if score >= MIN_WIDE_SCORE:
            good.append((score, lag / hz, count / hz))
    add_peaks(best, good, others)
    return best


def add_peaks(best, good, others):
    """Put the positions of match_envelopes that are not next to a better one in `others`, if that is a list."""
    if others is None or not best:
        return
    taken = {math.floor(best[1] / PEAK_SECONDS): best[1]}   # at most one position fits in each stretch
    for fit in sorted(good, reverse=True):
        spot = math.floor(fit[1] / PEAK_SECONDS)
        if all(abs(fit[1] - taken.get(near, math.inf)) >= PEAK_SECONDS for near in (spot - 1, spot, spot + 1)):
            taken[spot] = fit[1]
            others.append(fit)


def local_match(a, b, lags, min_overlap, hz, others=None):
    """The same Pearson score as match_envelopes, computed directly for a few lags."""
    best, good = None, []
    for lag in lags:
        ai, az = max(0, lag), min(len(a), lag + len(b))
        count = az - ai
        if count < min_overlap * hz:
            continue
        xa, xb = a[ai:az], b[ai - lag:az - lag]
        suma, sumb = math.fsum(xa), math.fsum(xb)
        va = math.fsum(x * x for x in xa) - suma * suma / count
        vb = math.fsum(x * x for x in xb) - sumb * sumb / count
        if va <= .01 or vb <= .01:
            continue
        score = (math.fsum(map(operator.mul, xa, xb)) - suma * sumb / count) / math.sqrt(va * vb)
        if best is None or score > best[0]:
            best = (score, lag / hz, count / hz)
        if score >= MIN_WIDE_SCORE:
            good.append((score, lag / hz, count / hz))
    add_peaks(best, good, others)
    return best


def audio_overlap_floor(duration):
    """How much shared sound a place needs before a clip of this length can be put there."""
    return min(20.0, max(MIN_WAVEFORM_OVERLAP, duration * .7))


def confirmed_single_anchor(candidates, ffmpeg, tries=6, ordered=False):
    """Clock offset for a camera without matches from two clips, e.g. one long take.

    A single loudness match is not proof: on 155 real clips, chance matches
    scored as high as true ones (up to 0.91). The 1 kHz waveform check told them
    apart completely (55 of 55 true matches confirmed, 0 of 90 chance matches),
    so one match only counts when the waveform confirms it.

    Not solved (test shoot 10 Nov 2026): a 7.7 s iPhone selfie clip with voice
    processing fails the waveform check, and its fine loudness curve matched
    other takes of the same lines almost as well (0.81 against 0.82). Such a clip
    keeps its clock and the report asks to check it; a guess would be worse.
    """
    ranked = list(candidates) if ordered else sorted(
        candidates, key=lambda c: c['score'] * min(c['overlap'], 30), reverse=True)[:tries]
    for candidate in ranked:
        source, reference = candidate['source'], candidate['reference']
        position = reference['timestamp'] - candidate['lag']
        try:
            fine = precise_audio_position(source, reference, position, ffmpeg)
        except RECOVERABLE:
            continue
        if fine:
            return {'offset': fine[1] - source['timestamp'], 'source_time': source['timestamp'],
                    'matches': [candidate], 'confirmed_by': 'waveform'}
    return None


def pcm_window(path, ffmpeg, start, seconds, sample_rate=1000, filters=None):
    """Samples of a stretch of sound; `start` counts from the first picture."""
    start, waiting = max(0, start), 0.0
    if str(path) in SOUND_START:
        lead, before = SOUND_START[str(path)]
        waiting = min(seconds, max(0.0, lead - start))   # nothing recorded yet: silence
        start, seconds = start + waiting + before, seconds - waiting
        if seconds <= 0:
            return [0.0] * round(waiting * sample_rate)
    # Not "-ss 0": FFmpeg then also plays the 21 ms before the real start of AAC sound. And not "-ss 2.4e-07", a rounding difference
    # between two times of day: FFmpeg can't read that, and then the sound would count as unreadable.
    command = [ffmpeg, '-v', 'error'] + (['-ss', str(start)] if start >= .0001 else []) + ['-i', str(path),
               '-map', '0:a:0', '-vn'] + (['-af', filters] if filters else []) + [
               '-ac', '1', '-ar', str(sample_rate), '-t', str(seconds), '-f', 'f32le', '-']
    raw = cached_audio(command, path, 120)
    samples = array('f')
    samples.frombytes(raw[:len(raw) // 4 * 4])
    samples = array('f', (x if math.isfinite(x) else 0.0 for x in samples))
    return [0.0] * round(waiting * sample_rate) + list(samples)


def window_position(source, reference, coarse_position, source_seek, length, ffmpeg):
    """Position of a source according to one stretch of its sound: (waveform score, position) or None."""
    predicted = coarse_position - reference['timestamp'] + source_seek
    reference_seek = max(0.0, predicted - 2.0)
    if predicted + length <= 0 or reference_seek >= reference['duration']:
        return None
    a = pcm_window(source['path'], ffmpeg, source_seek, length)
    b = pcm_window(reference['path'], ffmpeg, reference_seek, length + 4)
    if not a or not b:
        return None
    match = match_envelopes(a, b, min(8.0, length * .65), hz=1000,
                            expected_lag=reference_seek - predicted,
                            lag_tolerance=FINE_SECONDS)
    if match and match[0] >= WAVEFORM_SCORE:
        position = reference['timestamp'] + reference_seek - match[1] - source_seek
        if abs(position - coarse_position) <= FINE_SECONDS:
            return match[0], position
    return None


def precise_audio_position(source, reference, coarse_position, ffmpeg):
    """Refine an established energy match with signed waveforms at 1 kHz."""
    relative = coarse_position - reference['timestamp']
    candidates = []
    # Compare inside the part both recordings share, wherever that sits in the source.
    overlap_start = max(0.0, -relative)
    overlap_end = min(source['duration'], reference['duration'] - relative)
    if round(overlap_end - overlap_start, 3) < MIN_WAVEFORM_OVERLAP:   # times of day leave 2.9999998 of exactly 3 s
        return None
    windows = [overlap_start]
    if overlap_end - overlap_start > 45:
        windows.append(overlap_start + (overlap_end - overlap_start) / 2 - 10)
    for source_seek in windows:
        found = window_position(source, reference, coarse_position, source_seek,
                                min(20.0, overlap_end - source_seek), ffmpeg)
        if found:
            candidates.append(found)
    return max(candidates) if candidates else None


SPECTRAL_RATE = 2000
SPECTRAL_WINDOW = 256
SPECTRAL_HOP = 50
SPECTRAL_BANDS = ((50, 130), (130, 220), (220, 350),
                  (350, 500), (500, 700), (700, 950))


def spectral_features(path, ffmpeg, start, seconds):
    """Short-time frequency bands survive differing camera microphones better than RMS."""
    samples = pcm_window(path, ffmpeg, start, seconds, SPECTRAL_RATE)
    taper = [.5 - .5 * math.cos(2 * math.pi * i / (SPECTRAL_WINDOW - 1))
             for i in range(SPECTRAL_WINDOW)]
    bands = [[] for _ in SPECTRAL_BANDS]
    for start_sample in range(0, len(samples) - SPECTRAL_WINDOW, SPECTRAL_HOP):
        spectrum = fft([samples[start_sample + i] * taper[i]
                        for i in range(SPECTRAL_WINDOW)])
        powers = [z.real * z.real + z.imag * z.imag
                  for z in spectrum[:SPECTRAL_WINDOW // 2 + 1]]
        for index, (low, high) in enumerate(SPECTRAL_BANDS):
            first = max(1, round(low * SPECTRAL_WINDOW / SPECTRAL_RATE))
            last = min(len(powers), round(high * SPECTRAL_WINDOW / SPECTRAL_RATE))
            bands[index].append(math.log1p(sum(powers[first:last]) / (last - first)))
    return bands


def spectral_match(source, reference, expected_frame, search_frames):
    """Find a unique peak across frequency bands, rejecting repeated sounds."""
    length = len(source[0])
    if length < 120 or any(len(x) != length for x in source):
        return None
    source_stats = [(sum(x), sum(v * v for v in x)) for x in source]
    ref_stats = []
    for band in reference:
        sums, squares = [0.0], [0.0]
        for value in band:
            sums.append(sums[-1] + value)
            squares.append(squares[-1] + value * value)
        ref_stats.append((sums, squares))
    candidates = []
    for offset in range(expected_frame - search_frames,
                        expected_frame + search_frames + 1):
        if offset < 0 or offset + length > len(reference[0]):
            continue
        score, used = 0.0, 0
        for index, band in enumerate(source):
            suma, qa = source_stats[index]
            sums, squares = ref_stats[index]
            sumb = sums[offset + length] - sums[offset]
            qb = squares[offset + length] - squares[offset]
            va = qa - suma * suma / length
            vb = qb - sumb * sumb / length
            if va <= 1e-6 or vb <= 1e-6:
                continue
            dot = sum(a * b for a, b in zip(band, reference[index][offset:offset + length]))
            score += (dot - suma * sumb / length) / math.sqrt(va * vb)
            used += 1
        if used:
            candidates.append((score / used, offset))
    if not candidates:
        return None
    best_score, best_frame = max(candidates)
    runner_up = max((score for score, frame in candidates
                     if abs(frame - best_frame) * SPECTRAL_HOP / SPECTRAL_RATE > .5),
                    default=-1.0)
    if best_score < .24 or best_score - runner_up < .08 or best_score < 1.5 * max(runner_up, .03):
        return None
    return best_score, best_frame, runner_up


def spectral_audio_position(source, reference, coarse_position, ffmpeg):
    """Resolve weak waveform cases to one video frame using shared sound spectrum."""
    relative = coarse_position - reference['timestamp']
    source_seek = max(0.0, -relative + 1.0)
    predicted = relative + source_seek
    # File clocks are already calibrated by several independent matches.
    # A larger search can lock onto a repeated noise several seconds away.
    margin = 1.5
    if predicted < 0 or predicted >= reference['duration'] - 3:
        return None
    length = min(25.0, source['duration'] - source_seek,
                 reference['duration'] - predicted - margin)
    if length < 4.0:
        return None
    reference_seek = max(0.0, predicted - margin)
    reference_length = min(reference['duration'] - reference_seek,
                           predicted - reference_seek + length + margin)
    a = spectral_features(source['path'], ffmpeg, source_seek, length)
    b = spectral_features(reference['path'], ffmpeg, reference_seek, reference_length)
    expected = round((predicted - reference_seek) * SPECTRAL_RATE / SPECTRAL_HOP)
    match = spectral_match(a, b, expected, round(margin * SPECTRAL_RATE / SPECTRAL_HOP))
    if not match:
        return None
    score, offset, runner = match
    position = reference['timestamp'] + reference_seek + offset * SPECTRAL_HOP / SPECTRAL_RATE - source_seek
    if abs(position - coarse_position) > margin:
        return None
    return score, position, runner


def choose_reference_camera(rows, warnings):
    """The sync reference: the preferred camera, else the dedicated camera with most audio.

    Long coverage gives the most reliable sync; which camera you hear is decided
    later by measuring sound quality (rank_audio).
    """
    totals = defaultdict(float)
    phones = set()
    for row in rows:
        if row['audio']:
            totals[row['camera']] += row['duration']
            if row['is_phone']:
                phones.add(row['camera'])
    if not totals:
        return None
    wanted = PREFERRED_AUDIO_CAMERA.strip().lower()
    if wanted:
        matches = [camera for camera in totals if wanted in camera.lower()]
        if matches:
            return max(matches, key=totals.get)
    dedicated = [camera for camera in totals if camera not in phones]
    return max(dedicated or list(totals), key=totals.get)


def local_time(timestamp):
    """Local wall time; Windows refuses timestamps around 1970 and far in the future."""
    try:
        return datetime.fromtimestamp(timestamp)
    except (OSError, OverflowError, ValueError):
        return datetime(1970, 1, 1) + timedelta(seconds=min(max(timestamp, 0), 1e11))


def shoot_days(rows):
    """Local calendar day per clip; a shoot that runs past midnight keeps the day it began."""
    days, by_camera = {}, defaultdict(list)
    for row in rows:
        by_camera[row['camera']].append(row)
    for clips in by_camera.values():
        day, end = None, None
        for row in sorted(clips, key=lambda r: (r['timestamp'], r['path'])):
            if end is None or row['timestamp'] > end + SYNC_DAY_GAP_HOURS * 3600:
                day = local_time(row['timestamp']).date()
                end = row['timestamp']
            end = max(end, row['timestamp'] + row['duration'])
            days[row['path']] = day
    return days


def shared_seconds(start, duration, reference):
    return (min(start + duration, reference['timestamp'] + reference['duration'])
            - max(start, reference['timestamp']))


def overlaps_reference(source, references, offset, tolerance=0.0):
    floor = audio_overlap_floor(source['duration'])
    return any(shared_seconds(source['timestamp'] + offset, source['duration'], ref) >= floor - tolerance
               for ref in references)


def day_votes(sources, references, offsets, sound, others_out=None):
    """Test each candidate clock on each clip of one camera-day; a clip votes once, for its best fit.

    offsets: (offset, search tolerance in seconds) pairs. Every other fit that
    passes the score goes to `others`, for the waveform check of a single take.
    """
    votes, others = {}, []
    for source in sources:
        floor = audio_overlap_floor(source['duration'])
        minimum = .60 if source['duration'] < 30 else .50
        best = None
        for offset, tolerance in offsets:
            start = source['timestamp'] + offset
            for ref in references:
                if shared_seconds(start, source['duration'], ref) < floor - tolerance:
                    continue
                match = match_envelopes(sound(source), sound(ref), floor,
                                        expected_lag=ref['timestamp'] - start, lag_tolerance=tolerance)
                if not match or match[0] < minimum:
                    continue
                score, lag, overlap = match
                fit = {'source': source, 'reference': ref, 'score': score, 'lag': lag,
                       'overlap': overlap, 'offset': ref['timestamp'] - source['timestamp'] - lag}
                others.append(fit)
                if best is None or score * min(overlap, 30) > best['score'] * min(best['overlap'], 30):
                    best = fit
        if best:
            votes[source['path']] = best
    if others_out is not None:
        others_out.extend(f for f in others if all(f is not v for v in votes.values()))
    return votes


def other_place(offsets):
    """The rival to name in the report: the one on the camera's own clock if there is one, else the strongest."""
    return next((o for o in offsets if abs(o) <= OWN_CLOCK_SECONDS), offsets[0] if offsets else None)


def consensus_anchor(votes, ffmpeg=None):
    """The clock offset that most independent clips agree on, if it clearly beats the next one.

    A tie is broken by the 1 kHz waveform check (see confirmed_single_anchor), and by nothing else.
    The clock of another day can't do it: somebody may have set the camera in between.
    """
    groups = []
    for vote in sorted(votes, key=lambda v: v['score'] * min(v['overlap'], 30), reverse=True):
        group = next((g for g in groups if abs(g[0]['offset'] - vote['offset']) <= 1.5), None)
        if group is None:
            groups.append([vote])
        elif all(v['source']['path'] != vote['source']['path'] for v in group):
            group.append(vote)
    def weight(group):
        return sum(v['score'] * min(v['overlap'], 30) for v in group)
    def proven(group):
        if len(group) < 2:
            return False
        return not (len(group) == 2 and group[0]['reference']['path'] == group[1]['reference']['path']
                    and min(v['score'] for v in group) < .75)
    def middle(group, field):
        values = sorted(field(v) for v in group)
        return values[len(values) // 2]
    ranked = sorted((g for g in groups if proven(g)), key=weight, reverse=True)
    if not ranked:
        return None
    best = ranked[0]
    rivals = [g for g in ranked[1:] if weight(g) * 1.3 > weight(best)]
    if rivals:
        confirmed = [g for g in [best] + rivals if ffmpeg and waveform_confirms(g, ffmpeg)]
        if len(confirmed) == 1:
            best, rivals = confirmed[0], []
    others = [middle(g, lambda v: v['offset']) for g in rivals]
    runner_up = other_place(others)
    return {'offset': middle(best, lambda v: v['offset']),
            'source_time': middle(best, lambda v: v['source']['timestamp']),
            'matches': best, 'ambiguous': bool(rivals), 'runner_up': runner_up,
            'runner_up_matches': rivals[others.index(runner_up)] if rivals else []}


def waveform_confirms(group, ffmpeg, tries=3):
    for vote in sorted(group, key=lambda v: v['score'], reverse=True)[:tries]:
        try:
            if precise_audio_position(vote['source'], vote['reference'],
                                      vote['reference']['timestamp'] - vote['lag'], ffmpeg):
                return True
        except RECOVERABLE:
            continue
    return False


class TooMany(Exception):
    """More positions fit by loudness than can be checked."""


def only_loose_clips(rivals, proof):
    """Whether these rivals are isolated clips rather than a competing clock for the whole day.

    On a long shoot with sawing or sanding, a few unrelated clips can match another moment by chance.
    When at least DAY_PROOF_CLIPS other clips prove the chosen clock by waveform across at least
    DAY_PROOF_REFERENCES reference clips, isolated rivals at unrelated offsets put only those clips in doubt.
    Two distinct clips pointing within SAME_CLOCK_SECONDS of the same other clock (e.g. repeated music),
    or more than 20% of proven clips having rivals, put the whole day in doubt.
    """
    clean = [reference for path, reference in proof.items() if path not in rivals]
    if (len(clean) < DAY_PROOF_CLIPS or len(set(clean)) < DAY_PROOF_REFERENCES
            or len(rivals) > max(3, len(clean) // 5)):
        return False
    for other in (lambda pair: pair[1], lambda pair: pair[1] - pair[0]):
        clocks = sorted((other(pair), path) for path, pairs in rivals.items() for pair in pairs)
        if any(one[1] != two[1] and round(two[0] - one[0], 3) <= SAME_CLOCK_SECONDS for one, two in zip(clocks, clocks[1:])):
            return False
    return True


def settle_rivals(anchor, fits, references, sound, ffmpeg, *, placed=None, day=(), proof=None):
    """Check the strongest competing clocks from the wide search with 1 kHz waveform checks.

    Two takes to the same playback track sound alike: loudness and waveform can both agree with
    the wrong take. On a short shoot (< DAY_PROOF_CLIPS waveform-confirmed clips or < DAY_PROOF_REFERENCES
    reference clips), the first confirmed rival >= RIVAL_SECONDS away puts the whole day in doubt.
    On a strongly proven day, multi-clip competing clusters are checked first and isolated single-clip
    rivals stay per-clip doubt so scattered machine noise never mutes/unmutes a whole proven day.
    Bounded by RIVAL_CLUSTERS and WAVEFORM_CHECKS so analysis stays fast on all-day shoots.
    """
    if not anchor or (anchor.get('ambiguous') and not anchor.get('runner_up_matches')):
        return anchor
    clips = {source['path']: source for source in [f['source'] for f in list(anchor['matches']) + list(fits)] + list(day)}
    chosen = {f['source']['path']: f for f in anchor['matches']}
    middle = next((f for f in anchor['matches'] if f['offset'] == anchor['offset']), anchor['matches'][0])
    checked, places, unread, later, kept = {}, dict(placed or {}), [], {}, set()
    rivals, proof = [], {} if anchor.get('ambiguous') else proof or {}
    proven_day = len(proof) >= DAY_PROOF_CLIPS and len(set(proof.values())) >= DAY_PROOF_REFERENCES
    def measured(fit):
        """The offset of this fit according to the 1 kHz waveform, or None when it doesn't confirm it."""
        source, reference = fit['source'], fit['reference']
        key = (source['path'], reference['path'], round(fit['lag'], 1))
        if key not in checked:
            if len(checked) >= WAVEFORM_CHECKS:
                raise TooMany
            checked[key] = None
            fine = precise_audio_position(source, reference, reference['timestamp'] - fit['lag'], ffmpeg)
            if fine:
                checked[key] = fine[1] - source['timestamp']
        return checked[key]
    def distance(offset, fit):
        """How far this offset is from the place of the clip of this fit, in whole milliseconds."""
        path = fit['source']['path']
        if path not in places:
            try:
                place = measured(chosen.get(path, middle))
            except RECOVERABLE:
                place = None
            places[path] = anchor['offset'] if place is None else place
        return round(abs(offset - places[path]), 3)
    def limit(fit):
        """From how far on this place is a rival, or can become one."""
        moves = placed and len(references) > 1 and fit['reference']['path'] != fit['source'].get('sync_parent')
        return round(RIVAL_SECONDS - (REFERENCE_APART_SECONDS if moves else 0), 3)
    def elsewhere(fit):
        return distance(fit['offset'], fit) >= limit(fit) - FINE_SECONDS
    def keep(kind, fit, offset):
        source, reference = fit['source'], fit['reference']
        mark = kind, source['path'], reference['path'], round(offset, 2)
        if mark not in kept:
            kept.add(mark)
            later.setdefault(source['path'], {'found': [], 'unread': []})[kind].append(
                {'clip': reference, 'after': source['timestamp'] + offset - reference['timestamp']})
    def confirmed(candidates, max_tries=None):
        """Check candidates strongest first; return True as soon as rivals put the whole day in doubt."""
        ranked = sorted(filter(elsewhere, candidates), key=lambda f: f['score'] * min(f['overlap'], 30), reverse=True)
        for fit in ranked[:max_tries] if max_tries else ranked:
            try:
                offset = measured(fit)
            except RECOVERABLE:
                if distance(fit['offset'], fit) >= RIVAL_SECONDS - FINE_SECONDS:
                    unread.append(fit)
                else:
                    keep('unread', fit, fit['offset'])
                continue
            if offset is None or distance(offset, fit) < limit(fit):
                continue
            if distance(offset, fit) < RIVAL_SECONDS:
                keep('found', fit, offset)
                continue
            rivals.append(dict(fit, offset=offset))
            pairs = defaultdict(list)
            for rival in rivals:
                pairs[rival['source']['path']].append((places[rival['source']['path']], rival['offset']))
            if not only_loose_clips(pairs, proof):
                return True
        return False
    def doubt(found, **more):
        """The anchor in doubt because of these fits, the first one of each clip."""
        apart = {}
        for fit in found:
            path = fit['source']['path']
            apart.setdefault(path, (places[path], fit['offset'], fit['reference']['path']))
        return dict(anchor, ambiguous=True, runner_up=found[0]['offset'], measured=apart, **more)
    try:
        if anchor.get('ambiguous'):
            return doubt(rivals) if confirmed(anchor['runner_up_matches']) else anchor
        far = [fit for fit in filter(elsewhere, fits) if fit['overlap'] >= audio_overlap_floor(fit['source']['duration'])]
        by_place = defaultdict(list)
        for fit in far:
            by_place[math.floor(fit['offset'] / 1.5)].append(fit)
        clusters = sorted(clock_clusters(far), key=lambda k: abs(k[0]['offset']) > OWN_CLOCK_SECONDS)
        if proven_day:
            # On a strongly proven day (10+ waveform-confirmed clips across 3+ refs), only a multi-clip
            # competing cluster can represent another take (e.g. repeated music), not scattered machine noise.
            ordered_clusters = [c for c in clusters if len(c) >= 2][:RIVAL_CLUSTERS]
        else:
            ordered_clusters = clusters[:RIVAL_CLUSTERS]
        for cluster in ordered_clusters:
            offset = cluster[0]['offset']
            spot = math.floor(offset / 1.5)
            here = [f for place in (spot - 1, spot, spot + 1) for f in by_place[place] if abs(f['offset'] - offset) <= 1.5]
            if confirmed(here, max_tries=3):
                return doubt(rivals)
            if confirmed(day_votes(list(clips.values()), references, [(offset, 2.0)], sound).values(), max_tries=3):
                return doubt(rivals)
    except TooMany:
        if not proven_day:
            return doubt(rivals, undecided=True) if rivals else dict(anchor, ambiguous=True, runner_up=None, undecided=True)
    if unread:
        return doubt(rivals + unread, unread=unread)
    if rivals:
        loose = defaultdict(list)
        for fit in rivals:
            source, reference = fit['source'], fit['reference']
            loose[source['path']].append({'clip': reference, 'after': source['timestamp'] + fit['offset'] - reference['timestamp']})
        anchor = dict(anchor, loose=dict(loose))
    return dict(anchor, places=later) if later else anchor


def clock_clusters(candidates):
    """Matches that agree on the clock, together: at most one per clip in a cluster, the strongest cluster first.

    Offsets that several clips already share come before single peaks, so a
    busy day full of chance matches can't push the real clock out of the top 12.
    """
    clusters, by_place = [], defaultdict(list)
    for c in sorted(candidates, key=lambda c: c['score'] * min(c['overlap'], 30), reverse=True):
        spot = math.floor(c['offset'] / 1.5)
        near = [i for place in (spot - 1, spot, spot + 1) for i in by_place[place] if abs(clusters[i][0]['offset'] - c['offset']) <= 1.5]
        if not near:
            by_place[spot].append(len(clusters))
            clusters.append([c])
        elif all(k['source']['path'] != c['source']['path'] for k in clusters[min(near)]):
            clusters[min(near)].append(c)
    return sorted(clusters, key=lambda k: sum(c['score'] * min(c['overlap'], 30) for c in k), reverse=True)


def candidate_offsets(candidates, extra=()):
    """Clock offsets worth testing on a whole day, as (offset, search tolerance) pairs. This only finds the
    best clock; settle_rivals looks at all the others."""
    tested = [(k[0]['offset'], 2.0) for k in clock_clusters(candidates)[:12]]
    # Another day's clock is tested on top of these, more widely: clocks drift.
    for value in extra:
        if all(abs(value - o) > 5 for o, _ in tested):
            tested.extend([(value, 2.0), (value, PRIOR_DRIFT_SECONDS)])
    return tested


def sync_audio(rows, ffmpeg):
    """Place other cameras by matching their audio to the reference camera, not by file clocks.

    The reference camera keeps its own clock. Independent matches across the
    day's recordings establish one robust clock offset per other camera. Fine
    matches may move a clip slightly, but never reverse its camera's clip order.
    """
    warnings, evidence = [], []
    reference_camera = choose_reference_camera(rows, warnings)
    reference_rows = [r for r in rows if r['camera'] == reference_camera and r['audio']]
    other = [r for r in rows if r['camera'] != reference_camera]
    for r in rows:
        if r['duration'] > 1800 and r['audio']:
            warnings.append(note('Wide audio clock comparison limited to the first 30 minutes: %s', r['path']))
    for r in rows:
        r['reference_audio'] = r['camera'] == reference_camera
        r['clock_offset'] = 0.0
        r['sort_time'] = r['timestamp']
        r['sync_method'] = 'sound reference' if r['reference_audio'] and r['audio'] else 'metadata'
    if not reference_rows and len({r['camera'] for r in rows}) > 1:
        warnings.append(note('None of the %d cameras recorded sound, so nothing confirms that they are in sync: their clips '
                             'sit at the recording times the cameras stored. Check the sync by eye (%s).',
                             len({r['camera'] for r in rows}), name_some(sorted({r['camera'] for r in rows}))))
    if not reference_rows or not other:
        return evidence, warnings, reference_camera
    cache, unreadable, coarse_cache = {}, set(), {}
    def sound(row):
        if row['path'] not in cache:
            try:
                cache[row['path']] = envelope(row['path'], ffmpeg)
            except RECOVERABLE as error:
                cache[row['path']] = []
                unreadable.add(row['path'])
                warnings.append(note('Audio sync skipped for %s: %s', row['path'], error))
        return cache[row['path']]
    def coarse(row):
        if row['path'] not in coarse_cache:
            samples = sound(row)
            coarse_cache[row['path']] = [(samples[i] + samples[i + 1]) / 2
                                         for i in range(0, len(samples) - 1, 2)]
        return coarse_cache[row['path']]
    days = shoot_days(rows)
    candidates_by_day, rivals_by_day = defaultdict(list), defaultdict(list)
    unheard_by_day = defaultdict(dict)   # clips of the reference camera that this day had to be compared with, but that can't be read
    for reference in reference_rows:
        for source in other:
            if (not source['audio'] or source['duration'] < 4
                    or source.get('timestamp_source', 'metadata') != 'metadata'
                    or reference.get('timestamp_source', 'metadata') != 'metadata'):
                continue
            if abs(source['timestamp'] - reference['timestamp']) > MAX_CLOCK_ERROR_SECONDS + reference['duration']:
                continue
            floor, shortest = audio_overlap_floor(source['duration']), min(source['duration'], reference['duration'])
            if shortest < floor:
                continue
            key, others = (source['camera'], days[source['path']]), []
            match = match_envelopes(coarse(source), coarse(reference), floor, hz=5, others=others)
            if match is None or match[0] < MIN_WIDE_SCORE:
                match, others = None, []
            if reference['path'] in unreadable:
                unheard_by_day[key][reference['path']] = reference['name']
            for found, fits in ((candidates_by_day, [match] if match else []), (rivals_by_day, others)):
                for score, lag, overlap in fits:
                    offset = reference['timestamp'] - source['timestamp'] - lag
                    if abs(offset) <= MAX_CLOCK_ERROR_SECONDS:
                        found[key].append({'source': source, 'reference': reference, 'offset': offset,
                                           'score': score, 'lag': lag, 'overlap': overlap})
    # A wide search can lock onto repeated noise (sanding, sawing) minutes away,
    # and two such chance matches once agreed on a wrong clock for a whole day
    # (test footage 19 Nov 2026: 200 s off). Every candidate clock is therefore
    # tested on all clips of that day; the clock most clips agree on wins.
    day_sources = defaultdict(list)
    for source in other:
        if (source['audio'] and source['duration'] >= 4
                and source.get('timestamp_source', 'metadata') == 'metadata'):
            day_sources[(source['camera'], days[source['path']])].append(source)
    usable_references = [r for r in reference_rows if r.get('timestamp_source', 'metadata') == 'metadata']
    def anchors_for(key, tested):
        sources = day_sources.get(key, [])
        others = []
        votes = day_votes(sources, usable_references, tested, sound, others)
        # A clip without a clear vote keeps its best wide-search match as evidence.
        for candidate in sorted(candidates_by_day.get(key, []), key=lambda c: c['score'], reverse=True):
            votes.setdefault(candidate['source']['path'], candidate)
        fits = candidates_by_day.get(key, []) + rivals_by_day.get(key, []) + others
        chosen = {None: consensus_anchor(list(votes.values()), ffmpeg)}
        apps = sorted({s.get('capture_app', '') for s in sources})
        if len(apps) > 1:   # one phone, two recording apps: each app may keep its own clock
            for app in apps:
                subset = [v for v in votes.values() if v['source'].get('capture_app', '') == app]
                chosen[app] = consensus_anchor(subset, ffmpeg)
        # A single take is checked on every wide-search candidate, not only its best vote.
        # Most likely first: the clips' best fits, then their other fits, then the wide search.
        def ranked(fits):
            return sorted(fits, key=lambda c: c['score'] * min(c['overlap'], 30), reverse=True)
        singles = (ranked(votes.values())[:6] + ranked(others)[:3]
                   + ranked(c for c in candidates_by_day.get(key, []) if all(c is not v for v in votes.values()))[:6])
        return chosen, singles, fits
    keys = set(candidates_by_day) | set(day_sources)
    results = {key: anchors_for(key, candidate_offsets(candidates_by_day.get(key, [])))
               for key in keys if candidates_by_day.get(key)}
    def proven_elsewhere(key):
        return [result[0][None]['offset'] for other_key, result in results.items()
                if other_key[0] == key[0] and other_key != key and result[0][None]
                and not result[0][None]['ambiguous']]
    # Second pass: a day without any answer is also tested at the clock that other days of the
    # same camera proved (clocks drift seconds, not minutes). It still needs its own sound matches
    # there. A day with two answers stays in doubt: another day says nothing about which is right.
    for key in sorted(keys, key=lambda k: (k[0], str(k[1]))):
        current = results.get(key)
        if current and current[0][None]:
            continue
        prior = proven_elsewhere(key)
        if not prior or not any(overlaps_reference(s, usable_references, p, PRIOR_DRIFT_SECONDS)
                                for s in day_sources.get(key, []) for p in prior):
            continue
        results[key] = anchors_for(key, candidate_offsets(candidates_by_day.get(key, []), prior))
    clocks = {}   # {(camera and day, app): anchor}; app None: every clip of that day without a clock of its own app
    for key in sorted(results, key=lambda k: (k[0], str(k[1]))):
        chosen, votes, _ = results[key]
        for app, anchor in chosen.items():
            # An app-level tie must not overrule the clock of the whole day.
            if anchor and (app is None or not anchor['ambiguous']):
                clocks[key, app] = anchor
        if chosen[None] is None:
            single = confirmed_single_anchor(votes, ffmpeg, ordered=True)
            if single:
                clocks[key, None] = single
    def clock_of(source):
        """The key in `clocks` of the clock for this clip, whether there is one or not."""
        key, app = (source['camera'], days[source['path']]), source.get('capture_app', '')
        return (key, app) if (key, app) in clocks else (key, None)
    for camera in {r['camera'] for r in other if r['audio']}:
        if not any(key[0] == camera and app is None for key, app in clocks):
            warnings.append(note('No reliable sound match between %s and %s; recording times used instead.', reference_camera, camera))
    proposals = []
    unanchored = defaultdict(list)
    shared_clock = set()
    for source in other:
        key, app = clock_of(source)
        anchor = clocks.get((key, app))
        if not anchor:
            unanchored[key].append(source)
            continue
        if app is None and source.get('capture_app'):
            shared_clock.add((source['camera'], source['capture_app'], key[1]))
        source['clock_offset'] = anchor['offset']
        source['sort_time'] = source['timestamp'] + anchor['offset']
        source['sync_method'] = 'audio clock anchor'
        if not source['audio']:
            continue
        for ref in reference_rows:
            expected = ref['timestamp'] - source['sort_time']
            if expected > source['duration'] + 2 or expected < -ref['duration'] - 2:
                continue
            floor = audio_overlap_floor(source['duration'])
            match = match_envelopes(sound(source), sound(ref), floor,
                                    expected_lag=expected, lag_tolerance=2.0)
            if match and match[0] >= (.60 if source['duration'] < 30 else .50):
                score, lag, overlap = match
                proposals.append((score, overlap, source, ref,
                                  ref['timestamp'] - lag))
            # A raw waveform can still match when microphone gain or
            # compression prevents a reliable loudness-envelope match.
            proposals.append((0.0, 0.0, source, ref, source['sort_time']))
    # Two recording apps on one phone may keep different clocks; one app alone needs no note.
    apps_per_day = defaultdict(set)
    for source in other:
        apps_per_day[(source['camera'], days[source['path']])].add(source.get('capture_app', ''))
    for app in sorted({app for camera, app, day in shared_clock if len(apps_per_day[(camera, day)]) > 1}):
        warnings.append(note('No separate sound anchor for %s; shared camera clock used.', app))
    reference_days = {days[r['path']] for r in reference_rows}
    elsewhere = defaultdict(list)
    for (camera, day), clips in sorted(unanchored.items(), key=lambda x: (x[0][0], str(x[0][1]))):
        if day in reference_days:
            warnings.append(note('No sound match for %d clip(s) from %s on %s; their recording times are used. '
                                 'Check the sync by eye: %s.', len(clips), camera, day, name_some([r['name'] for r in clips], 10)))
        else:
            elsewhere[camera] += [r['name'] for r in clips]
    for camera, names in sorted(elsewhere.items()):
        warnings.append(note('%d clip(s) from %s were recorded on days without %s; they keep their recording time, so check the '
                             'sync by eye where another camera ran as well: %s.', len(names), camera, reference_camera,
                             name_some(names, 10)))
    # Start from the proven common offset. Accept the best clip-level positions
    # first, only when they fit between adjacent clips of that same camera.
    by_camera = defaultdict(list)
    confirmed_beside = {}   # {path: path of the clip of the reference camera beside which the waveform confirmed it}
    for source in other:
        by_camera[source['camera']].append(source)
    for camera in by_camera:
        by_camera[camera].sort(key=lambda r: (r['timestamp'], r['name']))
    for score, overlap, source, ref, position in sorted(proposals, key=lambda x: x[:2], reverse=True):
        if source['sync_method'] in ('audio match', 'waveform match', 'spectral match'):
            continue
        try:
            fine = precise_audio_position(source, ref, position, ffmpeg)
            spectral = None if fine else spectral_audio_position(source, ref, position, ffmpeg)
        except RECOVERABLE as error:
            warnings.append(note('Fine audio match unavailable for %s: %s', source['path'], error))
            continue
        if fine:
            waveform_score, position = fine
        elif spectral:
            spectral_score, position, spectral_runner = spectral
            waveform_score = None
        elif score == 0:
            continue
        else:
            waveform_score = None
        sequence = by_camera[source['camera']]
        index = sequence.index(source)
        previous = sequence[index - 1] if index else None
        following = sequence[index + 1] if index + 1 < len(sequence) else None
        if previous and position < previous['sort_time'] + previous['duration'] - .04:
            continue
        if following and position + source['duration'] > following['sort_time'] + .04:
            continue
        source['sort_time'] = position
        source['clock_offset'] = position - source['timestamp']
        source['sync_method'] = ('spectral match' if spectral else
                                 ('audio match' if score else 'waveform match'))
        # Frame-accurate against this one reference clip (see refine_reference_clips).
        source['sync_parent'] = ref['path'] if (fine or spectral) else None
        if fine:
            confirmed_beside[source['path']] = ref['path']
        evidence.append({'source': source['name'], 'reference': ref['name'],
                         'offset_seconds': round(source['clock_offset'], 2),
                         'score': round(score, 3), 'overlap_seconds': round(overlap, 1),
                         'waveform_score': round(waveform_score, 3) if waveform_score is not None else None,
                         'spectral_score': round(spectral_score, 3) if spectral else None,
                         'spectral_runner_up': round(spectral_runner, 3) if spectral else None})
    # Only now, with every clip in its place: a rival adds a doubt and plays no part in the choice, and whether it is far
    # enough away depends on where the clip itself ended up.
    placed = {source['path']: source['clock_offset'] for source in other}
    reference_by_path = {r['path']: r for r in reference_rows}
    for (key, app), anchor in clocks.items():
        followers = [source for source in other if clock_of(source) == (key, app)]
        if not followers:
            continue   # every clip of that day follows the clock of its own app, so nobody uses this one
        fits = [f for f in results[key][2] if clock_of(f['source']) == (key, app)]
        day = [source for source in day_sources.get(key, []) if clock_of(source) == (key, app)]
        proof = {} if any(source['path'] in unreadable for source in day) else {
            source['path']: confirmed_beside[source['path']] for source in day if source['path'] in confirmed_beside
            and abs(source['clock_offset'] - anchor['offset']) <= SAME_CLOCK_SECONDS}
        anchor = settle_rivals(anchor, fits, usable_references, sound, ffmpeg, placed=placed, day=day, proof=proof)
        loose = anchor.get('loose', {})
        if not anchor.get('ambiguous') and unheard_by_day.get(key):
            anchor = dict(anchor, ambiguous=True, runner_up=None, unheard=list(unheard_by_day[key].values()))
        entry = {'camera': key[0], 'day': str(key[1]), 'offset_seconds': round(anchor['offset'], 2),
                 'matches': [(c['source']['name'], c['reference']['name'], round(c['score'], 3)) for c in anchor['matches']]}
        if app is not None:
            entry['capture_app'] = app
        if anchor.get('confirmed_by'):
            entry['confirmed_by'] = anchor['confirmed_by'] + ', single match'
        evidence.append(entry)
        clock = {'camera': key[0], 'day': key[1], 'app': app, 'anchor': anchor, 'entry': entry, 'clips': followers,
                 'references': reference_by_path, 'line': None, 'proof': proof, 'loose': {}}
        for source in followers:
            source.update(clock=clock, places=anchor.get('places', {}).get(source['path']))
        doubt_clips(clock, loose)
        if anchor.get('ambiguous'):
            doubt_clock(clock, warnings)
        elif anchor.get('confirmed_by'):
            match = anchor['matches'][0]
            clock['line'] = note('Clock of %s set from one sound match (%s with %s), confirmed on the %s. '
                                 'Check the sync by eye once.', key[0], match['source']['name'], match['reference']['name'],
                                 anchor['confirmed_by'])
            warnings.append(clock['line'])
    warnings.extend(unmatched_lines(other).values())
    return evidence, warnings, reference_camera


def unmatched_lines(rows):
    """{camera: the line about its clips that only follow the clock of their camera}."""
    names = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r['timestamp'], r['name'])):
        if row['sync_method'] == 'audio clock anchor':
            names[row['camera']].append(row['name'])
    return {camera: note('%d clip(s) from %s use the proven clock correction without a direct sound match: %s.',
                         len(found), camera, name_some(found, 10)) for camera, found in names.items()}


def clock_name(clock):
    return clock['camera'] if clock['app'] is None else note('%s (%s)', clock['camera'], clock['app'] or note('clips without the name of an app'))


def clips_in_doubt(clock, shift=lambda clip: 0.0):
    """What the other places of the clips that follow this clock say now: ({path: rivals}, {path: those that could not be read}, whether all
    clips of the clock are in doubt with them). Empty for a clock that is in doubt as a whole already. shift: see rival_places."""
    found, unread, pairs = {path: list(places) for path, places in clock.get('loose', {}).items()}, {}, {}
    for row in clock['clips']:
        path, (rivals, unknown) = row['path'], rival_places(row, shift)
        if rivals:
            found[path] = found.get(path, []) + [place for place in rivals if all(place is not known for known in found.get(path, []))]
        if unknown:
            unread[path] = unknown
        if path in found:
            pairs[path] = [(row['sort_time'] + shift(row) - row['timestamp'], moment_of(place) + shift(place['clip']) - row['timestamp'])
                           for place in found[path]]
    return found, unread, bool(unread) or bool(found) and not only_loose_clips(pairs, clock.get('proof', {}))


def doubt_clips(clock, found):
    """Put only these clips of a clock in doubt: {path: their rivals} (see only_loose_clips). They stay where they are, mute nothing and
    prove nothing about the clips of the reference camera. clip_checks writes the line for the report, when every clip is in its place."""
    for row in clock['clips']:
        if row['path'] in found and row['path'] not in clock.get('loose', {}):
            # beside: when the clip of the reference camera that it was matched to shifts, it goes along.
            row.update(sync_method='uncertain clock', beside=row.get('sync_parent'), sync_parent=None, elsewhere=found[row['path']][0],
                       sync_entry=clock['entry'])   # see report_other_places
    clock['loose'] = found


def doubt_clock(clock, warnings):
    """Put every clip that follows this clock in doubt: none of them mutes anything, and the report says why (see settle_rivals)."""
    anchor, entry, day = clock['anchor'], clock['entry'], clock['day']
    used = next(iter(anchor.get('measured', {}).values()), (anchor['offset'],))[0]   # of the same clip as the other offset
    camera = clock_name(clock)
    if anchor.get('unheard'):
        line = note('The sync check of %s on %s is incomplete, because sound could not be read: %s. The best match is used '
                    '(%.1f s), but the clips can also belong next to the sound that is missing.', camera, day,
                    name_some(anchor['unheard']), anchor['offset'])
    elif anchor.get('undecided'):
        line = note('The sound of %s on %s fits in too many places to check them all, for example because of a machine '
                    'or a beat that repeats. The best match is used (%.1f s), but another one can be right.',
                    camera, day, anchor['offset'])
    elif anchor.get('unread'):
        pairs = dict.fromkeys((f['source']['name'], f['reference']['name']) for f in anchor['unread'])
        line = note('The sync check of %s on %s is incomplete, because sound could not be read: %s. By loudness it also fits '
                    'at a clock offset of %.1f s. The best match is used (%.1f s), but the other one can be right.', camera, day,
                    name_some(note('%s with %s', *pair) for pair in pairs), anchor['runner_up'], used)
    else:
        own = abs(anchor['runner_up']) <= OWN_CLOCK_SECONDS
        line = note('Two clock offsets for %s on %s fit the sound almost equally well, or well enough to be right (%.1f s and '
                    '%.1f s), for example two takes with the same music. The first one is used: the sound match is '
                    'strongest there.%s', camera, day, used, anchor['runner_up'],
                    note(' The other one is where the camera\'s own clock puts the clips.' if own else ''))
    warnings.append(line)
    if anchor.get('runner_up') is not None:
        entry['runner_up_offset_seconds'] = round(anchor['runner_up'], 2)
    for source in clock['clips']:
        # Matched to the frame, but perhaps with the wrong take: not proof enough to mute anything.
        source['sync_method'], source['sync_parent'] = 'uncertain clock', None
        if source['path'] in anchor.get('measured', {}):
            _, other_offset, where = anchor['measured'][source['path']]
            clip = clock['references'][where]
            source['elsewhere'] = {'clip': clip, 'after': source['timestamp'] + other_offset - clip['sort_time']}
            source['sync_entry'] = entry   # see report_other_places


def judge_clocks(rows, warnings):
    """Put the clips of a camera in doubt of which another place lies far enough away now that every clip is where it stays.

    settle_rivals found those places, but they were still too close then. Two clips of the reference camera that are not
    lined up with each other can have shifted in opposite directions since. Lines that are no longer true are taken back.
    Clips that were in doubt alone count as well: together with a new one they can put the whole day in doubt (only_loose_clips).
    """
    before = unmatched_lines(rows)
    for clock in {id(row['clock']): row['clock'] for row in rows if row.get('clock')}.values():
        if clock['anchor'].get('ambiguous'):
            continue
        found, unread, whole = clips_in_doubt(clock)
        if not whole:
            doubt_clips(clock, found)
            continue
        by_path, measured = {row['path']: row for row in clock['clips']}, {}
        for path, others in (found or unread).items():
            row, place = by_path[path], others[0]
            measured[path] = row['clock_offset'], moment_of(place) - row['timestamp'], place['clip']['path']
        clock['anchor'] = dict(clock['anchor'], ambiguous=True, measured=measured, runner_up=next(iter(measured.values()))[1])
        if not found:
            clock['anchor']['unread'] = [{'source': by_path[path], 'reference': place['clip']} for path, others in unread.items() for place in others]
        doubt_clock(clock, warnings)
        warnings[:] = [line for line in warnings if line is not clock['line']]
    after = unmatched_lines(rows)
    for camera, line in before.items():
        if after.get(camera) != line:
            warnings[:] = [after.get(camera) if w == line else w for w in warnings if w != line or camera in after]


def report_other_places(rows, evidence):
    """Add to the JSON report how far away the other place of a clip in doubt is. Only when every clip is where it
    stays: then it is the same distance as in the readable report (see clip_checks)."""
    for row in rows:
        seconds = seconds_to_other_place(row)
        if seconds is None:
            continue
        entry = row.get('sync_entry')
        if entry is None:
            entry = {'recorder': row['name']}
            evidence.append(entry)
        entry.setdefault('seconds_to_other_place', {})[file_name(row['path'])] = round(seconds, 2)


def refine_reference_clips(rows, recorders, ffmpeg, warnings, evidence):
    """Line up the reference camera's own clips with each other, to the frame.

    The reference camera keeps its own clock, but that clock may store whole
    seconds only (a Sony with Rec Run timecode gets its place from CreationDate).
    Clips synced to one reference clip are then exact against that clip, yet up to
    a second off against the next one. A clip or recorder that was matched to the
    frame against one reference clip and also runs over another reference clip
    measures how far that other one is off. Test footage 19 Nov 2026: one Sony
    clip sat 0.54 s (13 frames) beside an iPhone clip that ran over two Sony clips.

    Two clips that are lined up with each other, directly or through other clips, never shift more than
    REFERENCE_SHIFT_SECONDS beside each other. Clips that are not linked can each shift that far, so REFERENCE_APART_SECONDS
    beside each other. A clip or recorder proves nothing here when another place of it can turn out to be a rival within
    REFERENCE_SHIFT_SECONDS, nor when that is how it turns out: then the shifts are worked out again without it. Afterwards
    every camera clock and every recorder is judged by where all clips are then (judge_clocks, judge_recorder).
    """
    references = [r for r in rows if r.get('reference_audio') and r['audio']
                  and r.get('timestamp_source', 'metadata') == 'metadata']
    if len(references) < 2:
        return
    nodes = {r['path']: r for r in rows + recorders}
    reference_paths = {r['path'] for r in references}
    def root(row):
        seen = set()
        while row['path'] not in reference_paths:
            parent = row.get('sync_parent')
            if not parent or parent in seen or parent not in nodes:
                return None
            seen.add(parent)
            row = nodes[parent]
        return row['path']
    def unsettled(member):
        """Whether it has another place that can still move away from it, far enough to become a rival."""
        def moves_along(place):
            return (root(place['clip']) or place['clip']['path']) == root(member)
        places, limit = member.get('places') or {}, RIVAL_SECONDS - REFERENCE_SHIFT_SECONDS
        return not all(moves_along(place) for kind, least in (('found', limit), ('unread', limit - FINE_SECONDS))
                       for place in places_elsewhere(places.get(kind, []), member['sort_time'], least))
    trees = defaultdict(list)
    for row in rows + recorders:
        if row['path'] not in reference_paths and row.get('sync_parent'):
            top = root(row)
            if top:
                trees[top].append(row)
    links = defaultdict(list)
    for top, members in trees.items():
        for member in members:
            if unsettled(member):
                continue
            through, row = set(), member   # everything that this link relies on
            while row['path'] not in reference_paths:
                through.add(row['path'])
                row = nodes[row['sync_parent']]
            for ref in references:
                if ref['path'] == top:
                    continue
                shared = (min(member['sort_time'] + member['duration'], ref['sort_time'] + ref['duration'])
                          - max(member['sort_time'], ref['sort_time']))
                if shared < 3:
                    continue
                placed = dict(ref, timestamp=ref['sort_time'])
                try:
                    fine = precise_audio_position(member, placed, member['sort_time'], ffmpeg)
                    spectral = None if fine else spectral_audio_position(member, placed, member['sort_time'], ffmpeg)
                except RECOVERABLE as error:
                    warnings.append(note('Fine audio match unavailable for %s: %s', member['path'], error))
                    continue
                found = fine or spectral
                if not found or abs(member['sort_time'] - found[1]) > REFERENCE_SHIFT_SECONDS:
                    continue
                link = {'quality': (bool(fine), found[0]), 'shift': member['sort_time'] - found[1], 'through': through,
                        'via': member['name'], 'method': 'waveform' if fine else 'spectral'}
                links[top].append(dict(link, to=ref['path']))
                links[ref['path']].append(dict(link, to=top, shift=-link['shift']))
    by_path, doubtful = {r['path']: r for r in references}, set()
    while links:
        moved, origin, lines = reference_shifts(links, trees, by_path, rows)
        def shift(row):
            return moved.get(root(row) or row.get('beside'), 0.0)
        for clock in {id(row['clock']): row['clock'] for row in rows if row.get('clock')}.values():
            found, _, whole = clips_in_doubt(clock, shift)
            doubtful.update([clip['path'] for clip in clock['clips']] if whole else found)
        doubtful.update(recorder['path'] for recorder in recorders if any(rival_places(recorder, shift)))
        proven = {path: [link for link in found if not link['through'] & doubtful] for path, found in links.items()}
        if proven == links:
            break
        links = {path: found for path, found in proven.items() if found}
    if not links:
        return
    warnings.extend(lines)
    for path, seconds in moved.items():
        link = origin.get(path)
        evidence.append({'reference_clip': by_path[path]['name'], 'moved_seconds': round(seconds, 3),
                         'measured_via': link['via'] if link else None,
                         'confirmed_by': link['method'] if link else None,
                         'score': round(link['quality'][1], 3) if link else None})
        for row in [by_path[path]] + trees.get(path, []) + [row for row in rows if row.get('beside') == path]:
            row['sort_time'] += seconds
            row['clock_offset'] = row.get('clock_offset', 0.0) + seconds
            if row.get('recorder'):
                row['timestamp'] += seconds
    judge_clocks(rows, warnings)
    for recorder in recorders:
        judge_recorder(recorder, warnings)


def reference_shifts(links, trees, by_path, rows):
    """How far these links move the clips of the reference camera: ({path: seconds}, {path: the link that moved it}, lines for
    the report). links: {path: what each link to another clip measured}, trees: {path: the clips that were matched to it}."""
    warnings, shifts, conflicts, origin = [], {}, set(), {}
    order = sorted(links, key=lambda p: (len(trees.get(p, [])), by_path[p]['duration']), reverse=True)
    group, span = {}, {}   # {clip: the first one of all clips it is linked with}, {that one: lowest and highest shift among them}
    for start in order:
        if start in group:
            continue
        span[start], todo = (0.0, 0.0), [start]
        while todo:
            path = todo.pop()
            if path not in group:
                group[path] = start
                todo += [link['to'] for link in links[path]]
    for start in order:
        if start in shifts:
            continue
        # Best links first, also over several steps: waveform before spectral, then score.
        shifts[start], queue, tie = 0.0, [], 0
        for link in links[start]:
            tie += 1
            heapq.heappush(queue, (-int(link['quality'][0]), -link['quality'][1], tie, start, link))
        while queue:
            *_, current, link = heapq.heappop(queue)
            expected = shifts[current] + link['shift']
            pair = tuple(sorted((current, link['to'])))
            if link['to'] in shifts:
                if abs(shifts[link['to']] - expected) > .08 and pair not in conflicts:
                    conflicts.add(pair)
                    warnings.append(note('Sound places %s and %s differently by %.2f s; check them by eye.', by_path[pair[0]]['name'],
                                         by_path[pair[1]]['name'], abs(shifts[link['to']] - expected)))
                continue
            low, high = span[group[current]]
            low, high = min(low, expected), max(high, expected)
            if high - low > REFERENCE_SHIFT_SECONDS:
                if pair not in conflicts:
                    conflicts.add(pair)
                    warnings.append(note('By sound %s and %s belong %.2f s from where their recording times put them. Together with the '
                                         'other clips of this camera that is a shift of more than %.1f s, too much to be rounding, so it '
                                         'was not used: check them by eye.', by_path[pair[0]]['name'], by_path[pair[1]]['name'],
                                         abs(link['shift']), REFERENCE_SHIFT_SECONDS))
                continue
            span[group[current]] = low, high
            shifts[link['to']], origin[link['to']] = expected, link
            for following in links[link['to']]:
                tie += 1
                heapq.heappush(queue, (-int(following['quality'][0]), -following['quality'][1], tie,
                                       link['to'], following))
    moved = {p: s for p, s in shifts.items() if abs(s) >= .01}
    # The same camera cannot record two clips at once (silent clips of it count too).
    camera_clips = [r for r in rows if r.get('reference_audio')]
    while True:
        ordered = sorted(camera_clips, key=lambda r: r['sort_time'] + moved.get(r['path'], 0.0))
        clash = None
        for a, b in zip(ordered, ordered[1:]):
            if (a['sort_time'] + moved.get(a['path'], 0.0) + a['duration']
                    > b['sort_time'] + moved.get(b['path'], 0.0) + .04):
                clash = next((r for r in (b, a) if r['path'] in moved), None)
                if clash:
                    break
        if not clash:
            break
        warnings.append(note('Fine position of %s not used: it would overlap another clip of the same camera.', clash['name']))
        moved.pop(clash['path'])
    return moved, origin, warnings


def clock_drift(row, partner, ffmpeg):
    """How far two recordings run apart during their overlap.

    Returns None when they share too little time to drift. Otherwise (seconds into `row`, error
    there, what it was measured on): 'line' when start, middle and end agree, 'ends' when the
    middle holds no sound to compare, or (None, None, 'unknown'). One position per file is exact at
    one moment only: the clocks of two devices differ by up to about 0.01%, half a second in 80
    minutes. The middle must lie on the line between the ends; otherwise a repeated sound was matched.
    """
    placed = dict(partner, timestamp=partner['sort_time'])
    first = max(0.0, partner['sort_time'] - row['sort_time'])
    last = min(row['duration'], partner['sort_time'] + partner['duration'] - row['sort_time'])
    length = last - first
    if length < DRIFT_MIN_SECONDS:
        return None
    def measure(places):
        for place in places:
            found = window_position(row, placed, row['sort_time'], place, 20.0, ffmpeg)
            if found:
                return place + 10, found[1] - row['sort_time']
        return None
    # Silence is normal: try further inwards at both ends, and to both sides of the middle.
    steps = [step for step in (0, 20, 40, 70, 110, 160, 220, 300) if step <= length / 4]
    begin, end = measure(first + step for step in steps), measure(last - 20 - step for step in steps)
    if begin is None or end is None or abs(end[1] - begin[1]) > (end[0] - begin[0]) * .001:
        return None, None, 'unknown'
    middle = measure(first + length * share - 10 for share in (.5, .45, .55, .4, .6, .35, .65, .3, .7))
    change = end[1] - begin[1]
    if middle and abs(middle[1] - begin[1] - change * (middle[0] - begin[0]) / (end[0] - begin[0])) > max(.01, abs(change) / 4):
        return None, None, 'unknown'
    return max((begin, end), key=lambda point: abs(point[1])) + ('line' if middle else 'ends',)


def check_drift(rows, recorders, fps, ffmpeg, warnings=None):
    """Note long recordings that end up more than one timeline frame out of sync somewhere, those that
    could only be compared at both ends, and those for which nothing could be measured."""
    references = [r for r in rows if r.get('reference_audio') and r['audio']]
    unknown, ends_only = [], []
    for row in rows + recorders:
        # A clip placed with its camera's clock has its own line in the report, just as an uncertain one.
        if row.get('reference_audio') or not row['audio'] or row['sync_method'] not in CONFIRMED_SYNC or (
                row['sync_method'] == 'audio clock anchor'):
            continue
        partners = sorted((r for r in references if r is not row), reverse=True, key=lambda r: shared_seconds(
            row['sort_time'], row['duration'], dict(r, timestamp=r['sort_time'])))[:3]
        found, tried = [], False
        for partner in partners:
            try:
                drift = clock_drift(row, partner, ffmpeg)
            except RECOVERABLE:
                drift = (None, None, 'unknown')
            tried = tried or drift is not None
            if drift and drift[2] != 'unknown':
                found.append((abs(drift[1]), drift, partner))
        if tried and not found:
            unknown.append(row['name'])
        worst = max(found, key=lambda f: f[0], default=None)
        drifts = worst is not None and worst[0] > 1 / fps
        if any(drift[2] == 'ends' for _, drift, _ in found) and not (drifts and worst[1][2] == 'ends'):
            ends_only.append(row['name'])
        if drifts:
            _, (moment, error, how), partner = worst
            row.setdefault('checks', []).append((moment, note(
                'runs %.2f s away from %s here, because the clocks of the two devices differ%s. The clip stays in one piece: '
                'cut it before this moment and shift the last part if you see or hear it', abs(error), partner['name'],
                note('' if how == 'line' else ' (measured near its start and end only: there was no shared sound in the middle)'))))
    if ends_only and warnings is not None:
        warnings.append(note('These long recordings were compared near their start and end only, because there was no shared sound in '
                             'the middle: %s. They fit there; check the sync by eye halfway.', name_some(ends_only, 10)))
    if unknown and warnings is not None:
        warnings.append(note('Whether the clocks run apart could not be measured in these long recordings, for example because '
                             'of silence: %s. Check the sync by eye near their end.', name_some(unknown, 10)))


def drop_duplicate_files(recorders, warnings):
    """The same recording copied twice would otherwise end up on two tracks."""
    seen, unique = defaultdict(list), []
    for row in recorders:
        try:
            with open(row['path'], 'rb') as handle:
                mark = (os.path.getsize(row['path']), hashlib.sha256(handle.read(1 << 20)).hexdigest())
            # The same size and first megabyte also fits two recordings that start with silence.
            copy = any(filecmp.cmp(row['path'], other, shallow=False) for other in seen[mark])
        except OSError:
            unique.append(row)
            continue
        if copy:
            warnings.append(note('Same recording found twice; used once: %s', row['name']))
            continue
        seen[mark].append(row['path'])
        unique.append(row)
    return unique


def places_elsewhere(places, position, distance=RIVAL_SECONDS):
    """Those of these places that are not this position, where the clips are now (see rival_places)."""
    return [place for place in places if round(abs(moment_of(place) - position), 3) >= distance]


def find_recorder(recorder, heard, clips, sound, ffmpeg):
    """Every place where a recorder fits the sound of these clips (5 Hz loudness + 1 kHz waveform).

    Bounded by WAVEFORM_CHECKS so repetitive sound never stalls the script. Returns
    {'found': confirmed places, 'unread': unchecked loudness fits, 'first': primary place or None,
    'undecided': whether WAVEFORM_CHECKS stopped the search, 'failed': unreadable clip names,
    'partly': partially compared clip names}.
    """
    target = {'path': recorder['path'], 'duration': recorder['duration'], 'timestamp': 0.0}
    found, unread, failed, partly = [], [], [], []
    first, checks, undecided = None, 0, False
    def floor(clip):
        return audio_overlap_floor(min(clip['duration'], recorder['duration']))
    def settled():
        return undecided or (first and places_elsewhere(found, moment_of(first)))
    def spent():
        nonlocal checks, undecided
        undecided = checks >= WAVEFORM_CHECKS
        checks += not undecided
        return undecided
    def check(clip, fits):
        nonlocal first
        lags = [lag for _, lag, _ in fits]
        for number_, (_, lag, _) in enumerate(fits):
            if settled():
                return
            # Once primary position `first` is proven, skip loudness peaks that merely re-confirm the
            # same timeline moment so a continuous recorder across 16+ clips never exhausts WAVEFORM_CHECKS.
            if first is not None and abs(clip['sort_time'] + lag - moment_of(first)) < RIVAL_SECONDS - FINE_SECONDS:
                continue
            try:
                if spent():
                    return
                fine = precise_audio_position(clip, target, -lag, ffmpeg)
            except RECOVERABLE:
                unread.extend({'clip': clip, 'after': left} for left in lags[number_:])
                partly.extend([clip['name']] if number_ else [])
                raise
            if fine:
                found.append({'clip': clip, 'after': -fine[1], 'score': fine[0]})
                if first is None and number_ == 0:
                    first = found[-1]
    for clip in clips:
        if settled():
            break
        try:
            others = []
            match = match_envelopes(sound(clip), heard, floor(clip), hz=5, others=others)
            check(clip, [match] + others if match and match[0] >= MIN_WIDE_SCORE else [])
        except RECOVERABLE:
            failed.append(clip['name'])
    return {'found': sorted(found, key=lambda place: place['score'], reverse=True), 'unread': unread, 'first': first,
            'undecided': undecided, 'failed': failed, 'partly': partly}


def judge_recorder(recorder, warnings):
    """Whether the place of a recorder is in doubt; then it mutes nothing and the report says why.

    Every place in 'found' passed the waveform check, so each of them can be the right one. An unread place is known by
    loudness only: the waveform could still have moved it. refine_reference_clips calls this again, because both the
    recorder and the clips in which its other places lie can have moved. A place that was too close to be a rival can
    be one then, and the clip that decided its place can be in doubt itself. A doubt never goes away, and its line in the
    report is replaced, not added again. In doubt or not, a recorder stays beside that clip, also when it has moved.
    """
    places = recorder['places']
    position = moment_of(places['first'] or places['found'][0])   # without `first`: only a second-best place fits
    recorder.update(sort_time=position, timestamp=position)
    if not places['first'] or places['first']['clip']['sync_method'] not in CONFIRMED_SYNC:
        recorder.update(sync_method='uncertain clock', sync_parent=None)
    rivals, unread = rival_places(recorder)
    if rivals:
        kind, others = 'rival', rivals[:1]
    elif places['undecided']:
        kind, others = 'undecided', []
    elif unread:
        kind, others = 'unread', unread
    else:
        kind, others = recorder.get('doubt', (None, []))
    if kind is None:
        return
    recorder.update(sync_method='uncertain clock', sync_parent=None, doubt=(kind, others), elsewhere=others[0] if others else None)
    if kind == 'rival':
        line = note('%s fits the sound in two places, %.1f s apart, for example two takes with the same music. It is '
                    'where the longest clip that fits puts it.', recorder['name'], abs(seconds_to_other_place(recorder)))
    elif kind == 'undecided':
        line = note('The sound of %s fits in too many places to check them all. It is where the longest clip that fits '
                    'puts it, but another place can be right: check the sync by eye.', recorder['name'])
    else:
        line = note('The sync check of %s is incomplete, because sound could not be read: %s. By loudness it also fits '
                    '%.1f s away from the place it has now, and that one can be right: check the sync by eye.', recorder['name'],
                    name_some(dict.fromkeys(place['clip']['name'] for place in others)), abs(seconds_to_other_place(recorder)))
    before, recorder['doubt_line'] = recorder.get('doubt_line'), line
    warnings[:] = [line if w is before else w for w in warnings] + ([] if before else [line])


def place_recorders(recorders, rows, ffmpeg, warnings, excluded):
    """Find audio-only files on the shoot's clock, by sound alone.

    Recorders rarely store a usable recording time, so every file is searched
    from start to end. A loudness match is only a candidate; the 1 kHz waveform
    decides (see confirmed_single_anchor). Measured on 18 real recordings without
    any time stamp: all 6 camera clips found, chance matches rejected. Clock
    drift of the recorder was about 10 ms per hour, so one position per file holds.

    The longest reference clip that fits decides the place. Subsequent clips are checked only for
    genuinely different competing positions (at least RIVAL_SECONDS - FINE_SECONDS away) up to
    WAVEFORM_CHECKS, so a continuous recorder across many camera clips never exhausts the budget on
    its own confirmed position. A competing position confirmed by 1 kHz waveform, or an unreadable
    competing loudness match, puts the recorder in doubt; an unreadable video clip never removes an
    already confirmed placement and is named in the report.
    """
    def coarse(samples):
        return [(samples[i] + samples[i + 1]) / 2 for i in range(0, len(samples) - 1, 2)]
    clips = sorted((r for r in rows if r['audio'] and r['sync_method'] in CONFIRMED_SYNC + ('uncertain clock',)),
                   key=lambda r: (r['reference_audio'], r['duration']), reverse=True)
    limit = RECORDER_MAX_HOURS * 3600
    sounds = {}
    def sound(clip):
        if clip['path'] not in sounds:
            sounds[clip['path']] = None
            sounds[clip['path']] = coarse(envelope(clip['path'], ffmpeg, limit))
        need(sounds[clip['path']] is not None, 'Cannot read audio: %s', clip['path'])
        return sounds[clip['path']]
    matched = []
    for recorder in recorders:
        say('Searching', recorder['name'])
        if recorder['duration'] > limit:
            warnings.append(note('Only the first %d hours were searched: %s', RECORDER_MAX_HOURS, recorder['path']))
        try:
            heard = coarse(envelope(recorder['path'], ffmpeg, limit))
        except RECOVERABLE as error:
            excluded.append({'file': recorder['path'], 'reason': note('Audio file could not be read: %s', error)})
            continue
        places = find_recorder(recorder, heard, clips, sound, ffmpeg)
        found, first, failed, partly = (places[key] for key in ('found', 'first', 'failed', 'partly'))
        if not found:
            excluded.append({'file': recorder['path'], 'reason': note('%s%s', note(
                'The sound fits in too many places to check them all, and no checked place was confirmed; not placed.' if places['undecided']
                else 'No matching sound found in the video clips; not placed.'), note(
                ' It could not be compared with %s: the sound could not be read.', name_some(failed)) if failed else note(''))})
            continue
        recorder.update(reference_audio=False, clock_offset=0.0, places=places, sync_method='recorder match',
                        sync_parent=first and first['clip']['path'])
        judge_recorder(recorder, warnings)
        kind, others = recorder.get('doubt', (None, []))
        named = {place['clip']['name'] for place in others} if kind == 'unread' else ()
        missed = [name for name in failed if name not in named]
        whole = [name for name in missed if name not in partly]
        if whole:
            warnings.append(note('%s was not compared with %s, because that sound could not be read. Its place comes from the other '
                                 'clips.', recorder['name'], name_some(whole)))
        if len(whole) < len(missed):
            warnings.append(note('%s was not compared with %s at every place that fits by loudness, because part of that sound could not '
                                 'be read. Its place comes from the comparisons that did work.', recorder['name'],
                                 name_some([name for name in missed if name in partly])))
        matched.append(recorder)
    # Two recordings at once are usually two speakers, so neither is muted.
    for i, a in enumerate(matched):
        for b in matched[i + 1:]:
            if min(a['sort_time'] + a['duration'], b['sort_time'] + b['duration']) - max(a['sort_time'], b['sort_time']) > 1:
                warnings.append(note('Two audio recordings run at the same time and both stay audible: %s and %s. '
                                     'Mute one if they are the same voice.', a['name'], b['name']))
    return matched


def import_recorders(pool, recorders, imported, excluded, ffmpeg, warnings):
    kept, remarks = [], defaultdict(list)
    for row in recorders:
        try:
            clips = [c for c in pool.ImportMedia([row['path']]) or [] if c]
        except RuntimeError:
            clips = []
        if not clips or clips[0].GetClipProperty().get('Online Status') == 'Offline':
            excluded.append({'file': row['path'], 'reason': note('Resolve could not import this audio file.')})
            continue
        imported[row['key']] = clips[0]
        row['fps'] = number(clips[0].GetClipProperty().get('FPS')) or None
        try:
            doubled, remark = stereo_mapping(clips[0], row['path'], ffmpeg)
            if doubled:
                remarks[note('One microphone copied to left and right')].append(row['name'])
            if remark:
                remarks[remark].append(row['name'])
        except RECOVERABLE as error:
            warnings.append(note('Check the channels of %s: %s', row['path'], error))
        kept.append(row)
    warnings.extend(channel_warnings(remarks))
    return kept


def place_recorder_audio(pool, timeline, imported, recorders, spans, fps, warnings):
    """Put each recorder under the picture: only the parts that have picture above them.

    spans: (real start, real end, timeline frame of the real start). Returns (row, item, None, source
    seconds, (asked first frame, asked end frame, items that fill the last frames)) entries. Both are
    worked out here, before anything is placed: Resolve can start a clip a frame late, or end it a few
    frames early when its frame rate differs, and check_heard has to compare with what was asked, not
    with what came of it. Every part of at least one timeline frame is placed; shorter ones are reported.
    """
    entries, frames, too_short = [], sorted(frame for _, _, frame in spans), []
    for row in recorders:
        rate, clip = row.get('fps') or fps, imported[row['key']]
        track, limit = row['audio_track_index'], row.get('frames') or round(row['duration'] * rate)
        def place(record, begin, until):
            return append_audio(pool, timeline, clip, track, record, begin, until,
                                {i.GetUniqueId() for e in entries for i in [e[1]] + e[4][2]} | {i.GetUniqueId() for i in placed})
        for start, end, frame in spans:
            first, last = max(start, row['sort_time']), min(end, row['sort_time'] + row['duration'])
            if last - first <= .001:
                continue   # no picture above it, or only a rounding difference
            placed = []
            record, source = frame + round((first - start) * fps), first - row['sort_time']
            until = min([frame + round((last - start) * fps)] + [other for other in frames if other > frame])
            begin = round(source * rate)
            if row['sort_time'] + row['duration'] <= end:   # the recording stops here: only its whole source frames can be heard
                whole = math.floor(row.get('frames') or row['duration'] * rate + 1e-6)
                until = min(until, frame + round((row['sort_time'] + whole / rate - start) * fps))
            if until <= record:
                too_short.append(note('%s at %s', row['name'], timeline_code(timeline, record, fps)))
                continue
            item = place(record, begin, fitting_end(begin, until - record, rate, fps, limit))
            if item is None:
                warnings.append(note('Audio recorder file missing on the timeline at %s (%d frame(s)): %s',
                                     timeline_code(timeline, record, fps), until - record, row['path']))
                continue
            placed.append(item)
            extra = fill_end(place, item.GetEnd(), record, until, source * fps - record, rate, fps, limit)
            entries.append((row, item, None, source, (record, until, [extra] if extra else [])))
    if too_short:
        warnings.append(note('A last or first bit of recorder sound of less than one timeline frame could not be placed: %s.',
                             name_some(too_short, 10)))
    return entries


def overlap_windows(source_rows, reference_rows):
    """Moments both cameras recorded, cut into a few evenly spread stretches."""
    pieces = []
    for a in source_rows:
        for b in reference_rows:
            first = max(a['sort_time'], b['sort_time']) + .5
            last = min(a['sort_time'] + a['duration'], b['sort_time'] + b['duration']) - .5
            while last - first >= 4:
                length = min(QUALITY_WINDOW_SECONDS, last - first)
                pieces.append((first, length, a, b))
                first += length
    pieces.sort(key=lambda piece: piece[0])
    if len(pieces) > QUALITY_WINDOWS:
        step = len(pieces) / QUALITY_WINDOWS
        pieces = [pieces[int(i * step)] for i in range(QUALITY_WINDOWS)]
    return pieces


def sound_metrics(path, ffmpeg, start, seconds):
    """Voice-to-background contrast, top end and clipping of one stretch of sound."""
    full = pcm_window(path, ffmpeg, start, seconds, QUALITY_RATE)
    high = pcm_window(path, ffmpeg, start, seconds, QUALITY_RATE, 'highpass=f=4000,highpass=f=4000')
    block = QUALITY_RATE // 20  # 50 ms
    levels = []
    for i in range(0, min(len(full), len(high)) - block + 1, block):
        levels.append((sum(x * x for x in full[i:i + block]) / block,
                       sum(x * x for x in high[i:i + block]) / block))
    if len(levels) < 40:
        return None
    def db(value):
        return 10 * math.log10(max(value, 1e-12))
    ordered = sorted(energy for energy, _ in levels)
    # Loud moments are the voice; quiet moments are what the microphone hears
    # between words: room noise, echo tail, hiss.
    contrast = db(ordered[int(len(ordered) * .95)]) - db(ordered[int(len(ordered) * .10)])
    threshold = ordered[int(len(ordered) * .80)]
    loud = [(energy, top) for energy, top in levels if energy >= threshold]
    top_end = db(sum(top for _, top in loud)) - db(sum(energy for energy, _ in loud))
    clipped = sum(abs(x) >= .98 for x in full) / len(full)
    return {'contrast_db': contrast, 'top_end_db': top_end, 'clipped': clipped}


def quality_score(metrics):
    """Contrast counts most; a muffled sound loses a little; audible clipping a lot."""
    return (min(metrics['contrast_db'], CONTRAST_CAP_DB) + .3 * metrics['top_end_db']
            - 10000 * max(0.0, metrics['clipped'] - 1e-4))


def average_metrics(measured):
    return {key: sum(m[key] for m in measured) / len(measured) for key in measured[0]}


def describe_metrics(metrics):
    return note('voice vs background %.1f dB, top end %.1f dB, clipping %.2f%%',
                metrics['contrast_db'], metrics['top_end_db'], metrics['clipped'] * 100)


def rank_audio(rows, ffmpeg, reference_camera, warnings):
    """Decide which camera you hear, by measuring sound where cameras recorded together.

    Every camera is compared with the sync reference on the same stretches of
    time, so the same voice in the same room is measured. A camera only takes
    over when it scores clearly better (QUALITY_MARGIN_DB). Sets row['audio_rank']
    (0 = audible first) and returns report lines plus raw measurements.
    """
    cameras = defaultdict(list)
    for row in rows:
        if row['audio']:
            cameras[row['camera']].append(row)
    phones = {row['camera'] for row in rows if row['is_phone']}
    total = {camera: sum(r['duration'] for r in clips) for camera, clips in cameras.items()}
    def default_key(camera):
        return (camera != reference_camera, camera in phones, -total[camera], camera)
    difference, details = {}, {}
    reference_measured = []
    references = [r for r in cameras.get(reference_camera, []) if r['sync_method'] in CONFIRMED_SYNC]
    for camera, clips in cameras.items():
        if camera == reference_camera:
            continue
        synced = [r for r in clips if r['sync_method'] in CONFIRMED_SYNC]
        mine, theirs = [], []
        try:
            for start, length, own, ref in overlap_windows(synced, references):
                a = sound_metrics(own['path'], ffmpeg, start - own['sort_time'], length)
                b = sound_metrics(ref['path'], ffmpeg, start - ref['sort_time'], length)
                if a and b:
                    mine.append(a)
                    theirs.append(b)
        except RECOVERABLE as error:
            warnings.append(note('Sound quality not measured for %s: %s', camera, error))
            continue
        if not mine:
            continue
        reference_measured.extend(theirs)
        own_average, their_average = average_metrics(mine), average_metrics(theirs)
        difference[camera] = quality_score(own_average) - quality_score(their_average)
        details[camera] = {'metrics': own_average, 'compared_stretches': len(mine),
                           'difference_vs_reference_db': round(difference[camera], 1)}
    if reference_measured:
        difference[reference_camera] = 0.0
        details[reference_camera] = {'metrics': average_metrics(reference_measured),
                                     'compared_stretches': len(reference_measured),
                                     'difference_vs_reference_db': 0.0}
    recorders = {row['camera'] for row in rows if row.get('recorder')}
    for camera in sorted(recorders - set(details)):
        # Placed through another camera, or too little overlap to compare: still check the file itself.
        clip = max(cameras.get(camera, []), key=lambda r: r['duration'], default=None)
        try:
            own = clip and sound_metrics(clip['path'], ffmpeg, max(0.0, clip['duration'] / 2 - 7.5),
                                         min(15.0, clip['duration']))
        except RECOVERABLE:
            own = None
        if own:
            details[camera] = {'metrics': own, 'compared_stretches': 0, 'difference_vs_reference_db': None}
    def broken(camera):
        metrics = details.get(camera, {}).get('metrics')
        if not metrics:
            return None
        if metrics['clipped'] > RECORDER_MAX_CLIPPED:
            return note('audible clipping')
        if metrics['contrast_db'] < RECORDER_MIN_CONTRAST_DB:
            return note('hardly any voice against the background')
        return None
    wanted = PREFERRED_AUDIO_CAMERA.strip().lower()
    if wanted and not any(wanted in c.lower() for c in cameras):
        warnings.append(note('PREFERRED_AUDIO_CAMERA "%s" matches no camera with sound; chose one automatically.', PREFERRED_AUDIO_CAMERA))
        wanted = ''
    chosen = [c for c in sorted(recorders) if wanted and wanted in c.lower()]
    # A broken recorder never becomes main audio by itself: it goes to the back.
    bad = set() if chosen else {c for c in recorders if broken(c)}
    for camera in sorted(bad):
        warnings.append(note('Audio recorder %s not used as main audio: %s. Listen to it, or set '
                             'PREFERRED_AUDIO_CAMERA to use it anyway.', camera, broken(camera)))
    scored = {c: d for c, d in difference.items() if c not in bad}
    best = max(scored, key=scored.get) if scored else None
    measured = sorted(scored, key=lambda c: (-scored[c], default_key(c)))
    unmeasured = sorted((c for c in cameras if c not in scored and c not in bad), key=default_key)
    if wanted and reference_camera and wanted in reference_camera.lower():
        order = [reference_camera] + [c for c in measured + unmeasured if c != reference_camera]
        reason = note('chosen with PREFERRED_AUDIO_CAMERA')
    elif best and best != reference_camera and scored[best] >= QUALITY_MARGIN_DB:
        order = measured + unmeasured
        reason = note('measured clearly cleaner than %s (%+.1f dB)', reference_camera, scored[best])
    else:
        order = ([reference_camera] if reference_camera in cameras and reference_camera not in bad else []) + [
            c for c in measured + unmeasured if c != reference_camera]
        reason = (note('no other camera sounded clearly better (margin %g dB)', QUALITY_MARGIN_DB)
                  if difference else note('default: no overlapping sound to compare'))
    kept = chosen or ([] if wanted else [c for c in order if c in recorders])
    if kept:
        order = kept + [c for c in order if c not in kept]
        reason = note('chosen with PREFERRED_AUDIO_CAMERA' if chosen
                      else 'a separate audio recorder always goes first')
    order += sorted(bad)
    # Recorders that go first share rank 0: two lavaliers are usually two speakers, both stay audible.
    rank = {camera: (0 if camera in kept else index) for index, camera in enumerate(order)}
    for row in rows:
        row['audio_rank'] = rank.get(row['camera'], len(order))
    lines = []
    if order:
        lines.append(note('Heard first: %s (%s).', note(' and '.join(['%s'] * len(kept)), *kept) if len(kept) > 1 else order[0],
                          reason))
    for camera in order:
        if camera in details:
            d = details[camera]
            lines.append(note('%s: %s%s', camera, describe_metrics(d['metrics']),
                              note('') if camera == reference_camera or d['difference_vs_reference_db'] is None
                              else note('; score %+.1f dB vs %s', d['difference_vs_reference_db'], reference_camera)))
        else:
            lines.append(note('%s: not measured (no confirmed overlap with %s).', camera, reference_camera))
    if order:
        lines.append(note('The check measures noise, echo, distortion and muffled sound, not taste. '
                          'Set PREFERRED_AUDIO_CAMERA to overrule it.'))
    return lines, details


def channel_levels(path, ffmpeg, channels=2):
    """Loudness (RMS, dBFS) of the first channels per quarter of a second, over the whole file and all frequencies.

    FFmpeg does the measuring, so an hour takes seconds. Some cameras and recorders store one
    channel per audio stream; those streams are read one after the other.
    """
    found = []
    for stream in range(channels):
        try:
            found += measured_levels(path, ffmpeg, ['-map', '0:a:%d' % stream, '-vn', '-af'], '')
        except RECOVERABLE:
            if not found:
                raise
            break   # no second audio stream
        if len(found) >= channels:
            break
    need(found and found[0], 'No sound could be measured: %s', path)
    return found[:channels]


def measured_levels(path, ffmpeg, options, filters):
    """The loudness per quarter of a second of every channel that comes out of these FFmpeg options and filters."""
    command = [ffmpeg, '-v', 'error', '-i', str(path)] + options + [
        filters + 'aresample=48000,asetnsamples=n=%d:p=0,astats=metadata=1:reset=1:measure_perchannel=RMS_level:'
        'measure_overall=none,ametadata=print:file=-' % (48000 * LEVEL_SECONDS), '-f', 'null', '-']
    levels = defaultdict(list)
    for line in cached_audio(command, path, 900).decode('ascii', 'replace').splitlines():
        if line.startswith('lavfi.astats.'):
            key, _, value = line.partition('=')
            levels[int(key.split('.')[2])].append(max(-200.0, number(value, -200.0)))
    return [levels[channel] for channel in sorted(levels)]


def loudest(levels):
    """The loudest sound that lasts for more than a click: three quarters of a second."""
    return max((min(run_) for run_ in zip(levels, levels[1:], levels[2:])), default=max(levels, default=-200.0))


def without_other_channel(path, ffmpeg, quiet, share):
    """The loudness of channel `quiet` (0 or 1) after taking away `share` of the other channel, sample by sample."""
    take_away = 'aformat=sample_fmts=fltp,pan=mono|c0=c%d%+.9f*c%d,' % (quiet, -share, 1 - quiet)
    try:   # one channel per audio stream; FFmpeg refuses this when there is no second stream
        return measured_levels(path, ffmpeg, ['-vn', '-filter_complex'], '[0:a:0][0:a:1]amerge=inputs=2,' + take_away)[0]
    except RECOVERABLE:
        return measured_levels(path, ffmpeg, ['-map', '0:a:0', '-vn', '-af'], take_away)[0]


def has_own_sound(path, ffmpeg, levels, quiet):
    """Whether the quiet channel holds, or may hold, a sound of its own: more than its background, and more
    than what leaks into an unused input from the other channel.

    A leak is the same waveform, only softer. So it has to disappear, everywhere in the file, when that
    share of the other channel is taken away. Following the other channel in loudness is no proof: two
    people can speak at the same moment. Too few moments to tell also counts as a sound of its own, and
    so does one that hardly rises above the noise: only a channel that is even all the way is empty.
    """
    mine, other = levels[quiet], levels[1 - quiet]
    limit = max(SILENT_DB, sorted(mine)[int(len(mine) * .10)] + EVEN_NOISE_DB)
    moments = sum(level > limit for level in mine)
    if moments < LEAK_BLOCKS:
        return moments > 0
    top = max(other) - 10.0
    distances = sorted(b - a for a, b in zip(mine, other) if b >= top)
    share = 10 ** (-distances[len(distances) // 2] / 20)
    for sign in (1, -1):   # some inputs turn the waveform upside down
        rest = without_other_channel(path, ffmpeg, quiet, sign * share)
        if len(rest) >= len(mine) - 1 and max(rest) <= limit:
            return False
    return True


def pick_channels(path, ffmpeg):
    """What goes left and right from the first two channels of a file. Returns (channels, remark).

    Both channels stay, because two microphones or two speakers can sit on them. One channel goes to
    both speakers only when the other one holds nothing in any quarter of a second of the whole
    file, or only what is proven to leak in: a single short answer keeps both, also a very soft one.
    """
    try:
        levels = channel_levels(path, ffmpeg)
    except RECOVERABLE:
        return [1, 2], note('The two audio channels could not be measured, so both are kept')
    if len(levels) == 2:
        lasting = [loudest(channel) for channel in levels]
        quiet = 0 if lasting[0] < lasting[1] else 1
        peak, voice = max(levels[quiet], default=-200.0), lasting[1 - quiet]
        empty = peak < SILENT_DB < voice
        if not empty and peak < NOTHING_TO_HEAR_DB and voice - peak >= 40:
            try:
                empty = not has_own_sound(path, ffmpeg, levels, quiet)
            except RECOVERABLE:
                pass   # not measured, so not proven
        if empty:
            return [2 - quiet, 2 - quiet], None
        if voice - lasting[quiet] >= 20:
            return [1, 2], note('One channel is much quieter than the other, and both are kept. If you hear the voice on one '
                                'side only, set that clip to mono in Clip Attributes › Audio')
    return [1, 2], None


def stereo_mapping(clip, path, ffmpeg):
    """Give the clip one stereo track from its first two channels. Returns (one microphone doubled, remark)."""
    mapping = json.loads(clip.GetAudioMapping())
    channels = int(mapping.get('embedded_audio_channels') or 0)
    need(channels >= 1, 'No embedded audio channels available: %s', path)
    selected, remark = pick_channels(path, ffmpeg) if channels > 1 else ([1, 1], None)
    if channels > 2 and remark is None:
        remark = note('More than two audio channels; you hear channels 1 and 2 (Clip Attributes › Audio shows them all)')
    payload = {'track_mapping': {'1': {'channel_idx': selected,
                                       'mute': False, 'type': 'stereo'}}}
    need(clip.SetAudioMapping(json.dumps(payload)), 'Could not map camera audio to stereo: %s', path)
    actual = json.loads(clip.GetAudioMapping())['track_mapping']['1']
    need(actual['type'].lower() == 'stereo' and actual['channel_idx'] == selected,
         'Could not verify the stereo audio mapping: %s', path)
    return selected[0] == selected[1], remark


def name_some(names, most=5):
    """'a.mov, b.mov and 7 more'"""
    names = list(names)
    kept, more = names[:most], len(names) - most
    template = ', '.join(['%s'] * len(kept))
    return note(template + ' and %d more', *kept, more) if more > 0 else note(template, *kept)


def channel_warnings(remarks):
    """One line per kind of remark, however many clips it is about."""
    return [note('%s: %s.', remark, name_some(names)) for remark, names in remarks.items()]


def primary_stereo_mapping(clip, path, ffmpeg):
    """Keep a phone's primary stereo audio; omit extra spatial stems. Returns (something doubled or left out, remark).

    Some phone recordings expose AAC stereo plus four spatial-audio tracks.
    Appending all five mappings spills them onto adjacent camera tracks and
    can make Resolve return None for one of the appended audio items.
    Exactly two mono tracks are something else: two microphones, so both are measured.
    """
    mapping = json.loads(clip.GetAudioMapping())
    tracks = mapping.get('track_mapping') or {}
    if not tracks:
        raise RuntimeError(note('No audio mapping available: %s', path))
    kinds = [str(track.get('type', '')).lower() for track in tracks.values()]
    if kinds == ['stereo']:
        return False, None
    primary = tracks.get('1') or tracks[min(tracks, key=int)]
    channels = primary.get('channel_idx') or []
    need(channels, 'No primary audio channel for %s', path)
    remark, two_inputs = None, sorted(track.get('channel_idx') or [] for track in tracks.values()) == [[1], [2]]
    if kinds == ['mono', 'mono'] and two_inputs:
        selected, remark = pick_channels(path, ffmpeg)
    else:
        selected = channels[:2] if len(channels) >= 2 else [channels[0], channels[0]]
        two_inputs = False
    payload = {'track_mapping': {'1': {'channel_idx': selected, 'mute': False,
                                       'type': 'stereo'}}}
    need(clip.SetAudioMapping(json.dumps(payload)),
         'Could not set the primary source audio: %s', path)
    actual = json.loads(clip.GetAudioMapping()).get('track_mapping') or {}
    need(list(actual) == ['1'] and actual['1']['channel_idx'] == selected
         and actual['1']['type'].lower() == 'stereo',
         'Could not verify the primary source audio: %s', path)
    return not two_inputs or selected[0] == selected[1], remark


def timeline_source_item(timeline, media_type, track_index, record_frame, key):
    """Read back the real item: Resolve can return None for a successful append."""
    for item in timeline.GetItemListInTrack(media_type, track_index) or []:
        if item is None or abs(item.GetStart() - record_frame) > 1:
            continue
        media = item.GetMediaPoolItem()
        if media and path_key(media.GetClipProperty('File Path')) == key:
            return item
    return None


def link_source_audio(timeline, pairs):
    for video_item, audio_item, path in pairs:
        need(abs(video_item.GetStart() - audio_item.GetStart()) <= 1,
             'Picture and its audio were not placed on the same frame: %s', path)
        linked_ids = {item.GetUniqueId() for item in video_item.GetLinkedItems() or [] if item}
        if audio_item.GetUniqueId() not in linked_ids:
            need(timeline.SetClipsLinked([video_item, audio_item], True),
                 'Could not link audio to picture: %s', path)
            linked_ids = {item.GetUniqueId() for item in video_item.GetLinkedItems() or [] if item}
            need(audio_item.GetUniqueId() in linked_ids,
                 'Could not verify the link between audio and picture: %s', path)


def source_from_resolve(resolve):
    directory = resolve.Fusion().RequestDir('Choose the footage folder for the %s timeline' % WORKFLOW)
    if not directory:
        return None, {}, []
    directory = Path(directory)
    need(directory.is_dir(), 'The chosen folder does not exist: %s', directory)
    paths = select_media_paths(directory)
    say('Footage folder: ' + str(directory.resolve()) + ' (' + str(len(paths)) + ' video files)')
    project = need(resolve.GetProjectManager().GetCurrentProject(), 'Open a project first.')
    return project, {}, paths


def proxy_note(rows, proxies):
    used = {str(Path(p).resolve()) for p in proxies} & {r['path'] for r in rows}
    if not used:
        return []
    return [note('%d proxy file(s) used because the original is missing (first: %s). '
                 'Put the originals back in the folder for full quality.', len(used), min(used))]


def drop_converted_proxies(rows, likely, warnings):
    """Leave out a proxy whose original has another extension, once name, duration and time agree.

    The original keeps it in row['spare'] for when Resolve can't import that original.
    """
    by_path, kept, doubtful = {r['path']: r for r in rows}, [], []
    for row in rows:
        originals = [by_path[path] for path in likely.get(row['path'], []) if path in by_path]
        same = [o for o in originals if abs(o['duration'] - row['duration']) <= max(.1, 2 / (o['source_fps'] or 25)) and (
            'metadata' not in (o.get('timestamp_source'), row.get('timestamp_source')) or
            o.get('timestamp_source') != row.get('timestamp_source') or
            abs(o['timestamp'] - row['timestamp']) <= 2)]
        for original in same:
            original.setdefault('spare', []).append(row)
        if same:
            continue
        if originals:
            doubtful.append(row['name'])
        kept.append(row)
    if doubtful:
        warnings.append(note('In a proxy folder, but not the same take as the file with that name next to it, so both are '
                             'on the timeline: %s.', name_some(doubtful)))
    if len(kept) < len(rows):
        say('Proxy copies skipped (other extension):', len(rows) - len(kept))
    return kept


def stand_in(original, proxy):
    """The row for a proxy that takes the place of its original: the original says who recorded it and when."""
    kept = ('camera', 'make', 'camera_model', 'camera_folder', 'is_phone', 'capture_app', 'timestamp', 'timestamp_source',
            'profile', 'tagged_709', 'sony_metadata')
    return dict(proxy, **{key: original[key] for key in kept if key in original})


def rescue_with_proxies(rows, excluded, spares, ffprobe, warnings):
    """Use the proxy with exactly the same name for a file FFprobe refused. Its row never existed, so
    nothing else would look at that proxy. spares: {file: its proxies}."""
    used = []
    for item in excluded:
        readable = [r for r in inspect_sources(spares.get(str(item['file']), []), ffprobe)[0] if not r.get('recorder')]
        if readable:
            rows.append(dict(readable[0], spare=readable[1:]))
            used.append(readable[0]['name'])
            item['reason'] = note('%s Its proxy is used instead.', item['reason'])
    if used:
        warnings.append(note('The original of these clips could not be read, so their proxies are on the timeline: %s. Replace the '
                             'originals with a good copy for full quality.', name_some(used)))


class MediaPaths(list):
    def __init__(self, values, warnings=(), ignored=0, proxies=(), likely=None, spares=None):
        super().__init__(values)
        self.warnings = list(warnings)
        self.ignored = ignored
        self.proxies = list(proxies)   # proxy files used because their original is missing
        self.likely = dict(likely or {})   # proxy file: originals with the same name but another extension
        self.spares = dict(spares or {})   # original: its proxies with exactly the same name, left out


def select_media_paths(directory):
    """Scan recursively without following folder links or guessing by filenames."""
    directory = Path(directory)
    warnings, paths, seen = [], [], set()
    ignored = 0
    def scan_error(error):
        warnings.append(note('Folder not readable: %s', error))
    for parent, folders, filenames in os.walk(directory, followlinks=False, onerror=scan_error):
        folders[:] = sorted(f for f in folders if not f.startswith('.') and f not in ('__MACOSX',))
        for name in sorted(filenames):
            path = Path(parent) / name
            if name.startswith('.') or path.suffix.lower() not in VIDEO_SUFFIXES | AUDIO_SUFFIXES:
                ignored += 1
                continue
            try:
                real = path.resolve(strict=True)
                if not real.is_file() or path_key(real) in seen:
                    continue
                seen.add(path_key(real))
                paths.append(path)
            except OSError as error:
                warnings.append(note('File not accessible: %s (%s)', path, error))
    paths.sort()
    proxy_names = {'proxy', 'proxies', 'proxy media', 'optimized media'}
    def owner(path):
        for ancestor in path.parents:
            if ancestor == directory.parent:
                break
            if ancestor.name.casefold() in proxy_names:
                return ancestor.parent
        return None
    originals, stems, spares = {}, defaultdict(list), defaultdict(list)
    for path in paths:
        if owner(path) is None:
            originals[(path.parent, path.name.casefold())] = str(path.resolve())
            if path.suffix.lower() in VIDEO_SUFFIXES:   # take.wav next to Proxy/take.mov is a recorder, not its original
                stems[(path.parent, path.stem.casefold())].append(str(path.resolve()))
    selected, proxy_only, stand_ins, likely = [], defaultdict(list), [], {}
    for path in paths:
        proxy_owner = owner(path)
        if proxy_owner is None:
            selected.append(path)
        elif (proxy_owner, path.name.casefold()) in originals:
            spares[originals[(proxy_owner, path.name.casefold())]].append(str(path.resolve()))
        else:
            try:
                duplicate = any(filecmp.cmp(path, previous, shallow=False)
                                for previous in proxy_only[path.name.casefold()])
            except OSError:
                duplicate = False
            if not duplicate:
                proxy_only[path.name.casefold()].append(path)
                selected.append(path)
                stand_ins.append(path)
                # take.MP4 with Proxy/take.mov: the same take, if the duration agrees (checked after reading both).
                if path.suffix.lower() in VIDEO_SUFFIXES and stems.get((proxy_owner, path.stem.casefold())):
                    likely[str(path.resolve())] = stems[(proxy_owner, path.stem.casefold())]
    say('Proxy copies skipped:', len(paths) - len(selected), '; non-video/helper files ignored:', ignored)
    return MediaPaths(selected, warnings, ignored, stand_ins, likely, spares)


def configured_profile(camera):
    """Longest matching CAMERA_PROFILES key wins, so 'Canon EOS R6' beats 'Canon'."""
    matches = [key for key in CAMERA_PROFILES if key and key.lower() in camera.lower()]
    return CAMERA_PROFILES[max(matches, key=len)] if matches else None


def choose_profile(row, detected):
    """Return (input colour space, evidence); strongest evidence first."""
    configured = configured_profile(row['camera'])
    if configured:
        return configured, 'CAMERA_PROFILES setting'
    if row['profile']:
        return row['profile'], 'camera metadata'
    detected = clean(detected)
    # Resolve reads camera metadata for many log formats (Apple Log, BRAW, Canon, ...).
    # 'Project' and Rec.709 are its defaults, not evidence about the camera.
    if detected and detected.lower() != 'project' and not detected.lower().startswith('rec.709'):
        return detected, 'detected by Resolve'
    if row['tagged_709']:
        return 'Rec.709 Gamma 2.4', 'Rec.709 tag in the file'
    return None, None


def assign_profiles(rows, imported, warnings):
    """Decide and apply each clip's input colour space; report it per camera."""
    for row in rows:
        detected = imported[row['key']].GetClipProperty('Input Color Space')
        row['colour'], row['colour_source'] = choose_profile(row, detected)
    # A clip without evidence takes its camera's profile from same-day recordings
    # in the same folder, but only when those all agree.
    for row in rows:
        if row['colour']:
            continue
        siblings = [o for o in same_folder_and_day(row, rows)
                    if o['camera'] == row['camera'] and o['colour_source'] in
                    ('CAMERA_PROFILES setting', 'camera metadata', 'detected by Resolve')]
        profiles = {o['colour'] for o in siblings}
        if len(profiles) == 1:
            row['colour'] = profiles.pop()
            row['colour_source'] = 'same camera, same folder and day'
            warnings.append(note('Colour profile for %s taken from recordings of the same camera; metadata missing.', row['name']))
    unknown = defaultdict(int)
    for row in rows:
        if not row['colour']:
            unknown[row['camera']] += 1
            continue
        clip = imported[row['key']]
        try:
            applied = clip.SetClipProperty('Input Color Space', row['colour'])
            actual = clip.GetClipProperty('Input Color Space')
            if not applied or actual != row['colour']:
                warnings.append(note('Check the colour profile of %s: asked for "%s", Resolve reports "%s". '
                                     'Is the name spelled exactly as in Resolve?', row['path'], row['colour'], actual))
        except RuntimeError as error:
            warnings.append(note('Colour profile not set for %s: %s', row['path'], error))
    for camera, count in sorted(unknown.items()):
        warnings.append(note('Colour profile unknown for %d clip(s) from %s; treated as Rec.709. If this camera '
                             'recorded log or HDR, add it to CAMERA_PROFILES at the top of the script.', count, camera))


def camera_summary(rows):
    summary = {}
    for row in rows:
        entry = summary.setdefault(row['camera'], {'camera': row['camera'], 'clips': 0,
                                                   'reference_audio': row['reference_audio'], 'colours': set()})
        entry['clips'] += 1
        if row.get('recorder'):
            entry['colours'].add(note('none, sound only'))
            continue
        if not row['colour']:
            entry['colours'].add(note('unknown, treated as Rec.709'))
            continue
        # A name typed into CAMERA_PROFILES can be anything; the others come from the camera or Resolve.
        typed = row['colour_source'] == 'CAMERA_PROFILES setting'
        entry['colours'].add(note('%s (%s)', row['colour'] if typed else note(row['colour']), note(row['colour_source'])))
    return [{'camera': e['camera'], 'clips': e['clips'], 'reference_audio': e['reference_audio'],
             'colour': note('; '.join(['%s'] * len(e['colours'])), *sorted(e['colours']))} for e in summary.values()]


# --- Multicam -----------------------------------------------------------------
# The script's own sync decides where every clip belongs. Each clip gets that
# moment as its start timecode in Resolve (the file itself is never changed) and
# a camera number; Resolve then builds the multicam on timecode, one angle per
# camera. Resolve's multicam audio modes either fall silent where the first angle
# did not record, or play every camera at once (tested 18 Oct 2026), so the
# timeline uses the multicam for picture only and places the cameras' own sound
# underneath, exactly like the YouTube timeline: best camera audible, the next
# one taking over in its gaps.

MAX_SHOOT_HOURS = 20  # timecode starts at 01:00:00:00 and must stay below 24 hours


def shoot_sessions(rows):
    """Group recordings into shoots: a long pause or a different day starts a new one."""
    sessions = []
    for row in sorted(rows, key=lambda r: (r['sort_time'], r['path'])):
        end = row['sort_time'] + row['duration']
        if (sessions and row['sort_time'] <= sessions[-1]['end'] + SHOOT_GAP_HOURS * 3600
                and end - sessions[-1]['start'] <= MAX_SHOOT_HOURS * 3600):
            sessions[-1]['rows'].append(row)
            sessions[-1]['end'] = max(sessions[-1]['end'], end)
        else:
            sessions.append({'start': row['sort_time'], 'end': end, 'rows': [row]})
    return sessions


def picture_stretches(rows, gap=.5):
    """Runs of time with at least one camera recording; shorter gaps than `gap` seconds stay."""
    stretches = []
    for row in sorted(rows, key=lambda r: r['sort_time']):
        end = row['sort_time'] + row['duration']
        if stretches and row['sort_time'] <= stretches[-1]['end'] + gap:
            stretches[-1]['rows'].append(row)
            stretches[-1]['end'] = max(stretches[-1]['end'], end)
        else:
            stretches.append({'start': row['sort_time'], 'end': end, 'rows': [row]})
    return stretches


def picture_gaps(stretch, fps):
    """Pauses inside a stretch in which no camera recorded, from one frame long: (start, end)."""
    gaps, end = [], stretch['start']
    for row in sorted(stretch['rows'], key=lambda r: r['sort_time']):
        if round((row['sort_time'] - end) * fps) >= 1:
            gaps.append((end, row['sort_time']))
        end = max(end, row['sort_time'] + row['duration'])
    return gaps


def source_end(in_frame, frames, fps, rate, available=None):
    """Last source frame for a piece of `frames` timeline frames. Resolve rounds a clip with
    another frame rate down, so rounding here too would leave a black frame after the piece."""
    needed = frames / fps * rate
    # A clip slower than the timeline moves in whole source frames: stay short, a piece can't overlap the next.
    end = in_frame + (math.ceil(needed - 1e-6) if rate >= fps else max(1, math.floor(needed + 1e-6)))
    return min(end, available) if available else end


def picture_plan(stretch, angle, minimum):
    """What goes on V1: (start, end, None for the multicam, or the clip that has picture).

    The multicam shows angle 1, so it is used wherever angle 1 recorded. Elsewhere
    the best camera with picture fills in. Parts shorter than `minimum` seconds join
    the part before them, if that part can run on: a clip can't pass its own end.
    """
    rows = sorted(stretch['rows'], key=lambda r: (angle[r['camera']], r['sort_time']))
    main = [(r['sort_time'], r['sort_time'] + r['duration']) for r in rows if angle[r['camera']] == 1]
    moments = sorted({stretch['start'], stretch['end']}
                     | {t for r in rows for t in (r['sort_time'], r['sort_time'] + r['duration'])
                        if stretch['start'] < t < stretch['end']})
    plan = []
    for start, end in zip(moments, moments[1:]):
        middle = (start + end) / 2
        if any(a <= middle < b for a, b in main):
            source = None
        else:
            # A gap of under half a second has no camera at all: the multicam covers it.
            source = next((r for r in rows if r['sort_time'] <= middle < r['sort_time'] + r['duration']), None)
        last = plan[-1][2] if plan else False
        room = last is None or (last and last['sort_time'] + last['duration'] >= end)
        if plan and (last is source or (end - start < minimum and room)):
            plan[-1][1] = end
        else:
            plan.append([start, end, source])
    return [tuple(part) for part in plan]


def timecode_string(frames, rate, drop_frame=False):
    """Frame count to timecode at a clip's own rate; 29.97/59.94 drop-frame when the clip uses it."""
    nominal = int(round(rate))
    if drop_frame and nominal in (30, 60):
        drop = 2 if nominal == 30 else 4
        per_minute = nominal * 60 - drop
        per_ten = per_minute * 10 + drop
        tens, rest = divmod(frames, per_ten)
        frames += drop * 9 * tens + (drop * ((rest - drop) // per_minute) if rest > drop else 0)
    ff = frames % nominal
    seconds = frames // nominal
    return '%02d:%02d:%02d%s%02d' % (seconds // 3600, seconds // 60 % 60, seconds % 60,
                                     ';' if drop_frame and nominal in (30, 60) else ':', ff)


def multicam_timecode(elapsed, clip_rate, drop_frame=False):
    """Start timecode for a clip that starts `elapsed` real seconds into a shoot.

    Resolve turns a clip's start timecode into time as frame count / real frame
    rate, also for 23.976/29.97/59.94 non-drop clips (measured 18 Oct 2026: a
    29.97 non-drop clip labelled by the clock landed 0.1% late, 4.6 s at 76
    minutes). So every clip gets the frame number of its real start time, at its
    own real rate, counted from a shared origin of one hour; drop-frame or
    non-drop only changes how that frame number is written.
    """
    nominal = int(round(clip_rate))
    rate = nominal * 1000 / 1001 if abs(clip_rate - nominal * 1000 / 1001) < .01 else clip_rate
    return timecode_string(round((3600 + elapsed) * rate), clip_rate, drop_frame and nominal in (30, 60))


def same_timecode(a, b):
    return str(a).replace(';', ':') == str(b).replace(';', ':')


def set_multicam_identity(clip, row, timeline_fps, first, number_, camera):
    """Give one clip its synced start timecode and camera number; read both back."""
    drop = str(clip.GetClipProperty().get('Drop frame', '0')) == '1'
    code = multicam_timecode(row['sort_time'] - first, row.get('fps') or timeline_fps, drop)
    metadata = {'Camera #': str(number_), 'Angle': angle_name(number_, camera)}
    if not (clip.SetClipProperty('Start TC', code) and clip.SetMetadata(metadata)):
        return False
    stored = clip.GetMetadata() or {}
    return (same_timecode(clip.GetClipProperty().get('Start TC'), code)
            and all(stored.get(key) == value for key, value in metadata.items()))


def angle_name(number, camera):
    # Resolve orders angles by name: the number keeps the best-sounding camera first.
    return '%d · %s' % (number, camera)


def colour_groups_per_camera(project, timeline, camera_of_clip, warnings, colours=None):
    """One colour group per camera, and every clip that sits on V1 directly joins its camera's group.

    Those clips are not part of the multicam, so a grade on that camera inside the multicam
    never reaches them (measured in Resolve Studio 21.2, 8 Nov 2026); a group grade does.
    The clips inside the multicam can't be reached through the API: the user adds them to
    the same group after Open in Timeline. Each group's name carries its camera's clip colour
    (colour_group_name), in the order of `colours`. Returns {camera: group}.
    """
    groups = {}
    present = set(camera_of_clip.values())
    for camera in [c for c in (colours or {}) if c in present] + sorted(present - set(colours or {})):
        group = project.AddColorGroup(colour_group_name(camera, colours or {}))
        if group:
            groups[camera] = group
        else:
            warnings.append(note('Could not make a colour group for camera %s.', camera))
    missed = 0
    for item in timeline.GetItemListInTrack('video', 1) or []:
        clip = item.GetMediaPoolItem() if item else None
        camera = camera_of_clip.get(clip.GetUniqueId()) if clip else None
        if camera and not (camera in groups and item.AssignToColorGroup(groups[camera])):
            missed += 1
    if missed:
        warnings.append(note('%d clip(s) on V1 could not join their camera\'s colour group; grade them by hand.', missed))
    return groups


# Resolve's own clip colours, the most distinct first; Blue is left out because it looks like an uncoloured clip.
CAMERA_COLOURS = ['Orange', 'Teal', 'Yellow', 'Violet', 'Lime', 'Pink', 'Brown', 'Navy',
                  'Apricot', 'Olive', 'Green', 'Purple', 'Tan', 'Beige', 'Chocolate']


def camera_order(rows):
    """Cameras in multicam angle order: best sound first (as build_multicam numbers the angles), then by name."""
    return sorted({r['camera'] for r in rows},
                  key=lambda c: (min(r.get('audio_rank', 99) for r in rows if r['camera'] == c), c))


def colour_group_name(camera, colours):
    """'Sony ILCE-7M4 (Orange)': the clip colour in the group's name links the Clip Color filter to its group."""
    return '%s (%s)' % (camera, colours[camera]) if camera in colours else camera


def clip_colour_per_camera(clip_cameras, warnings, order=None):
    """Give every source clip its camera's clip colour, so you can see which clip came from which camera.

    The colour sits on the media pool clip, so it shows on the clips inside the multicam (Open in Timeline)
    and on the clips that sit on V1 directly, on the Edit and the Color page; there the Clips filter
    (Clip Color) shows one camera at a time (measured in Resolve Studio 21.2, 8 Nov 2026). The multicam
    item itself keeps no colour: it holds every camera. Colours follow `order` (angle order: angle 1 is
    Orange), with any camera not in it after, by name. Returns {camera: colour} in that order.
    """
    present = {camera for _, camera in clip_cameras}
    cameras = [c for c in (order or []) if c in present] + sorted(present - set(order or []))
    colours = {camera: CAMERA_COLOURS[i % len(CAMERA_COLOURS)] for i, camera in enumerate(cameras)}
    if len(cameras) > len(CAMERA_COLOURS):
        warnings.append(note('%d cameras but only %d clip colours: some cameras share a colour, so check the camera '
                             'before you add filtered clips to a group.', len(cameras), len(CAMERA_COLOURS)))
    applied, missed = set(), 0
    for clip, camera in clip_cameras:
        if clip.SetClipColor(colours[camera]):
            applied.add(camera)
        else:
            missed += 1
    if missed:
        warnings.append(note('%d clip(s) did not get their camera\'s clip colour.', missed))
    # Only list a camera's colour when at least one of its clips really has it.
    return {camera: colour for camera, colour in colours.items() if camera in applied}


def build_multicam(resolve, project, pm, pool, imported, rows, recorders, fps, report, warnings, excluded, ffmpeg):
    sessions = shoot_sessions(rows)
    if len(sessions) > 1:
        warnings.append(note('%d separate shoots found (more than %g hours apart, or longer than %d hours); '
                             'each gets its own multicam clip.', len(sessions), SHOOT_GAP_HOURS, MAX_SHOOT_HOURS))
    title = WORKFLOW + ' timeline ' + datetime.now().strftime('%Y-%m-%d %H%M%S')
    timeline = need(pool.CreateEmptyTimeline(title), 'Could not create the timeline.')
    report['timeline'] = title
    need(project.SetCurrentTimeline(timeline), 'Could not open the timeline.')
    need(timeline.SetSettings({'useCustomSettings': '1', 'timelineResolutionWidth': WIDTH,
                              'timelineResolutionHeight': HEIGHT, 'videoMonitorFormat': monitor_format(fps)}),
         'Could not apply custom timeline settings.')
    need(timeline.SetSettings(managed_color_settings()), 'Could not apply timeline colour management.')
    settings = timeline.GetSettings()
    need(settings.get('useCustomSettings') == '1', '"Use project settings" is still on.')
    need(settings.get('timelineResolutionWidth') == WIDTH and settings.get('timelineResolutionHeight') == HEIGHT,
         'The timeline has the wrong picture size.')
    need(abs(number(settings.get('timelineFrameRate')) - fps) < .02, 'The timeline has the wrong frame rate.')
    need(settings.get('videoMonitorFormat') == monitor_format(fps), 'The timeline monitor has the wrong frame rate.')
    need(all(settings.get(key) == value for key, value in managed_color_settings().items()),
         'Project and timeline use different colour management.')
    need(timeline.SetTrackName('video', 1, 'Multicam'), 'Could not name the video track.')
    labels = allocate_tracks(rows + recorders, fps)  # MAIN_CAMERA doesn't apply to multicam
    audio_labels = {row['audio_track_index']: row['lane_label'] for row in rows + recorders}
    for label in labels.values():
        if 'overlap' in label:
            warnings.append(note('Clips of one camera overlap in time and share one multicam angle; '
                                 'check them by hand: %s', label))
    for index, label in sorted(audio_labels.items()):
        while timeline.GetTrackCount('audio') < index:
            need(timeline.AddTrack('audio', 'stereo'), 'Could not add an audio track.')
        need(timeline.SetTrackName('audio', index, label + ' audio'), 'Could not name an audio track.')
    cursor = timeline.GetStartFrame()
    accepted, audio_items, multicams, spans, black = [], [], [], [], []
    direct, asked, off = 0, {}, []
    for number_, session in enumerate(sessions, 1):
        # Timecode and angles are relative to the earliest clip Resolve accepts, so
        # a refused clip means a second pass over the clips that are left.
        members = list(session['rows'])
        while members:
            cameras = sorted({r['camera'] for r in members},
                             key=lambda c: (min(r.get('audio_rank', 99) for r in members if r['camera'] == c), c))
            angle = {camera: i + 1 for i, camera in enumerate(cameras)}
            first = min(r['sort_time'] for r in members)
            refused = [row for row in sorted(members, key=lambda r: (angle[r['camera']], r['sort_time']))
                       if not set_multicam_identity(imported[row['key']], row, fps, first,
                                                    angle[row['camera']], row['camera'])]
            if not refused:
                break
            for row in refused:
                excluded.append({'file': row['path'], 'reason': note('Resolve did not accept the multicam timecode for this clip.')})
            members = [r for r in members if r not in refused]
        if not members:
            continue
        if len(cameras) == 1:
            warnings.append(note('Shoot %d has only one camera (%s); its multicam has a single angle.', number_, cameras[0]))
        name = note('Multicam %d · %s', number_, note(local_time(session['start']).strftime('%Y-%m-%d %H:%M')))
        options = {'name': str(name), 'angleSyncMode': resolve.MULTICAM_ANGLE_SYNC_TIMECODE,
                   'detectSameCameraClipsMode': resolve.MULTICAM_DETECT_BY_CAMERA_NUMBER,
                   'angleNameMode': resolve.MULTICAM_ANGLE_NAME_ANGLE,
                   'multicamAudioMode': resolve.MULTICAM_AUDIO_REFERENCE,
                   'frameRate': float(fps), 'createBinForSourceClips': False}
        created = [m for m in pool.CreateMulticamClip([imported[r['key']] for r in members], options) or [] if m]
        need(len(created) == 1, 'Resolve could not create the multicam clip for shoot %d.', number_)
        multicam = created[0]
        expected = round((max(r['sort_time'] + r['duration'] for r in members) - first) * fps)
        length = int(number(multicam.GetClipProperty().get('Frames')))
        # Whole frames per clip: with a slower camera in it, a multicam ends up to one of its frames early.
        rounding = 1 + max(math.ceil(fps / (r.get('fps') or fps) - 1e-6) for r in members)
        if abs(length - expected) > rounding:
            warnings.append(note('Multicam %d is %.1f s long, expected %.1f s: Resolve may have left a clip out. '
                                 'Check it with Clip › Open in Timeline.', number_, length / fps, expected / fps))
        multicams.append({'name': name, 'angles': [note('%d · %s', angle[c], c) for c in cameras],
                          'clips': len(members), 'start_frame': cursor})
        asked[name] = [(r, angle_name(angle[r['camera']], r['camera']), r['sort_time'] - first,
                        imported[r['key']].GetName()) for r in members]
        accepted.extend(members)
        # The timeline shows only the stretches with picture; pauses between
        # recordings stay inside the multicam clip and never reach the edit.
        for stretch in picture_stretches(members):
            ends = [cursor]
            black += [note('%s (%.2f s)', timeline_code(timeline, cursor + round((first_ - stretch['start']) * fps), fps), last_ - first_)
                      for first_, last_ in picture_gaps(stretch, fps)]
            # A script can't choose a multicam item's angle, and a new item always shows
            # angle 1. Where that camera has no picture, the clip that has picture goes on
            # V1 itself; with one camera there is nothing to switch to anyway.
            for part_start, part_end, row in picture_plan(stretch, angle, 2 / fps):
                record = cursor + round((part_start - stretch['start']) * fps)
                frames = cursor + round((part_end - stretch['start']) * fps) - record
                if frames < 1:
                    continue
                if row is None:
                    in_frame = round((part_start - first) * fps)
                    info = {'mediaPoolItem': multicam, 'startFrame': in_frame,
                            'endFrame': min(in_frame + frames, length or expected)}
                else:
                    rate = row.get('fps') or fps
                    in_frame = round((part_start - row['sort_time']) * rate)
                    info = {'mediaPoolItem': imported[row['key']], 'startFrame': in_frame,
                            'endFrame': source_end(in_frame, frames, fps, rate, row.get('frames'))}
                    direct += 1
                if info['endFrame'] <= info['startFrame']:
                    continue
                present = {i.GetUniqueId() for i in timeline.GetItemListInTrack('video', 1) or [] if i}
                try:
                    pool.AppendToTimeline([dict(info, recordFrame=record, trackIndex=1, mediaType=1)])
                except RuntimeError:
                    pass
                items = [i for i in timeline.GetItemListInTrack('video', 1) or [] if i and i.GetUniqueId() not in present]
                placed = next((i for i in items if i.GetStart() == record), None) or next(
                    (i for i in items if abs(i.GetStart() - record) <= 1), None)
                if placed is None and frames <= 2:
                    # A camera with another frame rate ran on for less than one timeline frame.
                    off.append(note('%s at %s could not be placed (%d frame(s) of picture)', name if row is None else row['name'],
                                    timeline_code(timeline, record, fps), frames))
                    direct -= row is not None
                    continue
                need(placed, 'Could not place multicam clip %d on the timeline.', number_)
                ends.append(placed.GetEnd())
                # Compared with the plan. Only the frames lost to rounding at the end of a clip are forgiven.
                possible = round((info['endFrame'] - in_frame) * fps / (fps if row is None else rate))
                forgiven = rounding if row is None else math.ceil(fps / rate - 1e-6)
                problem = placement_problem(placed, record, possible if 0 < frames - possible <= forgiven else frames,
                                            in_frame, fps if row is None else rate, fps)
                if problem:
                    off.append(note('%s at %s %s', name if row is None else row['name'], timeline_code(timeline, record, fps), problem))
            audio_requests = [(row, cursor + round((row['sort_time'] - stretch['start']) * fps))
                              for row in stretch['rows'] if row['audio']]
            if audio_requests:
                try:
                    pool.AppendToTimeline([{'mediaPoolItem': imported[r['key']], 'recordFrame': pos,
                                            'trackIndex': r['audio_track_index'], 'mediaType': 2} for r, pos in audio_requests])
                except RuntimeError:
                    pass
                index = timeline_items_index(timeline, 'audio', {r['audio_track_index'] for r, _ in audio_requests})
                for row, position in audio_requests:
                    item = index.get((row['audio_track_index'], position, row['key']))
                    if item is None:
                        try:
                            pool.AppendToTimeline([{'mediaPoolItem': imported[row['key']], 'recordFrame': position,
                                                    'trackIndex': row['audio_track_index'], 'mediaType': 2}])
                        except RuntimeError:
                            pass
                        item = timeline_source_item(timeline, 'audio', row['audio_track_index'], position, row['key'])
                    if item is None:
                        warnings.append(note('Source audio missing on the timeline: %s', row['path']))
                        continue
                    audio_items.append((row, item))
                    ends.append(item.GetEnd())
                    problem = placement_problem(item, position, sound_frames(row, fps))
                    if problem:
                        off.append(note('sound of %s at %s %s', row['name'], timeline_code(timeline, position, fps), problem))
            spans.append((stretch['start'], stretch['end'], cursor))
            # The next stretch starts after whatever ends last, picture or sound.
            cursor = max(ends)
        say('Multicam', number_, '/', len(sessions), ':', len(members), 'clips,', len(cameras), 'cameras')
    need(multicams, 'No multicam clip could be made; see the report.')
    if off:
        warnings.append(note('Not placed as asked: %s.', name_some(off, 10)))
    if black:
        warnings.append(note('Short pause in which no camera recorded, so the picture is black there: %s.', name_some(black, 10)))
    report['selected'] = len(accepted)
    for index in audio_labels:
        need(timeline.SetTrackEnable('audio', index, True), 'Could not enable an audio track.')
    wanted = apply_audio_priority(timeline, pool, imported, [(row, item, None, 0.0) for row, item in audio_items]
                                  + place_recorder_audio(pool, timeline, imported, recorders, spans, fps, warnings), fps, warnings,
                                  ffmpeg)
    link_audio_to_picture(timeline, pool, {imported[r['key']].GetUniqueId(): (r.get('fps') or fps, r.get('frames') or round(r['duration'] * (r.get('fps') or fps)))
                                           for r in accepted + recorders}, fps, warnings)
    check_heard(timeline, imported, wanted, fps, warnings)
    colours = clip_colour_per_camera([(imported[r['key']], r['camera']) for r in accepted], warnings,
                                     camera_order(accepted))
    report['clip_colours'] = colours
    before = len(warnings)
    grouped_cameras = colour_groups_per_camera(
        project, timeline, {imported[r['key']].GetUniqueId(): r['camera'] for r in accepted}, warnings, colours)
    report['colour_groups'] = [note('%s (%s)', camera, note(colours[camera])) if camera in colours else note('%s', camera)
                               for camera in grouped_cameras]
    if direct:
        # Only claim the groups worked when colour_groups_per_camera added no warning of its own.
        grouped = note(' Each one is in its camera\'s colour group: to grade a camera once, open the multicam '
                       '(Edit page › Clip › Open in Timeline), go to the Color page, show that camera\'s clips (Clips › Clip '
                       'Color), add them to the same group and grade the group (Group Post-Clip).')
        warnings.append(note('%d stretch(es) had no picture from the first camera: the clip that has picture sits on V1 '
                             'directly, so those parts are not multicam.%s', direct, grouped if len(warnings) == before else note('')))
    landscape = [r for r in accepted if r.get('orientation') == 'landscape']
    if VERTICAL and landscape:
        warnings.append(note('%d landscape clip(s) are centre-cropped to 9:16 inside the multicam: only the middle third '
                             'of the picture stays visible. Check that nobody is cut off.', len(landscape)))
    clip_checks(accepted + recorders, spans, timeline, fps, warnings)
    save_new_project(pm, report['project'])
    # After saving, so that nothing is lost if this extra check goes wrong. Nor may it make a
    # finished timeline look like a failed one: the report then says "contents not checked".
    try:
        check_multicams(resolve, timeline, asked, multicams, fps, warnings)
    except Exception:
        for entry in multicams:
            entry['verified_clips'] = None
    report.update(timeline=title, timeline_fps=fps, multicams=multicams,
                  source_frame_rates=sorted({r['source_fps'] for r in accepted}),
                  source_files=[r['path'] for r in accepted + recorders], cameras=camera_summary(accepted + recorders),
                  duration_seconds=(cursor - timeline.GetStartFrame()) / fps,
                  color_output=project.GetSettings().get('colorSpaceOutput'), warnings=sorted(set(warnings)))
    resolve.OpenPage('edit')
    return report


def build(resolve, project, imported, disk_paths, ffprobe, ffmpeg):
    started = time.monotonic()
    trim_audio_cache()
    report = {'status': 'preflight', 'script_version': VERSION, 'platform': sys.platform, 'warnings': list(getattr(disk_paths, 'warnings', [])),
              'ignored_nonvideo_files': getattr(disk_paths, 'ignored', 0), 'excluded': [], 'selected': 0}
    try:
        result = build_inner(resolve, project, imported, disk_paths, ffprobe, ffmpeg, report)
        result['status'] = 'completed_with_notes' if result['warnings'] or result['excluded'] else 'completed'
    except Exception as error:
        report['status'] = 'failed'
        report['error'] = message_of(error)
        # Keep partial output inspectable; never report partial work as complete.
        if report.get('project'):
            try:
                save_new_project(resolve.GetProjectManager(), report['project'])
            except Exception:
                pass
        report['elapsed_seconds'] = round(time.monotonic() - started, 2)
        save_report(report)
        raise
    result['elapsed_seconds'] = round(time.monotonic() - started, 2)
    trim_audio_cache()
    return save_report(result)


def build_inner(resolve, project, imported, disk_paths, ffprobe, ffmpeg, report):
    # First, before the long analysis: may the new project go here, and is the open work safe?
    pm = resolve.GetProjectManager()
    problem = library_problem(pm)
    need(problem is None, problem)
    identity = project_identity(pm, project)
    untitled = identity[1] == 'Untitled Project'
    if untitled:
        problem = untitled_problem(project)
        need(problem is None, problem)
    if MULTICAM:
        need(getattr(resolve, 'MULTICAM_ANGLE_SYNC_TIMECODE', None) is not None
             and callable(getattr(project.GetMediaPool(), 'CreateMulticamClip', None)),
             '%s Timeline needs DaVinci Resolve 21.1 or newer.', note(WORKFLOW))
    paths = list(dict.fromkeys(Path(p).resolve() for p in
                 ([Path(p) for p in imported] if disk_paths is None else disk_paths)))
    rows, excluded = inspect_sources(paths, ffprobe)
    report['excluded'] = excluded
    warnings = report['warnings']
    rescue_with_proxies(rows, excluded, getattr(disk_paths, 'spares', {}), ffprobe, warnings)
    likely = getattr(disk_paths, 'likely', {})
    rows = drop_converted_proxies(rows, likely, warnings)
    warnings.extend(proxy_note(rows, [p for p in getattr(disk_paths, 'proxies', [])
                                      if not any(o in {r['path'] for r in rows} for o in likely.get(str(Path(p).resolve()), []))]))
    recorders = drop_duplicate_files([r for r in rows if r.get('recorder')], warnings)
    rows = [r for r in rows if not r.get('recorder')]
    need(rows, 'No usable video in this format found; see the report.')
    warnings.extend(reconcile_missing_camera_metadata(rows))
    separate_equal_cameras(rows, ffmpeg, warnings)
    def inspected(found):
        return [{'file': r['path'], 'camera': r['camera'], 'camera_folder': r.get('camera_folder', ''), 'model': model_name(r)}
                for r in found]
    report['inspected'] = inspected(rows + recorders)
    for row in rows:
        if row.get('timestamp_source', 'metadata') != 'metadata':
            warnings.append(note('No recording time for %s; file date used, order not confirmed.', row['path']))
    fps = timeline_frame_rate(rows)
    for row in rows:
        if row.get('rate_warning'):
            warnings.append(note('%s: %s', row['path'], row['rate_warning']))
    need_same_project(pm, identity)
    if untitled:
        problem = untitled_problem(project)   # again: you may have started working in it meanwhile
        need(problem is None, problem)
    else:
        need(pm.SaveProject(), 'Could not save the current project, so nothing was changed. Save it yourself '
                               '(File › Save Project), then run the script again.')
        need_same_project(pm, identity)
    new_name = WORKFLOW + ' ' + datetime.now().strftime('%Y-%m-%d %H%M%S-%f')
    project = need(pm.CreateProject(new_name), 'Could not create a new project.')
    report['project'] = new_name
    settings = managed_color_settings()
    settings.update({'colorSpaceInput': 'Rec.709 Gamma 2.4',
                     'timelineResolutionWidth': WIDTH, 'timelineResolutionHeight': HEIGHT,
                     'timelineFrameRate': format(fps, 'g'), 'videoMonitorFormat': monitor_format(fps)})
    if VERTICAL and MULTICAM:
        # Angles inside a multicam can't be scaled one by one through the API; the
        # project rule "scale full frame with crop" fills 9:16 with landscape angles.
        settings['timelineInputResMismatchBehavior'] = 'scaleToCrop'
    need(project.SetSettings(settings), 'Could not apply project and colour settings.')
    if VERTICAL and MULTICAM:
        need(project.GetSettings().get('timelineInputResMismatchBehavior') == 'scaleToCrop',
             'Could not set "scale full frame with crop" for the multicam angles.')
    pool = project.GetMediaPool()
    need(pool.SetCurrentFolder(pool.GetRootFolder()), 'Could not open the Master bin.')
    originals = {r['path'] for r in rows}
    def spares(row):
        """Proxies of a file Resolve refused. They stay out until then: the original always goes first."""
        same_name, _ = inspect_sources(getattr(disk_paths, 'spares', {}).get(row['path'], []), ffprobe)
        return [stand_in(row, proxy) for proxy in same_name + row.get('spare', []) if not proxy.get('recorder')]
    rows, imported = import_sources(pool, rows, excluded, spares)
    need(rows, 'Resolve cannot use any of the selected video files; see the report.')
    used = [r for r in rows if r['path'] not in originals]
    if used:
        report['inspected'] += inspected(used)
        warnings.append(note('Resolve could not import the original of these clips, so their proxies are on the timeline: %s. '
                             'Convert the originals to a format Resolve reads for full quality.', name_some(r['name'] for r in used)))
    # An unsupported low-rate file must not dictate the surviving timeline rate.
    fps = timeline_frame_rate(rows)
    need(project.SetSettings({'timelineFrameRate': format(fps, 'g'), 'videoMonitorFormat': monitor_format(fps)}),
         'Could not set the frame rate of the imported clips.')
    need(abs(number(project.GetSetting('timelineFrameRate')) - fps) < .02,
         'Resolve did not apply the chosen project frame rate.')
    warnings.extend(frame_rate_warnings(rows, fps))
    channel_notes = defaultdict(list)
    for row in rows:
        clip = imported[row['key']]
        if row['audio']:
            try:
                if not row['is_phone']:
                    doubled, remark = stereo_mapping(clip, row['path'], ffmpeg)
                    if doubled:
                        warnings.append(note('Single camera microphone copied to left and right: %s', row['name']))
                else:
                    changed, remark = primary_stereo_mapping(clip, row['path'], ffmpeg)
                    if changed:
                        warnings.append(note('Primary stereo pair used (mono doubled or extra channels left out): %s', row['path']))
                if remark:
                    channel_notes[remark].append(row['name'])
            except RECOVERABLE as error:
                # Do not let unknown spatial/multichannel mappings spill into another track.
                row['audio'] = False
                warnings.append(note('Source audio not placed for %s; picture kept: %s', row['path'], error))
    warnings.extend(channel_warnings(channel_notes))
    assign_profiles(rows, imported, warnings)
    say('Media imported:', len(rows), '; checking audio sync.')
    evidence, sync_warnings, reference_camera = sync_audio(rows, ffmpeg)
    warnings.extend(sync_warnings)
    recorders = place_recorders(recorders, rows, ffmpeg, warnings, excluded)
    refine_reference_clips(rows, recorders, ffmpeg, warnings, evidence)
    report_other_places(rows + recorders, evidence)
    check_drift(rows, recorders, fps, ffmpeg, warnings)
    recorders = import_recorders(pool, recorders, imported, excluded, ffmpeg, warnings)
    say('Audio synced; comparing sound quality.')
    report['audio_summary'], report['audio_quality'] = rank_audio(rows + recorders, ffmpeg, reference_camera, warnings)
    rows.sort(key=lambda r: (r['sort_time'], r['path']))
    report['audio_sync_evidence'] = evidence
    report['audio_reference_camera'] = reference_camera
    if MULTICAM:
        return build_multicam(resolve, project, pm, pool, imported, rows, recorders, fps, report, warnings, excluded, ffmpeg)
    title = WORKFLOW + ' timeline ' + datetime.now().strftime('%Y-%m-%d %H%M%S')
    timeline = need(pool.CreateEmptyTimeline(title), 'Could not create the timeline.')
    report['timeline'] = title
    need(project.SetCurrentTimeline(timeline), 'Could not open the timeline.')
    need(timeline.SetSettings({'useCustomSettings': '1', 'timelineResolutionWidth': WIDTH,
                              'timelineResolutionHeight': HEIGHT, 'videoMonitorFormat': monitor_format(fps)}),
         'Could not apply custom timeline settings.')
    need(timeline.SetSettings(managed_color_settings()), 'Could not apply timeline colour management.')
    need(timeline.GetSetting('useCustomSettings') == '1', '"Use project settings" is still on.')
    need(timeline.GetSetting('timelineResolutionWidth') == WIDTH and timeline.GetSetting('timelineResolutionHeight') == HEIGHT,
         'The timeline has the wrong picture size.')
    need(abs(number(timeline.GetSetting('timelineFrameRate')) - fps) < .02, 'The timeline has the wrong frame rate.')
    need(timeline.GetSetting('videoMonitorFormat') == monitor_format(fps), 'The timeline monitor has the wrong frame rate.')
    need(all(timeline.GetSetting(key) == value for key, value in managed_color_settings().items()),
         'Project and timeline use different colour management.')
    labels = allocate_tracks(rows + recorders, fps, warnings)
    if labels:
        report['top_video'] = labels[max(labels)]
    audio_labels = {row['audio_track_index']: row['lane_label'] for row in rows + recorders}
    for index, label in labels.items():
        while timeline.GetTrackCount('video') < index:
            need(timeline.AddTrack('video'), 'Could not add a video track.')
        need(timeline.SetTrackName('video', index, str(label)), 'Could not name a video track.')
        if 'overlap' in label:
            warnings.append(note('Extra track created for simultaneous clips: %s', label))
    for index, label in sorted(audio_labels.items()):
        while timeline.GetTrackCount('audio') < index:
            need(timeline.AddTrack('audio', 'stereo'), 'Could not add an audio track.')
        need(timeline.SetTrackName('audio', index, label + ' audio'), 'Could not name an audio track.')
    groups = []
    for row in rows:
        end = row['sort_time'] + row['duration']
        if not groups or row['sort_time'] > groups[-1]['end']:
            groups.append({'start': row['sort_time'], 'end': end, 'rows': [row]})
        else:
            groups[-1]['end'] = max(groups[-1]['end'], end)
            groups[-1]['rows'].append(row)
    start = cursor = timeline.GetStartFrame()
    accepted, pairs_all, spans, off = [], [], [], []
    for group_number, group in enumerate(groups, 1):
        requests, positions = [], []
        for row in group['rows']:
            position = cursor + round((row['sort_time'] - group['start']) * fps)
            base = {'mediaPoolItem': imported[row['key']], 'recordFrame': position,
                    'trackIndex': row['track_index'], 'mediaType': 1}
            requests.append(base)
            positions.append((row, position))
        try:
            pool.AppendToTimeline(requests)
        except RuntimeError as error:
            warnings.append(note('Group import incomplete; missing clips are retried: %s', error))
        indices = {row['track_index'] for row, _ in positions}
        video_index = timeline_items_index(timeline, 'video', indices)
        placed, surviving, audio_requests = {}, [], []
        for row, position in positions:
            item = video_index.get((row['track_index'], position, row['key']))
            if item is None:
                try:
                    pool.AppendToTimeline([{'mediaPoolItem': imported[row['key']], 'recordFrame': position,
                                            'trackIndex': row['track_index'], 'mediaType': 1}])
                except RuntimeError:
                    pass
                item = timeline_source_item(timeline, 'video', row['track_index'], position, row['key'])
            if item is None:
                excluded.append({'file': row['path'], 'reason': note('Resolve could not place this clip on the timeline.')})
                continue
            placed[row['key']] = item
            problem = placement_problem(item, position, math.floor(row['duration'] * fps + 1e-6))
            if problem:
                off.append(note('%s at %s %s', row['name'], timeline_code(timeline, position, fps), problem))
            surviving.append((row, position))
            accepted.append(row)
            report['selected'] = len(accepted)
            if row['audio']:
                audio_requests.append({'mediaPoolItem': imported[row['key']], 'recordFrame': position,
                                       'trackIndex': row['audio_track_index'], 'mediaType': 2})
        if audio_requests:
            try:
                pool.AppendToTimeline(audio_requests)
            except RuntimeError:
                pass
            audio_index = timeline_items_index(timeline, 'audio', {r['audio_track_index'] for r, _ in surviving})
            pairs = []
            for row, position in surviving:
                if not row['audio']:
                    continue
                index = row['audio_track_index']
                audio_item = audio_index.get((index, position, row['key']))
                if audio_item is None:
                    try:
                        pool.AppendToTimeline([{'mediaPoolItem': imported[row['key']],
                                                'recordFrame': position, 'trackIndex': index, 'mediaType': 2}])
                    except RuntimeError:
                        pass
                    audio_item = timeline_source_item(timeline, 'audio', index, position, row['key'])
                if audio_item is None:
                    row['audio'] = False
                    warnings.append(note('Source audio missing on the timeline; picture kept: %s', row['path']))
                    continue
                problem = placement_problem(audio_item, position, sound_frames(row, fps))
                if problem:
                    off.append(note('sound of %s at %s %s', row['name'], timeline_code(timeline, position, fps), problem))
                pairs.append((placed[row['key']], audio_item, row['path']))
                pairs_all.append((row, placed[row['key']], audio_item))
            link_source_audio(timeline, pairs)
        if placed:
            spans.append((group['start'], group['end'], cursor))
            cursor = max(item.GetEnd() for item in placed.values())
        if group_number % 10 == 0 or group_number == len(groups):
            say('Timeline groups:', group_number, '/', len(groups), '; video clips:', len(accepted), '/', len(rows))
    need(accepted, 'No clip could be placed on the timeline; see the report.')
    for index in audio_labels:
        need(timeline.SetTrackEnable('audio', index, True), 'Could not enable an audio track.')
    wanted = apply_audio_priority(timeline, pool, imported, [(row, audio, video, 0.0) for row, video, audio in pairs_all]
                                  + place_recorder_audio(pool, timeline, imported, recorders, spans, fps, warnings), fps, warnings,
                                  ffmpeg)
    link_recorders_to_picture(timeline, pool, imported, recorders, fps, warnings)
    check_heard(timeline, imported, wanted, fps, warnings)
    clip_checks(accepted + recorders, spans, timeline, fps, warnings)
    if off:
        warnings.append(note('Not placed as asked: %s.', name_some(off, 10)))
    placed = [item for i in range(1, timeline.GetTrackCount('video') + 1)
              for item in timeline.GetItemListInTrack('video', i) or [] if item]
    need(len(accepted) == len(placed), 'Clip counts do not match.')
    end = start
    for first, last in sorted((item.GetStart(), item.GetEnd()) for item in placed):
        if first > end:
            warnings.append(note('Timeline gap after skipped media: %s–%s.', timeline_code(timeline, end, fps), timeline_code(timeline, first, fps)))
        end = max(end, last)
    filled = []
    if WORKFLOW == 'Reels':
        # SCALE_FILL = "Scale full frame with crop". SCALE_CROP would be "Center crop
        # with no resizing": black bars on 1080p sources and extra zoom on 4K.
        fill = getattr(resolve, 'SCALE_FILL', 3)
        by_key = {r['key']: r for r in accepted}
        for item in placed:
            key = path_key(item.GetMediaPoolItem().GetClipProperty('File Path'))
            need(item.SetProperty('Scaling', fill), 'Could not scale to fill: %s', by_key[key]['path'])
            need(abs(number(item.GetProperty('Scaling')) - number(fill)) < .5,
                 'Could not confirm scale to fill: %s', by_key[key]['path'])
            if by_key[key]['orientation'] == 'landscape':
                filled.append(by_key[key]['path'])
        if filled:
            warnings.append(note('%d landscape clip(s) are centre-cropped to 9:16: only the middle third of the picture '
                                 'stays visible. Check that nobody is cut off.', len(filled)))
    save_new_project(pm, report['project'])
    report.update(timeline=title, timeline_fps=fps, selected=len(accepted),
                  source_frame_rates=sorted({r['source_fps'] for r in accepted}),
                  source_files=[r['path'] for r in accepted + recorders],
                  cameras=camera_summary(accepted + recorders),
                  portrait=sum(r.get('orientation') == 'portrait' for r in accepted),
                  landscape_fill_cropped=filled, duration_seconds=(end - start) / fps,
                  color_output=project.GetSetting('colorSpaceOutput'),
                  warnings=sorted(set(warnings)))
    resolve.OpenPage('edit')
    return report


def audio_pieces(start, end, better, minimum):
    """Split [start, end) into (first, last, covered) pieces by the better audio around it.

    Uncovered scraps shorter than `minimum` frames count as covered. The timeline uses 2: a
    single frame can't be placed as a piece of its own.
    """
    pieces, cursor = [], start
    for first, last in sorted(better):
        first, last = max(first, start), min(last, end)
        if last <= cursor or first >= end:
            continue
        if first > cursor:
            pieces.append([cursor, first, False])
        pieces.append([max(first, cursor), last, True])
        cursor = last
    if cursor < end:
        pieces.append([cursor, end, False])
    for piece in pieces:
        if not piece[2] and piece[1] - piece[0] < minimum:
            piece[2] = True
    merged = []
    for first, last, covered in pieces:
        if merged and merged[-1][1] == first and (merged[-1][2] == covered or last - first < 2):
            merged[-1][1] = last
        else:
            merged.append([first, last, covered])
    if len(merged) > 1 and merged[0][1] - merged[0][0] < 2:
        merged[1][0] = merged[0][0]
        merged.pop(0)
    return [tuple(piece) for piece in merged]


def track_item_ids(timeline, track):
    return {i.GetUniqueId() for i in timeline.GetItemListInTrack('audio', track) or [] if i}


def append_audio(pool, timeline, clip, track, record, first, last, skip=()):
    """Place part of a clip on an audio track; read the real item back, Resolve's answer can be empty."""
    try:
        pool.AppendToTimeline([{'mediaPoolItem': clip, 'mediaType': 2, 'trackIndex': track, 'recordFrame': record,
                                'startFrame': first, 'endFrame': max(last, first + 1)}])
    except RuntimeError:
        return None
    items = [i for i in timeline.GetItemListInTrack('audio', track) or [] if i and i.GetUniqueId() not in skip]
    return (next((i for i in items if i.GetStart() == record), None)
            or next((i for i in items if abs(i.GetStart() - record) <= 1), None))


def source_cuts(edges, left, rate, fps, limit=None):
    """The source frame at every cut, worked out once: the sound before a cut ends on the frame
    where the sound after it begins. `left`: timeline frames of the clip before the first edge."""
    cuts = [round((left + edge - edges[0]) * rate / fps) for edge in edges]
    return [min(cut, limit) for cut in cuts] if limit else cuts


def fitting_end(begin, frames, rate, fps, limit=None):
    """The last source frame (exclusive) for a piece that fills `frames` timeline frames as well as
    possible without running past them. Resolve rounds a piece down to whole timeline frames."""
    def length(end):
        return math.floor((end - begin) * fps / rate + 1e-6)
    end = begin + max(1, round(frames * rate / fps))
    if limit:
        end = max(begin + 1, min(end, limit))
    while end - begin > 1 and length(end) > frames:
        end -= 1
    while length(end) < frames and length(end + 1) <= frames and (not limit or end < limit):
        end += 1
    return end


def fill_end(place, reached, first, last, offset, rate, fps, limit=None):
    """Fill the last timeline frames of a piece that had to stay short with its last source frame. Returns that item, or None.

    `place(record, begin, until)` puts source frames on the track. The piece runs over [first, last)
    and got as far as `reached`; `offset`: timeline frames from a record frame to the start of the file.
    """
    count = max(1, math.ceil(rate / fps - 1e-6))
    record = last - math.floor(count * fps / rate + 1e-6)
    if reached >= last or record <= first:
        return None
    begin = round((record + offset) * rate / fps)
    if limit:
        begin = min(begin, limit - count)
    return place(record, begin, begin + count)


class Pieces(list):
    """The pieces of a cut clip, one between every two cuts. `extra`: a sliver that fills the last
    timeline frames, where whole source frames don't fit exactly."""
    extra = ()


def place_pieces(pool, timeline, clip, track, edges, left, enabled, rate, fps, limit, warnings):
    """Put consecutive pieces of one clip on its track, left to right, and read every edge back.

    `left`: timeline frames of the clip before the first edge. Returns (Pieces, whether all of them
    are in place). With another frame rate, Resolve rounds the length of a piece down to whole
    timeline frames, which would leave silent frames before the next piece. Such a piece gets one
    source frame extra; if that makes it too long, the next piece goes over it. After the last piece
    there is nothing to go over it: it stays short, and the last source frame fills what is left.
    """
    neighbours, placed, extra = track_item_ids(timeline, track), Pieces(), []
    cuts = source_cuts(edges, left, rate, fps, limit)
    def place(record, begin, until):
        return append_audio(pool, timeline, clip, track, record, begin, until,
                            neighbours | {i.GetUniqueId() for i in placed})
    for index, (first, last) in enumerate(zip(edges, edges[1:])):
        final = index == len(edges) - 2
        begin = cuts[index]
        end = fitting_end(begin, last - first, rate, fps, limit) if final else max(cuts[index + 1], begin + 1)
        piece = place(first, begin, end)
        if (piece is not None and piece.GetEnd() < last and not final and (not limit or end < limit)
                and timeline.DeleteClips([piece], False)):
            piece = place(first, begin, end + 1) or place(first, begin, end)
        if piece is None:
            return placed, False
        placed.append(piece)
        if not piece.SetClipEnabled(enabled[index]):
            return placed, False
    sliver = fill_end(place, placed[-1].GetEnd(), edges[-2], edges[-1], left - edges[0], rate, fps, limit)
    if sliver is not None:
        extra.append(sliver)
        placed.extra = extra
        if not sliver.SetClipEnabled(enabled[-1]):
            return placed, False
    wrong = []
    for index, piece in enumerate(placed):
        # The left offset is exact; older Resolve versions don't give it.
        offset = piece.GetLeftOffset(True) if callable(getattr(piece, 'GetLeftOffset', None)) else None
        end = extra[0].GetEnd() if extra and index + 1 == len(placed) and extra[0].GetStart() <= piece.GetEnd() else piece.GetEnd()
        joined = end == (edges[-1] if index + 1 == len(placed) else placed[index + 1].GetStart())
        if not joined or piece.GetStart() != edges[index] or (
                isinstance(offset, (int, float)) and abs(offset - cuts[index] * fps / rate) > max(1.0, fps / rate) + .01):
            wrong.append(timeline_code(timeline, edges[min(index + 1, len(edges) - 1)] if not joined else edges[index], fps))
    if wrong:
        warnings.append(note('The sound of %s may skip or repeat a frame where it was cut: %s.', clip.GetName(), name_some(wrong)))
    return placed, True


def replace_with_pieces(timeline, pool, clip, row, item, pieces, fps, warnings, video=None, source=0.0, extra=()):
    """Swap one audio item for cut pieces, muted where better audio covers them. `extra`: what filled its last frames.

    If a piece can't be placed, the whole clip goes back: audible double sound
    with a note beats a clip that is gone.
    """
    track = row['audio_track_index']
    start, whole_end, rate = pieces[0][0], pieces[-1][1], row.get('fps') or fps
    limit = row.get('frames') or round(row['duration'] * rate)
    edges = [first for first, _, _ in pieces] + [pieces[-1][1]]
    if video is not None:
        need(timeline.SetClipsLinked([video, item], False), 'Could not unlink source audio: %s', row['path'])
    need(timeline.DeleteClips([item] + list(extra), False), 'Could not cut source audio: %s', row['path'])
    placed, complete = place_pieces(pool, timeline, clip, track, edges, source * fps, [not covered for _, _, covered in pieces],
                                    rate, fps, limit, warnings)
    if complete and (video is None or timeline.SetClipsLinked([video] + placed + list(placed.extra), True)):
        return True
    if placed:
        timeline.DeleteClips(placed + list(placed.extra), False)
    begin = source_cuts(edges, source * fps, rate, fps, limit)[0]
    whole = append_audio(pool, timeline, clip, track, start, begin,
                         fitting_end(begin, whole_end - start, rate, fps, limit), track_item_ids(timeline, track))
    if whole is None:
        warnings.append(note('Source audio lost while cutting, picture kept: %s', row['path']))
        return False
    whole.SetClipEnabled(True)
    if video is not None:
        timeline.SetClipsLinked([video, whole], True)
    warnings.append(note('Could not cut this clip, so it stays audible as a whole; check for double sound: %s', row['path']))
    return False


def timeline_code(timeline, frame, fps):
    """A timeline frame as the timecode you see in Resolve."""
    start = getattr(timeline, 'GetStartTimecode', None)
    return note(timecode_string(int(frame), fps, ';' in str(start() if callable(start) else '')))


def clip_loudness(row, ffmpeg):
    """Loudness of a clip per quarter of a second (its loudest channel), and the level of its voice."""
    channels = channel_levels(row['path'], ffmpeg)
    levels = [max(values) for values in zip(*channels)] if len(channels) > 1 else channels[0]
    levels = from_picture_start(levels, row['path'], 1 / LEVEL_SECONDS, -200.0)
    return levels, sorted(levels)[int(len(levels) * .95)]


class Loudness:
    """What one track holds, per quarter of a second: nothing, only background noise, or sound."""

    def __init__(self, levels, voice):
        ordered = sorted(levels)
        lowest = ordered[int(len(ordered) * .10)]
        # Background noise is measured where the microphone was on: a track can start with digital silence.
        signal = [level for level in ordered if level >= NO_SIGNAL_DB] or ordered
        background = signal[int(len(signal) * .10)]
        voice = max(voice, loudest(levels) - 10.0)   # a track that is quiet most of the time has a voice too
        self.voice, self.levels = voice, levels
        self.nothing = max(SILENT_DB, voice - SILENT_BELOW_VOICE_DB)
        self.heard = max(NOTHING_TO_HEAR_DB, min(voice - HEARD_BELOW_VOICE_DB, lowest + HEARD_ABOVE_NOISE_DB))
        # A track with nothing but one answer in digital silence has no noise under it: then the silence is the background.
        self.clear = max(NOTHING_TO_HEAR_DB, voice - HEARD_BELOW_VOICE_DB, CLEAR_ABOVE_NOISE_DB + (
            background if voice - background >= CLEAR_ABOVE_NOISE_DB else lowest))
        # From here on this track proves that it holds more than its background.
        self.proof = max(NOTHING_TO_HEAR_DB, background + HEARD_ABOVE_NOISE_DB)
        self.only_background = voice < min(STEADY_QUIET_DB, background + CLEAR_ABOVE_NOISE_DB)
        # Without a quiet part (a clip of just one answer, a street) nothing shows what is background here.
        self.no_quiet_part = voice - lowest < CLEAR_ABOVE_NOISE_DB
        self.steady = set()   # blocks with soft noise that hardly changes, whatever else is on the track
        for first in range(len(levels) - STEADY_BLOCKS + 1):
            part = levels[first:first + STEADY_BLOCKS]
            if NO_SIGNAL_DB <= min(part) and max(part) < STEADY_QUIET_DB and max(part) - min(part) <= STEADY_RANGE_DB:
                self.steady.update(range(first, first + STEADY_BLOCKS))

    def level_at(self, position):
        """The level over one block that starts here; `position` can lie inside a block."""
        first = math.floor(position + 1e-6)
        part = max(0.0, position - first)
        def energy(index):
            return 10 ** (self.levels[index] / 10) if 0 <= index < len(self.levels) else 0.0
        return 10 * math.log10(max(1e-20, (1 - part) * energy(first) + part * energy(first + 1)))

    def stretches(self, test, allowed=lambda index: True):
        """Runs of consecutive blocks for which test(level) and allowed(block) hold: (first block, end block)."""
        found, first = [], None
        for index, level in enumerate(self.levels + [None]):
            if level is not None and test(level) and allowed(index):
                first = index if first is None else first
            elif first is not None:
                found.append((first, index))
                first = None
        return found

    def without_sound(self):
        """(first block, end block, whether there is nothing at all) where this track proves no sound of
        its own: nothing, or no more than its background. What comes after the last measured block is
        unknown, so it is no proof either."""
        quiet = [(first, last, False) for first, last in self.stretches(
            lambda level: level >= self.nothing, lambda index: self.levels[index] < self.proof or index in self.steady)]
        silent = [(first, last, True) for first, last in self.stretches(lambda level: level < self.nothing)]
        return sorted(quiet + silent + [(len(self.levels), len(self.levels) + 10 ** 7, True)])


def opening(row_sound, first, last, nothing, allowed=lambda index: True, shortest=2, clear=None):
    """Which part of [first, last), in blocks of this row, has to be heard because the better track is
    quiet there: (from, to) or a list of them. first and last can lie inside a block.

    Where the better track holds nothing at all, any sound opens the whole stretch. Where it holds
    background noise, only clear sound of at least `shortest` blocks opens, only that sound, and only in
    the blocks that are `allowed`. `clear`: the level from which sound is clear, if not the usual one.
    """
    if row_sound is None:
        return [(first, last)]   # not measured: nothing proves that this track is empty here
    levels = row_sound.levels
    if nothing:
        inside = range(max(0, math.ceil(first - 1e-6)), min(len(levels), math.floor(last + 1e-6)))
        touching = range(max(0, math.floor(first + 1e-6)), min(len(levels), math.ceil(last - 1e-6)))
        heard = (any(levels[i] >= row_sound.heard for i in inside) if len(inside) else
                 len(touching) > 0 and all(levels[i] >= row_sound.heard for i in touching))
        return [(first, last)] if heard else []
    clear = row_sound.clear if clear is None else clear
    return [(max(first - 1, a), min(last + 1, b)) for a, b in row_sound.stretches(lambda level: level >= clear, allowed)
            if b - a >= shortest and min(last, b) - max(first, a) >= 1 - 1e-6]


def audible_gaps(start, end, covered):
    """Merge the covered parts of [start, end), so that everything between them can really be heard.

    A piece of one frame can't be placed on its own. A gap of one frame grows to two, and a covered
    part of one frame stays audible: a frame of double sound is better than a missing one.
    """
    merged = []
    for first, last in sorted((max(first, start), min(last, end)) for first, last in covered):
        if last <= first:
            continue
        if merged and first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    kept, cursor = [], start
    for first, last in merged:
        if first - cursor == 1:
            first += 1
        if last - first >= 2 or (first, last) == (start, end):
            kept.append((first, last))
            cursor = last
    if kept and end - kept[-1][1] == 1:
        first, last = kept.pop()
        if last - 1 - first >= 2:
            kept.append((first, last - 1))
    return kept


def apply_audio_priority(timeline, pool, imported, entries, fps, warnings, ffmpeg=None):
    """One voice at a time: a clip is muted only where a better one is proven to have sound, or
    where the clip itself has none.

    entries: (row, audio item, video item or None, source seconds), for a recorder also (the first and
    the end frame that were asked for, items that fill its last frames). Clips without confirmed
    sync stay whole and audible, because their position isn't proven, and never mute another
    clip. A clip placed with its camera's clock, but not matched by sound itself, goes behind
    every clip that was matched. Judged per quarter of a second (LEVEL_SECONDS). Loudness is all
    that is measured: not who speaks, or whether both microphones hear the same person.
    Returns what must be heard: (row, first frame, end frame), see check_heard.
    """
    asked = [entry[4] if len(entry) > 4 else (entry[1].GetStart(), entry[1].GetEnd(), []) for entry in entries]
    spans = [(entry[0], first, last, entry[3]) for entry, (first, last, _) in zip(entries, asked)]
    loudness, unmeasured, silent, double = {}, set(), defaultdict(set), []
    block = LEVEL_SECONDS * fps
    def heard(row):
        if row['path'] not in loudness:
            try:
                loudness[row['path']] = Loudness(*clip_loudness(row, ffmpeg))
            except RECOVERABLE:
                loudness[row['path']] = None
        return loudness[row['path']]
    def order(row):
        return row['sync_method'] == 'audio clock anchor', row['audio_rank']
    def opened(row, begin, other, other_begin, first, last):
        """The parts of [first, last), where `other` can be heard, in which `row` must be heard as well."""
        theirs, mine, found = heard(other), heard(row), []
        def stands_out(index):
            """Steady sound on the better track is no voice, but loud steady sound can be: then mine must be louder."""
            level = theirs.level_at(index + (begin - other_begin) / block)
            return index not in mine.steady and (
                level < max(theirs.heard, STEADY_QUIET_DB) or mine.levels[index] >= level + STEADY_LOUDER_DB)
        def far_louder(index):
            """For a track that can't be compared with its own quiet part: compare it with the better track itself."""
            level = theirs.level_at(index + (begin - other_begin) / block)
            return index not in mine.steady and level < STEADY_QUIET_DB and mine.levels[index] >= level + CLEAR_ABOVE_NOISE_DB
        for a, b, nothing in theirs.without_sound():
            start, end = max(first, other_begin + a * block), min(last, other_begin + b * block)
            if end - start < .5:
                continue   # half a frame
            shortest = 1 if theirs.only_background else 2
            places = opening(mine, (start - begin) / block, (end - begin) / block, nothing, stands_out, shortest)
            # A clip of just an answer has no quiet part. A longer clip like that can also be a street that never
            # stops: it opens where the better track is quiet for longer than a pause between two sentences.
            if not nothing and mine is not None and mine.no_quiet_part and (
                    b - a >= STEADY_BLOCKS or len(mine.levels) <= STEADY_BLOCKS):
                places += opening(mine, (start - begin) / block, (end - begin) / block, False, far_louder, shortest,
                                  max(NOTHING_TO_HEAR_DB, mine.voice - HEARD_BELOW_VOICE_DB))
            if nothing and not places:
                # A word can sit on the edge of the silence, in a block that is only partly silent.
                for i in {math.floor((start - begin) / block + 1e-6), math.ceil((end - begin) / block - 1e-6) - 1}:
                    if (0 <= i < len(mine.levels) and mine.levels[i] >= mine.clear and mine.levels[i] - mine.voice
                            > theirs.level_at(i + (begin - other_begin) / block) - theirs.voice + 4.0):
                        places.append((i, i + 1))
            for x, y in places:
                found.append((begin + x * block, begin + y * block))
                if nothing:
                    if min(end, last) - start >= 1:
                        silent[other['name']].add((max(first, math.ceil(start - 1e-6)), min(last, math.floor(end + 1e-6))))
                    # A microphone that stops halfway a block still looks loud in it: start a block early, end one late.
                    edge = theirs.voice - 1.0
                    if a and a - 1 < len(theirs.levels) and theirs.levels[a - 1] < edge:
                        found.append((begin + (x - 1) * block, begin + x * block))
                    if b < len(theirs.levels) and theirs.levels[b] < edge:
                        found.append((begin + y * block, begin + (y + 1) * block))
        return [(max(first, math.floor(a + 1e-6)), min(last, math.ceil(b - 1e-6))) for a, b in found]
    audible = []   # (row, first frame, end frame, timeline frame of the start of its file)
    def covered(row, start, end, begin):
        """The parts of [start, end) in which a better clip can be heard."""
        found = []
        for other, first, last, other_begin in audible:
            first, last = max(first, start), min(last, end)
            if last <= first or other['sync_method'] not in CONFIRMED_SYNC or order(other) >= order(row):
                continue
            if ffmpeg is None:
                found.append((first, last))
                continue
            if heard(other) is None:
                unmeasured.add(other['name'])
                continue
            cursor = first
            for a, b in sorted(opened(row, begin, other, other_begin, first, last)):
                if a > cursor:
                    found.append((cursor, a))
                cursor = max(cursor, b)
            if last > cursor:
                found.append((cursor, last))
        return found
    cut, plan = 0, {}
    # Best sound first: a clip that is muted itself can't mute the next one.
    for number_ in sorted(range(len(entries)), key=lambda i: order(entries[i][0])):
        row, start, end, source = spans[number_]
        begin = start - source * fps
        if row['sync_method'] not in CONFIRMED_SYNC:
            plan[number_] = [(start, end, False)]
        else:
            plan[number_] = audio_pieces(start, end, audible_gaps(start, end, covered(row, start, end, begin)), 1)
        audible += [(row, first, last, begin) for first, last, muted in plan[number_] if not muted]
    for number_, (row, item, video, source) in enumerate(entry[:4] for entry in entries):
        start, end, pieces, extra = spans[number_][1], spans[number_][2], plan[number_], asked[number_][2]
        if row['sync_method'] not in CONFIRMED_SYNC:
            need(item.SetClipEnabled(True), 'Could not enable source audio: %s', row['path'])
            beside = [max(first, start) for other, first, last, _ in spans
                      if other['camera'] != row['camera'] and min(last, end) > max(first, start)]
            if beside:
                double.append(note('%s at %s', row['name'], timeline_code(timeline, min(beside), fps)))
        elif len(pieces) == 1:
            need(all([part.SetClipEnabled(not pieces[0][2]) for part in [item] + extra]),
                 'Could not enable/mute source audio: %s', row['path'])
        else:
            cut += replace_with_pieces(timeline, pool, imported[row['key']], row, item, pieces, fps, warnings, video, source, extra)
    if cut:
        warnings.append(note('%d clip(s) cut on the audio track: they sound only where a better camera has no sound.', cut))
    if double:
        warnings.append(note('Sync not confirmed by sound, so these clips stay audible next to another camera; check the '
                             'sync and listen for double sound: %s.', name_some(double, 10)))
    for name, places in sorted(silent.items()):
        warnings.append(note('%s has no sound at %s, so you hear another camera there. Was the microphone off?', name,
                             name_some(note('%s–%s', timeline_code(timeline, first, fps), timeline_code(timeline, last, fps))
                                       for first, last in sorted(places))))
    if unmeasured:
        warnings.append(note('The sound of %s could not be measured, so nothing was muted for it; check for double sound.',
                             name_some(sorted(unmeasured))))
    return [(row, first, last) for row, first, last, _ in audible]


def check_heard(timeline, imported, wanted, fps, warnings):
    """After every cut and link: is all sound that must be heard still on the timeline, and on?

    wanted: (row, first frame, end frame) from apply_audio_priority; for a recorder these are the frames
    that were asked for before anything was placed. Rounding, or a piece Resolve refused or shifted, can
    leave a hole that no single step sees."""
    by_clip = defaultdict(list)
    for track in {row['audio_track_index'] for row, _, _ in wanted}:
        for item in timeline.GetItemListInTrack('audio', track) or []:
            if item and item.GetClipEnabled():
                media = item.GetMediaPoolItem()
                if media:
                    by_clip[(track, media.GetUniqueId())].append((item.GetStart(), item.GetEnd()))
    for spans in by_clip.values():
        spans.sort()
    missing = []
    for row, first, last in wanted:
        parts = by_clip.get((row['audio_track_index'], imported[row['key']].GetUniqueId()), ())
        cursor = first
        for start, end in list(parts) + [(last, last)]:
            if min(start, last) > cursor:
                missing.append(note('%s at %s (%d frame(s))', row['name'], timeline_code(timeline, cursor, fps),
                                    min(start, last) - cursor))
            cursor = max(cursor, end)
    if missing:
        warnings.append(note('Sound that should be heard is missing after cutting: %s. Drag the edge of the audio clip over it, or '
                             'switch on another camera there.', name_some(missing, 10)))


def cut_points(start, end, pictures):
    """Where one audio item crosses the edges of the picture items above it.

    No cut within 2 frames of the item's ends or of the previous cut: a one-frame
    piece would be overwritten when it is placed back.
    """
    kept = []
    for edge in sorted({edge for span in pictures for edge in span if start + 2 <= edge <= end - 2}):
        if not kept or edge - kept[-1] >= 2:
            kept.append(edge)
    return kept


def split_audio(timeline, pool, item, track, points, rate, available, fps, warnings):
    """Cut one audio item at these timeline frames; the sound itself doesn't change."""
    clip, start, end = item.GetMediaPoolItem(), item.GetStart(), item.GetEnd()
    # GetSourceStartFrame() rounds down, often one frame too early; the left offset is exact.
    left, enabled = item.GetLeftOffset(True), item.GetClipEnabled()
    edges = [start] + points + [end]
    if not timeline.DeleteClips([item], False):
        warnings.append(note('Could not cut this audio at the picture edges, so it stays whole: %s', clip.GetName()))
        return [item]
    placed, complete = place_pieces(pool, timeline, clip, track, edges, left, [enabled] * (len(edges) - 1),
                                    rate, fps, available, warnings)
    if complete:
        return placed
    if placed:
        timeline.DeleteClips(placed + list(placed.extra), False)
    begin = source_cuts(edges, left, rate, fps, available)[0]
    whole = append_audio(pool, timeline, clip, track, start, begin,
                         fitting_end(begin, end - start, rate, fps, available), track_item_ids(timeline, track))
    if whole is None:
        warnings.append(note('Audio lost while linking it to the picture: %s', clip.GetName()))
        return []
    whole.SetClipEnabled(enabled)
    warnings.append(note('Could not cut this audio at the picture edges, so it stays whole: %s', clip.GetName()))
    return [whole]


def link_audio_to_picture(timeline, pool, sources, fps, warnings):
    """Link every sound to the picture above it, so a trim on V1 takes the sound along.

    Sound that runs under two picture items is cut there first: linked to both,
    it would chain all those items into one group.
    """
    videos = sorted((i for i in timeline.GetItemListInTrack('video', 1) or [] if i), key=lambda i: i.GetStart())
    spans = [(i.GetStart(), i.GetEnd()) for i in videos]
    sounds = []
    for track in range(1, timeline.GetTrackCount('audio') + 1):
        for item in [i for i in timeline.GetItemListInTrack('audio', track) or [] if i]:
            points = cut_points(item.GetStart(), item.GetEnd(), spans)
            if points:
                clip = item.GetMediaPoolItem()
                rate, available = sources.get(clip.GetUniqueId(), (fps, None))
                pieces = split_audio(timeline, pool, item, track, points, rate, available, fps, warnings)
                if len(pieces) == len(points) + 1:
                    sounds += pieces + list(getattr(pieces, 'extra', ()))
                # Uncut, it would tie the sound under all those pictures to one of them: leave it unlinked.
            else:
                sounds.append(item)
    groups = defaultdict(list)
    for sound in sounds:
        shared = [min(sound.GetEnd(), last) - max(sound.GetStart(), first) for first, last in spans]
        if shared and max(shared) > 0:
            groups[shared.index(max(shared))].append(sound)
    failed = sum(not timeline.SetClipsLinked([videos[index]] + group, True) for index, group in groups.items())
    if failed:
        warnings.append(note('%d picture item(s) could not be linked to their sound: trim those with Linked Selection off, '
                             'and check the sync.', failed))


def visible_pictures(timeline):
    """The picture you see from moment to moment: (start, end, item) on the highest video track."""
    items = [(index, item) for index in range(1, timeline.GetTrackCount('video') + 1)
             for item in timeline.GetItemListInTrack('video', index) or [] if item]
    edges = sorted({edge for _, item in items for edge in (item.GetStart(), item.GetEnd())})
    visible = []
    for first, last in zip(edges, edges[1:]):
        over = [(index, item) for index, item in items if item.GetStart() <= first and item.GetEnd() >= last]
        if not over:
            continue
        top = max(over, key=lambda pair: pair[0])[1]
        if visible and visible[-1][2] is top and visible[-1][1] == first:
            visible[-1] = (visible[-1][0], last, top)
        else:
            visible.append((first, last, top))
    return visible


def link_recorders_to_picture(timeline, pool, imported, recorders, fps, warnings):
    """Link each recorder piece to the picture you see above it, so a trim there takes the recorder along.

    The recorder is cut at the edges of that picture first; what you hear doesn't change. Linked to
    two picture items, it would chain them into one group.
    """
    if not recorders:
        return
    visible = visible_pictures(timeline)
    spans = [(first, last) for first, last, _ in visible]
    sources = {imported[r['key']].GetUniqueId(): (r.get('fps') or fps, r.get('frames') or round(r['duration'] * (r.get('fps') or fps)))
               for r in recorders}
    sounds = []
    for track in sorted({r['audio_track_index'] for r in recorders}):
        for item in [i for i in timeline.GetItemListInTrack('audio', track) or [] if i]:
            points = cut_points(item.GetStart(), item.GetEnd(), spans)
            if points:
                rate, available = sources.get(item.GetMediaPoolItem().GetUniqueId(), (fps, None))
                pieces = split_audio(timeline, pool, item, track, points, rate, available, fps, warnings)
                if len(pieces) == len(points) + 1:
                    sounds += pieces + list(getattr(pieces, 'extra', ()))
                # Uncut, it would tie the sound under all those pictures to one of them: leave it unlinked.
            else:
                sounds.append(item)
    groups = {}
    for sound in sounds:
        shared = [min(sound.GetEnd(), last) - max(sound.GetStart(), first) for first, last, _ in visible]
        if shared and max(shared) > 0:
            picture = visible[shared.index(max(shared))][2]
            groups.setdefault(id(picture), (picture, []))[1].append(sound)
    # SetClipsLinked replaces a link group (measured 13 Nov 2026), so the camera's own sound goes along.
    failed = sum(not timeline.SetClipsLinked([picture] + (picture.GetLinkedItems() or []) + group, True)
                 for picture, group in groups.values())
    if failed:
        warnings.append(note('%d picture item(s) could not be linked to the recorder: trim those with Linked Selection off, '
                             'and check the sync.', failed))


def resolve_modules_folders():
    if IS_WINDOWS:
        data = os.environ.get('PROGRAMDATA') or r'C:\ProgramData'
        return [os.path.join(data, 'Blackmagic Design', 'DaVinci Resolve', 'Support', 'Developer', 'Scripting', 'Modules')]
    if IS_MAC:
        return ['/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules']
    return ['/opt/resolve/Developer/Scripting/Modules', '/home/resolve/Developer/Scripting/Modules']


def connect():
    app = globals().get('resolve')
    if app is None and globals().get('bmd') is not None:
        app = globals()['bmd'].scriptapp('Resolve')
    if app is None:
        try:
            import DaVinciResolveScript
        except ImportError:
            sys.path.extend(resolve_modules_folders())
            import DaVinciResolveScript
        app = DaVinciResolveScript.scriptapp('Resolve')
    return need(app, 'DaVinci Resolve cannot be reached.')


def open_file(path):
    try:
        if IS_WINDOWS:
            os.startfile(path)
        elif IS_MAC:
            subprocess.Popen(['/usr/bin/open', path])
        else:
            subprocess.Popen(['xdg-open', path])
    except (OSError, AttributeError):
        pass


def main():
    app = connect()
    try:
        # Before the folder is chosen: without working FFmpeg, or with another project library open than
        # PROJECT_LIBRARY, the user gets a report, not silence. build() checks the library again.
        ffprobe, ffmpeg = binaries()
        problem = library_problem(app.GetProjectManager())
        need(problem is None, problem)
    except RuntimeError as error:
        save_report({'status': 'failed', 'script_version': VERSION, 'platform': sys.platform,
                     'error': message_of(error), 'warnings': [], 'excluded': []})
        if LAST_REPORT.get('text_report_path'):
            open_file(LAST_REPORT['text_report_path'])
        raise
    project, imported, disk_paths = source_from_resolve(app)
    if project is None:
        say('Cancelled; no project changed.')
        return None
    try:
        return build(app, project, imported, disk_paths, ffprobe, ffmpeg)
    finally:
        if LAST_REPORT and LAST_REPORT.get('text_report_path'):
            open_file(LAST_REPORT['text_report_path'])


if __name__ == '__main__':
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise
