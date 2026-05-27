import libtorrent as lt
import time
import sys
import os
import subprocess
import threading
import re
import argparse
import struct
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

# --- CONFIGURATION ---
SAVE_DIR = os.path.expanduser("/mnt/LinuxData1/Tordown")
PLAYER_PATH = "/usr/bin/mpv" 
PORT = 9999  
# ---------------------

# --- GLOBAL ENGINE SETUP ---
settings = lt.default_settings()
settings['alert_mask'] = (lt.alert.category_t.status_notification | 
                          lt.alert.category_t.dht_notification | 
                          lt.alert.category_t.storage_notification)
settings['dht_bootstrap_nodes'] = "router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881"
settings['enable_upnp'] = True
settings['enable_natpmp'] = True
settings['enable_lsd'] = True
settings['enable_incoming_utp'] = True
settings['enable_outgoing_utp'] = True
settings['connections_limit'] = 200      
settings['connection_speed'] = 20        

SES = lt.session(settings)
# ---------------------------------------------

TORRENT_HANDLE = None
TORRENT_INFO = None
TARGET_FILE_PATH = ""
FILE_SIZE = 0
FILE_OFFSET = 0
FIRST_PIECE = 0
LAST_PIECE = 0
SERVER_STARTED = False 
PLAYER_PROCESS = None 

# New Global States for HLS and Smart Seeking
HLS_PLAYLIST = None
CURRENT_START_PIECE = 0
CURRENT_END_PIECE = 0

def save_fast_resume():
    if TORRENT_HANDLE and TORRENT_HANDLE.is_valid() and TORRENT_HANDLE.status().has_metadata:
        print("\n[*] Saving Fast-Resume data...")
        TORRENT_HANDLE.save_resume_data()
        timeout = time.time() + 3
        while time.time() < timeout:
            alert = SES.wait_for_alert(100)
            if alert:
                for a in SES.pop_alerts():
                    if type(a).__name__ == 'save_resume_data_alert':
                        try:
                            resume_path = os.path.join(SAVE_DIR, f"{TORRENT_INFO.info_hash()}.fastresume")
                            with open(resume_path, "wb") as f:
                                f.write(lt.bencode(lt.write_resume_data(a.params)))
                        except: pass
                        return
                    elif type(a).__name__ == 'save_resume_data_failed_alert':
                        return

# --- CLPI PARSER & HLS GENERATOR ---
def parse_clpi_file(file_path):
    """Extracts the EP_map from a .clpi file to get frame-accurate byte offsets."""
    try:
        with open(file_path, 'rb') as f:
            header = f.read(32)
            cpi_start_address = struct.unpack_from('>I', header, 16)[0]
            if cpi_start_address == 0: return []
            
            f.seek(cpi_start_address)
            struct.unpack('>I', f.read(4))[0] 
            if (struct.unpack('>H', f.read(2))[0] & 0x0F) != 1: return []
            
            ep_map_start_pos = f.tell()
            num_stream_pids = struct.unpack('>H', f.read(2))[0] & 0xFF 
            
            for _ in range(num_stream_pids):
                struct.unpack('>H', f.read(2))[0] 
                packed_counts = int.from_bytes(f.read(6), byteorder='big')
                num_coarse = (packed_counts >> 18) & 0xFFFF
                num_fine = packed_counts & 0x3FFFF
                start_addr = struct.unpack('>I', f.read(4))[0]
                
                f.seek(ep_map_start_pos + start_addr)
                ep_fine_table_start_addr = struct.unpack('>I', f.read(4))[0]
                
                coarse_table = []
                fine_table = []
                
                for _ in range(num_coarse):
                    val = struct.unpack('>Q', f.read(8))[0]
                    coarse_table.append({
                        'ref_to_EP_fine_id': (val >> 46) & 0x3FFFF,
                        'PTS_EP_coarse': (val >> 32) & 0x3FFF,
                        'SPN_EP_coarse': val & 0xFFFFFFFF
                    })
                
                f.seek(ep_map_start_pos + start_addr + ep_fine_table_start_addr)
                for _ in range(num_fine):
                    val = struct.unpack('>I', f.read(4))[0]
                    fine_table.append({
                        'PTS_EP_fine': (val >> 17) & 0x7FF,
                        'SPN_EP_fine': val & 0x1FFFF
                    })
                
                master_index = []
                coarse_idx = 0
                for fine_idx, fine in enumerate(fine_table):
                    while coarse_idx < len(coarse_table) - 1 and coarse_table[coarse_idx + 1]['ref_to_EP_fine_id'] <= fine_idx:
                        coarse_idx += 1
                    
                    c = coarse_table[coarse_idx]
                    exact_spn = (c['SPN_EP_coarse'] & 0xFFFE0000) + fine['SPN_EP_fine']
                    exact_pts = ((c['PTS_EP_coarse'] & ~1) << 19) + (fine['PTS_EP_fine'] << 9)
                    master_index.append({'pts': exact_pts, 'byte_offset': exact_spn * 192})
                
                return master_index 
    except Exception as e:
        print(f"[-] CLPI Parse Error: {e}")
        return []

def generate_hls(master_index, total_m2ts_size, output_path):
    """Converts the parsed EP_map into a virtual Apple HLS Playlist and saves it to disk."""
    global HLS_PLAYLIST
    print("\n[*] Compiling virtual HLS Playlist from map...")
    
    max_duration = 0
    segments = []
    
    for i in range(len(master_index)):
        pts = master_index[i]['pts']
        offset = master_index[i]['byte_offset']
        
        if i + 1 < len(master_index):
            next_pts = master_index[i+1]['pts']
            next_offset = master_index[i+1]['byte_offset']
        else:
            next_pts = pts + 90000 
            next_offset = total_m2ts_size
            
        duration_sec = (next_pts - pts) / 90000.0
        length = next_offset - offset
        
        if length > 0 and duration_sec > 0:
            if duration_sec > max_duration: max_duration = duration_sec
            segments.append(f"#EXTINF:{duration_sec:.5f},\n#EXT-X-BYTERANGE:{length}@{offset}\nhttp://localhost:{PORT}/stream")

    target_duration = int(max_duration) + 1
    
    playlist = [
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        ""
    ]
    playlist.extend(segments)
    playlist.append("#EXT-X-ENDLIST")
    
    HLS_PLAYLIST = "\n".join(playlist)
    
    # --- SAVE TO DISK ---
    try:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(HLS_PLAYLIST)
        print(f"[+] HLS Playlist mapped and saved to disk at:\n    {output_path}")
    except Exception as e:
        print(f"[-] Could not save playlist to disk: {e}")
        print(f"[+] HLS Playlist mapped in RAM! ({len(segments)} seekable chunks created.)")

# --- HTTP PROXY HANDLER ---
class StreamingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        global TORRENT_HANDLE, TORRENT_INFO, TARGET_FILE_PATH, FILE_SIZE, FILE_OFFSET
        global FIRST_PIECE, LAST_PIECE, CURRENT_START_PIECE, CURRENT_END_PIECE, HLS_PLAYLIST

        if self.path == '/playlist.m3u8' and HLS_PLAYLIST:
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
            self.send_header('Content-Length', str(len(HLS_PLAYLIST)))
            self.end_headers()
            self.wfile.write(HLS_PLAYLIST.encode('utf-8'))
            return

        if TORRENT_HANDLE is None or not TORRENT_HANDLE.is_valid() or self.path != '/stream':
            self.send_response(404)
            self.end_headers()
            return

        range_header = self.headers.get('Range')
        start_byte = 0
        end_byte = FILE_SIZE - 1

        if range_header:
            match = re.search(r'bytes=(\d+)-(\d*)', range_header)
            if match:
                start_byte = int(match.group(1))
                if match.group(2): end_byte = int(match.group(2))

        self.send_response(206 if range_header else 200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Range', f'bytes {start_byte}-{end_byte}/{FILE_SIZE}')
        self.send_header('Content-Length', str(end_byte - start_byte + 1))
        self.end_headers()

        while not os.path.exists(TARGET_FILE_PATH):
            time.sleep(0.5)

        chunk_size = 1024 * 1024  
        current_byte = start_byte
        piece_length = TORRENT_INFO.piece_length()
        
        start_piece = (FILE_OFFSET + start_byte) // piece_length
        end_piece = min(LAST_PIECE, (FILE_OFFSET + end_byte) // piece_length + 5) 

        try:
            if abs(start_piece - CURRENT_START_PIECE) > 5:
                print(f"\n[*] SEEK DETECTED: Jumping to Piece {start_piece}. Redirecting bandwidth...")
                for p in range(FIRST_PIECE, LAST_PIECE + 1):
                    if p < start_piece or p > end_piece:
                        TORRENT_HANDLE.piece_priority(p, 0)
                CURRENT_START_PIECE = start_piece
            
            CURRENT_END_PIECE = max(CURRENT_END_PIECE, end_piece)

            for p in range(start_piece, CURRENT_END_PIECE + 1):
                if not TORRENT_HANDLE.have_piece(p):
                    TORRENT_HANDLE.piece_priority(p, 7)
                    TORRENT_HANDLE.set_piece_deadline(p, (p - start_piece) * 200)

            with open(TARGET_FILE_PATH, 'rb') as f:
                while current_byte <= end_byte:
                    current_piece = (FILE_OFFSET + current_byte) // piece_length

                    while not TORRENT_HANDLE.have_piece(current_piece):
                        time.sleep(0.1)

                    f.seek(current_byte)
                    data = f.read(min(chunk_size, end_byte - current_byte + 1))
                    if not data: break
                    
                    try:
                        self.wfile.write(data)
                    except Exception:
                        return 

                    current_byte += len(data)
                    
                    new_start_piece = (FILE_OFFSET + current_byte) // piece_length
                    if new_start_piece > start_piece:
                        start_piece = new_start_piece
                        end_piece = min(LAST_PIECE, start_piece + 5)
                        CURRENT_END_PIECE = max(CURRENT_END_PIECE, end_piece)
                        
                        for p in range(start_piece, CURRENT_END_PIECE + 1):
                            if not TORRENT_HANDLE.have_piece(p):
                                TORRENT_HANDLE.piece_priority(p, 7)
                                TORRENT_HANDLE.set_piece_deadline(p, (p - start_piece) * 200)

        except RuntimeError:
            return 

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer): pass

def start_server():
    server = ThreadedHTTPServer(('localhost', PORT), StreamingHandler)
    server.serve_forever()

def selective_stream(torrent_source):
    global TORRENT_HANDLE, TORRENT_INFO, TARGET_FILE_PATH, FILE_SIZE, FILE_OFFSET
    global FIRST_PIECE, LAST_PIECE, CURRENT_START_PIECE, CURRENT_END_PIECE, SERVER_STARTED, PLAYER_PROCESS

    os.makedirs(SAVE_DIR, exist_ok=True)

    if os.path.isfile(torrent_source) and torrent_source.lower().endswith('.torrent'):
        info = lt.torrent_info(torrent_source)
    else:
        match = re.search(r'urn:btih:([a-zA-Z0-9]+)', torrent_source)
        info_hash_hex = match.group(1) if match else torrent_source
        torrent_file_path = os.path.join(SAVE_DIR, f"{info_hash_hex}.torrent")

        if os.path.exists(torrent_file_path):
            info = lt.torrent_info(torrent_file_path)
        else:
            print(f"\n[*] Bootstrapping DHT for hash: {info_hash_hex}...")
            params = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{info_hash_hex}")
            params.save_path = SAVE_DIR
            TORRENT_HANDLE = SES.add_torrent(params)
            
            while not TORRENT_HANDLE.status().has_metadata:
                print(f"\r[>] DHT Nodes: {SES.status().dht_nodes} | Searching for metadata...", end="")
                time.sleep(1)
                
            print("\n[+] Metadata received!")
            info = TORRENT_HANDLE.torrent_file() 
            creator = lt.create_torrent(info)
            with open(torrent_file_path, "wb") as f:
                f.write(lt.bencode(creator.generate()))

    if TORRENT_HANDLE and TORRENT_HANDLE.is_valid():
        save_fast_resume()
        try: SES.remove_torrent(TORRENT_HANDLE)
        except Exception: pass

    resume_file = os.path.join(SAVE_DIR, f"{info.info_hash()}.fastresume")
    if os.path.exists(resume_file):
        with open(resume_file, 'rb') as f:
            try: torrent_params = lt.read_resume_data(f.read())
            except Exception: torrent_params = lt.add_torrent_params()
    else:
        torrent_params = lt.add_torrent_params()

    torrent_params.ti = info
    torrent_params.save_path = SAVE_DIR
    TORRENT_HANDLE = SES.add_torrent(torrent_params)
    TORRENT_INFO = TORRENT_HANDLE.torrent_file() 

    file_storage = TORRENT_INFO.files()
    num_files = TORRENT_INFO.num_files()

    while True:
        try:
            print("\n" + "="*60)
            print("                 AVAILABLE FILES")
            print("="*60)
            for i in range(num_files):
                path = file_storage.file_path(i)
                size = file_storage.file_size(i)
                print(f" [{i}] {path} ({size / 1024**2:.2f} MB)")
            print("="*60)
            
            choice_str = input(f"\n[?] Enter file number (0-{num_files-1}), 'b' to change torrent, or 'q' to quit: ")
            
            if choice_str.lower() == 'q':
                save_fast_resume()
                sys.exit(0)
            elif choice_str.lower() == 'b':
                if PLAYER_PROCESS and PLAYER_PROCESS.poll() is None: PLAYER_PROCESS.terminate()
                if TORRENT_HANDLE and TORRENT_HANDLE.is_valid():
                    save_fast_resume()
                    SES.remove_torrent(TORRENT_HANDLE)
                TORRENT_HANDLE = None
                return 
                
            choice = int(choice_str)
            if not (0 <= choice < num_files): continue

            target_file_index = choice
            selected_path = file_storage.file_path(choice)
            FILE_SIZE = file_storage.file_size(choice)
            FILE_OFFSET = file_storage.file_offset(choice)
            TARGET_FILE_PATH = os.path.join(SAVE_DIR, selected_path.replace('/', os.sep))
            piece_length = TORRENT_INFO.piece_length()

            # --- 1. DYNAMIC CLPI MAP INJECTION & DISK CACHING ---
            global HLS_PLAYLIST
            HLS_PLAYLIST = None
            
            if selected_path.endswith('.m2ts'):
                # Generate a safe, unique filename based on the Torrent Name + M2TS File Name
                safe_torrent_name = "".join(c for c in TORRENT_INFO.name() if c.isalnum() or c in " ._-")
                playlist_filename = f"{safe_torrent_name}_{os.path.basename(selected_path).replace('.m2ts', '.m3u8')}"
                playlist_path = os.path.join(SAVE_DIR, playlist_filename)

                # Check if we already mapped this file previously
                if os.path.exists(playlist_path):
                    print(f"\n[*] Found cached HLS Playlist on disk: {playlist_filename}")
                    print("[*] Loading timeline mapping directly from disk, bypassing map download...")
                    with open(playlist_path, "r", encoding="utf-8") as f:
                        HLS_PLAYLIST = f.read()
                else:
                    clpi_path = selected_path.replace('STREAM', 'CLIPINF').replace('.m2ts', '.clpi')
                    clpi_index = next((i for i in range(num_files) if file_storage.file_path(i) == clpi_path), -1)
                    
                    if clpi_index != -1:
                        print(f"\n[*] Found associated Index Map: {clpi_path}")
                        print("[*] Prioritizing map download to unlock instant seeking...")
                        
                        fp = [0] * num_files
                        fp[clpi_index] = 1
                        TORRENT_HANDLE.prioritize_files(fp)
                        TORRENT_HANDLE.resume()
                        
                        while TORRENT_HANDLE.file_progress()[clpi_index] < file_storage.file_size(clpi_index):
                            time.sleep(0.2)
                            
                        print("[+] Index map downloaded!")
                        
                        full_clpi = os.path.join(SAVE_DIR, file_storage.file_path(clpi_index).replace('/', os.sep))
                        m_idx = parse_clpi_file(full_clpi)
                        
                        # Generate the playlist and pass the disk path to save it
                        if m_idx: generate_hls(m_idx, FILE_SIZE, playlist_path)

            # --- 2. THE .PARTS FILE KILLER ---
            FIRST_PIECE = FILE_OFFSET // piece_length
            LAST_PIECE = (FILE_OFFSET + FILE_SIZE - 1) // piece_length  

            file_priorities = [0] * TORRENT_INFO.num_files()
            file_priorities[target_file_index] = 1
            
            for i in range(TORRENT_INFO.num_files()):
                offset = TORRENT_INFO.files().file_offset(i)
                size = max(1, TORRENT_INFO.files().file_size(i)) 
                first_p = offset // piece_length
                last_p = (offset + size - 1) // piece_length
                
                if first_p == FIRST_PIECE or last_p == FIRST_PIECE or \
                   first_p == LAST_PIECE or last_p == LAST_PIECE:
                    file_priorities[i] = 1

            TORRENT_HANDLE.prioritize_files(file_priorities)
            
            for p in range(FIRST_PIECE, LAST_PIECE + 1):
                TORRENT_HANDLE.piece_priority(p, 0)
                
            CURRENT_START_PIECE = FIRST_PIECE
            CURRENT_END_PIECE = FIRST_PIECE

            if not SERVER_STARTED:
                server_thread = threading.Thread(target=start_server, daemon=True)
                server_thread.start()
                SERVER_STARTED = True

            # --- 3. LAUNCH PLAYER ---
            if HLS_PLAYLIST:
                stream_url = f"http://localhost:{PORT}/playlist.m3u8"
                print(f"\n[*] Launching {os.path.basename(PLAYER_PATH)} with HLS Timeline mapping!")
            else:
                stream_url = f"http://localhost:{PORT}/stream"
                print(f"\n[*] Launching {os.path.basename(PLAYER_PATH)} in raw stream mode...")
                
            try:
                PLAYER_PROCESS = subprocess.Popen([PLAYER_PATH, stream_url])
            except FileNotFoundError: pass

            print("\n[!] STREAM ACTIVE: Press Ctrl+C to STOP this stream and GO BACK to the menu.\n")
            state_str = ['Queued', 'Checking', 'Meta', 'Downloading', 'Finished', 'Seeding', 'Alloc', 'Fastresume']
            
            try:
                while True:
                    status = TORRENT_HANDLE.status()
                    current_state = state_str[status.state]
                    dl_rate = status.download_rate / 1000
                    print(f"\r[>] {current_state} | Active Pieces: [ {CURRENT_START_PIECE} -> {CURRENT_END_PIECE} ] | DL: {dl_rate:.1f} kB/s | Peers: {status.num_peers}    ", end="")
                    time.sleep(1)
                    
            except KeyboardInterrupt:
                if PLAYER_PROCESS and PLAYER_PROCESS.poll() is None: PLAYER_PROCESS.terminate()
                if TORRENT_HANDLE and TORRENT_HANDLE.is_valid():
                    for p in range(FIRST_PIECE, LAST_PIECE + 1):
                        TORRENT_HANDLE.piece_priority(p, 0)
                        TORRENT_HANDLE.reset_piece_deadline(p)
                print("\n[*] Returning to file menu...\n")
                time.sleep(1)
                continue

        except ValueError: pass
        except KeyboardInterrupt:
            save_fast_resume()
            sys.exit(0)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Universal Streaming Engine")
    parser.add_argument("source", nargs="?", default=None)
    parser.add_argument("-p", "--port", type=int, default=9999)
    player_group = parser.add_mutually_exclusive_group()
    player_group.add_argument("--vlc", action="store_true")
    player_group.add_argument("--mpv", action="store_true")
    
    args = parser.parse_args()
    PORT = args.port

    if args.vlc:
        PLAYER_PATH = "/usr/bin/vlc"
    else:
        PLAYER_PATH = "/usr/bin/mpv" 

    if args.source:
        selective_stream(args.source.strip('"').strip("'"))

    while True:
        try:
            new_source = input("\n[>] Source: ").strip()
        except KeyboardInterrupt:
            save_fast_resume()
            sys.exit(0)

        if new_source.lower() == 'q':
            save_fast_resume()
            sys.exit(0)
        elif new_source == "": continue

        selective_stream(new_source.strip('"').strip("'"))
