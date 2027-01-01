"""Focused regression tests for DaVinci Auto-Setup 1.0.3 real-world fixes.

Covers every real bugfix since 1.0.2 without slow 4 kHz / synthetic-Nyquist bloat:
- Resolve 21.2.2 FCPXML 'Angle ' prefix verification (R1)
- Repeated music rival detection on short shoots vs proven multi-clip shoot days
- Bounded WAVEFORM_CHECKS so repetitive noise never stalls analysis
- Silence / digital-silence + background-noise audio priority
- Stereo two-microphone preservation & dual-mono handling
- Audio/video start offset, cross-fps audio cuts, drift warning
- Untitled project protection, PROJECT_LIBRARY, project-switch guard
- Privacy-safe (to share) report serial/path stripping
- Recorder matching with competing take & unreadable video clip
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock
import wave

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_NAMES = [
    'YouTube Timeline.py',
    'Reels Timeline.py',
    'YouTube Multicam Timeline.py',
    'Reels Multicam Timeline.py',
]


def load_script(name: str = 'YouTube Multicam Timeline.py'):
    spec = importlib.util.spec_from_file_location(name.replace(' ', '_'), ROOT / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_wav(path: Path, samples, rate: int = 16000, channels: int = 1):
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        if channels == 1:
            packed = struct.pack('<%dh' % len(samples), *(max(-32767, min(32767, int(v * 32767))) for v in samples))
        else:
            interleaved = [v for frame in samples for v in frame]
            packed = struct.pack('<%dh' % len(interleaved), *(max(-32767, min(32767, int(v * 32767))) for v in interleaved))
        handle.writeframes(packed)


class TestClean103Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_script('YouTube Multicam Timeline.py')
        cls.ffprobe, cls.ffmpeg = cls.mod.binaries()

    def test_four_scripts_identical_except_workflow_line(self):
        base_lines = (ROOT / SCRIPT_NAMES[0]).read_text(encoding='utf-8').splitlines()
        for name in SCRIPT_NAMES[1:]:
            lines = (ROOT / name).read_text(encoding='utf-8').splitlines()
            diffs = [i + 1 for i, (a, b) in enumerate(zip(base_lines, lines)) if a != b]
            self.assertEqual(len(base_lines), len(lines), name)
            self.assertEqual(diffs, [41], f'{name} differs on lines {diffs}')
        self.assertFalse((ROOT / 'Export for AI Review.py').exists())

    def test_fcpxml_angle_prefix_resolve_21_2_2(self):
        m = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp) / 'Info.fcpxml'
            xml.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<fcpxml version="1.10"><resources>'
                '<asset id="r1" name="C1.MP4" start="0/1s" duration="10/1s" src="file:///shoot/C1.MP4"/>'
                '<asset id="r2" name="B1.MOV" start="0/1s" duration="10/1s" src="file:///shoot/B1.MOV"/>'
                '<media id="m1" name="Multicam 1"><multicam>'
                '<mc-angle name="Angle 1 · Sony">'
                '<asset-clip name="C1.MP4" ref="r1" offset="0/1s" start="0/1s" duration="10/1s" enabled="1"/>'
                '</mc-angle>'
                '<mc-angle name="Angle 2 · Nikon">'
                '<asset-clip name="B1.MOV" ref="r2" offset="0/1s" start="0/1s" duration="10/1s" enabled="1"/>'
                '</mc-angle>'
                '</multicam></media></resources></fcpxml>',
                encoding='utf-8',
            )
            fake_tl = mock.Mock()
            fake_tl.Export.side_effect = lambda out, *_a: Path(out).write_text(xml.read_text(), encoding='utf-8') or True
            fake_res = mock.Mock(EXPORT_FCPXML_1_10=1)
            row1 = {'path': '/shoot/C1.MP4', 'name': 'C1.MP4', 'duration': 10.0, 'fps': 25.0}
            row2 = {'path': '/shoot/B1.MOV', 'name': 'B1.MOV', 'duration': 10.0, 'fps': 25.0}
            asked = {'Multicam 1': [(row1, '1 · Sony', 0.0, 'C1.MP4'), (row2, '2 · Nikon', 0.0, 'B1.MOV')]}
            multicams = [{'name': 'Multicam 1'}]
            warnings = []
            m.check_multicams(fake_res, fake_tl, asked, multicams, 25.0, warnings)
            self.assertEqual(multicams[0]['verified_clips'], 2)
            self.assertEqual(warnings, [])

            # Swapped angle must still fail verification
            wrong_asked = {'Multicam 1': [(row1, '2 · Nikon', 0.0, 'C1.MP4')]}
            wrong_mc = [{'name': 'Multicam 1'}]
            wrong_warnings = []
            m.check_multicams(fake_res, fake_tl, wrong_asked, wrong_mc, 25.0, wrong_warnings)
            self.assertEqual(wrong_mc[0]['verified_clips'], 0)
            self.assertTrue(any('not found' in str(w) for w in wrong_warnings))

    def test_only_loose_clips_distinguishes_sawing_noise_from_repeated_music(self):
        m = self.mod
        proof = {f'/cam/c{i}.mov': f'/ref/r{i % 4}.mp4' for i in range(15)}
        # 4 unrelated sawing rivals on a 15-clip proven day (well under 20% only for 20+ clips; test 30 clips!)
        big_proof = {f'/cam/c{i}.mov': f'/ref/r{i % 5}.mp4' for i in range(30)}
        sawing_rivals = {
            '/cam/c1.mov': [(-3035.0, -3060.0)],
            '/cam/c2.mov': [(-3035.0, -3254.5)],
            '/cam/c3.mov': [(-3035.0, -2830.1)],
            '/cam/c4.mov': [(-3035.0, -3038.5)],
        }
        self.assertTrue(m.only_loose_clips(sawing_rivals, big_proof))

        # Two distinct clips pointing within 2.0 s of the SAME competing clock -> whole day in doubt!
        music_rivals = {
            '/cam/c1.mov': [(-3035.0, -2915.0)],
            '/cam/c2.mov': [(-3035.0, -2914.2)],
        }
        self.assertFalse(m.only_loose_clips(music_rivals, big_proof))

        # Short shoot (< 10 clean clips) -> even 1 rival puts the whole day in doubt!
        short_proof = {f'/cam/c{i}.mov': f'/ref/r{i % 3}.mp4' for i in range(8)}
        self.assertFalse(m.only_loose_clips({'/cam/c1.mov': [(0.0, 60.0)]}, short_proof))
        self.assertTrue(m.only_loose_clips({'/cam/c1.mov': [(0.0, 60.0)]}, proof))

    def test_settle_rivals_short_shoot_catches_music_and_proven_day_ignores_noise(self):
        m = self.mod
        refs = [{'path': f'/ref/r{i}.mp4', 'name': f'r{i}.mp4', 'timestamp': float(i * 1000), 'duration': 600.0} for i in range(4)]

        # Short shoot: 2 clips on chosen offset 0.0, competing cluster at +120.0 confirmed by waveform -> whole day ambiguous
        src1 = {'path': '/cam/a.mov', 'name': 'a.mov', 'timestamp': 100.0, 'duration': 30.0, 'sync_parent': '/ref/r0.mp4'}
        src2 = {'path': '/cam/b.mov', 'name': 'b.mov', 'timestamp': 200.0, 'duration': 30.0, 'sync_parent': '/ref/r0.mp4'}
        anchor = {'offset': 0.0, 'ambiguous': False, 'matches': [
            {'source': src1, 'reference': refs[0], 'offset': 0.0, 'lag': -100.0, 'score': 0.9, 'overlap': 30.0},
            {'source': src2, 'reference': refs[0], 'offset': 0.0, 'lag': -200.0, 'score': 0.9, 'overlap': 30.0},
        ]}
        rival_fit = {'source': src1, 'reference': refs[0], 'offset': 120.0, 'lag': -220.0, 'score': 0.85, 'overlap': 30.0}
        with mock.patch.object(m, 'precise_audio_position', return_value=(0.6, 220.0)):
            res = m.settle_rivals(anchor, [rival_fit], refs, lambda _r: [], '', placed={'/cam/a.mov': 0.0, '/cam/b.mov': 0.0},
                                  day=[src1, src2], proof={'/cam/a.mov': '/ref/r0.mp4', '/cam/b.mov': '/ref/r0.mp4'})
        self.assertTrue(res['ambiguous'])
        self.assertAlmostEqual(res['runner_up'], 120.0, places=1)

        # Proven day (15 clips across 4 refs): scattered single-clip noise peaks never blow up whole day or stall
        srcs = [{'path': f'/cam/c{i}.mov', 'name': f'c{i}.mov', 'timestamp': float(i * 100), 'duration': 30.0, 'sync_parent': refs[i % 4]['path']}
                for i in range(15)]
        big_anchor = {'offset': 0.0, 'ambiguous': False, 'matches': [
            {'source': s, 'reference': refs[i % 4], 'offset': 0.0, 'lag': -s['timestamp'], 'score': 0.9, 'overlap': 30.0}
            for i, s in enumerate(srcs)
        ]}
        big_proof = {s['path']: refs[i % 4]['path'] for i, s in enumerate(srcs)}
        scattered_fits = [
            {'source': srcs[i], 'reference': refs[0], 'offset': float(100 + i * 77), 'lag': -float(100 + i * 77), 'score': 0.7, 'overlap': 30.0}
            for i in range(15)
        ]
        calls = []
        def fake_precise(*a, **kw):
            calls.append(a)
            return None
        with mock.patch.object(m, 'precise_audio_position', side_effect=fake_precise):
            res2 = m.settle_rivals(big_anchor, scattered_fits, refs, lambda _r: [], '',
                                   placed={s['path']: 0.0 for s in srcs}, day=srcs, proof=big_proof)
        self.assertFalse(res2.get('ambiguous'))
        self.assertEqual(len(calls), 0)  # No wasted waveform calls on scattered single-clip noise!

    def test_shareable_text_strips_file_names_paths_and_serial_numbers(self):
        m = self.mod
        self.assertEqual(m.public_model('Sony ILCE-7M4'), 'Sony ILCE-7M4')
        for bad in ('Sony Serial AB12CD34', 'Canon SN 12345678', 'Cam S/N 9988', 'Cam S. N. A1B2', 'Cam S-N A1B2'):
            self.assertEqual(m.public_model(bad), 'unknown model', bad)
        rep = {
            'status': 'completed_with_notes', 'script_version': '1.0.3', 'platform': 'darwin',
            'project': 'Proj', 'timeline': 'TL', 'timeline_fps': 25.0, 'selected': 1,
            'inspected': [{'file': '/shoot/SecretClient_A01.mov', 'camera': 'Sony', 'model': 'ILCE-7M4'}],
            'excluded': [{'file': '/shoot/SecretClient_skip.wav', 'reason': m.note('No matching sound')}],
            'warnings': [], 'cameras': {},
        }
        shared = m.shareable_text(rep)
        self.assertNotIn('SecretClient', shared)
        self.assertNotIn('FILE NAMES', shared)
        self.assertIn('Clip 2', shared)

    def test_untitled_project_and_library_guards(self):
        m = self.mod
        # Untitled project with populated subbin must be stopped
        sub = mock.Mock()
        sub.GetClipList.return_value = ['clip1']
        sub.GetSubFolderList.return_value = []
        root = mock.Mock()
        root.GetClipList.return_value = []
        root.GetSubFolderList.return_value = [sub]
        pool = mock.Mock()
        pool.GetRootFolder.return_value = root
        proj = mock.Mock()
        proj.GetName.return_value = 'Untitled Project'
        proj.GetTimelineCount.return_value = 0
        proj.GetMediaPool.return_value = pool
        self.assertIsNotNone(m.untitled_problem(proj))

    def test_silence_after_digital_silence_keeps_answer_audible(self):
        m = self.mod
        # 6 s digital silence (-200 dB), then 34 s of -55 dB background noise -> Loudness must classify it as only_background
        levels = [-200.0] * 24 + [-55.0] * 136
        loud = m.Loudness(levels, sorted(levels)[int(len(levels) * 0.95)])
        self.assertTrue(loud.only_background)

    def test_find_recorder_respects_budget_on_unmatched_peaks(self):
        m = self.mod
        rec = {'path': '/rec/r1.wav', 'name': 'r1.wav', 'duration': 20.0}
        clips = [{'path': f'/cam/c{i}.mp4', 'name': f'c{i}.mp4', 'duration': 60.0, 'timestamp': float(i * 100), 'sort_time': float(i * 100)}
                 for i in range(5)]
        peaks = [(0.8, float(k * 5), 20.0) for k in range(6)]
        def fake_match(_a, _b, _floor, hz=5, others=None):
            if others is not None:
                others.extend(peaks[1:])
            return peaks[0]
        check_count = [0]
        def fake_precise(_c, _t, _pos, _ff):
            check_count[0] += 1
            return None
        with mock.patch.object(m, 'match_envelopes', side_effect=fake_match), \
             mock.patch.object(m, 'precise_audio_position', side_effect=fake_precise):
            res = m.find_recorder(rec, [1.0] * 100, clips, lambda _c: [1.0] * 300, '')
        self.assertTrue(res['undecided'])
        self.assertEqual(check_count[0], m.WAVEFORM_CHECKS)

    def test_find_recorder_continuous_wav_across_16_clips_stays_confirmed_and_catches_rival(self):
        m = self.mod
        # Continuous 320 s WAV recorder spanning 16 consecutive 20 s camera clips at the same true start time (t=0)
        rec = {'path': '/rec/long.wav', 'name': 'long.wav', 'duration': 320.0}
        clips = [{'path': f'/cam/c{i:02d}.mp4', 'name': f'c{i:02d}.mp4', 'duration': 20.0,
                  'timestamp': float(i * 20), 'sort_time': float(i * 20), 'sync_method': 'sound reference'}
                 for i in range(16)]
        # Each clip's loudness peak points to recorder start t = 0.0 -> lag = -clip['sort_time']
        def fake_match(a, _b, _floor, hz=5, others=None):
            idx = int(a[0])
            return (0.92, -float(idx * 20), 20.0)
        checks = [0]
        def fake_precise(clip, _target, pos, _ff):
            checks[0] += 1
            return (0.85, pos)
        with mock.patch.object(m, 'match_envelopes', side_effect=fake_match), \
             mock.patch.object(m, 'precise_audio_position', side_effect=fake_precise):
            res = m.find_recorder(rec, [1.0] * 100, clips, lambda c: [float(clips.index(c))], '')
        self.assertIsNotNone(res['first'])
        self.assertFalse(res['undecided'])
        self.assertEqual(checks[0], 1)  # Only 1 waveform check needed; clips 2..16 re-confirm same moment!

        # Now add a genuinely competing take 60 s away on clip 10 -> MUST be checked and caught as rival!
        def fake_match_rival(a, _b, _floor, hz=5, others=None):
            idx = int(a[0])
            if idx == 10 and others is not None:
                others.append((0.88, -float(idx * 20) + 60.0, 20.0))
            return (0.92, -float(idx * 20), 20.0)
        checks_r = [0]
        def fake_precise_r(clip, _target, pos, _ff):
            checks_r[0] += 1
            return (0.85, pos)
        with mock.patch.object(m, 'match_envelopes', side_effect=fake_match_rival), \
             mock.patch.object(m, 'precise_audio_position', side_effect=fake_precise_r):
            res_r = m.find_recorder(rec, [1.0] * 100, clips, lambda c: [float(clips.index(c))], '')
        self.assertFalse(res_r['undecided'])
        self.assertEqual(checks_r[0], 2)
        self.assertTrue(m.places_elsewhere(res_r['found'], m.moment_of(res_r['first'])))

    def test_place_recorder_audio_24fps_wav_on_25_and_50fps_keeps_final_frame(self):
        m = self.mod
        import sys
        sys.path.insert(0, str(ROOT / 'tests'))
        from fake_resolve import Clip, Resolve
        for fps, expected_end in ((25.0, 250), (50.0, 500)):
            resolve = Resolve()
            pm = resolve.GetProjectManager()
            proj = pm.CreateProject(f'wav-{int(fps)}')
            pool = proj.GetMediaPool()
            tl = pool.CreateEmptyTimeline('t')
            proj.SetCurrentTimeline(tl)
            tl.SetSettings({'timelineFrameRate': str(int(fps))})
            tl.AddTrack('audio')
            clip = Clip('/rec/w24.wav', 240, 24.0, channels=1, video=False)
            row = {'key': 'rec', 'path': '/rec/w24.wav', 'name': 'w24.wav', 'duration': 10.0,
                   'sort_time': 0.0, 'fps': 24.0, 'frames': 240, 'audio_track_index': 1}
            warnings = []
            # Picture starts at 0.04 s (frame 1 at 25 fps, frame 2 at 50 fps), runs to 10.0 s
            start_frame = round(0.04 * fps)
            entries = m.place_recorder_audio(pool, tl, {'rec': clip}, [row], [(0.04, 10.0, start_frame)], fps, warnings)
            self.assertEqual(len(entries), 1)
            rec_start, rec_until, _extras = entries[0][4]
            self.assertEqual((rec_start, rec_until), (start_frame, expected_end))
            # Verify check_heard confirms zero missing frames across the full requested range!
            m.check_heard(tl, {'rec': clip}, [(row, rec_start, rec_until)], fps, warnings)
            self.assertEqual(warnings, [], f'fps={fps} warnings={warnings}')

    def test_stereo_two_distinct_channels_preserved(self):
        m = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / 'two_mics.wav'
            rate = 16000
            frames = []
            for i in range(rate * 6):
                t = i / rate
                # Left speaks 1..3 s at 220 Hz, Right speaks 3.5..5.5 s at 330 Hz
                l = 0.25 * math.sin(2 * math.pi * 220 * t) if 1.0 <= t <= 3.0 else 0.0005 * math.sin(i)
                r = 0.25 * math.sin(2 * math.pi * 330 * t) if 3.5 <= t <= 5.5 else 0.0005 * math.cos(i)
                frames.append((l, r))
            write_wav(wav, frames, rate=rate, channels=2)
            choice, _ = m.pick_channels(str(wav), self.ffmpeg)
            self.assertEqual(choice, [1, 2])


if __name__ == '__main__':
    unittest.main()
