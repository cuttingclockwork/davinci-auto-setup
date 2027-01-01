# DaVinci Auto-Setup

**Video:** [watch the one-click demo on YouTube](https://youtu.be/0-eQRxd0rgQ)

DaVinci Resolve scripts that turn one folder of footage into a ready-to-edit timeline:

| Script | Timeline | Uses |
|---|---|---|
| **YouTube Timeline** | 3840 × 2160 (16:9), one track per camera | landscape clips |
| **Reels Timeline** | 1080 × 1920 (9:16) | portrait clips, plus landscape clips cropped to fill the frame |
| **YouTube Multicam Timeline** | 3840 × 2160 (16:9), one multicam clip per shoot: switch cameras while you edit | landscape clips (Resolve 21.1+) |
| **Reels Multicam Timeline** | 1080 × 1920 (9:16), one multicam clip per shoot | portrait clips, plus landscape clips cropped to fill (Resolve 21.1+) |

**Tracks or multicam?** All four sync the same way. Pick a plain **Timeline** script to see every camera on its own track and cut by hand, or a **Multicam Timeline** to switch angles live in the multicam viewer while the edit plays.

One click, and the script:

- imports every video in the folder (subfolders included), skipping photos, helper files and proxies. A proxy with another extension than its original is only skipped when name, duration and recording time (if both files store one) agree. A proxy is used, and named in the report, when its original is missing, can't be read, or can't be imported by Resolve. Only videos have proxies: a video in a proxy folder next to a sound file with the same name is an ordinary clip. The script also finds separate audio recordings (WAV and similar) by their sound;
- gives each camera its own video and audio track, and each recorder its own audio track;
- **syncs the cameras by sound**, even when their clocks are wrong (by up to 3 hours by default), and reports the clips it couldn't confirm;
- sets the **colour profile per camera** under DaVinci Resolve Color Management (output Rec.709 Gamma 2.4);
- picks a timeline frame rate that fits the footage;
- **measures the sound of every camera** and keeps the cleanest one audible: a clip is only muted where it holds no sound itself, or where the measured loudness shows sound on a better track ([how that is judged](#how-it-decides), and what it can miss);
- writes a readable report of what it did and what you should check.

Your source files are never changed. Each run saves your current project, then creates a **new project**, so your existing work stays as it is. If the open project is still called *Untitled Project* and holds anything, the script stops and asks you to save it under a name first. It also stops if you open another project or library while it is working.

## Requirements

- **DaVinci Resolve Studio 21.1 or newer.** From Resolve 21.1 on, Blackmagic runs Python scripts in Studio only: in the free edition `.py` files are not listed under Workspace › Scripts, and the Console has no Py3 tab (measured on the free edition for Windows, 16 Nov 2026; Blackmagic's 21.1 release notes say "Advanced scripting now requires DaVinci Resolve Studio"). Developed and tested on Resolve Studio 21.1 and 21.2 for macOS. Windows is supported in the code but has not been tested yet.
- **No separate Python needed on Resolve Studio 21.1 or newer.** Resolve runs scripts from the Workspace › Scripts menu with its own built-in Python. Only on Resolve Studio 21.0 do you need Python 3.10 or newer, installed system-wide:
  - macOS: usually already installed. Otherwise use [python.org](https://www.python.org/downloads/).
  - Windows: install from [python.org](https://www.python.org/downloads/) and tick **"Add python.exe to PATH"**.
- **FFmpeg** (`ffmpeg` and `ffprobe`), used by the four timeline scripts to read metadata and analyse sound.
  - macOS with Homebrew (recommended): `brew install ffmpeg`
  - Windows (recommended): `winget install Gyan.FFmpeg`
  - **No Homebrew, no Terminal (macOS):** on [evermeet.cx/ffmpeg](https://evermeet.cx/ffmpeg/) (the macOS download that [ffmpeg.org](https://ffmpeg.org/download.html) points to), download **both** the `ffmpeg` and the `ffprobe` ZIP, unzip them and put the two files `ffmpeg` and `ffprobe` in the scripts folder, next to the scripts (see [Installation](#installation)). These builds aren't notarized by Apple, so macOS blocks them the first time ("ffprobe" Not Opened). Click **Done**, not *Move to Bin*. Then open **System Settings › Privacy & Security**, scroll down, click **Open Anyway** and run the script again. macOS asks a few times (for `ffprobe` and for `ffmpeg`, and once more to confirm each); after that it's done for good. Only use Open Anyway for files you downloaded yourself from that page. These are Intel builds; on an Apple Silicon Mac they run through Rosetta 2 (macOS offers to install it if needed). Homebrew installs a native version. The report tells you when this is needed.
  - **No winget (Windows):** download a `.zip` build such as `ffmpeg-release-essentials.zip` from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/), unzip it, open its `bin` folder and copy `ffmpeg.exe` and `ffprobe.exe` into the scripts folder, next to the scripts (not the `bin` folder itself).
  - Restart Resolve after installing.

## Installation

1. Download the latest ZIP from [Releases](https://github.com/cuttingclockwork/davinci-auto-setup/releases/latest) and extract it.
2. Copy the scripts you want (`YouTube Timeline.py`, `Reels Timeline.py`, `YouTube Multicam Timeline.py`, `Reels Multicam Timeline.py`) into Resolve's script folder:

   - **macOS:** `~/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts/Utility/`
     In Finder, choose **Go › Go to Folder…** and paste this path.
   - **Windows:** `%APPDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility\`
     Paste this path into File Explorer's address bar.

   If Finder or File Explorer says the folder doesn't exist, paste the path only up to and including `Fusion`, create a folder `Scripts` there (or open it if it's already there), and create a folder `Utility` inside it.
3. Restart Resolve. The scripts appear under **Workspace › Scripts**.

To update, replace the files with the new version. Your settings live at the top of each script, so copy them over first.

## Use

1. Put all footage from one shoot in one folder. Subfolders per camera are fine.
2. In Resolve: **Workspace › Scripts**, then the script you want (for example **YouTube Timeline**).
3. Choose the folder.
4. Wait. Sound analysis takes longer the first time; results are cached.
5. The report opens automatically. Read the **PLEASE CHECK** section: it names the clips to look at (up to ten per subject, then a count) and, where it can, the timecode.

Reports are saved in `~/Library/Logs/Resolve Timeline Scripts/` (macOS) or `%LOCALAPPDATA%\Resolve Timeline Scripts\Logs\` (Windows). Each run writes a full report and a copy that ends in **(to share)**. That copy is built from numbers, dates and times, the script's own sentences, and camera models. Cameras and clips get a code (`Camera 1`, `Clip 3`), and the script leaves out the original file names, folder names, serial numbers, library names and system errors it knows of. A camera model is free text in your file. The whole field becomes `unknown model` when it is longer than 60 characters, or holds a slash, a colon, `@` or `#`, a label for a serial number (`Serial`, `S/N`, `SN`, `S. N.`, `S-N`, `Ser. No.`), five digits in a row, or a code of 8 or more characters with at least four digits in it (six when the code has dashes). Anything else stays as it is: a name, or a short code without such a label, is not recognised. Use this copy when you ask for help in public, and read it before you post it.

### YouTube Multicam and Reels Multicam Timeline

To see all cameras, turn on the multicam view: in the source viewer's menu (bottom left) choose **Multicam**, and use the dual viewer layout. A black angle means that camera wasn't recording at that moment.

Same sync, colour profiles and sound check as the track timelines, but the cameras end up in a **multicam clip**, so you cut by switching angles.

- **Long pauses are left out.** Where no camera recorded for more than half a second, the timeline skips to the next part with picture. A shorter pause stays in, as black; the report gives its timecode. Inside the multicam clip itself all pauses stay.
- **Sound is linked to the picture.** Every audio clip is linked to the picture above it, so trimming takes the sound along. To trim sound or picture on its own, turn off Linked Selection in the timeline toolbar.
- **One multicam per shoot.** A pause of more than `SHOOT_GAP_HOURS` (default 3) between recordings starts a new multicam. A shoot that runs past midnight stays together. The multicams follow each other on the timeline.
- **Angle 1 is the camera with the best sound**, then the others in order of sound quality. Angles are named after the camera.
- **Picture on V1, sound underneath.** The timeline holds the multicam for picture only. The cameras' own sound sits on the audio tracks below it, exactly like the YouTube timeline: the best camera audible, the next one taking over where it didn't record, or where its track is silent and the next one has sound.
- **How it syncs:** the script gives every clip its synced moment as start timecode inside Resolve and builds the multicam on timecode. That only changes the clip's timecode in this new project.
- **Checked afterwards.** Where Resolve allows it, the script exports the finished timeline to a temporary file, looks inside every multicam and compares angle, place, length, starting point and source file of every clip with what it asked for, and whether the clip is switched on. A clip that would run on after the end of its source file counts as only partly there. The report says how many clips it found back completely, and which ones are missing, only partly there, switched off or showing another file. When the export leaves out the length, the starting point or the source file of a clip, it says *contents not checked* and names those clips. It doesn't look at the picture itself.
- **Each camera has its own clip colour.** Every clip gets its camera's colour (the report lists them; angle 1 is always Orange), inside the multicam and on the timeline, so you can see which clip came from which camera. The multicam clip itself stays uncoloured: a coloured clip on V1 is a part where the first camera wasn't recording.
- **Grade each camera once, as a colour group.** The script makes one colour group per camera. On the Edit page, select a multicam clip › **Clip › Open in Timeline** and go to the Color page. Show one camera with the **Clips** filter › Clip Color › that camera's colour, select all, and add them to the group with that colour in its name, like *Sony ILCE-7M4 (Orange)* (right-click › Groups › Assign to Group). Grade the group on the *Group Post-Clip* layer, and set the filter back to *All Clips*. Every piece of that camera follows, also the parts where only that camera was recording: those sit on the timeline directly and are already in the group.
- **Reels Multicam** takes portrait and landscape cameras. Landscape angles are cropped to fill 9:16 in the centre (the project is set to *Scale full frame with crop*, because angles inside a multicam can't be repositioned one by one by a script). Reframe a shot by hand with *Clip › Open in Timeline* if someone is cut off.

## Settings

Open the script in a text editor. All settings sit at the top, under `SETTINGS`. Change the timeline scripts the same way: they are identical except for the `WORKFLOW` line.

| Setting | What it does |
|---|---|
| `CAMERA_PROFILES` | Colour profile per camera, for cameras that don't store it in their files (common for log on Panasonic, DJI, Fujifilm, many Canon MP4s). Use the camera name from the report and the exact name from Resolve's *Clip Attributes › Input Color Space* list. |
| `PREFERRED_AUDIO_CAMERA` | Always hear this camera (and sync the others to it). Empty = automatic: a separate audio recorder goes first; otherwise the script measures which camera sounds cleanest. |
| `MAIN_CAMERA` | YouTube and Reels timelines: the camera whose picture you see, on the top video track. Empty = the camera that recorded the most (the sync reference). Phones always go below the other cameras. |
| `TIMELINE_FPS` | Force a frame rate (e.g. `25` or `29.97`). Empty = the lowest frame rate in the footage. |
| `CLOCK_TOLERANCE_HOURS` | How far camera clocks may be off and still be matched by sound. Raise it if a camera is set to the wrong time zone. Larger values make the analysis slower. |
| `SHOOT_GAP_HOURS` | Multicam only: a pause longer than this between recordings starts a new multicam clip. Default 3. |
| `FFMPEG_FOLDER` | Only needed if the script can't find FFmpeg by itself. |
| `PROJECT_LIBRARY` | The project library (*Project Manager › Project Libraries*) the new project must go into, e.g. `'YouTube projects'`. Empty = the library that is open. When set, the script stops before you choose the folder, and before it changes anything, if another library is open. |

Example:

```python
CAMERA_PROFILES = {
    'Panasonic': 'Panasonic V-Gamut/V-Log',
}
```

## How it decides

**Cameras** are identified from metadata: make and model tags, Sony XML sidecars, iPhone tags. A file without any camera tags is grouped by folder and recording format. Folders that a camera makes itself (`CLIP`, `DCIM`, `100CANON`) don't count: the folder above them does.

**Two cameras of the same model** are told apart by serial number, if the files have one (Sony does, most phones don't). Without a serial number they need their own folder, and one of these signs: the folders are named like cameras (*Camera A* and *Camera B*, or *Cam 1* and *Cam 2*), two clips overlap in time, or at least two pairs of clips recorded the same sound. Folders named like cameras are looked at first. Otherwise the clips count as one camera, for example one phone with a folder per scene. The report names those folders and clips whenever they can have been recorded at the same time, allowing for clocks that are off by up to `CLOCK_TOLERANCE_HOURS`.

**Colour profile**, strongest evidence first:

1. your `CAMERA_PROFILES` entry;
2. camera metadata (Sony S-Log3 XML, HLG or PQ tags);
3. what Resolve detects itself (e.g. Apple Log, BRAW);
4. a Rec.709 tag in the file;
5. other recordings of the same camera in the same folder on the same day, but only if they all agree.

When none of these applies, the clip stays Rec.709 and the report tells you which camera to add to `CAMERA_PROFILES`.

**Sync.** Recording times give a first guess. The script then matches the sound of every camera (loudness below 200 Hz, then 1 kHz waveform) against the reference camera. A clock correction is trusted when at least two independent clips agree, and every candidate correction is tested on all clips of that day. The one with the most support wins: the number of clips counts, and also how well and how long they match. A camera with a single take (one long recording) gets its correction from one match only when the 1 kHz waveform itself confirms it; the report then asks you to check that sync once by eye. After that, each clip is fine-tuned on its own waveform. In a file whose sound doesn't start together with its picture, the difference is included in the sync; from half a timeline frame on, the report names the file.

To catch repeated takes (such as two takes to the same playback music), the script also checks the top competing clock clusters from the wide loudness search with 1 kHz waveform checks (bounded to keep analysis fast on all-day shoots). A competing position at least 3 seconds away that passes both loudness and 1 kHz waveform checks never moves a clip: it marks it as uncertain, lists it in the report with the distance to the other place, and keeps its sound audible so it mutes nothing. On a short shoot (fewer than 10 other waveform-confirmed clips, or fewer than 3 reference clips), one confirmed rival puts the whole day in doubt. On a well-proven shoot day (at least 10 waveform-confirmed clips across at least 3 reference clips), scattered single-clip competing peaks are skipped up front and only multi-clip competing clusters are checked; the whole day goes in doubt when at least two clips confirm the same competing clock (within 2 seconds), when fewer than 10 clean clips remain, or when rivals exceed `max(3, clean // 5)`. Purely high-pitched repeated sound above 200 Hz, very short partial overlaps (under 70% of the clip), or heavy repetitive machine loops beyond the search bound can still be missed without a warning — check the sync by eye on music shoots. The camera's own clock and the clock of another day never settle a doubt. The clock of another day is only tried on a day without any answer of its own, and still needs matching sound there.

A separate audio recorder has no usable clock: it goes to its best 1 kHz waveform match, starting with the longest clip of the reference camera, and gets the same doubt warning if its sound also confirms at another place at least 3 seconds away (within the bounded check). An unreadable video clip never takes away a place that another clip confirmed, and the report names it. Clips of the reference camera that the same clip of another camera runs over are lined up with each other by sound too (at most 1.2 s per linked step, 2.4 s between unlinked clips), because some cameras store their recording time in whole seconds. Every camera clip and recorder is judged again after those shifts.

**Which audio you hear.** Sync and sound are decided separately:

- The *sync reference* is the dedicated camera (not a phone) with the most recorded audio.
- Which camera you *hear* is measured. Wherever two cameras recorded at the same moment, the script compares them on exactly the same stretches (up to six of 15 seconds):
  - **voice vs background**: how loud the speech is compared with the quiet moments between words (room noise, echo, hiss). A mic close to your mouth scores high.
  - **top end**: how much high-frequency detail the voice has. A muffled built-in mic scores low.
  - **clipping**: distorted samples. A heavy penalty.
- Another camera only takes over when it scores at least 4 dB better. Near-equal tracks keep the default (dedicated camera before phone).
- The choice is made **once per camera**, never per clip, so the sound doesn't change character halfway through a sentence.
- A clip is muted only where a better track with confirmed sync can be heard, or where the clip holds no sound itself. The clip is cut on the audio track, and the covered part stays there, muted. Clips without confirmed sync stay audible and mute nothing; the report tells you where you may hear double sound.
- What "can be heard" means is measured per quarter of a second, by loudness only:
  - where the better track holds nothing at all (a microphone that was off, a link that dropped out), any sound on the next track opens it, and the report gives the timecode;
  - where the better track holds no more than its own background noise, the next track opens for clear sound of about half a second or longer, such as a short answer. Background noise is measured where the microphone was on: digital silence at the start of a file doesn't count. Next to a track that also holds a voice, the sound has to be clear in two quarters of a second in a row. So a click inside one quarter stays muted, but a click that falls on the border between two counts in both, and opens the next track for a moment. If the better track holds nothing but background noise in the whole recording, one loud quarter of a second is enough: then a single click or pulse always opens the next track for a moment. A clip without any quiet part of its own (nothing but one answer, or a street that never stops) is compared with the better track directly: it opens when it is at least 12 dB louder, and either the clip lasts 3 seconds or less, or the better track is quiet for at least 3 seconds. At the start or end of a pause you may hear both microphones for up to about half a second;
  - soft noise that hardly changes for 3 seconds or more (hiss, room tone) is no proof of a voice. Steady sound of -35 dBFS or louder can be somebody who talks without a pause, so the next track only opens when it is at least 6 dB louder;
  - a track that couldn't be measured mutes nothing.
- The script doesn't know *who* speaks. If the better track has other sound at that moment (another voice, music, traffic), it counts as heard, even when somebody can only be understood on the other microphone. A dropout shorter than about half a second can be missed. Listen to the edit once before you publish it.
- Both channels of a camera or recorder stay, because they can be two microphones. One channel goes to both sides only when the other one holds nothing of its own in the whole recording: silence, even hiss that nowhere rises more than 2 dB above its own background, or a faint leak of the first channel. A leak has to be proven: at least 2 seconds of it, with the same waveform. Two sounds at the same moment are no proof, so one short answer keeps both, also a very soft one. A sound so soft that it lifts the noise by 2 dB or less, or stays below -80 dBFS, can't be told from empty noise by loudness, and goes with that channel. This also goes for a phone that stores two microphones as two mono tracks. The report names the clips.
- A separate audio recorder always goes first: you put it there on purpose. Only a broken recording (audible clipping, or hardly any voice) loses that place, and the report says so. Phones that suppress noise between words no longer win on that alone: above 45 dB the voice-to-background contrast stops counting. Two recordings that run at the same time both stay audible, because they are usually two speakers; the report names them.

The report lists the measurements and the reason for the choice under **AUDIO**.

**Frame rate.** The timeline uses the lowest frame rate in the footage. Phones that record a variable frame rate (e.g. 29.87 fps on average) are rounded to the nearest standard rate. Slow-motion clips (120/240 fps) count as 60 and never pull the timeline down.

## Known limitations

**Timeline scripts**

- **Clocks run apart in long takes.** Every clip gets one position. Two devices can drift apart by up to about half a second in 80 minutes. Where a clip was matched by sound itself, and overlaps the reference camera for at least 4 minutes, the script compares the sound near the start, the middle and the end, and tries other moments when it is silent there. The report names clips that end up more than one frame off, clips where only the start and end could be compared (also when those fit), and clips where it couldn't be measured at all. Shorter clips and clips placed by their camera's clock aren't checked. Nothing is cut or stretched.
- **The same sound twice can fool the sync.** Two takes to the same playback track sound alike. The script looks for a second place that fits and warns you, but the clip itself can still be in the wrong take: check the clips it names by eye. A clip that only fits the wrong take can go wrong without a warning, for example because the right one is too noisy, or shares less than 3 seconds of sound with the clip. A short overlap can be missed too (see *Sync* above).
- **Mixed frame rates judder.** Resolve plays a 30 fps clip on a 25 fps timeline by skipping frames. The report warns you. Record every camera at the same frame rate, or a multiple of it (25 + 50, or 30 + 60).
- **Sync needs shared sound.** A camera without audio, or one that recorded something else, falls back to its own clock. The report says, per day, how many clips aren't confirmed.
- **Audio files need shared sound.** A recorder file is found by matching its sound to the cameras. A file without matching sound (music, a voice-over, another shoot) isn't placed; the report lists it. What a recorder heard while no camera was filming doesn't get onto the timeline either. Every part under the picture of one timeline frame or longer is placed; the report gives the timecode of a shorter bit that isn't. An overlap with the picture of at most 1 millisecond counts as a rounding difference and is not reported. Tested with a Røde Wireless PRO; other recorders should work the same way.
- **Short phone clips with voice processing.** Phones that clean up your voice (noise suppression, voice isolation) change the sound so much that a short clip from a phone without other clips can't be confirmed by sound. It then keeps the phone's own clock, and the report says so. Film with the phone for longer stretches, or record more than one clip with it.
- **Very short clips** (under about 4 seconds) can't be matched by sound. When their camera has no other matched clips, they follow that camera's own clock, which may be minutes off. The report counts them per day.
- **Wrong camera clocks.** Clocks off by more than `CLOCK_TOLERANCE_HOURS` aren't matched.
- **Reels crops landscape clips in the centre.** A 16:9 shot keeps only the middle ~32% of its width. Someone standing on the left or right third is (partly) cut off. Reposition those clips by hand. Sharp 9:16 crops also need 4K footage: 1080p landscape footage gets upscaled almost 1.8× and looks softer.
- **Log footage from unknown cameras** is treated as Rec.709 until you add the camera to `CAMERA_PROFILES`.
- **The audio check measures technique, not taste.** It catches noise, echo, distortion and muffled sound. It can't hear clothing rustle on a lavalier, a speaker turning away from the mic, or which sound you simply like better. Use `PREFERRED_AUDIO_CAMERA` to overrule it.
- **Spatial or multichannel audio**: only the main stereo pair is used, or the first two tracks if the camera stores one track per channel.
- **Very long clips**: the wide sound comparison uses the first 30 minutes of each file.

**Multicam timelines**

- **Needs DaVinci Resolve 21.1 or later** (the first version that lets scripts make multicam clips).
- **Parts without the first camera aren't multicam.** A script can't choose a multicam clip's angle, so where angle 1 has no picture, the clip that does sits on the timeline directly. With three or more cameras you can't switch between the others there; the report says how many parts this is. They are already in their camera's colour group, so a group grade reaches them; a grade on that camera inside the multicam does not.
- **Switching angles doesn't switch the sound.** That's on purpose: the best sound stays. Switch the audio tracks yourself if you want a different microphone.
- **A shoot can be at most 20 hours long**, because Resolve timecode stops at 24 hours. Longer shoots are split into more multicams, between two recordings. One single recording is never split.
- **Clips of one camera that overlap** (two recordings running at the same time on one camera) share one angle; check those by hand.

## Adapting it

The scripts are plain Python. To fit them to your own setup (another camera, resolution or track), give the script to an AI assistant such as Claude or ChatGPT, describe the change, and test the result on a copy of your footage first.

## Tested with

| Cameras | Situation | Resolve | System | Result |
|---|---|---|---|---|
| Sony A7 IV (S-Log3 + XML) and iPhone 16 Pro (Blackmagic Camera app, HLG) | Two shoots: 155 clips over a day, and 1.5 hours with long Sony takes; phone clock about 51 minutes off | Studio 21.1.1 | macOS | Synced within one frame; Multicam: one multicam per shoot |
| Sony A7 IV (Rec Run timecode) and iPhone 16 Pro (Blackmagic Camera app) | 129 clips over about ten days, a lot of sanding and sawing noise; phone clock about 50 minutes off | Studio 21.2; the fix measured on the source audio, outside Resolve | macOS | Every clearly matching camera pair within one frame (1.0.1) |
| Sony A7 IV (Rec Run timecode) and iPhone 16 Pro (Blackmagic Camera app) | 257 clips over 2 days with heavy sanding/sawing noise (2 multicams), plus 2-camera + separate WAV recorder test | Studio 21.2.2 | macOS | 257/257 multicam clips verified via FCPXML; 163/163 sync matches identical to 1.0.2; automatic audio muting active on both days; silent Sony microphone stretches rescued (1.0.3) |
| Generated test clips | Other brands' metadata (Canon, Panasonic, Fujifilm, Nikon, GoPro, DJI, Samsung, Pixel), 23.976–60 fps, 29.97 drop-frame, clocks off by seconds to hours, single takes, no sound, odd file names | Studio 21.1.1 / 21.2.2 (multicam) and automated tests | macOS | See [QUALITY.md](QUALITY.md) |

**Used it with other gear?** Open an [issue](https://github.com/cuttingclockwork/davinci-auto-setup/issues) with your cameras and the `.txt` report that ends in **(to share)**, whether it worked or not. Read [what is in it](#help-and-feedback) first.

## How this was built and tested

I'm a video creator, not a programmer: Claude (Anthropic's AI assistant) wrote this code, and I test it on my own footage. To make up for that, every release goes through the same checks:

- **Real-world test** in DaVinci Resolve Studio 21.1 on macOS, with iPhone and Sony footage (see *Tested with*).
- **Automated tests** (`tests/`) for the parts that don't need Resolve, and complete runs against a stand-in for Resolve. The tests cover frame rate choice, orientation, folder scanning, Sony metadata, sound sync, audio muting, stereo channel detection, drift checks, multicam verification and shareable reports. The sync tests generate clips with wrong clocks, other frame rates and odd file names, and check that the script places them within one frame, and that it does *not* force a camera into sync when it heard something else.
- **Code and safety review**, plus automatic code checks. The script never changes, moves or deletes your footage, runs FFmpeg without a shell, makes no internet connections, and only cleans up its own sound-analysis cache.

Details are in [QUALITY.md](QUALITY.md). Still, it's free software provided as is, without warranty (see the license). **Back up your project before your first run**, and check the report the script writes.

## Help and feedback

Found a bug or tested it with a camera or system not listed here? Open an [issue](https://github.com/cuttingclockwork/davinci-auto-setup/issues) and attach the `.txt` report that ends in **(to share)**. An issue is public. In that copy the script leaves out the original file names, folder names, project library, camera serial numbers and system errors it knows of; cameras and clips have a code. It does contain camera models as your files store them ([what is filtered](#use), and what isn't), recording times and measurements. Read it before you post it. Don't attach the full report or the `.json` file: those contain the full folder paths and file names on your computer.

For an email about new versions, click **Watch → Custom → Releases** at the top of this page.

Want this set up for your own team? Business enquiries: cuttingclockwork@gmail.com

## License

Free to use, also for paid client work, and free to change for your own use. Not for resale or redistribution: to share it, link to this page. See [LICENSE](LICENSE). Made by [Cutting Clockwork](https://www.youtube.com/@cuttingclockwork).
