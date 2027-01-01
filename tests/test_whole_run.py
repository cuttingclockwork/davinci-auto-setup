"""Whole runs of the timeline scripts against a stand-in for Resolve (fake_resolve.py), plus the
rules for sound: what is muted, where it is cut and which channels you hear.

Run from the repo root (needs FFmpeg on PATH):
    uvx --with pytest pytest -q tests
"""
import inspect
import json
import math
import subprocess

import pytest

import fake_resolve
from fake_resolve import Clip, Folder, Item, Resolve
from test_timeline import FFMPEG, load, make_clip, needs_ffmpeg, shared_room, shoot, write_wav

ALL = ['YouTube Timeline', 'Reels Timeline', 'YouTube Multicam Timeline', 'Reels Multicam Timeline']


@pytest.fixture
def script(tmp_path_factory, monkeypatch):
    """Load one of the four scripts, with its reports and cache in a temporary folder."""
    def get(name='YouTube Timeline'):
        module = load(name)
        monkeypatch.setattr(module, 'REPORT_ROOT', tmp_path_factory.mktemp('reports'))
        return module
    return get


def run(module, resolve, folder):
    """The whole script, from the chosen folder to the report. Returns (report, readable report)."""
    report = module.build(resolve, resolve.project, {}, module.select_media_paths(folder), *module.binaries())
    with open(report['text_report_path'], encoding='utf-8') as handle:
        return report, handle.read()


def track(resolve, kind, index=1):
    return resolve.project.current.GetItemListInTrack(kind, index)


def heard(resolve):
    """Per audio track name: the (first, last) seconds that sound, counted from the start of the timeline."""
    timeline, result = resolve.project.current, {}
    zero, fps = timeline.GetStartFrame(), timeline.fps
    for index in range(1, timeline.GetTrackCount('audio') + 1):
        parts = []
        for item in timeline.GetItemListInTrack('audio', index):
            if item.enabled and parts and parts[-1][1] == item.start:
                parts[-1][1] = item.end
            elif item.enabled:
                parts.append([item.start, item.end])
        result[timeline.names[('audio', index)]] = [tuple(round((x - zero) / fps, 2) for x in part) for part in parts]
    return result


# --- Existing work comes first ----------------------------------------------------

class Created(Exception):
    """CreateProject was reached."""


def untitled(clips=(), folders=(), timelines=0):
    resolve = Resolve('Untitled Project')
    resolve.project.pool.root = Folder(None if clips is None else list(clips), None if folders is None else list(folders))
    resolve.project.count = timelines
    def stop(project):
        raise Created
    resolve.on_create = stop
    return resolve


@pytest.mark.parametrize('name', ALL)
@pytest.mark.parametrize('content', [
    {'folders': [Folder([Clip('/a.mov', 100, 25.0)])]},   # everything in a bin, nothing in the Master bin
    {'folders': [Folder()]},                              # even an empty bin is work
    {'clips': [Clip('/a.mov', 100, 25.0)]},
    {'timelines': 1},
    {'clips': None}, {'folders': None}, {'timelines': None},   # Resolve gives no answer: don't guess
])
def test_an_untitled_project_with_work_is_never_left(script, monkeypatch, tmp_path, name, content):
    module, resolve = script(name), untitled(**content)
    monkeypatch.setattr(module, 'inspect_sources', lambda paths, ffprobe: ([usable_row(tmp_path)], []))
    if content.get('timelines', 0) is None:
        monkeypatch.setattr(resolve.project, 'GetTimelineCount', lambda: None)
    with pytest.raises(RuntimeError, match='Save') as stop:
        module.build(resolve, resolve.project, {}, [], 'ffprobe', 'ffmpeg')
    assert resolve.log == [] and 'Nothing was changed' in str(stop.value)


def usable_row(folder):
    return {'name': 'a.mov', 'path': str(folder / 'a.mov'), 'key': 'a', 'camera': 'Canon EOS R6', 'make': 'Canon',
            'camera_model': 'EOS R6', 'is_phone': False, 'audio': True, 'duration': 10.0, 'capture_app': '',
            'timestamp': 1.8e9, 'source_fps': 25.0, 'orientation': 'landscape', 'profile': None, 'tagged_709': False}


def test_an_empty_untitled_project_is_fine(script, monkeypatch, tmp_path):
    module, resolve = script(), untitled()
    monkeypatch.setattr(module, 'inspect_sources', lambda paths, ffprobe: ([usable_row(tmp_path)], []))
    with pytest.raises(Created):
        module.build(resolve, resolve.project, {}, [], 'ffprobe', 'ffmpeg')


@pytest.mark.parametrize('change', ['library', 'project', 'same name'])
def test_another_project_opened_during_the_analysis_stops_the_script(script, monkeypatch, tmp_path, change):
    """The analysis takes minutes, and Resolve saves and creates in whatever is open at that moment."""
    module, resolve = script(), Resolve('My film', 'Private')
    before = resolve.project
    def switch(paths, ffprobe):
        if change == 'library':
            resolve.library = 'Client'
        else:
            resolve.project = fake_resolve.Project('My film' if change == 'same name' else 'Client film')
        return [usable_row(tmp_path)], []
    monkeypatch.setattr(module, 'inspect_sources', switch)
    monkeypatch.setattr(module, 'PROJECT_LIBRARY', 'Private')
    with pytest.raises(RuntimeError, match='Nothing was changed'):
        module.build(resolve, before, {}, [], 'ffprobe', 'ffmpeg')
    assert resolve.log == []


def test_a_project_opened_while_the_timeline_is_made_is_not_saved(script, monkeypatch, tmp_path):
    module, resolve = script(), Resolve('My film')
    monkeypatch.setattr(module, 'inspect_sources', lambda paths, ffprobe: ([usable_row(tmp_path)], []))
    def switch(*args):
        resolve.project = fake_resolve.Project('Client film')
        raise RuntimeError('stopped halfway')
    monkeypatch.setattr(module, 'import_sources', switch)
    with pytest.raises(RuntimeError, match='halfway'):
        module.build(resolve, resolve.project, {}, [], 'ffprobe', 'ffmpeg')
    assert [entry[0] for entry in resolve.log] == ['save', 'create'] and resolve.log[0][2] == 'My film'


# --- What you hear -----------------------------------------------------------------

def stage(rate=24.0, fps=25.0, frames=240, start=0, tracks=1):
    """An empty timeline with one clip of `frames` source frames on A1."""
    project = fake_resolve.Project('test')
    project.settings['timelineFrameRate'] = str(fps)
    timeline = project.pool.CreateEmptyTimeline('test')
    project.current = timeline
    timeline.tracks['audio'] = [[] for _ in range(tracks)]
    clip = Clip('/rec.wav', frames, rate)
    project.pool.AppendToTimeline([{'mediaPoolItem': clip, 'mediaType': 2, 'trackIndex': 1, 'recordFrame': start}])
    project.pool.asked.clear()
    return project.pool, timeline, clip


@pytest.mark.parametrize('rate, fps, frames, points', [
    (24.0, 25.0, 240, [112]),            # a WAV on a 25 fps timeline: Resolve counts it at 24 fps
    (60.0, 25.0, 600, [101]),
    (24.0, 25.0, 2400, [101, 113, 555, 1000, 1777]),
    (29.97, 25.0, 3000, [77, 78 + 40, 900]),
    (24.0, 50.0, 2400, [101, 333, 1001]),
    (24.0, 23.976, 2400, [100, 1333]),
    (25.0, 25.0, 250, [100, 200]),
])
def test_a_cut_neither_loses_nor_repeats_sound(script, rate, fps, frames, points):
    module = script()
    pool, timeline, clip = stage(rate, fps, frames)
    item, warnings = timeline.GetItemListInTrack('audio', 1)[0], []
    end = item.end
    pieces = module.split_audio(timeline, pool, item, 1, points, rate, frames, fps, warnings)
    asked = sorted({r['recordFrame']: (r['startFrame'], r['endFrame']) for r in pool.asked}.values())   # the last try counts
    # Both sides of a cut use one source frame: nothing skipped, and at most one frame repeated
    # to fill the timeline frame that Resolve would otherwise leave silent.
    assert all(0 <= last - following <= 1 for (_, last), (following, _) in zip(asked, asked[1:]))
    assert len(pieces) == len(points) + 1 and warnings == []
    assert [p.start for p in pieces] == [0] + points
    assert [p.end for p in pieces[:-1]] == points and end - pieces[-1].end <= math.ceil(fps / rate)
    assert all(abs(p.source / rate - p.start / fps) <= .5 / rate + 1e-6 for p in pieces)


def test_a_cut_that_does_not_fit_is_reported(script):
    module = script()
    pool, timeline, clip = stage()
    pool.change = lambda request: dict(request, endFrame=request['endFrame'] - 30)
    warnings = []
    module.split_audio(timeline, pool, timeline.GetItemListInTrack('audio', 1)[0], 1, [112], 24.0, 240, 25.0, warnings)
    assert any('rec.wav' in w and '00:00:04:12' in w for w in warnings)


def priority(module, clips, fps=25.0, ffmpeg='ffmpeg'):
    """clips: (row, start frame, end frame). Returns ({name: audible (first, last) parts}, warnings)."""
    pool, timeline, _ = stage(fps, fps, 10, tracks=len(clips))
    timeline.tracks['audio'][0].clear()
    imported, entries = {}, []
    for number, (row, start, end) in enumerate(clips, 1):
        clip = imported[row['key']] = Clip(row['path'], end - start, fps)
        row.update(audio_track_index=number, frames=end - start, fps=fps, duration=(end - start) / fps)
        pool.AppendToTimeline([{'mediaPoolItem': clip, 'mediaType': 2, 'trackIndex': number, 'recordFrame': start}])
        entries.append((row, timeline.GetItemListInTrack('audio', number)[0], None, 0.0))
    warnings, extra = [], {}
    if 'ffmpeg' in inspect.signature(module.apply_audio_priority).parameters:
        extra['ffmpeg'] = ffmpeg
    module.apply_audio_priority(timeline, pool, imported, entries, fps, warnings, **extra)
    return {row['name']: [(i.start, i.end) for i in timeline.GetItemListInTrack('audio', row['audio_track_index'])
                          if i.enabled] for row, _, _ in clips}, warnings


def sounding(name, rank, method='audio match', path=None):
    return {'name': name, 'path': str(path or '/' + name), 'key': name, 'camera': 'Camera ' + name[0], 'audio': True,
            'audio_rank': rank, 'sync_method': method}


def test_sound_is_muted_only_where_better_sound_runs(script, monkeypatch):
    """The best camera stops for 0.4 s: the other one is the only sound there."""
    module = script()
    monkeypatch.setattr(module, 'clip_loudness', lambda row, ffmpeg: ([-25.0] * 40, -25.0), raising=False)
    audible, _ = priority(module, [(sounding('B1.mov', 0), 0, 125), (sounding('B2.mov', 0), 135, 250),
                                   (sounding('A.mov', 1, 'sound reference'), 0, 250)])
    assert audible == {'B1.mov': [(0, 125)], 'B2.mov': [(135, 250)], 'A.mov': [(125, 135)]}


def test_a_short_clip_without_better_sound_stays_audible(script):
    module = script()
    assert priority(module, [(sounding('A.mov', 0, 'sound reference'), 0, 10)])[0] == {'A.mov': [(0, 10)]}


def tone(path, parts, rate=48000):
    """parts: (seconds, loudness)."""
    import random
    rng = random.Random(3)
    return write_wav(path, [rng.uniform(-1, 1) * level for seconds, level in parts for _ in range(int(seconds * rate))], rate)


@needs_ffmpeg
def test_a_silent_track_never_mutes_a_voice(script, tmp_path):
    """The best microphone was off from 4 to 10 s; its track runs on with nothing on it."""
    module = script()
    best = tone(tmp_path / 'B.wav', [(4, .3), (6, 0), (4, .3)])
    other = tone(tmp_path / 'A.wav', [(14, .2)])
    audible, warnings = priority(module, [(sounding('B.wav', 0, path=best), 0, 350),
                                          (sounding('A.wav', 1, 'sound reference', other), 0, 350)], ffmpeg=FFMPEG)
    assert audible == {'B.wav': [(0, 350)], 'A.wav': [(100, 250)]}
    assert any('B.wav has no sound at 00:00:04:00–00:00:10:00' in w for w in warnings)


@needs_ffmpeg
def test_a_pause_between_words_opens_no_other_microphone(script, tmp_path):
    """A phone that removes all noise between words is silent there, and so is the room."""
    module = script()
    phone = tone(tmp_path / 'P.wav', [(4, .3), (4, 0), (6, .3)])
    room = tone(tmp_path / 'A.wav', [(4, .2), (4, .004), (6, .2)])
    audible, warnings = priority(module, [(sounding('P.wav', 0, path=phone), 0, 350),
                                          (sounding('A.wav', 1, 'sound reference', room), 0, 350)], ffmpeg=FFMPEG)
    assert audible == {'P.wav': [(0, 350)], 'A.wav': []} and warnings == []


def test_a_clock_correction_alone_never_mutes_a_matched_clip(script, monkeypatch):
    """The best camera's clip was only placed with the clock; the other one was matched by sound."""
    module = script()
    monkeypatch.setattr(module, 'clip_loudness', lambda row, ffmpeg: ([-25.0] * 40, -25.0), raising=False)
    clocked = sounding('B.mov', 0, 'audio clock anchor')
    audible, _ = priority(module, [(clocked, 50, 150), (sounding('A.mov', 1, 'sound reference'), 0, 250)])
    assert audible == {'B.mov': [], 'A.mov': [(0, 250)]}
    # Two clips on proven clocks, at a moment the reference camera did not record: one voice.
    third = sounding('C.mov', 2, 'audio clock anchor')
    assert priority(module, [(clocked, 0, 100), (third, 0, 100)])[0] == {'B.mov': [(0, 100)], 'C.mov': []}


def test_double_sound_names_the_clip_and_the_moment(script, monkeypatch):
    module = script()
    monkeypatch.setattr(module, 'clip_loudness', lambda row, ffmpeg: ([-25.0] * 40, -25.0), raising=False)
    audible, warnings = priority(module, [(sounding('B.mov', 0, 'metadata'), 100, 200),
                                          (sounding('A.mov', 1, 'sound reference'), 0, 250)])
    assert audible == {'B.mov': [(100, 200)], 'A.mov': [(0, 250)]}
    assert any('B.mov at 00:00:04:00' in w for w in warnings)


def two_channels(path, filters, seconds=20):
    subprocess.run([FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'aevalsrc=%s:s=48000:d=%d' % (filters, seconds),
                    '-c:a', 'pcm_s16le', str(path)], check=True)
    return path


def heard_channels(module, path, channels=2):
    clip = Clip(path, 100, 24.0, channels, video=False)
    result = module.stereo_mapping(clip, str(path), FFMPEG)
    return clip.mapping['1']['channel_idx'], result


@needs_ffmpeg
@pytest.mark.parametrize('sound', [
    '0.3*sin(80*2*PI*t)|0.3*sin(400*2*PI*t)',             # the second voice has no low end
    '0.3*sin(80*2*PI*t)|if(gt(t\\,950)\\,0.3*sin(100*2*PI*t)\\,0)',   # the second voice starts after 15 minutes
])
def test_two_microphones_both_stay(script, tmp_path, sound):
    path = two_channels(tmp_path / 'two.wav', sound, 970 if '950' in sound else 20)
    assert heard_channels(script(), path)[0] == [1, 2]


@needs_ffmpeg
@pytest.mark.parametrize('sound, expected', [
    ('0.3*sin(200*2*PI*t)|0', [1, 1]),
    ('0|0.3*sin(200*2*PI*t)', [2, 2]),
    ('0.3*sin(200*2*PI*t)|0.0003*random(0)', [1, 1]),      # only the noise of an empty input
    ('0.3*sin(200*2*PI*t)|0.3*sin(200*2*PI*t)', [1, 2]),
])
def test_one_microphone_goes_to_both_speakers(script, tmp_path, sound, expected):
    assert heard_channels(script(), two_channels(tmp_path / 'one.wav', sound))[0] == expected


@needs_ffmpeg
def test_a_quiet_second_channel_is_kept_and_mentioned(script, tmp_path):
    channels, result = heard_channels(script(), two_channels(tmp_path / 'q.wav', '0.3*sin(200*2*PI*t)|0.01*sin(300*2*PI*t)'))
    assert channels == [1, 2] and 'much quieter' in result[1]


@needs_ffmpeg
def test_one_channel_per_audio_stream(script, tmp_path):
    """Some cameras store every microphone as its own mono stream."""
    path = tmp_path / 'streams.mov'
    subprocess.run([FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'sine=200:d=5', '-f', 'lavfi', '-i', 'sine=900:d=5',
                    '-map', '0:a', '-map', '1:a', '-c:a', 'pcm_s16le', str(path)], check=True)
    assert heard_channels(script(), path)[0] == [1, 2]


# --- Whole runs --------------------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize('name', ['YouTube Timeline', 'YouTube Multicam Timeline'])
def test_a_plain_two_camera_shoot_needs_no_checks(script, tmp_path, name):
    shoot(tmp_path, {'A': [('a.mov', 0, 130, 0, 25, None)], 'B': [('b1.mov', 10, 50, 7, 25, None), ('b2.mov', 70, 50, 7, 25, None)]})
    resolve = Resolve()
    report, text = run(script(name), resolve, tmp_path)
    assert report['status'].startswith('completed') and report['selected'] == 3
    assert [w for w in report['warnings'] if 'Colour profile' not in w and 'copied to left' not in w
            and 'cut on the audio' not in w] == []
    assert sorted(sum(heard(resolve).values(), [])) == [(0.0, 130.0)]
    assert [entry[0] for entry in resolve.log] == ['save', 'create', 'save']


@needs_ffmpeg
@pytest.mark.parametrize('name', ['YouTube Timeline', 'YouTube Multicam Timeline'])
def test_cameras_without_sound_are_reported(script, tmp_path, name):
    shoot(tmp_path, {'A': [('a.mov', 0, 30, 0, 25, 'silent')], 'B': [('b.mov', 0, 30, 9, 25, 'silent')]})
    report, text = run(script(name), Resolve(), tmp_path)
    assert any('None of the 2 cameras recorded sound' in w and '(A, ' in w for w in report['warnings'])


@needs_ffmpeg
def test_a_short_pause_without_picture_is_reported_with_its_timecode(script, tmp_path):
    ffprobe, _ = shoot(tmp_path, {'A': [('a1.mov', 0, 10, 0, 25, None), ('a2.mov', 10, 10, 0, 25, None)]})
    module, resolve = script('YouTube Multicam Timeline'), Resolve()
    keep = module.inspect
    def later(path, ffprobe):
        row, reason = keep(path, ffprobe)
        row['timestamp'] += .4 if row['name'] == 'a2.mov' else 0
        return row, reason
    module.inspect = later
    report, text = run(module, resolve, tmp_path)
    assert any('no camera recorded' in w and '01:00:10:00 (0.40 s)' in w for w in report['warnings'])


@needs_ffmpeg
def test_skipped_files_are_mentioned_under_please_check(script, tmp_path):
    shoot(tmp_path, {'A': [('a.mov', 0, 10, 0, 25, None)]})
    make_clip(tmp_path / 'A' / 'tall.mov', 180, 320, 25, 5)
    module = script()
    report = module.save_report({'status': 'completed', 'warnings': [], 'excluded': [{'file': '/x/tall.mov', 'reason': 'portrait'}]})
    with open(report['text_report_path'], encoding='utf-8') as handle:
        checks = handle.read().split('PLEASE CHECK')[1]
    assert 'Nothing' not in checks and '1 file(s)' in checks and 'SKIPPED FILES' in checks


@needs_ffmpeg
def test_the_report_to_share_names_no_folder_and_no_serial_number(script, tmp_path):
    folder = tmp_path / 'Client Jansen' / 'Card "A"'
    shoot(folder, {'Interview Smith': [('a.mov', 0, 30, 0, 25, None)], 'Boardroom': [('b.mov', 0, 30, 0, 25, None)]})
    (folder / 'broken.mp4').write_bytes(b'nothing')
    write_wav(folder / 'loose.wav', shared_room(20, seed=99))
    module, resolve = script(), Resolve()
    keep = module.inspect
    def sony(path, ffprobe):
        row, reason = keep(path, ffprobe)
        if row and row['name'] == 'a.mov':
            row.update(camera='Sony ILCE-7M4 #7654321', make='Sony', camera_model='ILCE-7M4', camera_folder='')
        return row, reason
    module.inspect = sony
    report, private = run(module, resolve, folder)
    with open(report['shareable_report_path'], encoding='utf-8') as handle:
        shared = handle.read()
    assert '7654321' in private and str(folder) in private and report['shareable_report_path'] in private
    for secret in ('7654321', 'Jansen', 'Smith', 'Boardroom', 'Card', 'broken.mp4', 'loose.wav', str(tmp_path)):
        assert secret not in shared
    assert 'Sony ILCE-7M4 [camera ' in shared and 'Clip ' in shared and 'FILE NAMES' not in shared and 'PLEASE CHECK' in shared


@pytest.mark.parametrize('text', [
    'Folder not readable: [Errno 13] Permission denied: \'/Volumes/Work disk/Client Jansen/secret\'',
    r'Cannot read audio: C:\Users\Jansen\Videos\Client Jansen\a b.mov',
    "The open project library is 'Client Jansen', but PROJECT_LIBRARY asks for \"Jansen's own\". Open \"Jansen's own\" now.",
])
def test_paths_and_libraries_the_script_never_listed_are_left_out_too(script, text):
    module = script()
    report = module.save_report({'status': 'failed', 'error': text, 'warnings': [], 'excluded': []})
    with open(report['shareable_report_path'], encoding='utf-8') as handle:
        shared = handle.read()
    assert 'Jansen' not in shared and 'ERROR' in shared


def test_almost_equal_frame_rates_are_mentioned(script):
    module = script()
    for rate, fps in ((24.0, 23.976), (30.0, 29.97), (60.0, 59.94), (60.0, 29.97)):
        assert ['%g fps' % rate in w and 'hard to see' in w for w in module.frame_rate_warnings([{'source_fps': rate}], fps)] == [True]
    for rate, fps in ((50.0, 25.0), (59.94, 29.97), (60.0, 30.0), (23.976, 23.976)):
        assert module.frame_rate_warnings([{'source_fps': rate}], fps) == []


# --- Synchronisation -----------------------------------------------------------------

def clip_with_sound(path, samples, start, clock=0.0, rate=8000, fps=25, late=0.0, tags=()):
    """A clip whose sound is `samples` (its own rate), recorded `start` seconds into the shoot."""
    from datetime import datetime, timedelta, timezone
    path.parent.mkdir(parents=True, exist_ok=True)
    wav = write_wav(path.with_suffix('.tmp.wav'), samples, rate)
    created = (datetime(2026, 10, 1, 10, tzinfo=timezone.utc) + timedelta(seconds=start + clock)).isoformat()
    seconds = len(samples) / rate + late
    command = [FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=gray:s=320x180:r=%s:d=%s' % (fps, seconds),
               '-itsoffset', str(late), '-i', str(wav), '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
               '-c:a', 'pcm_s16le']
    for tag in ('creation_time=' + created,) + tuple(tags):
        command += ['-metadata', tag]
    command.append(str(path))
    subprocess.run(command, check=True)
    wav.unlink()
    return path


def placed_at(module, folder):
    """Sync without Resolve: ({name: row}, warnings), the way build_inner does it."""
    ffprobe, ffmpeg = module.binaries()
    rows, _ = module.inspect_sources(module.select_media_paths(folder), ffprobe)
    recorders, rows = [r for r in rows if r.get('recorder')], [r for r in rows if not r.get('recorder')]
    warnings, excluded = [], []
    if hasattr(module, 'separate_equal_cameras'):
        module.separate_equal_cameras(rows, ffmpeg, warnings)
    evidence, found, _ = module.sync_audio(rows, ffmpeg)
    warnings += found
    recorders = module.place_recorders(recorders, rows, ffmpeg, warnings, excluded)
    module.refine_reference_clips(rows, recorders, ffmpeg, warnings, evidence)
    if hasattr(module, 'check_drift'):
        module.check_drift(rows, recorders, 25.0, ffmpeg)
    zero = min(r['sort_time'] for r in rows if r['name'].startswith('ref'))
    for row in rows + recorders:
        row['at'] = row['sort_time'] - zero
    return {r['name']: r for r in rows + recorders}, warnings


@pytest.fixture(scope='module')
def two_takes(tmp_path_factory):
    """One camera runs on through two takes to the same music; the other one, and a recorder, only
    ran in the second take. Version 1.0.2 put all three in the first take, without a word."""
    folder = tmp_path_factory.mktemp('takes')
    music = shared_room(100, seed=1)
    def scene(seed, voices):
        return [m * .8 + n * voices for m, n in zip(music, shared_room(100, seed=seed))]
    everything = scene(102, .1) + [x * .02 for x in shared_room(20, seed=9)] + scene(103, .2)
    clip_with_sound(folder / 'Main' / 'ref.mov', everything, 0)
    for name, start in (('b1.mov', 130), ('b2.mov', 170)):   # close to the speaker: only music
        part = music[(start - 120) * 8000:(start - 90) * 8000]
        clip_with_sound(folder / 'Second' / name, [m * .7 + n * .1 for m, n in zip(part, shared_room(30, seed=start + 100))],
                        start, clock=3)
    (folder / 'Rec').mkdir()
    write_wav(folder / 'Rec' / 'rec.wav', [m * .7 + n * .1 for m, n in zip(music[5 * 8000:95 * 8000], shared_room(90, seed=177))])
    return folder


@needs_ffmpeg
def test_two_takes_to_the_same_music_are_never_settled_in_silence(script, two_takes):
    module = script()
    rows, warnings = placed_at(module, two_takes)
    for name in ('b1.mov', 'b2.mov', 'rec.wav'):
        assert rows[name]['sync_method'] not in module.CONFIRMED_SYNC, name   # so nothing is muted for it
    assert any('fit the sound almost equally well' in w for w in warnings)
    assert any('rec.wav fits the sound in two places, 120.0 s apart' in w for w in warnings)
    report, text = run(module, Resolve(), two_takes)
    # Changed for the review of 31 Dec 2026: of two places that fit equally the strongest sound match stays, as in
    # 1.0.2. The camera's own clock (130 and 170 s) moved the clips until then; now the report names it.
    assert (rows['b1.mov']['at'], rows['b2.mov']['at']) == (pytest.approx(10, abs=.05), pytest.approx(50, abs=.05))
    assert any('wrong take' in w and 'b1.mov at 01:00:10:00 (or 120.0 s later)' in w and 'rec.wav at 01:0' in w for w in report['warnings'])
    assert any("where the camera's own clock puts the clips" in w for w in warnings)


@needs_ffmpeg
def test_two_takes_with_a_camera_that_heard_both_stay_in_place_with_a_warning(script, tmp_path):
    """The camera also recorded the first take, so only one clock fits all of its clips. But the music does fit the
    other take, on its waveform too: the clips stay where they belong, the report says so, and they mute nothing."""
    music = shared_room(60, seed=1)
    def scene(seed):
        return [m * .8 + n * .15 for m, n in zip(music, shared_room(60, seed=seed))]
    everything = scene(2) + scene(3)
    clip_with_sound(tmp_path / 'Main' / 'ref.mov', everything, 0)
    for name, start in (('b1.mov', 5), ('b2.mov', 40), ('b3.mov', 75)):
        clip_with_sound(tmp_path / 'Second' / name, everything[start * 8000:(start + 25) * 8000], start, clock=-40)
    module = script()
    rows, warnings = placed_at(module, tmp_path)
    assert [rows[n]['at'] for n in ('b1.mov', 'b2.mov', 'b3.mov')] == [pytest.approx(s, abs=.02) for s in (5, 40, 75)]
    assert all(rows[n]['sync_method'] == 'uncertain clock' for n in ('b1.mov', 'b2.mov', 'b3.mov'))
    assert any('almost equally' in w for w in warnings)


@needs_ffmpeg
def test_sound_that_starts_after_the_picture(script, tmp_path):
    """The picture of these clips starts 0.4 s before their sound. Not the sound: the picture must be in place."""
    room = shared_room(130)
    clip_with_sound(tmp_path / 'A' / 'ref.mkv', room, 0)
    for name, start in (('b1.mkv', 10), ('b2.mkv', 70)):
        clip_with_sound(tmp_path / 'B' / name, room[int((start + .4) * 8000):(start + 40) * 8000], start, clock=8, late=.4)
    module = script()
    rows, warnings = placed_at(module, tmp_path)
    assert (rows['b1.mkv']['at'], rows['b2.mkv']['at']) == (pytest.approx(10, abs=.02), pytest.approx(70, abs=.02))
    for name in ('YouTube Timeline', 'YouTube Multicam Timeline'):
        report, text = run(script(name), Resolve(), tmp_path)
        assert any('b1.mkv at 01:00:10:00 (+0.40 s)' in w for w in report['warnings']), name


@needs_ffmpeg
def test_sound_that_starts_with_the_picture_is_measured_as_before(script, tmp_path):
    path = make_clip(tmp_path / 'a.mov', 320, 180, 25, 5, write_wav(tmp_path / 'a.wav', shared_room(5)))
    module = script()
    ffprobe, ffmpeg = module.binaries()
    row, _ = module.inspect(path, ffprobe)
    assert abs(row.get('sound_lead', 0)) < .05
    assert module.pcm_window(row['path'], ffmpeg, 1, 2) == module.pcm_window(str(path), ffmpeg, 1, 2)


@pytest.fixture(scope='module')
def long_takes(tmp_path_factory):
    """Two cameras and a recorder run for 14 minutes; the clock of the second camera is 0.01% fast."""
    folder = tmp_path_factory.mktemp('drift')
    rate, seconds = 2000, 840
    room = shared_room(seconds, rate, seed=5)
    clip_with_sound(folder / 'A' / 'ref.mov', room, 0, rate=rate, fps=5)
    slow = [room[min(len(room) - 1, int(i * (1 - 1e-4)))] for i in range(len(room) - 60 * rate)]
    clip_with_sound(folder / 'B' / 'drift.mov', slow, 0, clock=2, rate=rate, fps=5)
    clip_with_sound(folder / 'C' / 'steady.mov', [x * .7 for x in room[30 * rate:]], 30, clock=-4, rate=rate, fps=5)
    return folder


@needs_ffmpeg
def test_clocks_that_run_apart_are_reported(script, long_takes):
    for name in ('YouTube Timeline', 'YouTube Multicam Timeline'):
        report, text = run(script(name), Resolve(), long_takes)
        drifting = [w for w in report['warnings'] if 'away from ref.mov here' in w]
        assert len(drifting) == 1 and drifting[0].startswith('drift.mov at 01:1'), name   # near the end of the take


@needs_ffmpeg
@pytest.mark.parametrize('tags, folders, cameras', [
    (['make=Apple', 'model=iPhone 16 Pro'], ('A/DCIM/100APPLE', 'B/DCIM/100APPLE'), ['iPhone 16 Pro (A)', 'iPhone 16 Pro (B)']),
    (['make=Canon', 'model=Canon EOS R6'], ('Cam 1', 'Cam 2'), ['Canon EOS R6 (Cam 1)', 'Canon EOS R6 (Cam 2)']),
    ([], ('A/CLIP', 'B/CLIP'), ['Camera (A, h264 320x180 25p)', 'Camera (B, h264 320x180 25p)']),
    (['make=Canon', 'model=Canon EOS R6'], ('Main/100CANON', 'Main/101CANON'), ['Canon EOS R6']),   # one card
])
def test_two_cameras_of_one_model_in_their_own_folders(script, tmp_path, tags, folders, cameras):
    for number, folder in enumerate(folders):
        (tmp_path / folder).mkdir(parents=True)
        command = [FFMPEG, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=320x180:r=25:d=2', '-pix_fmt', 'yuv420p', '-movflags',
                   'use_metadata_tags']
        for tag in tags + ['creation_time=2026-10-01T10:%02d:00Z' % (number * 10)]:
            command += ['-metadata', tag]
        subprocess.run(command + [str(tmp_path / folder / ('c%d.mov' % number))], check=True)
    module = script()
    report, text = run(module, Resolve(), tmp_path)
    assert sorted(c['camera'] for c in report['cameras']) == cameras


def twin(name, folder, start, seconds=60.0, seed=None):
    return {'name': name, 'path': '/shoot/%s/%s' % (folder, name), 'camera': 'Canon EOS R6', 'audio': seed is not None,
            'timestamp': 1.8e9 + start, 'timestamp_source': 'metadata', 'duration': seconds, 'source_fps': 25.0}


def separated(module, rows, monkeypatch, together=False):
    monkeypatch.setattr(module, 'heard_together', lambda *args: together)
    warnings = []
    module.separate_equal_cameras(rows, 'ffmpeg', warnings)
    return sorted({r['camera'] for r in rows}), warnings


def test_equal_cameras_are_split_on_evidence_only(script, monkeypatch):
    module = script()
    assert separated(module, [twin('a.mov', 'Left', 0), twin('b.mov', 'Right', 30)], monkeypatch)[0] == [
        'Canon EOS R6 (Left)', 'Canon EOS R6 (Right)']                      # they overlap in time
    cameras, warnings = separated(module, [twin('a.mov', 'Left', 0), twin('b.mov', 'Right', 300)], monkeypatch, together=True)
    assert len(cameras) == 2 and any('hold the same sound' in w for w in warnings)
    cameras, warnings = separated(module, [twin('a.mov', 'Scene 1', 0), twin('b.mov', 'Scene 2', 300)], monkeypatch)
    assert cameras == ['Canon EOS R6'] and len(warnings) == 1 and '"Scene 1", "Scene 2"' in warnings[0]
    # Another day: nothing to sync, nothing to mention. The same file copied twice is no second camera.
    assert separated(module, [twin('a.mov', 'Day 1', 0), twin('b.mov', 'Day 2', 90000)], monkeypatch) == (['Canon EOS R6'], [])
    assert separated(module, [twin('a.mov', 'Card', 0), twin('a.mov', 'Selects', 0)], monkeypatch)[0] == ['Canon EOS R6']


def test_one_matching_pair_does_not_split_a_camera(script, monkeypatch):
    """Eleven real clips of one phone, a folder per scene, became two cameras after one chance match on sawing noise."""
    module = script()
    monkeypatch.setattr(module, 'envelope', lambda path, ffmpeg: [0.0, 1.0] * 50)
    monkeypatch.setattr(module, 'match_envelopes', lambda *args, **kwargs: (.9, 0.0, 20.0))
    scenes = [dict(twin('%d.mov' % i, 'Scene %d' % i, 300 * i), audio=True) for i in range(1, 5)]
    fits = {('/shoot/Scene 2/2.mov', '/shoot/Scene 1/1.mov'): (.28, 1.8e9), ('/shoot/Scene 4/4.mov', '/shoot/Scene 3/3.mov'): (.6, 1.8e9)}
    monkeypatch.setattr(module, 'precise_audio_position', lambda a, b, *args: fits.get((a['path'], b['path'])))
    warnings = []
    module.separate_equal_cameras(scenes, 'ffmpeg', warnings)
    assert {r['camera'] for r in scenes} == {'Canon EOS R6'}
    assert len(warnings) == 1 and 'Name the folders Camera A and Camera B' in warnings[0]


@needs_ffmpeg
def test_equal_cameras_with_clocks_an_hour_apart_are_synced(script, tmp_path):
    room = shared_room(130)
    def canon(folder, name, start, length, clock):
        clip_with_sound(tmp_path / folder / name, room[start * 8000:(start + length) * 8000], start, clock,
                        tags=('make=Canon', 'model=Canon EOS R6'))
    canon('Wide', 'ref.mov', 0, 130, 0)
    canon('Close', 'c1.mov', 10, 40, 3600)
    canon('Close', 'c2.mov', 70, 40, 3600)
    rows, warnings = placed_at(script(), tmp_path)
    assert (rows['c1.mov']['at'], rows['c2.mov']['at']) == (pytest.approx(10, abs=.04), pytest.approx(70, abs=.04))


# --- Checking what Resolve did ----------------------------------------------------------

@needs_ffmpeg
@pytest.mark.parametrize('name', ['YouTube Timeline', 'YouTube Multicam Timeline'])
def test_a_picture_that_ends_too_early_is_reported(script, tmp_path, name):
    shoot(tmp_path, {'A': [('a.mov', 0, 10, 0, 25, None)]})
    resolve = Resolve()
    def cut(project):
        project.pool.change = lambda r: dict(r, endFrame=r.get('startFrame', 0) + 225) if r['mediaType'] == 1 else r
    resolve.on_create = cut
    report, text = run(script(name), resolve, tmp_path)
    assert any('at 01:00:00:00 is 25 frames too short' in w for w in report['warnings'])


@needs_ffmpeg
def test_clips_missing_inside_a_multicam_are_reported(script, tmp_path):
    shoot(tmp_path, {'A': [('a.mov', 0, 60, 0, 25, None)], 'B': [('b1.mov', 5, 20, 0, 25, None), ('b2.mov', 30, 20, 0, 25, None)]})
    module, resolve = script('YouTube Multicam Timeline'), Resolve()
    resolve.on_create = lambda project: setattr(project.pool, 'multicam_change', lambda members: [
        m for m in members if m[0].name != 'b2.mov'])
    report, text = run(module, resolve, tmp_path)
    assert (report['multicams'][0]['clips'], report['multicams'][0]['verified_clips']) == (3, 2)
    assert any('not found at its place inside the multicam: b2.mov' in w for w in report['warnings'])
    assert '3 clip(s), 2 found back inside' in text


@needs_ffmpeg
def test_multicam_contents_are_confirmed_or_said_to_be_unchecked(script, tmp_path):
    shoot(tmp_path, {'A': [('a & b.mov', 0, 60, 0, 25, None)], 'B': [('b1.mov', 5, 20, 0, 29.97, None)]})
    module, resolve = script('YouTube Multicam Timeline'), Resolve()
    report, text = run(module, resolve, tmp_path)
    assert '2 clip(s), all found back inside' in text and not any('inside the multicam' in w for w in report['warnings'])
    keep = fake_resolve.Timeline.Export
    fake_resolve.Timeline.Export = lambda *args: False
    try:
        report, text = run(module, Resolve(), tmp_path)
    finally:
        fake_resolve.Timeline.Export = keep
    assert '2 clip(s), contents not checked' in text


# --- Files ---------------------------------------------------------------------------------

def test_two_recordings_that_only_start_the_same_are_both_kept(script, tmp_path):
    silence = b'\0' * (1 << 20)
    rows = []
    for name, data in (('a.wav', silence + b'one'), ('b.wav', silence + b'two'), ('copy.wav', silence + b'two')):
        (tmp_path / name).write_bytes(data)
        rows.append({'name': name, 'path': str(tmp_path / name)})
    warnings = []
    assert [r['name'] for r in script().drop_duplicate_files(rows, warnings)] == ['a.wav', 'b.wav']
    assert len(warnings) == 1 and 'copy.wav' in warnings[0]


@needs_ffmpeg
def test_a_proxy_with_another_extension_is_the_same_take(script, tmp_path):
    (tmp_path / 'Proxy').mkdir()
    created = '2026-10-01T10:00:00Z'
    make_clip(tmp_path / 'take.mp4', 320, 180, 25, 6, created=created)
    make_clip(tmp_path / 'Proxy' / 'take.mov', 160, 90, 25, 6, created=created)
    make_clip(tmp_path / 'other.mp4', 320, 180, 25, 6, created=created)
    make_clip(tmp_path / 'Proxy' / 'other.mov', 160, 90, 25, 3, created=created)   # the same name, another take
    module, resolve = script(), Resolve()
    report, text = run(module, resolve, tmp_path)
    names = sorted(path.replace('\\', '/').split('/')[-1] for path in report['source_files'])
    assert names == ['other.mov', 'other.mp4', 'take.mp4']
    assert any('not the same take' in w and 'other.mov' in w for w in report['warnings'])
    assert not any('original is missing' in w for w in report['warnings'])


@needs_ffmpeg
def test_a_proxy_stands_in_for_an_original_that_cannot_be_read(script, tmp_path):
    (tmp_path / 'Proxy').mkdir()
    (tmp_path / 'take.mp4').write_bytes(b'broken')
    make_clip(tmp_path / 'Proxy' / 'take.mov', 160, 90, 25, 3)
    report, text = run(script(), Resolve(), tmp_path)
    assert report['selected'] == 1 and any('original is missing' in w for w in report['warnings'])
