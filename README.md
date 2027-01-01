# grainlab

AV1 / HEVC re-encodes that keep the look of the original film grain, at roughly half the size.

grainlab measures the grain in your source — how strong it is in dark, mid-tone and bright areas and how
big the grain particles are — then brute-forces a grain filter and an encoder quality (CQ) so the encode
matches the original after NVENC has done its compression. Everything is measured, not guessed, and every
attempt is logged to a spreadsheet.

## Downl## Download

From the [Releases](../../releases) page:

- `grainlab.exe` - the app (window with live preview)
- `grainlab-cli.exe` - the same engine from the command line

You also need **FFmpeg** in your PATH (`winget install Gyan.FFmpeg`).

## Encoders

| Encoder | Speed | Notes |
|---|---|---|
| AV1 - NVIDIA (NVENC) | fast | RTX 40-series or newer. Recommended. |
| AV1 - Software (SVT-AV1) | slow | Smallest files; keeps every CPU core at 100%. |
| HEVC - NVIDIA (NVENC) | fast | For players without AV1. Larger files. |
| HEVC - Software (x265) | slowest | |

Encoders that don't work on your PC are greyed out.

## The app

1. **Source** - drop a show folder or a movie file on the window. It shows how many files will be encoded,
   which are skipped (already AV1, or already small web rips) and which are already done.
2. **Encoder** - see above.
3. **Quality slider**
   - *Left - closest to the original:* starts at a lower quality number and stops as soon as any detail loss shows.
   - *Middle - visually equal (recommended):* the smallest file where the detail lost stays hidden under the grain.
   - *Right - smallest files:* accepts some loss of fine detail you might see if you pause and zoom in.
   - *Custom settings:* a fixed quality number, grain matching on/off, grain strength, sharpening, AQ, SVT preset,
     quick or thorough tuning.
4. **Start.** The live view shows the frame being worked on plus a 100% zoom of the original next to the grain-matched
   version, with a plain-English description of each step, progress, speed and time left.
   *Stop after this file* or *Stop now* (the unfinished file is removed). Run again to carry on.

What it does:

1. **Sample** 30-second clips from across the show.
2. **Tune** grain strength (dark / mid / bright), grain size and the quality number against the originals
   (the long part, once per show - saved as a profile per encoder and slider position).
3. **Encode** every file into a `reencode` folder next to it, with safety checks: clean decode, same running time,
   same audio/subtitle/chapter tracks, bit-identical audio. **Originals are never modified or deleted.**

Results go to a `grainlab` folder inside the show folder: `grainlab_results.xlsx` (every tuning attempt),
`grainlab_cq_search.xlsx`, `grainlab_originals.xlsx`, `encode_log.xlsx` and the saved profiles.

nd line

```
grainlab-cli auto "H:\Media\Utopia" [--encoder nvenc|svt|hevc_nvenc|x265] [--quality 0-100]
                  [--fixed-q 24] [--no-grain] [--english-subs] [--retune] [--shutdown]
grainlab-cli tune  "folder of ... ORIGINAL ....mkv clips" --grid quick --auto-cq
grainlab-cli encode in.mkv out.mkv --params profile.json
grainlab-cli filter --params profile.json --width 1920 --height 1080
```

Works with 1080p and 4K, 8- and 10-bit, SDR and HDR10 sources.
