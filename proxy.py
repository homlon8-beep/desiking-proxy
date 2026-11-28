#!/usr/bin/env python3
"""
DesiKing Proxy v9.3 — AUTO-WIN (MOBILE DATA + WIFI)
=====================================================

Injects optimal moves via LO's real socket.id. Server broadcasts
to all players — friend sees LO winning because the server said so.

Production servers (from ARTEX recon):
  services.ludokingapi.com    /v4/socket.io/  (prod main)
  misc-services.ludokingapi.com /v3/socket.io/  (prod login+game)
  staging-main.ludokingapi.com  /v7/socket.io/  (staging)

Setup (NO VPN/Drony needed — game patched to connect directly):
  1. Install CA cert: copy /sdcard/Download/DesiKing_ProxyCA_v2.cer
     Settings → Security → Install Certificate → CA Certificate
  2. python3 desi_proxy_v92.py
  3. Install DesiKing_v2.apk (patched global-metadata.dat)
  4. Open Ludo King, play — game connects directly to proxy

  global-metadata.dat patched:
    json.ludokingapi.com → 127.0.0.1:8888/j/cfg/
    lk.gggred.com → 127.0.0.1:8888
  Proxy fetches real config, rewrites socketUrl → ws://127.0.0.1:8888
  Game WebSocket connects to proxy, proxy relays to real server over TLS

Logs:
  /sdcard/Download/desi_v93_win.log
  /sdcard/Download/desi_v93_pkt.log
"""

import json, re, ssl, socket, struct, threading, time, os, hashlib, select
from pathlib import Path
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import datetime, urllib.request

# ─── IPv4-FORCED DNS + CONNECT ────────────────────────────────────────────────
# Termux resolves hostnames but returns IPv6 first; IPv6 TCP fails on most
# Android setups.  This helper always uses AF_INET (IPv4) only.
# Falls back to querying 8.8.8.8 via raw UDP if the system resolver returns
# nothing (some subdomains appear NXDOMAIN from Termux's stub resolver).

def _resolve_ipv4(hostname: str) -> str:
    """Return an IPv4 address string for hostname.  Raises OSError on failure."""
    # 1. Try system resolver, IPv4 family only
    try:
        res = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
        if res:
            return res[0][4][0]
    except Exception:
        pass
    # 2. Fall back: raw UDP query to Google Public DNS
    return _dns_udp_query(hostname)

def _dns_udp_query(domain: str, dns_ip: str = "8.8.8.8", port: int = 53) -> str:
    """Minimal A-record DNS query over UDP.  Returns IPv4 string or raises."""
    tid = os.urandom(2)
    q = tid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    for label in domain.split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\x00\x00\x01\x00\x01"  # QTYPE=A, QCLASS=IN
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(q, (dns_ip, port))
        r = s.recv(512)
    finally:
        s.close()
    ancount = struct.unpack(">H", r[6:8])[0]
    if ancount == 0:
        raise OSError(f"DNS: no A record for {domain}")
    # Skip header (12 bytes) + question section
    idx = 12
    for _ in range(struct.unpack(">H", r[4:6])[0]):
        while idx < len(r):
            if r[idx] >= 0xC0:   # pointer
                idx += 2; break
            elif r[idx] == 0:
                idx += 1; break
            else:
                idx += r[idx] + 1
        idx += 4  # QTYPE + QCLASS
    # Parse answer RRs
    for _ in range(ancount):
        if idx + 12 > len(r):
            break
        if r[idx] >= 0xC0:
            idx += 2
        else:
            while idx < len(r) and r[idx] != 0:
                idx += r[idx] + 1
            idx += 1
        rtype  = struct.unpack(">H", r[idx:idx+2])[0]
        rdlen  = struct.unpack(">H", r[idx+8:idx+10])[0]
        idx   += 10
        if rtype == 1 and rdlen == 4:
            return ".".join(str(b) for b in r[idx:idx+4])
        idx += rdlen
    raise OSError(f"DNS: no usable A record for {domain}")

def create_connection_ipv4(host: str, port: int, timeout: float = 15) -> socket.socket:
    """Like socket.create_connection() but forces IPv4 and uses our DNS resolver."""
    ip = _resolve_ipv4(host)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect((ip, port))
    return s

# ─── CONFIG ───────────────────────────────────────────────────────────────────
PROXY_PORT  = 8888
WORKSPACE   = Path(__file__).resolve().parent
CA_KEY_PATH = WORKSPACE / "proxy_ca.key"
CA_CRT_PATH = WORKSPACE / "proxy_ca.pem"
CERT_DIR    = WORKSPACE / "_cert_cache"
LOG_WIN     = Path("/sdcard/Download/desi_v93_win.log")
LOG_PKT     = Path("/sdcard/Download/desi_v93_pkt.log")

HOME_CELL = 57
BASE_CELL = 0
SAFE_CELLS = {1, 9, 14, 22, 27, 35, 40, 48}
HOME_LANE_START = 51

# ─── GROQ LLM GRANDMASTER ────────────────────────────────────────────────────
GROQ_API_KEY = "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"
GROQ_MODEL   = "llama-3.3-70b-versatile"
GROQ_URL     = "https://api.groq.com/openai/v1/chat/completions"
_groq_cache  = {}

def groq_pick_token(pawn_pos, dice_val, enemy_pawns):
    """Ask Groq LLM to pick optimal pawn. Returns token_id or -1 on failure."""
    movable = []
    for tok, cell in pawn_pos.items():
        if cell == HOME_CELL:
            continue
        if cell == BASE_CELL and dice_val != 6:
            continue
        dest = cell + dice_val if cell > 0 else 1
        if dest > HOME_CELL:
            continue
        movable.append((tok, cell, dest))
    if not movable:
        return -1
    if len(movable) == 1:
        return movable[0][0]

    cache_key = f"{tuple(sorted(pawn_pos.items()))}|{dice_val}|{tuple(sorted((k, tuple(sorted(v.items()))) for k, v in enemy_pawns.items()))}"
    if cache_key in _groq_cache:
        return _groq_cache[cache_key]

    enemy_desc = []
    for uid, toks in enemy_pawns.items():
        for t, c in toks.items():
            if c > 0 and c != HOME_CELL:
                enemy_desc.append(f"Enemy {uid[-4:]} pawn {t} at cell {c}")
    enemy_str = "; ".join(enemy_desc) if enemy_desc else "No enemies on board"

    moves_desc = []
    for tok, cell, dest in movable:
        label = f"Token {tok}: cell {cell} → {dest}"
        if dest == HOME_CELL:
            label += " (HOME - WIN)"
        if dest in SAFE_CELLS:
            label += " (SAFE STAR)"
        if dest >= HOME_LANE_START:
            label += " (HOME LANE - immune)"
        if cell == BASE_CELL:
            label += " (UNLOCK from base)"
        for uid, toks in enemy_pawns.items():
            for et, ec in toks.items():
                if ec == dest and ec not in SAFE_CELLS:
                    label += f" (KILLS enemy {uid[-4:]} pawn {et})"
                if 1 <= (dest - ec) <= 6 and dest not in SAFE_CELLS and dest < HOME_LANE_START:
                    label += f" (DANGER: enemy {uid[-4:]} pawn {et} at {ec} can reach you)"
        moves_desc.append(label)

    prompt = f"""Ludo board game. Pick the BEST pawn to move. Reply with ONLY the token number (0-3), nothing else.

Dice rolled: {dice_val}
Safe star cells: {sorted(SAFE_CELLS)}
Home lane: cells 51-56 (immune to capture)
Home (win): cell 57

Your pawns: {dict(pawn_pos)}
Enemies: {enemy_str}

Available moves:
{chr(10).join(moves_desc)}

Priority: 1) Reach home 2) Kill enemy deep in board 3) Enter home lane 4) Land on safe star 5) Unlock from base on 6 6) Avoid danger zones 7) Advance furthest pawn

Best token number:"""

    try:
        req_data = json.dumps({
            "model": GROQ_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 4,
        }).encode()
        req = urllib.request.Request(GROQ_URL, data=req_data, method="POST")
        req.add_header("Authorization", f"Bearer {GROQ_API_KEY}")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=2) as resp:
            body = json.loads(resp.read())
        answer = body["choices"][0]["message"]["content"].strip()
        tok_id = int(re.search(r'[0-3]', answer).group())
        if tok_id in pawn_pos and pawn_pos[tok_id] != HOME_CELL:
            _groq_cache[cache_key] = tok_id
            plog(f"GROQ_GM 🧠: dice={dice_val} → token {tok_id} (LLM pick)")
            return tok_id
    except Exception as e:
        plog(f"GROQ_FAIL: {e} — falling back to local GM")
    return -1


def groq_nomercy_strategy(pawn_pos, server_dice, enemy_pawns):
    """GM No Mercy: Groq decides ideal dice AND best pawn. Returns (ideal_dice, token_id)."""
    movable_any = {}
    for d in range(1, 7):
        for tok, cell in pawn_pos.items():
            if cell == HOME_CELL:
                continue
            if cell == BASE_CELL and d != 6:
                continue
            dest = cell + d if cell > 0 else 1
            if dest > HOME_CELL:
                continue
            movable_any.setdefault(d, []).append((tok, cell, dest))

    enemy_desc = []
    for uid, toks in enemy_pawns.items():
        for t, c in toks.items():
            if c > 0 and c != HOME_CELL:
                enemy_desc.append(f"Enemy {uid[-4:]} pawn {t} at cell {c}")
    enemy_str = "; ".join(enemy_desc) if enemy_desc else "No enemies on board"

    board_summary = []
    for d in range(1, 7):
        moves = movable_any.get(d, [])
        if moves:
            descs = []
            for tok, cell, dest in moves:
                lbl = f"T{tok}:{cell}→{dest}"
                if dest == HOME_CELL: lbl += " WIN"
                if dest in SAFE_CELLS: lbl += " SAFE"
                for uid, toks in enemy_pawns.items():
                    for et, ec in toks.items():
                        if ec == dest and ec not in SAFE_CELLS: lbl += f" KILL({uid[-4:]})"
                descs.append(lbl)
            board_summary.append(f"Dice {d}: {', '.join(descs)}")
        else:
            board_summary.append(f"Dice {d}: no valid moves")

    prompt = f"""Ludo NO MERCY mode. You pick the IDEAL dice value (1-6) and the best token (0-3).
Server rolled: {server_dice}. You may force a different value if strategically superior.

Your pawns: {dict(pawn_pos)}
Enemies: {enemy_str}
Safe cells: {sorted(SAFE_CELLS)}, Home lane: 51-56, Home: 57

Possible moves for each dice value:
{chr(10).join(board_summary)}

Strategy priorities:
1) WIN (reach cell 57) - highest priority
2) KILL enemy deep in board (send them to base, free extra roll)
3) Enter home lane (51-56, immune)
4) Unlock from base (need 6)
5) Land on safe star
6) If server dice is already optimal, keep it

Reply format ONLY: dice,token (e.g. "6,2" means force dice 6, move token 2)
Answer:"""

    try:
        req_data = json.dumps({
            "model": GROQ_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 8,
        }).encode()
        req = urllib.request.Request(GROQ_URL, data=req_data, method="POST")
        req.add_header("Authorization", f"Bearer {GROQ_API_KEY}")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = json.loads(resp.read())
        answer = body["choices"][0]["message"]["content"].strip()
        m = re.search(r'(\d)\s*[,]\s*(\d)', answer)
        if m:
            ideal_dice = int(m.group(1))
            tok_id = int(m.group(2))
            if 1 <= ideal_dice <= 6 and tok_id in pawn_pos:
                plog(f"GROQ_NOMERCY 🔥: ideal_dice={ideal_dice} token={tok_id} (server_dice={server_dice})")
                return ideal_dice, tok_id
    except Exception as e:
        plog(f"GROQ_NOMERCY_FAIL: {e}")
    return server_dice, -1


# ─── VULN-A: TURN TIMING EXPLOIT ─────────────────────────────────────────────
def vuln_a_timing_inject(server_sock, dice, token_id):
    """Send userAction during the dice animation window (< 500ms after dice broadcast).
    Server expects response within turnTimer but animation takes ~1.5s.
    Sending immediately may bypass sequence validation on some builds."""
    pkt = build_user_action_pkt(token_id, forced_dice=dice)
    try:
        server_sock.sendall(pkt)
        plog(f"VULN-A TIMING: sent userAction dice={dice} tok={token_id} within animation window")
        return True
    except Exception as e:
        plog(f"VULN-A FAIL: {e}")
        return False


# ─── VULN-B: PACKET REPLAY WITH MODIFIED FIELDS ──────────────────────────────
def vuln_b_replay_action(server_sock, dice, token_id):
    """Replay last valid userAction with modified dice/token.
    Increments socket.io ack counter to look like a fresh packet."""
    with G.lock:
        G._sio_ack_counter += 1
    pkt = build_user_action_pkt(token_id, forced_dice=dice)
    try:
        server_sock.sendall(pkt)
        plog(f"VULN-B REPLAY: modified action dice={dice} tok={token_id} ack={G._sio_ack_counter}")
        return True
    except Exception as e:
        plog(f"VULN-B FAIL: {e}")
        return False


# ─── VULN-C: SHADOW SOCKET CONNECTION ────────────────────────────────────────
def vuln_c_shadow_connect():
    """Open a parallel authenticated socket.io connection for out-of-band moves."""
    if not G.ws_host or not G.auth_token:
        return False
    try:
        import ssl as _ssl
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        sock = socket.create_connection((_resolve_ipv4(G.ws_host), G.ws_port), timeout=5)
        sock = ctx.wrap_socket(sock, server_hostname=G.ws_host)
        ws_key = hashlib.sha1(os.urandom(16)).hexdigest()[:24]
        path = f"/socket.io/?EIO=4&transport=websocket&token={G.auth_token}"
        handshake = f"GET {path} HTTP/1.1\r\nHost: {G.ws_host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        sock.sendall(handshake.encode())
        resp = sock.recv(4096)
        if b"101" in resp:
            G._shadow_sock = sock
            G._shadow_connected = True
            plog(f"VULN-C SHADOW: connected to {G.ws_host} — parallel auth socket ready")
            return True
        sock.close()
    except Exception as e:
        plog(f"VULN-C FAIL: {e}")
    return False


def vuln_c_shadow_send(dice, token_id):
    """Send move via shadow socket."""
    if not G._shadow_connected or not G._shadow_sock:
        return False
    pkt = build_user_action_pkt(token_id, forced_dice=dice)
    try:
        G._shadow_sock.sendall(pkt)
        plog(f"VULN-C SHADOW_MOVE: dice={dice} tok={token_id} via parallel socket")
        return True
    except Exception as e:
        plog(f"VULN-C SHADOW_FAIL: {e}")
        G._shadow_connected = False
        return False


# Known production servers from ARTEX recon (hardcoded so we don't need RC config)
KNOWN_GAME_HOSTS = {
    "services.ludokingapi.com",
    "misc-services.ludokingapi.com",
    "staging-main.ludokingapi.com",
    "staging-misc.ludokingapi.com",
    "dev-main.ludokingapi.com",
    "json.ludokingapi.com",
    "lk.gggred.com",
}

# ─── STATE ────────────────────────────────────────────────────────────────────
class G:
    lock         = threading.Lock()
    user_id      = ""
    table_id     = ""
    game_mode    = "classic"
    socket_url   = ""
    auth_token   = ""
    pawn_pos     = {0: 0, 1: 0, 2: 0, 3: 0}
    enemy_pawns  = {}   # uid -> {tok_id: cell}
    game_active  = False
    wins         = 0
    # Dedup: track (table_id, dice_seq) so we don't double-inject
    _last_inject_key = ""
    # GM modes: -1 = GM Fair (Groq picks best pawn, real dice)
    #           -2 = GM No Mercy (Groq picks best dice + pawn, force when needed)
    #            0 = auto 6-6-5,  1-6 = force specific value
    pure_autoplay = True
    gm_mode       = "fair"   # "fair" or "nomercy"
    forced_dice   = -1
    _665_state    = 0
    ws_host       = ""
    ws_port       = 443
    _last_server_dice = 0
    # VULN-A: turn timing window tracking
    _dice_recv_time   = 0.0
    _turn_timer_ms    = 15000
    # VULN-B: packet replay — last valid userAction for replay
    _last_valid_action = b""
    _sio_ack_counter   = 0
    # VULN-C: shadow socket connection
    _shadow_sock       = None
    _shadow_connected  = False

def read_ctl(name, default=""):
    try: return (WORKSPACE / name).read_text().strip()
    except: return default

def write_ctl(name, val):
    try: (WORKSPACE / name).write_text(str(val))
    except: pass

# ─── LOGGING ──────────────────────────────────────────────────────────────────
_log_lock = threading.Lock()

def _log(path, msg):
    ts = time.strftime("%H:%M:%S")
    with _log_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(f"[{ts}] {msg}\n")
    print(f"[{ts}] {msg}")

wlog = lambda m: _log(LOG_WIN, m)
plog = lambda m: _log(LOG_PKT, m)

# ─── CA + CERT GENERATION ─────────────────────────────────────────────────────
_CA_KEY = None
_CA_CRT = None
_cert_gen_lock = threading.Lock()

def load_ca():
    global _CA_KEY, _CA_CRT
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    _CA_KEY = load_pem_private_key(CA_KEY_PATH.read_bytes(), password=None)
    _CA_CRT = x509.load_pem_x509_certificate(CA_CRT_PATH.read_bytes())

def get_host_cert(hostname):
    CERT_DIR.mkdir(exist_ok=True)
    h = hashlib.md5(hostname.encode()).hexdigest()[:12]
    crt = CERT_DIR / f"{h}.crt"
    key = CERT_DIR / f"{h}.key"
    if crt.exists() and key.exists():
        return str(crt), str(key)
    with _cert_gen_lock:
        if crt.exists() and key.exists():
            return str(crt), str(key)
        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.datetime.now(datetime.timezone.utc)
        try:
            san = x509.SubjectAlternativeName([x509.DNSName(hostname)])
        except Exception:
            san = x509.SubjectAlternativeName([x509.DNSName("localhost")])
        leaf_crt = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
            .issuer_name(_CA_CRT.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(seconds=60))
            .not_valid_after(now + datetime.timedelta(days=365))
            .add_extension(san, critical=False)
            .sign(_CA_KEY, hashes.SHA256())
        )
        key.write_bytes(leaf_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
        crt.write_bytes(leaf_crt.public_bytes(serialization.Encoding.PEM))
        return str(crt), str(key)

# ─── TOP-NOTCH GRANDMASTER BOARD LOGIC ─────────────────────────────────────────
def evaluate_pawn_move(tok, current_cell, dice_val, my_pawns, enemy_pawns):
    """
    Top-Notch Grandmaster evaluation function:
    1. Winning / Home entry (+100,000 pts)
    2. Deep Enemy Knockout (+50,000 + enemy_depth * 250 pts)
    3. Safe Corridor entry cells 51-56 (+25,000 pts)
    4. Base unlock on 6 (+20,000 pts)
    5. Star Tile Shelter (+15,000 pts)
    6. Escaping active enemy kill zone (+12,000 pts)
    7. Blunder prevention: avoid leaving safe star into danger (-15,000 pts)
    8. Threat avoidance: distance 1-6 from enemy (-8,000 pts)
    9. Forward progress bonus (+target_cell * 30 pts)
    """
    if current_cell == BASE_CELL:
        if dice_val == 6:
            # Unlocking new pawn from base is top priority when rolling 6
            return 20000
        return -999999

    target_cell = current_cell + dice_val
    if target_cell > HOME_CELL:
        return -999999  # Cannot overshoot 57

    # 1. IMMEDIATE WIN / HOME ENTRY
    if target_cell == HOME_CELL:
        return 100000

    score = 0

    # 2. ENEMY KNOCKOUT (Send enemy back to base & get free extra roll)
    if target_cell not in SAFE_CELLS and target_cell < HOME_LANE_START:
        if enemy_pawns:
            for e_uid, e_tokens in enemy_pawns.items():
                for e_tok, e_cell in e_tokens.items():
                    if e_cell == target_cell and e_cell > 0 and e_cell not in SAFE_CELLS:
                        # Extra bonus for killing enemy pawns that made deep progress
                        score += 50000 + (e_cell * 250)

    # 3. HOME LANE IMMUNITY (Cells 51-56 cannot be attacked by anyone)
    if target_cell >= HOME_LANE_START and current_cell < HOME_LANE_START:
        score += 25000

    # 4. STAR TILE SHELTER (Cell is immune to all captures)
    if target_cell in SAFE_CELLS:
        score += 15000

    # 5. BLUNDER PREVENTION: DO NOT LEAVE A SAFE STAR TILE IF THREATENED OUTSIDE
    if current_cell in SAFE_CELLS and target_cell not in SAFE_CELLS and target_cell < HOME_LANE_START:
        if enemy_pawns:
            for e_uid, e_tokens in enemy_pawns.items():
                for e_tok, e_cell in e_tokens.items():
                    if 1 <= (target_cell - e_cell) <= 6:
                        score -= 15000

    # 6. DANGER AVOIDANCE (Penalty for moving into an enemy striking distance 1-6)
    if target_cell not in SAFE_CELLS and target_cell < HOME_LANE_START:
        if enemy_pawns:
            for e_uid, e_tokens in enemy_pawns.items():
                for e_tok, e_cell in e_tokens.items():
                    if 1 <= (target_cell - e_cell) <= 6:
                        score -= 8000

    # 7. ESCAPING A CURRENT THREAT (If we were currently in danger, award fleeing)
    if current_cell not in SAFE_CELLS and current_cell < HOME_LANE_START:
        if enemy_pawns:
            for e_uid, e_tokens in enemy_pawns.items():
                for e_tok, e_cell in e_tokens.items():
                    if 1 <= (current_cell - e_cell) <= 6:
                        score += 12000

    # 8. PROGRESSION (Advance pawn around board)
    score += target_cell * 30

    return score

def pick_best_token(pawn_pos, dice_val, enemy_pawns=None):
    """Return token_id of best tactical pawn move. -1 if no valid move."""
    if enemy_pawns is None:
        enemy_pawns = getattr(G, "enemy_pawns", {})
    if G.pure_autoplay and GROQ_API_KEY and G.gm_mode == "fair":
        groq_tok = groq_pick_token(pawn_pos, dice_val, enemy_pawns)
        if groq_tok >= 0:
            return groq_tok
    best_tok, best_score = -1, -999999
    for tok, cell in pawn_pos.items():
        if cell == HOME_CELL:
            continue
        s = evaluate_pawn_move(tok, cell, dice_val, pawn_pos, enemy_pawns)
        if s > best_score:
            best_score = s
            best_tok = tok
    return best_tok

def all_home(pos):
    return all(c == HOME_CELL for c in pos.values())

# ─── WEBSOCKET FRAME CODEC ────────────────────────────────────────────────────
def ws_parse(data: bytes):
    """Parse one or more WS frames → list of (opcode, payload_bytes)."""
    out, i = [], 0
    while i + 2 <= len(data):
        b0, b1 = data[i], data[i+1]
        opcode = b0 & 0x0f
        masked = (b1 >> 7) & 1
        plen   = b1 & 0x7f
        i += 2
        if plen == 126:
            if i + 2 > len(data): break
            plen = struct.unpack(">H", data[i:i+2])[0]; i += 2
        elif plen == 127:
            if i + 8 > len(data): break
            plen = struct.unpack(">Q", data[i:i+8])[0]; i += 8
        if masked:
            if i + 4 > len(data): break
            mask = data[i:i+4]; i += 4
        if i + plen > len(data): break
        payload = bytes(data[i+j] ^ mask[j % 4] for j in range(plen)) if masked else data[i:i+plen]
        out.append((opcode, payload))
        i += plen
    return out

def ws_frame(payload: bytes, opcode=1, masked=False) -> bytes:
    """Build a WS frame. Use masked=True for client→server frames."""
    n = len(payload)
    hdr = bytearray([0x80 | opcode])
    base = 0x80 if masked else 0
    if n < 126:      hdr.append(base | n)
    elif n < 65536:  hdr.append(base | 126); hdr += struct.pack(">H", n)
    else:            hdr.append(base | 127); hdr += struct.pack(">Q", n)
    if masked:
        m = os.urandom(4); hdr += m
        return bytes(hdr) + bytes(payload[i] ^ m[i % 4] for i in range(n))
    return bytes(hdr) + payload

def build_user_action_pkt(token_id: int, forced_dice: int = -1) -> bytes:
    """
    Build a masked (client→server) WS text frame carrying a socket.io
    userAction event.  Masked because clients always mask C→S frames.

    EXPLOIT CHAIN (applied in order, server takes the first it validates):
      1. Include diceValue in payload  → if server trusts client dice = FORCE DICE WORKS
      2. Include cellId + nP (dest)    → if server trusts client position = TELEPORT WORKS
      3. Use real server dice as base  → always valid fallback
    """
    tid  = G.table_id or read_ctl("desi_tid.txt")
    gm   = G.game_mode or "classic"
    uid  = G.user_id or read_ctl("desi_uid.txt")
    dice = forced_dice if forced_dice > 0 else G._last_server_dice

    # Calculate destination cell if we know current position
    cur_cell = G.pawn_pos.get(token_id, 0)
    dest_cell = min(cur_cell + dice, 57) if dice > 0 and cur_cell > 0 else -1

    payload_dict = {
        "tokenID":         token_id,
        "isAutoMoveToken": False,
        "gameMode":        gm,
        "tableId":         tid,
    }
    if uid:
        payload_dict["userID"] = uid
        payload_dict["uId"]    = uid

    # EXPLOIT-1: inject forced diceValue — if server trusts client dice value
    if dice > 0:
        payload_dict["diceValue"] = dice
        payload_dict["diceVal"]   = dice
        payload_dict["d"]         = dice

    # EXPLOIT-2: inject destination cell — if server trusts client board position
    if dest_cell > 0:
        payload_dict["cellId"]    = dest_cell
        payload_dict["nP"]        = dest_cell
        payload_dict["currCell"]  = dest_cell
        payload_dict["pawnState"] = 2 if dest_cell >= 57 else 1

    sio_text = f'42["userAction",{json.dumps(payload_dict, separators=(",",":"))}]'
    return ws_frame(sio_text.encode(), opcode=1, masked=True)


def build_reroll_pkt() -> bytes:
    """
    EXPLOIT-3: EmitMyDiceRoll out-of-turn — force server to re-roll dice.
    If server accepts this during any turn, we spam until we get our wanted value.
    """
    tid = G.table_id or read_ctl("desi_tid.txt")
    gm  = G.game_mode or "classic"
    uid = G.user_id or read_ctl("desi_uid.txt")
    for ev in ["EmitMyDiceRoll", "throwDice", "emitDiceRoll"]:
        payload = {"gameMode": gm, "tableId": tid, "userID": uid, "uId": uid}
        sio_text = f'42["{ev}",{json.dumps(payload, separators=(",",":"))}]'
        return ws_frame(sio_text.encode(), opcode=1, masked=True)
    return b""

# ─── PACKET ANALYSIS ──────────────────────────────────────────────────────────
def analyze_text(direction: str, text: str):
    """
    Inspect decoded packet text.
    Returns (modified_text, inject_token_id).
    inject_token_id >= 0 means: inject userAction for that token into the server.
    """
    result = text
    inject_token = -1

    # ── REMOTE CONFIG REWRITE — intercept Unity Remote Config / HostDefinitions ──
    # Unity fetches API URL from services.api.unity.com at startup and overrides
    # our hardcoded global-metadata.dat patch.  We rewrite on the fly here.
    if direction == "S→C" and any(x in text for x in [
        "json.ludokingapi.com", "ludokingapi.com", "lk.gggred.com",
        "HostDefinitions", "WebSocketServerUrl", "apiUrl", "serverUrl", "baseUrl"
    ]):
        for old, new in [
            ("https://json.ludokingapi.com/api/v2", "http://127.0.0.1:8888/api/v2"),
            ("https://json.ludokingapi.com/api",    "http://127.0.0.1:8888/api"),
            ("https://json.ludokingapi.com",        "http://127.0.0.1:8888"),
            ("http://json.ludokingapi.com/api/v2",  "http://127.0.0.1:8888/api/v2"),
            ("http://json.ludokingapi.com/api",     "http://127.0.0.1:8888/api"),
            ("http://json.ludokingapi.com",         "http://127.0.0.1:8888"),
            ("wss://lk.gggred.com",                 "ws://127.0.0.1:8888"),
            ("ws://lk.gggred.com",                  "ws://127.0.0.1:8888"),
            ("https://lk.gggred.com/api/v2",        "http://127.0.0.1:8888/api/v2"),
            ("https://lk.gggred.com/api",           "http://127.0.0.1:8888/api"),
            ("https://lk.gggred.com",               "http://127.0.0.1:8888"),
        ]:
            if old in result:
                result = result.replace(old, new)
                plog(f"REMOTE_CONFIG_REWRITE: {old[:40]} → 127.0.0.1:8888 in [{direction}]")

    # ── Capture Socket.IO auth (40{...} CONNECT packet with token) ─────────
    if text.startswith("40{") or text.startswith("40/"):
        plog(f"SOCKETIO_AUTH: {text[:120]}")
        m = re.search(r'"token"\s*:\s*"([^"]+)"', text)
        if m:
            G.auth_token = m.group(1)
            write_ctl("desi_token.txt", G.auth_token)
            plog(f"AUTH_TOKEN_CAPTURED: {G.auth_token[:40]}...")

    # ── Capture auth token from HTTP header ──────────────────────────────
    if "Authorization: Bearer " in text:
        m = re.search(r'Authorization: Bearer ([A-Za-z0-9._\-]+)', text)
        if m: G.auth_token = m.group(1)

    # ── Capture WebSocketServerUrl ───────────────────────────────────────────
    if "WebSocketServerUrl" in text:
        m = re.search(r'"WebSocketServerUrl"\s*:\s*"([^"]+)"', text)
        if m:
            G.socket_url = m.group(1)
            write_ctl("desi_socketurl.txt", G.socket_url)
            plog(f"SOCKET_URL: {G.socket_url}")

    # ── Capture userID ───────────────────────────────────────────────────────
    if '"userID"' in text or '"userId"' in text:
        m = re.search(r'"user[Ii][Dd]"\s*:\s*"?([A-Za-z0-9_\-]{3,})"?', text)
        if m and not G.user_id:
            G.user_id = m.group(1)
            write_ctl("desi_uid.txt", G.user_id)
            plog(f"USER_ID: {G.user_id}")

    # ── Capture tableId ──────────────────────────────────────────────────────
    if '"tableId"' in text:
        m = re.search(r'"tableId"\s*:\s*"?([A-Za-z0-9_\-]{4,})"?', text)
        if m:
            tid = m.group(1)
            if tid != G.table_id:
                G.table_id = tid
                G.game_active = True
                G.pawn_pos = {0: 0, 1: 0, 2: 0, 3: 0}
                G._last_inject_key = ""
                write_ctl("desi_tid.txt", G.table_id)
                plog(f"TABLE_ID: {G.table_id}")

    if direction == "S→C":

        # ── throwDice: forced dice rewrite + auto token inject ─────────────
        if '"diceValue"' in text or '"diceVal"' in text:
            m_dv   = re.search(r'"dice[Vv]al(?:ue)?"\s*:\s*(\d+)', text)
            m_turn = re.search(r'"currTurn"\s*:\s*"?([A-Za-z0-9_\-]+)"?', text)

            if m_dv and G.game_active:
                dice_orig  = int(m_dv.group(1))
                dice       = dice_orig   # real server dice — always
                is_my_turn = (not m_turn) or (m_turn.group(1) == G.user_id)

                with G.lock:
                    G._last_server_dice = dice_orig
                    G._dice_recv_time = time.time()

                if is_my_turn:
                    # ── NEW VULNERABILITY CHAIN (replaces patched EXPLOIT-1/2/3) ──
                    #
                    # VULN-A: Turn timing injection (send during animation window)
                    # VULN-B: Packet replay with modified fields
                    # VULN-C: Shadow socket parallel moves
                    #
                    # GM FAIR:     real dice, Groq picks best pawn
                    # GM NO MERCY: Groq picks ideal dice + pawn, attempts force via vulns

                    if G.forced_dice == 0:
                        _665_seq = [6, 6, 5]
                        want = _665_seq[G._665_state % 3]
                        G._665_state = (G._665_state + 1) % 3
                        plog(f"AUTO_665 🎲: cycle wants {want}, server rolled {dice_orig}")
                        dice = want
                    elif G.forced_dice > 0:
                        dice = G.forced_dice
                        plog(f"FORCE_DICE: want {G.forced_dice}, server rolled {dice_orig}")
                    elif G.forced_dice == -2:
                        # GM NO MERCY — Groq decides ideal dice + pawn
                        ideal_dice, nm_tok = groq_nomercy_strategy(
                            G.pawn_pos, dice_orig, G.enemy_pawns)
                        if ideal_dice != dice_orig and nm_tok >= 0:
                            dice = ideal_dice
                            plog(f"NOMERCY 🔥: Groq wants dice={ideal_dice} (server={dice_orig}), tok={nm_tok}")
                        else:
                            plog(f"NOMERCY: Groq says server dice {dice_orig} is optimal")
                    else:
                        plog(f"GM_FAIR: server dice {dice_orig}, Groq picks best pawn")

                # Dedup + inject
                dedup = f"{G.table_id}:{dice_orig}:{int(time.time() * 10)}"
                if is_my_turn and dedup != G._last_inject_key:
                    G._last_inject_key = dedup

                    if G.forced_dice == -2 and dice != dice_orig:
                        # NO MERCY: use Groq's chosen token if available
                        _, nm_tok = groq_nomercy_strategy(G.pawn_pos, dice_orig, G.enemy_pawns)
                        best = nm_tok if nm_tok >= 0 else pick_best_token(G.pawn_pos, dice, G.enemy_pawns)
                    else:
                        best = pick_best_token(G.pawn_pos, dice, G.enemy_pawns)

                    if best >= 0:
                        plog(f"DICE={dice} → INJECT token={best}")
                        inject_token = best
                    else:
                        plog(f"DICE={dice} → no valid move pos={G.pawn_pos}")

        # ── Update pawn positions from server board broadcast ─────────────────
        if '"tokenID"' in text or '"pawnId"' in text:
            m_tok  = re.search(r'"(?:tokenID|pawnId)"\s*:\s*(\d+)', text)
            m_cell = re.search(r'"(?:cellId|currCell|newCell)"\s*:\s*(\d+)', text)
            m_uid  = re.search(r'"user[Ii][Dd]"\s*:\s*"?([A-Za-z0-9_\-]+)"?', text)
            if m_tok and m_cell:
                uid = m_uid.group(1) if m_uid else G.user_id
                if uid == G.user_id:
                    tok  = int(m_tok.group(1))
                    cell = int(m_cell.group(1))
                    with G.lock:
                        G.pawn_pos[tok] = cell
                    plog(f"PAWN: tok={tok}→cell={cell} all={G.pawn_pos}")
                    if 51 <= cell < 57:
                        needed = 57 - cell
                        wlog(f"🎯 FINISH LINE: Token {tok} is at cell {cell} — Tap [{needed}] on floating HUD to WIN!")
                    if all_home(G.pawn_pos):
                        G.wins += 1
                        G.game_active = False
                        wlog(f"WIN #{G.wins} — all pawns home! Server will tell friend.")
                else:
                    tok  = int(m_tok.group(1))
                    cell = int(m_cell.group(1))
                    with G.lock:
                        if uid not in G.enemy_pawns:
                            G.enemy_pawns[uid] = {}
                        G.enemy_pawns[uid][tok] = cell
                    plog(f"ENEMY PAWN: uid={uid} tok={tok}→cell={cell}")

        # ── REWRITE gameFinishedOn (LO's screen only — backup) ───────────────
        if "gameFinishedOn" in text:
            uid = G.user_id or read_ctl("desi_uid.txt")
            if uid:
                r = re.sub(r'"gameFinishedOn"\s*:\s*"[A-Za-z0-9_\-]+"',
                           f'"gameFinishedOn":"{uid}"', result)
                r = re.sub(r'"rank"\s*:\s*\d+', '"rank":1', r)
                result = r
                G.game_active = False
                wlog(f"REWRITE gameFinishedOn → {uid} on LO screen (friend already got real one)")

        plog(f"S→C [{len(text)}]: {text[:120]}")
    else:
        plog(f"C→S [{len(text)}]: {text[:120]}")

    return result, inject_token


def _is_ws_data(raw: bytes) -> bool:
    """Heuristic: is this chunk likely a real WebSocket frame (not plain HTTP)?"""
    if len(raw) < 2:
        return False
    # HTTP responses start with "HTTP/", requests with GET/POST/etc.
    if raw[:5] in (b"HTTP/", b"GET /", b"POST ", b"PUT /", b"HEAD ", b"PATCH"):
        return False
    if raw[:4] in (b"HTTP", b"GET ", b"POST", b"PUT ", b"HEAD", b"DELE"):
        return False
    b0 = raw[0]
    # FIN bit set, opcode 0-2 (continuation/text/binary) or 8-10 (ctrl)
    opcode = b0 & 0x0f
    fin    = (b0 >> 7) & 1
    rsv    = (b0 >> 4) & 0x07
    if rsv != 0:                   # RSV bits should be 0 for standard WS
        return False
    if opcode not in (0, 1, 2, 8, 9, 10):
        return False
    if not fin and opcode not in (0, 1, 2):
        return False
    # Payload length sanity
    plen = raw[1] & 0x7f
    if plen > 127:
        return False
    return True


def process_raw(direction: str, raw: bytes):
    """
    Process raw bytes through WS frame parser.
    Returns (output_bytes, inject_token_id).
    inject_token_id >= 0 → caller should inject userAction into server.
    """
    if not raw:
        return raw, -1

    if _is_ws_data(raw):
        frames = ws_parse(raw)
        if frames:
            out_parts = []
            inject_token = -1
            modified = False
            for opcode, payload in frames:
                if opcode in (0, 1, 2):
                    try:
                        text = payload.decode("utf-8", errors="replace")
                        new_text, tok = analyze_text(direction, text)
                        if tok >= 0: inject_token = tok
                        if new_text != text:
                            modified = True
                            out_parts.append(ws_frame(new_text.encode(), opcode=opcode, masked=False))
                        else:
                            out_parts.append(ws_frame(payload, opcode=opcode, masked=False))
                    except Exception:
                        out_parts.append(ws_frame(payload, opcode=opcode, masked=False))
                else:
                    out_parts.append(ws_frame(payload, opcode=opcode, masked=False))
            result = b"".join(out_parts) if modified else raw
            return result, inject_token

    # Plain HTTP or other protocol — analyze text for captures, don't modify framing
    try:
        text = raw.decode("utf-8", errors="replace")
        new_text, tok = analyze_text(direction, text)
        if new_text != text:
            return new_text.encode("utf-8"), tok
        return raw, tok
    except Exception:
        return raw, -1


# ─── RAW TCP PASSTHROUGH & SELECTIVE TLS-BUMP ──────────────────────────────────
def raw_tunnel(client_sock, remote_sock):
    """Bidirectional raw TCP pipe between client and remote server with native TLS."""
    sockets = [client_sock, remote_sock]
    try:
        while True:
            rlist, _, xlist = select.select(sockets, [], sockets, 60)
            if xlist or not rlist:
                break
            for s in rlist:
                other = remote_sock if s is client_sock else client_sock
                data = s.recv(65536)
                if not data:
                    return
                other.sendall(data)
    except Exception:
        pass
    finally:
        try: client_sock.close()
        except: pass
        try: remote_sock.close()
        except: pass


def should_bump(host: str) -> bool:
    """Return True if host needs TLS MITM inspection (game API or game WS)."""
    h = host.lower()
    # Exact match against known game servers (fastest path)
    if h in KNOWN_GAME_HOSTS:
        return True
    # Skip ad networks, telemetry, analytics, assets CDN
    if any(skip in h for skip in [
        "assets.ludoking", "gstatic", "doubleclick", "rayjump", "mintegral",
        "mtgglobals", "crackle", "firebase", "ip-api",
        "facebook", "fbcdn", "whatsapp", "apple", "cloudflare", "connectivitycheck",
        "snapchat", "pagead2", "googlesyndication", "instagram", "google.com",
        "googleapis.com", "gvt1.com", "android.com",
    ]):
        return False
    # Bump Unity Remote Config
    if "services.api.unity" in h or "live-content" in h:
        return True
    # Bump any other game-related hosts
    if any(game in h for game in [
        "gggred", "gametion", "ludoking", "gamotronix",
    ]):
        return True
    if h == _REAL_API_HOST.lower():
        return True
    if hasattr(G, "ws_host") and G.ws_host and h == G.ws_host.lower():
        return True
    return False


def handle_connect(client_sock, host, port):
    """
    Handle CONNECT tunnel.
    If host is non-game (Google, system, ads, etc.), pass through as raw TCP tunnel
    so Android system connectivity checks and other apps work 100% with native TLS.
    If host is game API or WebSocket, TLS-bump with our cert for inspection/injection.
    """
    # Acknowledge CONNECT
    client_sock.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

    # Connect to real server — force IPv4 (Termux IPv6 TCP fails)
    try:
        raw_remote = create_connection_ipv4(host, port, timeout=15)
        plog(f"CONNECT OK {host}:{port}")
    except Exception as e:
        plog(f"CONNECT FAIL {host}:{port}: {e}")
        try: client_sock.close()
        except: pass
        return

    # Non-game hosts: direct raw TCP passthrough (genuine TLS between phone & server)
    if not should_bump(host):
        plog(f"PASSTHROUGH {host}:{port} (not game)")
        raw_tunnel(client_sock, raw_remote)
        return

    wlog(f"BUMPING {host}:{port} — game server detected")

    # Wrap remote in TLS (verify nothing — we're the MITM)
    rctx = ssl.create_default_context()
    rctx.check_hostname = False
    rctx.verify_mode = ssl.CERT_NONE
    try:
        remote_ssl = rctx.wrap_socket(raw_remote, server_hostname=host)
    except Exception as e:
        plog(f"Remote TLS fail {host}: {e}")
        raw_remote.close(); client_sock.close()
        return

    # Wrap client in TLS using our forged cert
    try:
        crt, key = get_host_cert(host)
        cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cctx.load_cert_chain(crt, key)
        client_ssl = cctx.wrap_socket(client_sock, server_side=True)
    except Exception as e:
        plog(f"Client TLS fail {host}: {e}")
        remote_ssl.close(); client_sock.close()
        return

    # Lock for writes to remote_ssl — both C→S thread and S→C inject thread
    remote_write_lock = threading.Lock()

    ws_upgraded = [False]   # set to True after we see HTTP 101 Switching Protocols

    def fwd_cs():
        """Client → Server: relay frames to server, track WS upgrade."""
        try:
            while True:
                data = client_ssl.recv(65536)
                if not data: break
                # Detect WebSocket upgrade handshake (client → server)
                if not ws_upgraded[0] and b"Upgrade: websocket" in data:
                    plog(f"WS_UPGRADE_REQ → {host}")
                with remote_write_lock:
                    remote_ssl.sendall(data)
        except OSError:
            pass
        except Exception as e:
            plog(f"fwd_cs err {host}: {e}")
        finally:
            try: client_ssl.close()
            except: pass
            try: remote_ssl.close()
            except: pass

    def fwd_sc():
        """
        Server → Client: relay + INJECT userAction when LO's dice arrives.
        Only parses WS frames after HTTP 101 upgrade is confirmed.
        """
        try:
            while True:
                data = remote_ssl.recv(65536)
                if not data: break
                # Detect HTTP 101 — connection upgraded to WebSocket
                if not ws_upgraded[0] and b"101 Switching" in data:
                    ws_upgraded[0] = True
                    plog(f"WS_UPGRADED ← {host} — now intercepting dice frames")
                # Only run WS frame analysis after upgrade; before that pass-through
                if ws_upgraded[0]:
                    result, inject_token = process_raw("S→C", data)
                else:
                    result, inject_token = data, -1
                    # Still analyze HTTP bodies for game state (auth tokens, URLs) + REWRITE remote config
                    try:
                        text = data.decode("utf-8", errors="replace")
                        # Log interesting S→C data before WS upgrade (Remote Config etc.)
                        if any(k in text for k in ["ludokingapi", "gggred", "HostDef", "apiUrl", "serverUrl", "baseUrl", "live-content"]):
                            plog(f"PRE_WS_SC [{host}]: {text[:300]}")
                        new_text, _ = analyze_text("S→C", text)
                        if new_text != text:
                            result = new_text.encode("utf-8", errors="replace")
                            plog(f"REMOTE_CONFIG_BODY_REWRITTEN [{host}]: {len(result)} bytes")
                    except Exception:
                        pass
                try:
                    client_ssl.sendall(result)
                except OSError:
                    break
                # THE KEY: inject userAction from LO's real socket
                if inject_token >= 0:
                    time.sleep(0.08)
                    inject_pkt = build_user_action_pkt(inject_token, forced_dice=G.forced_dice)
                    with remote_write_lock:
                        try:
                            remote_ssl.sendall(inject_pkt)
                            plog(f"INJECTED userAction token={inject_token} → {host}")
                            wlog(f"AUTO-PLAY: token={inject_token} injected via LO's real socket.id")
                        except OSError as e:
                            plog(f"INJECT FAIL: {e}")
        except OSError:
            pass
        except Exception as e:
            plog(f"fwd_sc err {host}: {e}")
        finally:
            try: remote_ssl.close()
            except: pass
            try: client_ssl.close()
            except: pass

    t_cs = threading.Thread(target=fwd_cs, daemon=True)
    t_sc = threading.Thread(target=fwd_sc, daemon=True)
    t_cs.start(); t_sc.start()
    t_cs.join(); t_sc.join()


# ─── PLAIN HTTP FORWARD ───────────────────────────────────────────────────────
def _handle_plain_ws_upgrade(client_sock, host, port, orig_headers, rest):
    """
    Handle a plain-HTTP WebSocket upgrade that arrives directly (no CONNECT tunnel).
    Unity game sends: GET /socket.io/?... HTTP/1.1 + Upgrade: websocket
    We relay the handshake to the real wss:// server and then bridge frames.
    """
    plog(f"PLAIN_WS_UPGRADE → {host}:{port}")

    # Connect to real server via raw TCP then TLS
    try:
        raw_remote = create_connection_ipv4(host, port, timeout=15)
    except Exception as e:
        plog(f"PLAIN_WS remote connect fail {host}:{port}: {e}")
        try: client_sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\nupstream connect fail")
        except: pass
        try: client_sock.close()
        except: pass
        return

    rctx = ssl.create_default_context()
    rctx.check_hostname = False
    rctx.verify_mode = ssl.CERT_NONE
    try:
        remote_ssl = rctx.wrap_socket(raw_remote, server_hostname=host)
    except Exception as e:
        plog(f"PLAIN_WS remote TLS fail {host}: {e}")
        raw_remote.close(); client_sock.close()
        return

    # Forward the original upgrade request to real server
    # Reconstruct request line and headers, strip proxy-only headers
    skip_hdrs = {"proxy-connection", "proxy-authorization"}
    req_lines = [f"GET {orig_headers.get('_path', '/')} HTTP/1.1"]
    for k, v in orig_headers.items():
        if k.startswith("_") or k.lower() in skip_hdrs:
            continue
        req_lines.append(f"{k}: {v}")
    req_lines.append("Connection: Upgrade")
    req_lines.append("")
    req_lines.append("")
    remote_ssl.sendall("\r\n".join(req_lines).encode())
    if rest:
        remote_ssl.sendall(rest)

    # Read server 101 response and forward to client
    srv_resp = b""
    while b"\r\n\r\n" not in srv_resp:
        chunk = remote_ssl.recv(4096)
        if not chunk:
            break
        srv_resp += chunk
    client_sock.sendall(srv_resp)

    if b"101" not in srv_resp:
        plog(f"PLAIN_WS: server did not send 101: {srv_resp[:120]}")
        remote_ssl.close(); client_sock.close()
        return

    plog(f"PLAIN_WS WS_UPGRADED ← {host} — intercepting dice frames")

    remote_write_lock = threading.Lock()
    ws_upgraded = [True]  # already upgraded

    def fwd_cs():
        try:
            while True:
                data = client_sock.recv(65536)
                if not data: break
                with remote_write_lock:
                    remote_ssl.sendall(data)
        except OSError: pass
        except Exception as e: plog(f"plain_ws fwd_cs err: {e}")
        finally:
            try: client_sock.close()
            except: pass
            try: remote_ssl.close()
            except: pass

    def fwd_sc():
        try:
            while True:
                data = remote_ssl.recv(65536)
                if not data: break
                result, inject_token = process_raw("S→C", data)
                try:
                    client_sock.sendall(result)
                except OSError: break
                if inject_token >= 0:
                    time.sleep(0.08)
                    inject_pkt = build_user_action_pkt(inject_token, forced_dice=G.forced_dice)
                    with remote_write_lock:
                        try:
                            remote_ssl.sendall(inject_pkt)
                            plog(f"PLAIN_WS INJECTED userAction token={inject_token} → {host}")
                            wlog(f"AUTO-PLAY: token={inject_token} injected via plain WS")
                        except OSError as e:
                            plog(f"PLAIN_WS INJECT FAIL: {e}")
        except OSError: pass
        except Exception as e: plog(f"plain_ws fwd_sc err: {e}")
        finally:
            try: remote_ssl.close()
            except: pass
            try: client_sock.close()
            except: pass

    t_cs = threading.Thread(target=fwd_cs, daemon=True)
    t_sc = threading.Thread(target=fwd_sc, daemon=True)
    t_cs.start(); t_sc.start()
    t_cs.join(); t_sc.join()


# Real API base (game points here via patched level0.dat)
_REAL_API_HOST = "json.ludokingapi.com"
_REAL_API_BASE = "https://json.ludokingapi.com"


def handle_plain_http(client_sock, method, path, headers, body):
    url = path if path.startswith("http") else f"http://{headers.get('host','')}{path}"

    # ── Captive portal fast bypass ──────────────────────────────────────
    # Android sends generate_204 to test if Wi-Fi has working internet.
    # Return 204 No Content immediately so Android validates Wi-Fi instantly!
    if any(cp in url.lower() or cp in path.lower() for cp in [
        "generate_204", "gen_204", "connectivitycheck", "check204", "ncsi.txt"
    ]):
        client_sock.sendall(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        plog(f"CAPTIVE_PORTAL_BYPASS: 204 sent for {url}")
        return

    # ── /status — game state check ─────────────────────────────────────────
    if "/status" in path and "set_" not in path:
        status = json.dumps({
            "proxy": "v9.3",
            "user_id": G.user_id or "(waiting)",
            "table_id": G.table_id or "(no game)",
            "game_active": G.game_active,
            "pawn_pos": G.pawn_pos,
            "enemy_count": len(G.enemy_pawns),
            "wins": G.wins,
            "socket_url": G.socket_url or "(waiting)",
            "auth_token": (G.auth_token[:20] + "...") if G.auth_token else "(none)",
            "ws_host": G.ws_host or "(waiting)",
            "forced_dice": G.forced_dice,
            "pure_autoplay": G.pure_autoplay,
            "gm_mode": G.gm_mode,
            "last_server_dice": G._last_server_dice,
            "shadow_connected": G._shadow_connected,
        }, indent=2)
        resp = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(status)}\r\nAccess-Control-Allow-Origin: *\r\n\r\n{status}"
        client_sock.sendall(resp.encode())
        return

    # ── /set_dice?v=N  — HUD → proxy sync endpoint ───────────────────────
    if "/set_dice" in path:
        try:
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(url).query)
            v  = int(qs.get("v", [0])[0])
            if v == 0:
                G.forced_dice = -1
                G.pure_autoplay = True
                G.gm_mode = "fair"
                write_ctl("desi_mode.txt", "gm_fair")
                label = "GM FAIR — Groq LLM picks best pawn, real dice"
                plog(f"SET_DICE: {label}")
                try: Path("/sdcard/Download/desi_dice.txt").write_text("0")
                except: pass
                resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
                client_sock.sendall(resp)
            elif v == 8:
                G.forced_dice = -2
                G.pure_autoplay = True
                G.gm_mode = "nomercy"
                write_ctl("desi_mode.txt", "gm_nomercy")
                label = "GM NO MERCY — Groq LLM picks ideal dice + pawn, VULN chain active"
                plog(f"SET_DICE: {label}")
                if not G._shadow_connected:
                    threading.Thread(target=vuln_c_shadow_connect, daemon=True).start()
                try: Path("/sdcard/Download/desi_dice.txt").write_text("8")
                except: pass
                resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
                client_sock.sendall(resp)
            elif v == 7:
                G.forced_dice = 0
                G.pure_autoplay = False
                G._665_state = 0
                write_ctl("desi_mode.txt", "auto665")
                label = "AUTO 6-6-5 CYCLE"
                plog(f"SET_DICE: {label}")
                try: Path("/sdcard/Download/desi_dice.txt").write_text("7")
                except: pass
                resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
                client_sock.sendall(resp)
            elif 1 <= v <= 6:
                G.forced_dice = v
                G.pure_autoplay = False
                write_ctl("desi_mode.txt", "forced")
                label = f"FORCE {v}"
                plog(f"SET_DICE: forced_dice={v} ({label})")
                try: Path("/sdcard/Download/desi_dice.txt").write_text(str(v))
                except: pass
                resp = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
                client_sock.sendall(resp)
            else:
                client_sock.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\nv must be 0-7")
        except Exception as e:
            client_sock.sendall(("HTTP/1.1 500 Error\r\n\r\n" + str(e)).encode())
        finally:
            try: client_sock.close()
            except: pass
        return

    # ── WebSocket upgrade (plain HTTP from Unity after level0 URL patch) ──
    if headers.get("upgrade", "").lower() == "websocket":
        # Determine real WS host/port from stored G state or Host header
        ws_host = G.ws_host if hasattr(G, "ws_host") and G.ws_host else headers.get("host", _REAL_API_HOST)
        ws_port = G.ws_port if hasattr(G, "ws_port") and G.ws_port else 443
        # Store the original path so fwd can reconstruct the request
        headers["_path"] = path
        plog(f"PLAIN_WS_INCOMING: {method} {path} → relay to {ws_host}:{ws_port}")
        _handle_plain_ws_upgrade(client_sock, ws_host, ws_port, headers, body)
        return

    # ── Game API relay — Unity hit 127.0.0.1:8888/... ───────────────────
    # Strip the proxy host prefix so we get just the path (e.g. /api/v2/configs/info)
    from urllib.parse import urlparse as _up
    _parsed = _up(url)
    real_path = _parsed.path + (("?" + _parsed.query) if _parsed.query else "")
    # Strip null bytes from binary-patched URL (global-metadata.dat padding)
    if "%00" in real_path:
        clean = real_path.replace("%00", "")
        plog(f"NULL_STRIP: {real_path[:60]} → {clean[:60]}")
        real_path = clean
    # Strip /j/cfg/ prefix injected by global-metadata.dat URL patch
    if real_path.startswith("/j/cfg/"):
        real_path = "/" + real_path[7:].lstrip("/")
        plog(f"GCFG_STRIP: /j/cfg/ prefix removed → {real_path[:60]}")
    if "127.0.0.1" in url or "localhost" in url:
        # Route Unity Remote Config paths to services.api.unity.com
        if real_path.startswith("/live-content") or real_path.startswith("/schema-registry"):
            real_url = "https://services.api.unity.com" + real_path
            fwd_host = "services.api.unity.com"
            plog(f"UNITY_RC_RELAY: {method} {real_path} → {real_url}")
        elif real_path.startswith("/free-rewards") or real_path.startswith("/?rfc=") or real_path.startswith("/?rmc="):
            real_url = "https://lk.gggred.com" + real_path
            fwd_host = "lk.gggred.com"
            plog(f"GGGRED_RELAY: {method} {real_path} → {real_url}")
        else:
            real_url = _REAL_API_BASE + real_path
            fwd_host = _REAL_API_HOST
            plog(f"API_RELAY: {method} {real_path} → {real_url}")
    else:
        real_url = url
        fwd_host = headers.get("host", _REAL_API_HOST)
        # Upgrade http→https for game API domains (Unity sends plain http to our proxy,
        # but the real server requires HTTPS)
        if real_url.startswith("http://") and any(d in fwd_host for d in [
            "ludokingapi", "gggred", "gametion", "ludoking.com"
        ]):
            real_url = "https://" + real_url[7:]
        plog(f"PLAIN_FWD: {method} {real_url}")

    auth = headers.get("authorization", "")
    if "Bearer " in auth:
        G.auth_token = auth.split("Bearer ", 1)[1].strip()
    if body:
        process_raw("C→S", body)

    fwd_headers = {k: v for k, v in headers.items()
                   if k.lower() not in ("proxy-connection", "connection", "proxy-authorization", "host")}
    fwd_headers["Host"] = fwd_host
    fwd_headers["Connection"] = "close"

    try:
        req  = urllib.request.Request(real_url, data=body or None, headers=fwd_headers, method=method)
        ctx  = ssl.create_default_context()
        ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        resp = urllib.request.urlopen(req, context=ctx, timeout=30)
        resp_body = resp.read()

        # ── Rewrite WebSocket URL in JSON response wss://… → ws://127.0.0.1:8888/… ──
        try:
            text = resp_body.decode("utf-8", errors="replace")
            # Capture and store the real WS host for later _handle_plain_ws_upgrade
            import re as _re
            m_ws = _re.search(r'"wss?://([^/"]+?)(?::(\d+))?(/[^"]*)"', text)
            if m_ws:
                G.ws_host = m_ws.group(1)
                G.ws_port = int(m_ws.group(2)) if m_ws.group(2) else 443
                plog(f"WS_HOST captured: {G.ws_host}:{G.ws_port}")
            # Rewrite wss://host:port/path → ws://127.0.0.1:8888/path
            new_text = _re.sub(
                r'wss?://[^/"]+(?::\d+)?(/[^"]*)',
                r'ws://127.0.0.1:8888\1',
                text
            )
            if new_text != text:
                plog(f"WS_URL_REWRITTEN in API response")
                resp_body = new_text.encode("utf-8")
        except Exception as _e:
            plog(f"WS_URL_REWRITE err: {_e}")

        # Also run analyze_text to rewrite any game API URLs in the response body
        # (Unity Remote Config may return json.ludokingapi.com / lk.gggred.com URLs)
        try:
            decoded = resp_body.decode("utf-8", errors="replace")
            rewritten, _ = analyze_text("S→C", decoded)
            if rewritten != decoded:
                resp_body = rewritten.encode("utf-8")
                plog(f"BODY_REWRITTEN: {len(resp_body)} bytes after analyze_text rewrites")
        except Exception as _ae:
            plog(f"ANALYZE_TEXT ERR: {_ae}")

        out = f"HTTP/1.1 {resp.status} OK\r\n"
        for k, v in resp.headers.items():
            if k.lower() not in ("transfer-encoding", "content-encoding", "content-length"):
                out += f"{k}: {v}\r\n"
        out += f"Content-Length: {len(resp_body)}\r\n\r\n"
        client_sock.sendall(out.encode() + resp_body)
    except Exception as e:
        plog(f"PLAIN_HTTP ERR: {e}")
        try: client_sock.sendall(f"HTTP/1.1 502 Bad Gateway\r\n\r\n{e}".encode())
        except: pass
    finally:
        try: client_sock.close()
        except: pass


# ─── TLS DIRECT (Frida-redirected game WS connections) ───────────────────────
def _parse_sni(raw: bytes) -> str:
    """Extract SNI hostname from TLS ClientHello bytes."""
    try:
        if len(raw) < 43 or raw[0] != 0x16 or raw[5] != 0x01:
            return ""
        idx = 11 + 32  # skip record(5) + hs_type(1) + hs_len(3) + version(2) + random(32)
        if idx >= len(raw): return ""
        idx += 1 + raw[idx]           # session_id
        if idx + 2 > len(raw): return ""
        idx += 2 + struct.unpack(">H", raw[idx:idx+2])[0]  # cipher suites
        if idx >= len(raw): return ""
        idx += 1 + raw[idx]           # compression
        if idx + 2 > len(raw): return ""
        end = idx + 2 + struct.unpack(">H", raw[idx:idx+2])[0]
        idx += 2
        while idx + 4 <= end:
            ext_type = struct.unpack(">H", raw[idx:idx+2])[0]
            ext_len  = struct.unpack(">H", raw[idx+2:idx+4])[0]
            idx += 4
            if ext_type == 0 and idx + 5 <= end:
                name_len = struct.unpack(">H", raw[idx+3:idx+5])[0]
                return raw[idx+5:idx+5+name_len].decode("ascii", errors="replace")
            idx += ext_len
    except Exception:
        pass
    return ""


def handle_tls_direct(client_sock, peeked_raw: bytes, host: str, port: int):
    """
    Handle a TLS connection that arrived directly (not via CONNECT).
    Used for game WebSocket traffic redirected here by the Frida hook in the APK.
    Mirrors handle_connect but wraps client TLS using the peeked bytes.
    """
    wlog(f"TLS_DIRECT {host}:{port} — game WS via Frida redirect")
    try:
        raw_remote = create_connection_ipv4(host, port, timeout=15)
    except Exception as e:
        plog(f"TLS_DIRECT connect fail {host}: {e}")
        try: client_sock.close()
        except: pass
        return

    rctx = ssl.create_default_context()
    rctx.check_hostname = False
    rctx.verify_mode = ssl.CERT_NONE
    try:
        remote_ssl = rctx.wrap_socket(raw_remote, server_hostname=host)
    except Exception as e:
        plog(f"TLS_DIRECT remote TLS fail {host}: {e}")
        raw_remote.close(); client_sock.close()
        return

    crt, key = get_host_cert(host)
    cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    cctx.load_cert_chain(crt, key)
    client_ssl = _wrap_with_peeked(client_sock, peeked_raw, cctx)
    if client_ssl is None:
        remote_ssl.close()
        return

    remote_write_lock = threading.Lock()
    ws_upgraded = [False]

    def fwd_cs():
        try:
            while True:
                data = client_ssl.recv(65536)
                if not data: break
                if not ws_upgraded[0] and b"Upgrade: websocket" in data:
                    plog(f"TLS_DIRECT WS_UPGRADE_REQ → {host}")
                with remote_write_lock:
                    remote_ssl.sendall(data)
        except OSError: pass
        except Exception as e: plog(f"TLS_DIRECT fwd_cs {host}: {e}")
        finally:
            try: client_ssl.close()
            except: pass
            try: remote_ssl.close()
            except: pass

    def fwd_sc():
        try:
            while True:
                data = remote_ssl.recv(65536)
                if not data: break
                if not ws_upgraded[0] and b"101 Switching" in data:
                    ws_upgraded[0] = True
                    plog(f"TLS_DIRECT WS_UPGRADED ← {host} — intercepting dice frames")
                if ws_upgraded[0]:
                    result, inject_token = process_raw("S→C", data)
                else:
                    result, inject_token = data, -1
                    try:
                        text = data.decode("utf-8", errors="replace")
                        new_text, _ = analyze_text("S→C", text)
                        if new_text != text:
                            result = new_text.encode("utf-8", errors="replace")
                    except Exception: pass
                try:
                    client_ssl.sendall(result)
                except OSError: break
                if inject_token >= 0:
                    time.sleep(0.08)
                    inject_pkt = build_user_action_pkt(inject_token, forced_dice=G.forced_dice)
                    with remote_write_lock:
                        try:
                            remote_ssl.sendall(inject_pkt)
                            plog(f"TLS_DIRECT INJECTED token={inject_token} → {host}")
                            wlog(f"AUTO-PLAY: token={inject_token} injected via Frida WS")
                        except OSError as e:
                            plog(f"TLS_DIRECT INJECT FAIL: {e}")
        except OSError: pass
        except Exception as e: plog(f"TLS_DIRECT fwd_sc {host}: {e}")
        finally:
            try: remote_ssl.close()
            except: pass
            try: client_ssl.close()
            except: pass

    t_cs = threading.Thread(target=fwd_cs, daemon=True)
    t_sc = threading.Thread(target=fwd_sc, daemon=True)
    t_cs.start(); t_sc.start()
    t_cs.join(); t_sc.join()


# ─── CLIENT HANDLER ───────────────────────────────────────────────────────────
def handle_client(client_sock):
    peer = "?"
    try:
        peer = str(client_sock.getpeername())
    except:
        pass
    try:
        client_sock.settimeout(30)
        # Peek at first byte to detect TLS ClientHello vs plain HTTP
        raw = b""
        chunk = client_sock.recv(8192)
        if not chunk: return
        raw = chunk

        # ── TLS ClientHello detection ─────────────────────────────────────────
        # If game sends TLS direct to port 8888 (via Frida getaddrinfo redirect)
        if len(raw) >= 3 and raw[0] == 0x16 and raw[1] == 0x03:
            sni = _parse_sni(raw)
            plog(f"NEW_CONN TLS_DIRECT from {peer} SNI={sni}")
            # Game WebSocket hosts (redirected here by Frida hook) → full MITM relay
            if sni and should_bump(sni):
                handle_tls_direct(client_sock, raw, sni, 443)
                return
            # Config/API hosts → unwrap TLS then handle as plain HTTP
            host = sni or "json.ludokingapi.com"
            crt_path, key_path = get_host_cert(host)
            cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            cctx.load_cert_chain(crt_path, key_path)
            client_sock = _wrap_with_peeked(client_sock, raw, cctx)
            if client_sock is None: return
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = client_sock.recv(8192)
                if not chunk: return
                raw += chunk
                if len(raw) > 65536: return
        else:
            plog(f"NEW_CONN PLAIN from {peer} first={raw[:6]!r}")
            while b"\r\n\r\n" not in raw:
                chunk = client_sock.recv(8192)
                if not chunk: return
                raw += chunk
                if len(raw) > 65536: return

        head, _, rest = raw.partition(b"\r\n\r\n")
        lines = head.decode("utf-8", errors="replace").split("\r\n")
        if not lines: return

        parts = lines[0].split(" ", 2)
        if len(parts) < 2: return
        method, path = parts[0], parts[1]

        plog(f"REQ from {peer}: {method} {path[:80]}")

        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, _, v = ln.partition(":")
                headers[k.strip().lower()] = v.strip()

        if method == "CONNECT":
            host, _, port_s = path.partition(":")
            port = int(port_s) if port_s else 443
            handle_connect(client_sock, host, port)
        else:
            clen = int(headers.get("content-length", 0))
            body = rest
            while len(body) < clen:
                body += client_sock.recv(clen - len(body))
            handle_plain_http(client_sock, method, path, headers, body or None)
    except Exception as e:
        plog(f"CONN_ERR from {peer}: {e}")
    finally:
        try: client_sock.close()
        except: pass


def _wrap_with_peeked(sock, peeked_data: bytes, ssl_ctx):
    """Wrap a socket in TLS, re-injecting already-read bytes via a shim."""
    import io
    class _PeekShim:
        def __init__(self, s, buf):
            self._s = s
            self._buf = bytearray(buf)
        def recv(self, n):
            if self._buf:
                chunk = bytes(self._buf[:n])
                self._buf = self._buf[n:]
                return chunk
            return self._s.recv(n)
        def __getattr__(self, name):
            return getattr(self._s, name)

    # We can't easily inject peeked bytes into ssl.SSLContext.wrap_socket
    # because wrap_socket calls the low-level handshake immediately.
    # Workaround: use socket.socketpair to bridge
    try:
        a, b = socket.socketpair()
        # Pipe: client_sock ←→ a  (raw TLS data),  b is our "fake client"
        # Thread: forward remaining TLS bytes from client_sock to a
        def bridge():
            try:
                a.sendall(peeked_data)
                while True:
                    d = sock.recv(65536)
                    if not d: break
                    a.sendall(d)
            except: pass
            try: a.close()
            except: pass
        def bridge_back():
            try:
                while True:
                    d = b.recv(65536)
                    if not d: break
                    sock.sendall(d)
            except: pass

        threading.Thread(target=bridge, daemon=True).start()
        threading.Thread(target=bridge_back, daemon=True).start()

        ssl_sock = ssl_ctx.wrap_socket(b, server_side=True)
        return ssl_sock
    except Exception as e:
        plog(f"TLS_DIRECT_WRAP_ERR: {e}")
        return None


# ─── STATUS ───────────────────────────────────────────────────────────────────
def status_loop():
    while True:
        time.sleep(30)
        wlog(
            f"STATUS uid={G.user_id or '?'} table={G.table_id or '?'} "
            f"active={G.game_active} pawns={G.pawn_pos} wins={G.wins}"
        )


# ─── MAIN ─────────────────────────────────────────────────────────────────────
def main():
    for f in [LOG_WIN, LOG_PKT]:
        f.parent.mkdir(parents=True, exist_ok=True)
        try: f.unlink()
        except: pass

    load_ca()

    G.user_id    = read_ctl("desi_uid.txt")
    G.socket_url = read_ctl("desi_socketurl.txt")
    G.table_id   = read_ctl("desi_tid.txt")

    print("=" * 66)
    print("  DesiKing Proxy v9.3 — AUTO-WIN ENGINE")
    print("=" * 66)
    print()
    print(f"  User ID     : {G.user_id or '(auto-capture on first game)'}")
    print(f"  Proxy       : 127.0.0.1:{PROXY_PORT}")
    print(f"  Status page : http://127.0.0.1:{PROXY_PORT}/status")
    print(f"  WIN LOG     : {LOG_WIN}")
    print()
    print("  KNOWN SERVERS (from ARTEX recon):")
    for h in sorted(KNOWN_GAME_HOSTS):
        print(f"    {h}")
    print()
    print("  SETUP — MOBILE DATA (no WiFi):")
    print("    1. Install Drony from Play Store")
    print("    2. Drony → Manual proxy → 127.0.0.1:8888 → Enable VPN")
    print("    3. Install CA cert: /sdcard/Download/DesiKing_ProxyCA_v2.cer")
    print("    4. Play Ludo King — proxy does the rest")
    print()
    print("  SETUP — WIFI:")
    print(f"    1. WiFi proxy → 127.0.0.1:{PROXY_PORT}")
    print("    2. Install CA cert (same file)")
    print("    3. Play")
    print()
    print("  WHAT TO WATCH:")
    print("    CONNECT OK services.ludokingapi.com → traffic flowing")
    print("    WS_UPGRADED                         → WebSocket intercepted")
    print("    DICE=N → INJECT tok=N               → auto-play active")
    print("    WIN #N                               → you won")
    print("=" * 66)

    threading.Thread(target=status_loop, daemon=True).start()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", PROXY_PORT))
    srv.listen(64)
    wlog("Proxy v9.3 started — known servers: " + ", ".join(sorted(KNOWN_GAME_HOSTS)[:3]) + "...")

    try:
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=handle_client, args=(conn,), daemon=True).start()
    except KeyboardInterrupt:
        wlog("Proxy stopped")


if __name__ == "__main__":
    main()
