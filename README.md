# grainlab

AV1 re-encodes (NVIDIA NVENC) that keep the look of the original film grain, at roughly half the size.

grainlab measures the grain in your source — how strong it is in dark, mid-tone and bright areas and how
big the grain particles are — then brute-forces a grain filter and an encoder quality (CQ) so the encode
matches the original after NVENC has done its compression. Everything is measured, not guessed, and every
attempt is logged to a spreadsheet.

## Download

Get `grainlab.exe` from the [Releases](../../releases) page (or the latest build under **Actions → Build Windows exe → Artifacts**).

You also need **FFmpeg** in your PATH (`winget install Gyan.FFmpeg`) and an NVIDIA GPU with AV1 NVENC (RTX 40-series or newer).

## Use

Double-click `grainlab.exe` and drag a show folder or a movie file into the window — or drag the folder straight onto the exe.
It will:

1. **Check** which files are worth re-encoding (already-AV1 files and small web rips are skipped).
2. **Sample** 30-second clips from across the show.
3. **Tune** grain strength, grain size and CQ against the originals (the long part — a few hours, once per show).
4. **Save a profile** for the show, so later runs skip straight to encoding.
5. **Encode** every file into a `reencode` folder next to it, with safety checks: clean decode, same running time,
   same audio/subtitle/chapter tracks, and bit-identical audio. Originals are never modified or deleted.

Before each file there is a 5-second countdown: **P** pause, **S** skip, **Q** quit. Stop any time and run it again — finished files are skipped.

Results are written to a `grainlab` folder inside the show folder:
`grainlab_results.xlsx` (every tuning attempt), `grainlab_cq_search.xlsx`, `grainlab_originals.xlsx`, `encode_log.xlsx`, `profile.json`.

## Command line

```
grainlab auto  "H:\Media\Utopia" [--english-subs] [--retune] [--shutdown]
grainlab tune  "folder of ... ORIGINAL ....mkv clips" --grid quick --auto-cq
grainlab encode in.mkv out.mkv --params profile.json
grainlab filter --params profile.json --width 1920 --height 1080
```

Works with 1080p and 4K, 8- and 10-bit, SDR and HDR10 sources.
