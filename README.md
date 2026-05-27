# Universal P2P Torrent Streamer

A zero-buffering, fully seekable Python torrent streaming engine. It intercepts HTTP byte-range requests from media players (like MPV/VLC) and dynamically maps them to a BitTorrent swarm in real-time.

## Features
* **Smart P2P Windowing:** Only prioritizes the specific torrent pieces you are currently watching. If you skip ahead, it instantly drops old pieces and redirects bandwidth to the new timestamp.
* **Blu-Ray (.m2ts) Support via Virtual HLS:** Raw Blu-ray streams do not support seeking natively. This script automatically finds the associated `.clpi` (Clip Information) file in the torrent, parses the binary I-frame data, and generates an Apple HLS (`.m3u8`) playlist on the fly to enable flawless, Netflix-style seeking on 60GB raw disc rips.
* **Standard Media Support:** Natively streams and seeks `.ts`, `.mkv`, and `.mp4` files using proportional byte-math.
* **Fast-Resume Caching:** Dumps engine states to disk so repeating a movie bypasses the SHA-1 hash check.

## Prerequisites
* Python 3.x
* `libtorrent` 
* `mpv` (default) or `vlc`

On Arch Linux, you can install the dependencies via:
`sudo pacman -S python-libtorrent mpv`

## Usage
Run the script and provide a Magnet Link, Info Hash, or path to a local `.torrent` file.

```bash
# Basic usage (defaults to MPV)
python torrent_streamer.py "magnet:?xt=urn:btih:..."

# Use VLC instead and change the HTTP proxy port
python torrent_streamer.py --vlc -p 8080 "magnet:?xt=urn:btih:..."
