# Changelog

## 1.0.3 — 2027-01-02

Fixes after a full code review and live DaVinci Resolve Studio 21.2.2 testing on real multi-camera shoots. The main rules: a clip in doubt stays at its best sound match and gets a warning, sound is only muted when the measurements give a reason to, and what couldn't be measured is in the report.

**Repo cleanup**

- **`Export for AI Review.py` removed from this repo.** It is an unrelated utility for AI review exports; this repository now focuses strictly on the four timeline and multicam setup scripts.

**Your existing work**

- **An untitled project with footage or bins in it is never left behind.** The timeline scripts only looked for a timeline and clips in the main bin. Now they stop and ask you to save the project first, also when Resolve doesn't give a clear answer.
- **Switching projects during the analysis is safe.** The script checks the open library and project again right before it saves or creates anything, and stops if they changed.
- **New setting `PROJECT_LIBRARY` in the four timeline scripts.** Fill in the name of a project library (*Project Manager › Project Libraries*) and the script stops when another library is open: right at the start, before it asks for the footage folder, and again before it saves or creates anything. Empty (the default) works as before.

**Sync**

- **The same music in two takes** could put a camera or a recorder in the wrong take without a word. The script now checks the strongest competing clock clusters from the wide loudness search with bounded 1 kHz waveform checks. When a competing position at least 3 seconds away confirms, affected clips stay at their best sound match, get named in the report with the distance to the other place, and mute nothing. On a well-proven shoot day (at least 10 other waveform-confirmed clips across at least 3 reference clips), scattered single-clip competing peaks are skipped up front and only multi-clip competing clusters are checked; the whole day goes in doubt only when at least two clips confirm the same competing clock (within 2 seconds), fewer than 10 clean clips remain, or rivals exceed `max(3, clean // 5)`. Reference clip alignment is bounded to 1.2 s per linked step (2.4 s between unlinked clips), and clocks/recorders are re-checked after reference shifts.
- **Files whose sound doesn't start together with their picture** were placed that much too late or too early. The difference is now included, also when it is only a few milliseconds; the report names a file from half a timeline frame on.
- **Clocks that run apart in long takes** are now measured for clips that were matched by sound and overlap the reference camera for at least 4 minutes. The report gives clip name, size and timecode, and names the clips where it could not be measured, or at the start and end only. Clips are not cut or stretched.
- **Two cameras of the same model** without a serial number are kept apart when their folders are named like cameras, when they recorded at the same time, or when they recorded the same sound. If the script can't tell, they stay one camera, and the report names the folders and clips. Unknown cameras are now grouped by the folder you made, not by `CLIP` or `DCIM`.
- **One unreadable video clip** no longer takes away a separate recorder that another clip already matched. The report names the clip.
- **One phone with two recording apps:** when every clip follows the clock of its own app, the report no longer warns about a clock that nobody uses. A warning about the clock of one app gives the name of that app.
- **Cameras without any sound** are now named in the report: their sync comes from their clocks only.

**Sound**

- **Sound is only muted where the clip is silent itself, or where a better track has sound.** A better track that was silent, or a camera that paused for less than half a second, could leave a hole. Judged per quarter of a second by loudness; a track with only background noise (also after digital silence) doesn't mute a short answer on another track.
- **Two microphones on the left and right channel both stay.** One channel is copied to both sides only when the other holds nothing of its own in the whole recording (silence, even hiss within 2 dB of background, or proven waveform leak for at least 2 seconds). Phone dual-mono tracks are checked the same way.
- **Cuts in sound** no longer lose or duplicate a frame when the file's own frame rate differs from the timeline (e.g. 24 fps WAV on 25 fps). Every recorder overlap of at least one timeline frame is placed and checked against the requested range afterwards.
- **Clips without a confirmed sync stay audible,** and the report gives the clip and timecode where you may hear double sound.

**Files and report**

- **A proxy with another extension** (`take.MP4` with `Proxy/take.mov`) is recognised by name, duration and recording time (when both files store one) and skipped, or used as fallback if the original can't be read or imported.
- **Two recordings that only start the same** (e.g. a minute of silence) are no longer mistaken for duplicates (`filecmp` full comparison after 1 MiB prefilter).
- **What Resolve placed is checked:** clip identity, start, length, enabled state and source file — including inside every multicam via FCPXML (recognising Resolve 21.2.2's `Angle ` prefix).
- **A last camera that runs on for less than one timeline frame** no longer stops a multicam script.
- **Short pauses without picture** (up to half a second) are listed with their timecode.
- **A second report to share:** next to the full report there is now a `(to share)` copy with coded camera/clip names and stripped original file names, paths, library names, serial numbers and system errors.
- **PLEASE CHECK** no longer says "Nothing." when files were skipped.
- The four timeline scripts work again on Python 3.9.
- **README:** promises that were too strong are corrected (sync, audible sound, drift, black stretches, proxies, privacy of the report).

**Tested:** automated tests on Python 3.9 and 3.15 for macOS + live DaVinci Resolve Studio 21.2.2 benchmark on real multi-camera shoots (side-by-side against 1.0.2). Not yet tested on Windows.

## 1.0.2 — 2026-11-29

Two small setup fixes, found while answering a viewer's question about FFmpeg on Windows.

- **ffmpeg and ffprobe in the all-users script folder are now found on Windows.** The four timeline scripts looked in `%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility`, but Resolve's own scripting documentation gives `%PROGRAMDATA%\Blackmagic Design\DaVinci Resolve\Fusion\Scripts` (no `Support`) for all users. The per-user folder in `%APPDATA%` (with `Support`) was already right.
- **README, Installation:** what to do when the `Utility` folder doesn't exist yet (macOS and Windows): open the `Fusion` folder and create `Scripts` with `Utility` inside it.

**Tested:** 150 automated tests (new: the Windows script folders, also when `APPDATA` or `ProgramData` is missing). Windows itself is still not tested live.

## 1.0.1 — 2026-11-18, replaced on 2026-11-19

Sync fixes in the four timeline scripts, found on a real shoot over several days (Sony A7 IV with Rec Run timecode, iPhone 16 Pro with the Blackmagic Camera app, 129 clips, a lot of sanding and sawing noise). The first 1.0.1 of 18 November changed only the documentation; this release replaces it.

- **A whole day could end up minutes out of sync.** Repeated noise made two clips match the reference camera at the same wrong moment, and that wrong clock correction was then used for every clip of that day (200 seconds off). Each candidate correction is now tested on all clips of that day, and the one most clips agree on wins. When two corrections fit almost equally well, the waveform or the correction of another day decides, and the report says so.
- **Clips of the reference camera could sit up to a second apart from each other.** A Sony with Rec Run timecode stores its recording time in whole seconds. When a clip of another camera (or a recorder) runs over two of its clips, those clips are now lined up with each other by sound, to the frame. On the test shoot one Sony clip moved 0.51 seconds (13 frames).
- **More days get synced.** A day that the wide search couldn't settle is tested again at the clock that other days of the same camera proved; it still needs the same proof.
- **A shoot past midnight** stays one day for the sync (local time), instead of being split at midnight UTC.
- **An empty camera clock** (a date in 1970) no longer counts as a recording time, and odd dates can no longer stop the script on Windows.
- **Shorter report:** clips without a sound match are counted per day instead of listed one by one; clips from days without the reference camera get one line. A proxy file that stands in for a missing original is now named in the report.
- **Requirements now say DaVinci Resolve Studio 21.1 or newer.** From Resolve 21.1 on, Blackmagic runs Python scripts in Studio only. In the free edition the scripts don't appear under Workspace › Scripts and the Console has no Py3 tab (checked on the free edition for Windows). 1.0.0 still listed the free version as "supported in the code, not tested yet".

**Tested:** the multi-day shoot above (24 July unchanged and within a frame; 28 July from 200 s off to within a frame; 1 August now synced; every clearly matching camera pair checked independently: all within one frame); Cutting Clockwork's own test shoot (Sony A7 IV, Nikon Z fc, Røde Wireless PRO): no clip moved; a real shoot of 257 clips (Sony A7 IV + iPhone 16 Pro): no clip moved. 149 automated tests; code review by Antigravity, all points handled (see QUALITY.md).

## 1.0.0 — 2026-11-13

First public release.

**Five scripts for DaVinci Resolve** (Workspace › Scripts):

- **YouTube Timeline** and **Reels Timeline**: one folder of footage becomes a synced, colour-managed timeline, 16:9 or 9:16. Reels takes portrait clips plus landscape clips cropped to fill 9:16.
- **YouTube Multicam Timeline** and **Reels Multicam Timeline** (Resolve 21.1+): the same, but the cameras become a multicam clip per shoot, so you edit by switching angles. Angle 1 is the camera with the best sound. Recordings more than `SHOOT_GAP_HOURS` apart get their own multicam.
- **Export for AI Review**: exports the open timeline as an MP4 with sound for feedback from Gemini, ChatGPT or Claude, then puts the Deliver page back and checks it. Whole timeline or In/Out range (`RANGE`); never overwrites a file and never changes your file name setting.

**Sync**

- Works with any camera brand. Syncs cameras by sound, also when their clocks are hours off (`CLOCK_TOLERANCE_HOURS`).
- A camera with a single recording syncs too, from one sound match, but only when the 1 kHz waveform confirms it. On 155 real clips this check confirmed 55 of 55 true matches and none of 90 chance matches. The report asks you to check such a sync once by eye.
- **Separate audio recorders:** WAV, AIFF, FLAC, M4A and MP3 files in the folder are found by their sound, also without any recording time, and placed on their own audio track under the picture. Files that match nothing stay out and are listed in the report; the same file copied twice is used once.

**Sound**

- Measures the sound of every camera and keeps the cleanest one audible; you hear one microphone at a time. A camera's clip is cut on the audio track: it sounds only where a better camera didn't record and stays muted (but on the track) where one did. On 155 real clips: 0 seconds of double sound.
- A recorder is always heard first, unless its recording is broken (audible clipping or hardly any voice; then it goes to the back). Two recorders both stay audible. A noise-suppressed phone can't push the recorder aside. `PREFERRED_AUDIO_CAMERA` overrules the choice.
- **Sound trims along with the picture.** On the YouTube and Reels timelines each piece of recorder audio is linked to the camera clip you see above it, next to that camera's own sound. On the multicam timelines all audio is linked to the picture above it. Sound that runs under two picture items is cut at that edge first; what you hear doesn't change.

**Picture and colour**

- Colour profile per camera from metadata (Sony XML, iPhone HLG/Apple Log, BRAW and many cinema cameras) or the `CAMERA_PROFILES` setting. Regular Rec.709 clips keep their look (`useInverseDRT` on).
- `MAIN_CAMERA` chooses the picture on the top video track; without it, the camera that recorded the most goes on top. Phones sit below the other cameras.
- Multicam timelines skip pauses and never show a black angle. Each camera gets a clip colour and a colour group, so one group grade covers every piece of that camera.
- Warns about mixed frame rates and centre-cropped landscape clips.

**Setup**

- No separate Python on Resolve 21.1+: the scripts run on Resolve's own Python. FFmpeg is needed; the scripts find it in Homebrew's folders, in Resolve's scripts folder (next to the scripts) or in `~/bin`. Without working FFmpeg the script stops before you choose a folder and opens a report with the fix.
- macOS and Windows.

**Tested**

- DaVinci Resolve Studio 21.1.1 and 21.2 on macOS: generated clips of three cameras with clocks 37 s and 20 s off (all angles frame-accurate); 25 fps, 29.97 non-drop and drop-frame cameras; real shoots of 19 clips (Sony A7 IV + iPhone 16 Pro) and 149 clips; Cutting Clockwork's own test shoot (Sony A7 IV, Nikon Z fc and a Røde Wireless PRO recorder). Export for AI Review on MP4/H.265 and ProRes 422 HQ presets, an In/Out range and a fixed Deliver size.
- 140 automated tests. Code reviewed by Antigravity in several rounds, all findings handled (see QUALITY.md).
- Not yet tested: Windows and the free version of Resolve.
