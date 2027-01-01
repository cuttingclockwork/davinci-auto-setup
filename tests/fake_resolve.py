"""A small stand-in for DaVinci Resolve, so a whole run of the timeline scripts can be tested without it.

It copies what was measured in Resolve Studio 21.2: endFrame is exclusive, a piece of a clip with
another frame rate is rounded down to whole timeline frames, a clip placed over another one
replaces that part of it, a WAV reports 24 fps and no frame count, and GetLeftOffset(True) is exact.
It proves nothing about Resolve itself; QUALITY.md lists what was checked there.
"""
import itertools
import json
import math
import subprocess
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

ids = itertools.count(1)


class Thing:
    def __init__(self, name=''):
        self.name, self.id = name, 'id-%d' % next(ids)

    def GetName(self): return self.name
    def GetUniqueId(self): return self.id


class Clip(Thing):
    """A media pool clip; `frames` and `fps` as Resolve reports them."""

    def __init__(self, path, frames, fps, channels=2, video=True):
        super().__init__(Path(path).name)
        self.path, self.frames, self.fps, self.metadata, self.colour = str(path), frames, fps, {}, ''
        self.channels, self.video = channels, video
        self.properties = {'File Path': str(path), 'Frames': str(frames) if video else '', 'FPS': fps,
                           'Online Status': 'Online', 'Input Color Space': 'Project', 'Start TC': '00:00:00:00',
                           'Drop frame': '0', 'Type': 'Video + Audio' if video else 'Audio'}
        self.mapping = {'1': {'channel_idx': list(range(1, channels + 1)), 'mute': False,
                              'type': 'stereo' if channels == 2 else 'mono' if channels == 1 else 'adaptive'}}

    def GetClipProperty(self, key=None): return dict(self.properties) if key is None else self.properties.get(key)

    def SetClipProperty(self, key, value):
        self.properties[key] = value
        return True

    def GetMetadata(self): return dict(self.metadata)

    def SetMetadata(self, values):
        self.metadata.update(values)
        return True

    def GetAudioMapping(self):
        return json.dumps({'embedded_audio_channels': self.channels, 'track_mapping': self.mapping})

    def SetAudioMapping(self, text):
        self.mapping = json.loads(text)['track_mapping']
        return True

    def SetClipColor(self, colour):
        self.colour = colour
        return True


class Multicam(Clip):
    def __init__(self, name, frames, fps, members):
        super().__init__('/' + name, frames, fps)
        self.name, self.members = name, members
        self.properties['File Path'] = ''


class Item(Thing):
    def __init__(self, clip, kind, start, length, source, fps):
        super().__init__(clip.GetName())
        self.clip, self.kind, self.start, self.end, self.source, self.fps = clip, kind, start, start + length, source, fps
        self.enabled, self.linked, self.properties = True, [], {}

    def GetStart(self): return self.start
    def GetEnd(self): return self.end
    def GetDuration(self): return self.end - self.start
    def GetMediaPoolItem(self): return self.clip
    def GetLinkedItems(self): return [i for i in self.linked if i is not self]
    def GetClipEnabled(self): return self.enabled
    def GetLeftOffset(self, subframe=False): return self.source * self.fps / self.clip.fps
    def GetProperty(self, key): return self.properties.get(key)
    def AssignToColorGroup(self, group): return True

    def SetProperty(self, key, value):
        self.properties[key] = value
        return True

    def SetClipEnabled(self, enabled):
        self.enabled = enabled
        return True


class Timeline(Thing):
    def __init__(self, name, project):
        super().__init__(name)
        self.project, self.settings = project, dict(project.settings)
        self.tracks = {'video': [[]], 'audio': [[]]}
        self.names, self.export = {}, True

    @property
    def fps(self): return float(self.settings['timelineFrameRate'])
    def GetStartFrame(self): return round(self.fps) * 3600
    def GetStartTimecode(self): return '01:00:00:00'
    def GetSetting(self, key): return self.settings.get(key)
    def GetSettings(self): return dict(self.settings)
    def GetTrackCount(self, kind): return len(self.tracks[kind])

    def SetSettings(self, settings):
        self.settings.update(settings)
        return True

    def AddTrack(self, kind, *args):
        self.tracks[kind].append([])
        return True

    def SetTrackName(self, kind, index, name):
        self.names[kind, index] = name
        return index <= len(self.tracks[kind])

    def SetTrackEnable(self, *args): return True

    def GetItemListInTrack(self, kind, index):
        return sorted(self.tracks[kind][index - 1], key=lambda i: i.start)

    def DeleteClips(self, items, ripple=False):
        for track in self.tracks['video'] + self.tracks['audio']:
            track[:] = [i for i in track if i not in items]
        return True

    def SetClipsLinked(self, items, linked):
        for item in items:
            item.linked = list(items) if linked else []
        return True

    def place(self, item, track):
        """Placing over another clip replaces that part of it."""
        for other in list(track):
            if other.end <= item.start or other.start >= item.end:
                continue
            if other.start < item.start:
                other.end = item.start
            elif other.end > item.end:
                other.source += (item.end - other.start) * other.clip.fps / self.fps
                other.start = item.end
            else:
                track.remove(other)
        track.append(item)

    def Export(self, path, kind, *args):
        """Resolve writes a folder with Info.fcpxml in it (measured, 21.2)."""
        if not self.export:
            return False
        out = ['<?xml version="1.0" encoding="UTF-8"?>', '<fcpxml version="1.10"><resources>']
        multicams = {i.clip.id: i.clip for i in self.tracks['video'][0] if isinstance(i.clip, Multicam)}.values()
        def length(member):
            return '%d/1000s' % round(member.frames / member.fps * 1000)
        for member in {m.id: m for clip in multicams for m, _ in clip.members}.values():
            out.append('<asset id="%s" name="%s" start="0/1s" duration="%s"><media-rep kind="original-media" src="file://%s"/></asset>'
                       % (member.id, escape(member.name), length(member), quote(member.path)))
        for clip in multicams:
            out.append('<media name="%s"><multicam tcStart="3600/1s">' % clip.name)
            for angle in sorted({m.metadata['Angle'] for m, _ in clip.members}):
                out.append('<mc-angle name="%s">' % angle.replace('&', '&amp;'))
                for member, offset in clip.members:
                    if member.metadata['Angle'] == angle:
                        out.append('<clip offset="%d/1000s" name="%s" start="0/1s" duration="%s"><video offset="0/1s" ref="%s" '
                                   'start="0/1s" duration="%s"/></clip>' % (round(offset * 1000), member.name.replace('&', '&amp;'),
                                                                           length(member), member.id, length(member)))
                out.append('</mc-angle>')
            out.append('</multicam></media>')
        out.append('</resources></fcpxml>')
        Path(path).mkdir()
        (Path(path) / 'Info.fcpxml').write_text('\n'.join(out), encoding='utf-8')
        return True


class Folder(Thing):
    def __init__(self, clips=(), folders=()):
        super().__init__('Master')
        self.clips, self.folders = clips, folders

    def GetClipList(self): return self.clips if self.clips is None else list(self.clips)
    def GetSubFolderList(self): return self.folders if self.folders is None else list(self.folders)


class Pool:
    def __init__(self, project):
        self.project, self.root = project, Folder([])
        self.asked = []       # every clip AppendToTimeline was asked for
        self.change = None    # test hook: change or drop a request (return None)
        self.multicam_change = None

    def GetRootFolder(self): return self.root
    def SetCurrentFolder(self, folder): return True

    def ImportMedia(self, paths):
        clips = [self.read(path) for path in paths]
        self.root.clips += clips
        return clips

    @staticmethod
    def read(path):
        data = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                                         capture_output=True, check=True).stdout)
        video = next((s for s in data['streams'] if s['codec_type'] == 'video'), None)
        channels = sum(int(s['channels']) for s in data['streams'] if s['codec_type'] == 'audio')
        if video is None:
            return Clip(path, float(data['format']['duration']) * 24, 24.0, channels, video=False)
        fps = float(Fraction(video['r_frame_rate']))
        duration = float(video.get('duration') or data['format']['duration'])
        return Clip(path, int(video.get('nb_frames') or round(duration * fps)), round(fps, 3), channels)

    def CreateEmptyTimeline(self, name):
        timeline = Timeline(name, self.project)
        self.project.timelines.append(timeline)
        return timeline

    def CreateMulticamClip(self, clips, options):
        fps = options['frameRate']
        def real(clip):
            hours, minutes, seconds, frames = map(int, clip.properties['Start TC'].replace(';', ':').split(':'))
            nominal = round(clip.fps)
            return ((hours * 3600 + minutes * 60 + seconds) * nominal + frames) / clip.fps
        members = [(clip, real(clip)) for clip in clips]
        if self.multicam_change:
            members = self.multicam_change(members)
        first = min(start for _, start in members)
        length = max(start + clip.frames / clip.fps for clip, start in members) - first
        return [Multicam(options['name'], round(length * fps), fps, [(clip, start - first) for clip, start in members])]

    def AppendToTimeline(self, requests):
        timeline, items = self.project.current, []
        for request in requests:
            self.asked.append(dict(request))
            if self.change:
                request = self.change(dict(request))
                if request is None:
                    items.append(None)
                    continue
            clip, kind = request['mediaPoolItem'], {1: 'video', 2: 'audio'}[request['mediaType']]
            first = request.get('startFrame', 0)
            last = min(request.get('endFrame', clip.frames), clip.frames)
            length = math.floor((last - first) * timeline.fps / clip.fps + 1e-6)
            if length < 1:
                items.append(None)
                continue
            item = Item(clip, kind, int(request['recordFrame']), length, first, timeline.fps)
            timeline.place(item, timeline.tracks[kind][request['trackIndex'] - 1])
            items.append(item)
        return items


class Project(Thing):
    def __init__(self, name):
        super().__init__(name)
        self.settings, self.timelines, self.current = {'timelineFrameRate': '24'}, [], None
        self.pool, self.count = Pool(self), None

    def GetMediaPool(self): return self.pool
    def GetTimelineCount(self): return len(self.timelines) if self.count is None else self.count
    def GetSettings(self): return dict(self.settings)
    def GetSetting(self, key): return self.settings.get(key)
    def GetCurrentTimeline(self): return self.current

    def SetSettings(self, settings):
        self.settings.update(settings)
        return True

    def SetCurrentTimeline(self, timeline):
        self.current = timeline
        return True

    def AddColorGroup(self, name): return Thing(name)


class Resolve:
    """Resolve and its project manager in one; `log` holds every save and every new project."""

    MULTICAM_ANGLE_SYNC_TIMECODE = MULTICAM_DETECT_BY_CAMERA_NUMBER = MULTICAM_ANGLE_NAME_ANGLE = 1
    MULTICAM_AUDIO_REFERENCE, EXPORT_FCPXML_1_10, SCALE_FILL = 1, 2, 3

    def __init__(self, project='My film', library='Local'):
        self.project, self.library, self.log = Project(project), library, []
        self.on_create = None

    def GetProjectManager(self): return self
    def GetCurrentProject(self): return self.project
    def GetCurrentProjectLibrary(self): return {'ProjectLibraryName': self.library}
    def OpenPage(self, page): return True

    def SaveProject(self):
        self.log.append(('save', self.library, self.project.name))
        return self.project.name != 'Untitled Project'

    def CreateProject(self, name):
        self.log.append(('create', self.library, name))
        self.project = Project(name)
        if self.on_create:
            self.on_create(self.project)
        return self.project
