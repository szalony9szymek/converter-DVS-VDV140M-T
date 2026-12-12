# DVS-VDV140M-T `.media` Converter

Convert proprietary `.media` video recordings from the **DVS-VDV140M-T** camera into standard, playable QuickTime `.mov` files (or `.wav`, raw `.h265`, and `.mp4`) using pure Python.

## Features

- **Zero external dependencies** for `.mov`, `.wav`, and `.h265` (Python 3.7+ standard library only)
- **Cross-platform** (works on macOS, Windows, and Linux)
- **Lossless video remuxing** — preserves original H.265 (HEVC) frames, timestamps, A/V sync offset, and recording creation date
- **Built-in G.711 A-law audio decoding** — converts 8 kHz mono A-law audio directly to 16-bit linear PCM
- **Clip merging** — stitch sequential `.media` chunks (e.g., `0000.media`, `0011.media`) into one continuous video with `--merge`
- **Optional `.mp4` output** via `ffmpeg` (`--format mp4`)

## Requirements

- **Python 3.7+**
- *(Optional)* **FFmpeg** — only needed if you use `--format mp4`

## Usage

Place `convert_media.py` in the folder with your `.media` files (or pass file/folder paths as arguments):

```bash
# Convert all .media files in the current directory to .mov
python3 convert_media.py

# On Windows:
python convert_media.py
```

### Common Examples

```bash
# Convert specific files or a folder
python3 convert_media.py 0000.media 0011.media
python3 convert_media.py /path/to/recordings

# Write converted files to a separate output directory
python3 convert_media.py -o ./converted

# Merge sequential .media clips into a single continuous .mov
python3 convert_media.py --merge --merge-name combined

# Extract standalone audio (.wav) or raw HEVC bitstream (.h265)
python3 convert_media.py -f wav
python3 convert_media.py -f h265

# Export .mov, .wav, and .h265 together
python3 convert_media.py -f all

# Export .mp4 (requires ffmpeg on PATH)
python3 convert_media.py -f mp4
```

### CLI Options

| Flag | Description | Default |
| --- | --- | --- |
| `inputs` | Input `.media` file(s) or directory | All `*.media` in current directory |
| `-f`, `--format` | Output format: `mov`, `mp4`, `wav`, `h265`, `all` | `mov` |
| `-o`, `--output-dir` | Directory for output files | Same directory as input |
| `--merge` | Combine all input files chronologically into one file | Off |
| `--merge-name` | Output base filename when using `--merge` | `merged` |

## Playback Notes

- **macOS:** `.mov` files play natively in QuickTime Player and Finder Quick Look.
- **Windows / Linux:** Use **VLC**, **mpv**, or **MPC-HC**. (Built-in Windows Media Player/Photos may require the Microsoft *HEVC Video Extensions* codec or `--format mp4` via `ffmpeg`.)

## `.media` Format Details

Each `.media` file is a sequence of packets prefixed by a 24-byte little-endian header (`<IIQQ`):

| Offset | Size | Type | Description |
| --- | --- | --- | --- |
| `0x00` | 4 | `uint32` | Packet type (`1` = HEVC IDR keyframe, `0` = HEVC inter-frame, `3` = G.711 A-law audio) |
| `0x04` | 4 | `uint32` | Payload size in bytes |
| `0x08` | 8 | `uint64` | Wall-clock UTC timestamp (milliseconds since Unix epoch) |
| `0x10` | 8 | `uint64` | Presentation timestamp (`pts`, microseconds) |

- **Video:** Annex B H.265 / HEVC (`2304×1296`, ~15 fps)
- **Audio:** G.711 A-law, 8000 Hz, mono (typically 320 bytes / 40 ms per packet)
