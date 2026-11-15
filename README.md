# Umbrella Family

An experimental fork of [Umbrella for Kodi](https://github.com/umbrellaplug/umbrellaplug.github.io)
with optional scene skipping and subtitle-based word silencing. This project is
independent of the official Umbrella maintainers. Original copyright and license
notices are retained in the add-on source directories.

**Development status:** Family Filters is a beta and has not yet been validated
on a real Kodi/Fire TV device. Automated tests cover parsing and playback logic;
they do not establish child-safe playback or complete filter coverage.

**Installation status:** There is no published Umbrella Family release or Kodi update
repository yet. The ZIPs and repository installers inherited from upstream do
not contain the Family Filters changes. Build from the source directories below
for testing. The development add-on still uses `plugin.video.umbrella`, so a
manual installation replaces existing Umbrella code; back up first and disable
its automatic updates. A distinct add-on identity is planned before a public
binary release.

Source directories: `matrix/plugin.video.umbrella` (Kodi 19),
`nexus/plugin.video.umbrella` (Kodi 20), `omega/plugin.video.umbrella` (Kodi 21),
and `piers/plugin.video.umbrella` (Kodi 22). For example, to package Kodi 21 from
this repository's root:

```sh
cd omega
zip -r /tmp/umbrella-family-kodi21-beta.zip plugin.video.umbrella \
  -x '*/__pycache__/*' '*.pyc' '*/.DS_Store'
```

Install that ZIP using Kodi's **Add-ons → Install from zip file** after enabling
**Settings → System → Add-ons → Unknown sources**. Test with an adult present
before using filtering with children.

## Fork development: Family Filters beta

This checkout adds opt-in scene filtering and subtitle-based word silencing. The
feature is disabled by default. This is a development beta, not a guarantee that
all inappropriate content will be removed. Kodi startup, seeking and audio
passthrough need testing on the actual device before use with children.

### Using the feature

1. Open **Settings → Playback → Family Filters (beta)** and enable it.
2. Set category thresholds and, optionally, your comma-separated list of words
   and phrases to silence. Match inflections explicitly (for example, add both
   a word and its plural). Matches ignore case and use whole-word boundaries.
3. Start a movie through its normal title/source selection. Choose one source:
   - **CleanStream**: online lookup by IMDb movie ID, with a 24-hour local cache.
   - **Import**: choose a local/network `.edl`, MovieContentFilter `.mcf`, or
     VideoSkip `.skp` file obtained for your release.
   - **SRT silencing**: choose matching subtitle/closed-caption text exported to
     an `.srt` file. Every cue containing a selected word is silenced in full.
4. For combined scene filtering and word silencing, enable **Also silence words
   from an SRT subtitle file**. You will be prompted for an SRT after selecting
   scene filters. Scene and subtitle timing adjustments are independent.
5. Review the selected stream filename, source, edition information and final
   skip/mute intervals before confirming playback. Positive offsets move filters
   later; negative offsets move them earlier. Padding extends both ends.

Audio-only scene filters can silence or skip according to the setting. Explicit
SRT word filters always silence, independent of category thresholds. During
silenced intervals, subtitles are hidden too; mute/subtitle state is restored on
exit. Subtitle filtering operates on whole cues, not individual word timings.
Missing captions, alternate audio languages, censored captions, spelling variants
and mismatched timing can all miss spoken words. Live/embedded CC extraction,
automatic subtitle downloading and audible replacement bleeps are not included.

### Supported sources and limits

- [CleanStream](https://github.com/ameen-roayan/stremio-cleanstream#api-endpoints)
  is the first online adapter. It sends the movie IMDb ID to the configured HTTPS
  server. A response is not proof of complete coverage or an edition match;
  unverified segment counts are shown. Network failures never silently start an
  unfiltered movie. Expired cache entries are not used as an offline fallback.
- [VideoSkip Exchange](https://videoskip.org/exchange) files are imported after
  download; direct exchange browsing/download is deferred. The importer reads
  cue ranges and the file's local offset. Screenshots and automatic sync are not
  implemented. Video-only, blur and fast-forward edits become full skips;
  author-disabled `//` cues remain disabled. VideoSkip's combined sex/nudity
  labels currently map to Sexual content. Check the final ranges in review.
- [MovieContentFilter](https://github.com/delight-im/MovieContentFilter) 1.0.0 and
  1.1.0 imports support categories and channels. Video-only edits become skips.
  Recognized subcategories map to the matching setting; other categories remain
  Other/unclassified. Its online service is not connected.
- [Kodi/MPlayer EDL](https://kodi.wiki/view/Edit_decision_list) actions 0 and 3
  skip on every visit, action 1 mutes, and action 2 is a scene marker only. The
  file chooser accepts timestamps in seconds or timecodes. Convert frame-based
  EDLs to seconds first; the importer cannot infer the source frame rate.
- Commercial VidAngel/ClearPlay catalogs are not connected.

This beta supports normal HTTP(S) **movie** playback only. Episodes, raw cloud
playback, direct playlist playback and local/native-EDL playback are blocked
while the feature is enabled. Playback elsewhere in Kodi is outside its scope;
these settings are not a PIN-protected parental lock. Native local EDL cuts
change the player timeline, so they must not be combined with this controller.

Filter selection/review is repeated for each playback, including cached online
data; approval is not remembered across releases. An IMDb match or runtime
comparison cannot establish that edits line up. The controller stops playback
if a range exceeds the reported duration, the stream changes, or a seek fails
to leave its filtered range within two seconds. Streams without a usable duration
at startup may be rejected. Subtitle word lists are stored in add-on settings;
online responses are cached in the add-on profile's `family_filters.db`.

### Development and validation

Run `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v`.
Tests exercise parsers, providers, playback state, subtitle matching, Kodi
adapter behavior and parity across Matrix, Nexus, Omega and Piers. They use
synthetic timelines and mocked Kodi interfaces; they do not prove device-level
audio/video timing. The implementation polls the active playback session every
50 ms, with an additional seek check for resume targets.

Before a release, test on Kodi with a synthetic movie and known scene markers:
startup cuts, single-word captions, rewind/resume, pause/buffering, failed seeks,
stop/EOF, user mute state, subtitles and audio passthrough. Verify that provider
failure and cancelled review prevent playback. Check normal playback with the
feature disabled. Real-device testing and remaining source integrations are
outstanding. The source add-on still uses the upstream ID: assign a separate
fork ID/update repository before distribution to avoid replacing official
Umbrella. No existing release ZIPs or hosted repository indexes are updated by
these development changes.

## Upstream Umbrella documentation

The following original documentation describes official Umbrella. Its repository
URL installs the official add-on, not the Family Filters development code above.

Welcome to the umbrellaplug.github.io

Compatible with Kodi 19, 20, 21, and 22.

## Current Versions:
Umbrella - 6.8.01
Umbrella Repo - 2.2.6

## Installation Instructions:
From Kodi:
System > File Manager > Select Add Source

For "Enter the paths or browse for the media locations" select "None" and input:

**https://umbrellaplug.github.io**

Then Select Done. For "Enter a name for this media source" input "Umbrella" or whatever you would like to name the source.
Click Ok.

From the Kodi Homescreen select "Add-ons".
At the top on the left hand side select the box icon under "Add-ons" (Add-on Browser).

Install the Umbrella repository by clicking on Install from Zip File then "Umbrella" then repository.umbrella-x-x-x.zip and waiting for the repository installed icon to appear in the top right corner.

Select "Install From Repository" then Umbrella Repo then Video Add-ons then Umbrella. Click on Install and wait for the Add-on Enabled Notification.

## Setup Instructions

From the main menu, navigate to Tools > Settings > Trakt
Follow the onscreen instructions and authorize Trakt.

Next add any debrid services you use and follow the on-screen instructions.
Currently Supported Debrid Providers:
- All Debrid
- Real Debrid
- Premiumize
- TorBox
- OffCloud

Currently Supported Other Providers:
- Easynews
- Plex
- Google Drive

**The plugin will not work without at least 1 of these types of accounts**

## Issues
Please do not mention any other addons in issues.

## Logs
Information about what how to set up logging and what is needed can be found here:
https://github.com/umbrellaplug/umbrellaplug.github.io/discussions/649

## FAQ

**Q:** After setting up, I'm getting "No Sources Found"

**A:** Umbrella only searches your cloud from Providers you have entered. For additional sources, external providers can be installed. Umbrella does not offer support for any external providers.


**Q:** Do you take feature requests?

**A:** Some yes. Open an issue and use the feature request template.


[Setup Instructions](https://github.com/umbrellaplug/umbrellaplug.github.io/wiki#setup-instructions)
