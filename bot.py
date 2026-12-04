import hashlib
import json
import math
import random
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from curl_cffi import requests
from eth_account import Account
from eth_account.messages import encode_defunct

from utils.banner import show_banner

ROOT = Path(__file__).resolve().parent

RESET  = "\033[0m"
BOLD   = "\033[1m"
RED    = "\033[91m"
GREEN  = "\033[92m"
YELLOW = "\033[93m"

MY_PROJECT = "TitanX Testnet"
BASE_URL   = "https://testnet-api.titanx.cc"
REF_CODE   = "C9009B05E7"

FAUCET_FLOOR    = 2000.0
FAUCET_COOLDOWN = 3600

HEADERS_BASE = {
    "accept": "*/*",
    "accept-encoding": "identity",
    "accept-language": "en-US,en;q=0.9",
    "cache-control": "no-cache",
    "content-type": "application/json",
    "origin": "https://testnet.titanx.cc",
    "pragma": "no-cache",
    "priority": "u=1, i",
    "referer": "https://testnet.titanx.cc/",
    "sec-ch-ua": '"Firefox";v="135", "Not?A_Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
}


LIVE_ROWS = {}
LIVE_ORDER = []
LIVE_DRAWN = 0
LIVE_LOCK = threading.Lock()


def live_tty():
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def live_paint_locked():
    global LIVE_DRAWN
    rows = [LIVE_ROWS[key] for key in LIVE_ORDER if key in LIVE_ROWS]
    out = []
    if LIVE_DRAWN:
        out.append(f"\x1b[{LIVE_DRAWN}A")
    for text in rows:
        out.append("\x1b[2K" + text + "\n")
    spare = LIVE_DRAWN - len(rows)
    if spare > 0:
        out.append("\x1b[2K\n" * spare)
        out.append(f"\x1b[{spare}A")
    if out:
        sys.stdout.write("".join(out))
        sys.stdout.flush()
    LIVE_DRAWN = len(rows)


def live_clear_locked():
    global LIVE_DRAWN
    if LIVE_DRAWN:
        sys.stdout.write(f"\x1b[{LIVE_DRAWN}A")
        sys.stdout.write("\x1b[2K\n" * LIVE_DRAWN)
        sys.stdout.write(f"\x1b[{LIVE_DRAWN}A")
        sys.stdout.flush()
    LIVE_DRAWN = 0
    LIVE_ROWS.clear()
    LIVE_ORDER.clear()


def close_live():
    with LIVE_LOCK:
        live_clear_locked()


def announce_stopped():
    close_live()
    with LIVE_LOCK:
        sys.stdout.write(f"\n{RED}{BOLD}Script stopped by user.{RESET}\n")
        sys.stdout.flush()


def live_for(lane, msg):
    key = lane or ""
    row = f"{YELLOW}{BOLD}{msg}{RESET}"
    with LIVE_LOCK:
        if LIVE_ROWS.get(key) == row:
            return
        if key not in LIVE_ROWS:
            LIVE_ORDER.append(key)
        LIVE_ROWS[key] = row
        if live_tty():
            live_paint_locked()
        else:
            sys.stdout.write(row + "\n")
            sys.stdout.flush()


def live_warn(lane, msg):
    live_for(lane, msg)


def emit_line(paint, msg):
    with LIVE_LOCK:
        live_clear_locked()
        sys.stdout.write(f"{paint}{BOLD}{msg}{RESET}\n")
        sys.stdout.flush()


def log_green(msg):
    emit_line(GREEN, msg)


def log_yellow(msg):
    emit_line(YELLOW, msg)


def log_red(msg):
    emit_line(RED, msg)


STOP_EVENT = threading.Event()
SLEEP_SECONDS = 20


def install_interrupt_handler():
    def handler(signum, frame):
        STOP_EVENT.set()
    try:
        signal.signal(signal.SIGINT, handler)
        signal.signal(signal.SIGTERM, handler)
    except Exception:
        pass


def interruptible_sleep(seconds):
    deadline = time.monotonic() + seconds
    while not STOP_EVENT.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.25, remaining))
    return True


def wait_flat(seconds):
    return interruptible_sleep(seconds)


def countdown(seconds, label):
    total = max(0, int(seconds))
    if not live_tty():
        with LIVE_LOCK:
            live_clear_locked()
            sys.stdout.write(f"{YELLOW}{BOLD}{label} {total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}{RESET}\n")
            sys.stdout.flush()
        interruptible_sleep(total)
        return
    remaining = total
    while remaining > 0 and not STOP_EVENT.is_set():
        frame = f"{YELLOW}{BOLD}{label} {remaining // 3600:02d}:{(remaining % 3600) // 60:02d}:{remaining % 60:02d}{RESET}"
        with LIVE_LOCK:
            live_clear_locked()
            sys.stdout.write("\x1b[2K\r" + frame)
            sys.stdout.flush()
        interruptible_sleep(1)
        remaining -= 1
    with LIVE_LOCK:
        sys.stdout.write("\x1b[2K\r")
        sys.stdout.flush()


def pnl_figure(amount):
    return f"{pnl_color(amount)}{BOLD}{amount:+.2f} USDCX{RESET}{YELLOW}{BOLD}"


def clean_text(value, fallback):
    text = "" if value is None else str(value)
    for symbol in "[]|#!@$%^&*()-":
        text = text.replace(symbol, " ")
    text = " ".join(text.split())
    return text if text else fallback


def pnl_color(value):
    return GREEN if value >= 0 else RED


def mask_proxy(proxy_url):
    try:
        value = proxy_url.split("://")[-1]
        after_at = value.split("@")[-1]
        host_part = after_at.split(":")[0]
        port_part = after_at.split(":")[1] if ":" in after_at else ""
        octets = host_part.split(".")
        if len(octets) == 4:
            masked_host = f"{octets[0]}*****{octets[3]}"
        elif len(host_part) > 4:
            masked_host = f"{host_part[:2]}*****{host_part[-2:]}"
        else:
            masked_host = "***"
        suffix = f":{port_part}" if port_part else ""
        return f"http://user:pass@{masked_host}{suffix}"
    except Exception:
        return "http://user:pass@***:***"


def load_config():
    try:
        with open(ROOT / "config.json") as handle:
            return json.load(handle)
    except Exception:
        return {"settings": {"sleep_seconds": 20}}


def load_private_key():
    try:
        lines = open(ROOT / ".env").read().splitlines()
    except Exception:
        return None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip() != "PRIVATEKEY":
            continue
        value = value.strip().strip('"').strip("'")
        if re.fullmatch(r"(0x)?[0-9a-fA-F]{64}", value):
            return value if value.startswith("0x") else f"0x{value}"
    return None


def load_proxies():
    try:
        return [l.strip() for l in open(ROOT / "proxy.txt").readlines() if l.strip()]
    except Exception:
        return []


def get_proxy(proxies, idx):
    if not proxies:
        return None
    return proxies[idx % len(proxies)]


def kv(key, value):
    return f"{key}:".ljust(14) + str(value)


def iso_ts(ms):
    dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    base = dt.strftime("%Y-%m-%dT%H:%M:%S")
    frac = f"{ms % 1000:03d}".rstrip("0")
    return f"{base}.{frac}Z" if frac else f"{base}Z"


def decimal(value):
    text = str(value).strip()
    match = re.fullmatch(r"(-?)(\d*)(?:\.(\d*))?", text)
    if not match or (match.group(2) == "" and not match.group(3)):
        raise ValueError(f"invalid decimal {value}")
    sign, whole, frac = match.group(1), match.group(2), match.group(3) or ""
    if len(frac) > 10:
        raise ValueError(f"decimal {value} has more than 10 fractional digits")
    whole = re.sub(r"^0+(?=\d)", "", whole) or "0"
    frac = frac.ljust(10, "0")
    if whole == "0" and re.fullmatch(r"0*", frac):
        sign = ""
    return f"{sign}{whole}.{frac}"


FAILURE_SENTENCES = {
    "session_too_long": "the session lifetime was above the allowed ceiling",
    "session_cap_too_high": "the session notional cap was above the allowed ceiling",
    "bad_version": "the request protocol version was outdated",
    "rate_limited": "the server asked us to slow down",
    "token_reused": "the challenge token had already been used",
    "bad_challenge": "the challenge token was not accepted",
    "wrong_deployment": "the deployment identifier was not the expected one",
    "party_unbound": "no party was bound to this wallet",
    "invalid_leverage": "the leverage value was outside the allowed band",
    "leverage_not_flat": "leverage cannot change while a position is open",
    "price_out_of_band": "the price sat outside the allowed band",
    "no_position": "no open position was found to close",
    "position_cap": "the position size was above the allowed cap",
    "position_cap_exceeded": "the position size was above the allowed cap",
    "notional_cap": "the order notional was above the allowed cap",
    "notional_cap_exceeded": "the order notional was above the allowed cap",
    "engine_session_rejected": "the engine refused the trading session",
    "challenge_unavailable": "the exchange answered the auth challenge without a payload",
}


def failure_sentence(error):
    detail = error.detail().lower()
    for key in FAILURE_SENTENCES:
        if key in detail:
            return FAILURE_SENTENCES[key]
    return "the exchange refused this request"


CLOCK_LIMIT_MS = 172800000
CLOCK_DEADBAND_MS = 5000
CLOCK_SKEW_MS = 0


def now_ms():
    return int(time.time() * 1000) + CLOCK_SKEW_MS


def size_str(value):
    text = f"{float(value):.8f}".rstrip("0")
    return text[:-1] if text.endswith(".") else text


def canon_query(query):
    if not query:
        return ""
    text = query[1:] if query.startswith("?") else query
    if not text:
        return ""
    segments = [s for s in text.split("&") if s]
    if not segments:
        return ""
    return "&".join(sorted(segments, key=lambda s: s.split("=")[0].encode()))


def body_hash(body):
    if body is None or len(body) == 0:
        return "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    return hashlib.sha256(body.encode()).hexdigest()


class TitanError(Exception):
    def __init__(self, status, code, payload=None, message="", request_id="", retry_after=0):
        super().__init__(f"HTTP {status} {code}".strip())
        self.status = status
        self.code = code
        self.payload = payload
        self.message = message
        self.request_id = request_id
        self.retry_after = retry_after

    def detail(self):
        code = str(self.code or self.status)
        reason = ""
        if isinstance(self.payload, dict):
            error = self.payload.get("error")
            if isinstance(error, dict):
                details = error.get("details")
                if isinstance(details, dict):
                    reason = str(details.get("reason") or "")
        parts = [code]
        if reason and reason != code:
            parts.append(reason)
        if self.message:
            parts.append(self.message)
        return ": ".join(parts)


def parse_response(response):
    try:
        payload = response.json()
    except Exception:
        payload = None
    if response.status_code >= 400:
        code = ""
        message = ""
        request_id = ""
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                code = error.get("code") or ""
                message = error.get("message") or ""
            if not code:
                code = payload.get("code") or ""
            if not message:
                message = payload.get("message") or ""
            request_id = payload.get("requestId") or ""
        retry_after = 0
        if isinstance(payload, dict):
            raw_body_retry = payload.get("retryAfterSeconds")
            if raw_body_retry is None and isinstance(payload.get("error"), dict):
                raw_body_retry = payload["error"].get("retryAfterSeconds")
            if raw_body_retry is not None:
                try:
                    retry_after = int(float(raw_body_retry))
                except (TypeError, ValueError):
                    retry_after = 0
        if not retry_after:
            raw_retry = response.headers.get("Retry-After") if response.headers else None
            if raw_retry is not None and str(raw_retry).strip().isdigit():
                retry_after = int(str(raw_retry).strip())
        raise TitanError(response.status_code, str(code), payload, str(message), str(request_id), retry_after)
    return payload if payload is not None else {}


def unsigned_call(method, path, body=None, query="", proxy=None, timeout=30):
    text = json.dumps(body, separators=(",", ":")) if body is not None else None
    proxies = {"http": proxy, "https": proxy} if proxy else None
    started_ms = int(time.time() * 1000)
    response = requests.request(
        method,
        f"{BASE_URL}{path}{query}",
        data=text,
        headers=HEADERS_BASE,
        proxies=proxies,
        timeout=timeout,
        impersonate="firefox135",
    )
    ended_ms = int(time.time() * 1000)
    clock_sample(response, started_ms, ended_ms)
    return parse_response(response)


def clock_sample(response, started_ms, ended_ms):
    global CLOCK_SKEW_MS
    try:
        header = response.headers.get("date")
    except Exception:
        return
    if not header:
        return
    try:
        server_ms = int(datetime.strptime(header, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=timezone.utc).timestamp() * 1000)
    except Exception:
        return
    offset = server_ms - (started_ms + ended_ms) // 2
    if abs(offset) > CLOCK_LIMIT_MS:
        return
    CLOCK_SKEW_MS = 0 if abs(offset) < CLOCK_DEADBAND_MS else int(offset)


class Session:
    def __init__(self, session_id, signer_key, proxy):
        self.session_id = session_id
        self.key = signer_key
        self.proxy = proxy
        self.nonces = {}
        self.cooldowns = {}
        self.lock = threading.RLock()
        self.faucet_lock = threading.Lock()

    def nonce(self, lane):
        with self.lock:
            value = max(self.nonces.get(lane, 0) + 1, now_ms())
            self.nonces[lane] = value
            return value

    def request_headers(self, method, path, query, body):
        nonce = self.nonce("request")
        ts = iso_ts(now_ms())
        message = "\n".join([
            "Daml-Perp-Request v=2",
            "aud: rest",
            f"origin: {BASE_URL}",
            f"session: {self.session_id}",
            "conn: ",
            f"method: {method}",
            f"path: {path}",
            f"query: {canon_query(query)}",
            f"body: {body_hash(body)}",
            f"ts: {ts}",
            f"nonce: {nonce}",
            "expires: ",
        ])
        return {
            "X-Session-Id": self.session_id,
            "X-Request-Ts": ts,
            "X-Request-Nonce": str(nonce),
            "X-Request-Sig": self.key.sign(message.encode()).hex(),
        }

    def call(self, method, path, body=None, query="", timeout=30):
        text = json.dumps(body, separators=(",", ":")) if body is not None else None
        headers = dict(HEADERS_BASE)
        headers.update(self.request_headers(method, path, query, text))
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        started_ms = int(time.time() * 1000)
        response = requests.request(
            method,
            f"{BASE_URL}{path}{query}",
            data=text,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            impersonate="firefox135",
        )
        ended_ms = int(time.time() * 1000)
        clock_sample(response, started_ms, ended_ms)
        return parse_response(response)


def signed_call(session, method, path, canon, payload, query=""):
    body = json.dumps(payload, separators=(",", ":"))
    headers = dict(HEADERS_BASE)
    headers.update(session.request_headers(method, path, query, body))
    headers["X-Session-Sig"] = session.key.sign(canon.encode()).hex()
    proxies = {"http": session.proxy, "https": session.proxy} if session.proxy else None
    started_ms = int(time.time() * 1000)
    response = requests.request(
        method,
        f"{BASE_URL}{path}{query}",
        data=body,
        headers=headers,
        proxies=proxies,
        timeout=30,
        impersonate="firefox135",
    )
    ended_ms = int(time.time() * 1000)
    clock_sample(response, started_ms, ended_ms)
    return parse_response(response)


def fetch_challenge(proxy):
    attempts = 0
    while True:
        try:
            return unsigned_call("GET", "/v1/auth/challenge", proxy=proxy)
        except TitanError as error:
            detail = error.detail().lower()
            if "rate" not in detail or attempts >= 2:
                raise
            attempts += 1
            time.sleep(error.retry_after or 20)


def authorize(wallet_key, session_key, proxy):
    public_hex = session_key.public_key().public_bytes_raw().hex()
    account = Account.from_key(wallet_key)
    caps = [1000000, 100000, 10000]
    last = None
    for cap in caps:
        challenge = fetch_challenge(proxy)
        challenge_value = str(challenge.get("challenge") or "")
        deployment_value = str(challenge.get("deployment") or "")
        if not challenge_value or not deployment_value:
            raise TitanError(0, "challenge_unavailable", challenge, "the server answered the auth challenge without a usable payload", "", 5)
        expiry_ms = now_ms() + 604800000 - 600000
        message = "\n".join([
            "Daml-Perp-Session-Auth v=3",
            kv("scheme", "evm"),
            kv("credential", account.address.lower()),
            kv("sessionPubKey", public_hex),
            kv("expiry", iso_ts(expiry_ms)),
            kv("maxNotional", decimal(cap)),
            kv("userNonce", str(now_ms() * 1000000)),
            kv("label", ""),
            kv("scope", "full"),
            kv("deployment", deployment_value),
            kv("challenge", challenge_value),
        ])
        signature = Account.sign_message(
            encode_defunct(text=message), private_key=wallet_key
        ).signature.hex()
        if signature.startswith("0x"):
            signature = signature[2:]
        try:
            return unsigned_call(
                "POST",
                "/v1/auth/session",
                {
                    "v": 3,
                    "scheme": "evm",
                    "message": message,
                    "signature": signature,
                },
                proxy=proxy,
            )
        except TitanError as error:
            last = error
            detail = error.detail().lower()
            if "cap" not in detail and "rate" not in detail:
                raise
            time.sleep(error.retry_after or 20)
            if "cap" not in detail:
                raise
    raise last


def fetch_markets(proxy):
    return unsigned_call("GET", "/v1/markets", proxy=proxy)


def fetch_mark(session, market):
    return session.call("GET", f"/v1/markets/{market}/mark")


def fetch_balance(session):
    return session.call("GET", "/v1/me/balance")


def account_party(session):
    try:
        data = fetch_balance(session)
    except TitanError as error:
        if str(error.code) in ("party_unbound", "unauthorized", "forbidden"):
            return None
        raise
    return data.get("userParty")


def fetch_positions(session):
    data = session.call("GET", "/v1/me/positions", query="?limit=50")
    return data.get("items") or []


def set_leverage(session, market, leverage):
    nonce = session.nonce("leverage")
    ts = iso_ts(now_ms())
    canon = "\n".join([
        "Daml-Perp-Leverage v=2",
        kv("sessionId", session.session_id),
        kv("market", market),
        kv("leverage", leverage),
        kv("ifFlat", "false"),
        kv("nonce", str(nonce)),
        kv("ts", ts),
    ])
    return signed_call(
        session,
        "PUT",
        f"/v1/me/leverage/{market}",
        canon,
        {"v": 2, "ifFlat": False, "market": market, "leverage": leverage, "nonce": nonce, "ts": ts},
    )


def slip_price(price, side, slippage_pct, sz_decimals):
    if price <= 0 or slippage_pct < 0:
        return None
    target = price * (1 + slippage_pct) if side == "buy" else price * (1 - slippage_pct)
    if target <= 0:
        return None
    cap = max(0, 6 - sz_decimals)
    digits = 4 - math.floor(math.log10(target))
    step = max(0, min(cap, digits))
    factor = 10 ** step
    target = math.floor(target * factor) / factor if side == "buy" else math.ceil(target * factor) / factor
    return target if target > 0 else None


def tick_step(price):
    if price <= 0:
        return 0.1
    digits = math.floor(math.log10(price)) + 1
    return max(10 ** (digits - 5), 0.1)


def grid_trigger(level, price, mark, guard, want_above):
    step = tick_step(max(price, mark))
    if want_above:
        target = max(level, max(price, mark) + guard)
        return round(math.ceil(target / step) * step, 10)
    target = min(level, min(price, mark) - guard)
    return round(math.floor(target / step) * step, 10)


def place_order(session, market, side, size, price, tif, reduce_only, take_profit, stop_loss, leverage=None):
    nonce = session.nonce("order")
    ts = iso_ts(now_ms())
    tp_trigger = (take_profit or {}).get("trigger") or 0
    sl_trigger = (stop_loss or {}).get("trigger") or 0
    canon = "\n".join([
        "Daml-Perp-Order v=3",
        kv("sessionId", session.session_id),
        kv("market", market),
        kv("side", side),
        kv("type", "limit"),
        kv("size", decimal(size)),
        kv("price", decimal(price)),
        kv("tif", tif),
        kv("asMarket", "false"),
        kv("reduceOnly", "true" if reduce_only else "false"),
        kv("leverage", "" if leverage is None else str(leverage)),
        kv("tpTrigger", decimal(tp_trigger)),
        kv("tpLimit", decimal(0)),
        kv("tpSize", decimal(0)),
        kv("slTrigger", decimal(sl_trigger)),
        kv("slLimit", decimal(0)),
        kv("slSize", decimal(0)),
        kv("clientOrderId", ""),
        kv("nonce", str(nonce)),
        kv("ts", ts),
    ])
    payload = {
        "v": 3,
        "market": market,
        "side": side,
        "type": "limit",
        "size": size_str(size),
        "price": size_str(price),
        "tif": tif,
    }
    if reduce_only:
        payload["reduceOnly"] = True
    if leverage is not None:
        payload["leverage"] = leverage
    if take_profit:
        payload["tp"] = {"trigger": size_str(tp_trigger)}
    if stop_loss:
        payload["sl"] = {"trigger": size_str(sl_trigger)}
    payload["nonce"] = nonce
    payload["ts"] = ts
    return signed_call(session, "POST", "/v1/orders", canon, payload)


def fetch_sizing(session, market, price):
    return session.call("GET", "/v1/me/sizing", query=f"?market={market}&price={size_str(price)}")


def claim_faucet(session):
    with session.faucet_lock:
        until = session.cooldowns.get("faucet", 0)
        if time.time() < until:
            return
        try:
            result = session.call("POST", "/v1/me/faucet", body={})
        except TitanError as error:
            code = str(error.code)
            wait = int(error.retry_after or 0) or FAUCET_COOLDOWN
            if code == "rate_limited" or error.status == 429:
                session.cooldowns["faucet"] = time.time() + wait
                log_yellow("Faucet is on cooldown, the claim waits for the next window")
            elif code in ("conflict", "already_funded", "alreadyFunded") or error.status == 409:
                session.cooldowns["faucet"] = time.time() + wait
                log_yellow("Faucet was already claimed for this wallet")
            else:
                session.cooldowns["faucet"] = time.time() + FAUCET_COOLDOWN
                log_yellow("Faucet is not open for this wallet yet")
            return
        session.cooldowns["faucet"] = time.time() + FAUCET_COOLDOWN
        amount = result.get("amount") or result.get("credited") or result.get("credit")
        if amount:
            log_green(f"Faucet credited {clean_text(amount, 0)} USDCX")
        else:
            log_green("Faucet claim accepted, deposit queued")


def reclaim_faucet(session):
    if time.time() < session.cooldowns.get("faucet", 0):
        return
    try:
        balance = fetch_balance(session)
    except TitanError:
        return
    value = float(balance.get("balance") or balance.get("available") or 0)
    if value >= FAUCET_FLOOR:
        return
    log_yellow(f"Balance {clean_text(f'{value:.2f}', 0)} USDCX is below the faucet floor, the top up is requested")
    claim_faucet(session)


def ts_millis(stamp):
    text = str(stamp or "").replace("Z", "")
    if not text:
        return 0
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            moment = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return int(moment.timestamp() * 1000)
        except ValueError:
            continue
    return 0


def closed_realized(session, market, since):
    data = session.call("GET", "/v1/me/fills", query=f"?limit=500&market={market}")
    total = 0.0
    for fill in data.get("items") or []:
        if ts_millis(fill.get("ts")) < since:
            continue
        total += float(fill.get("realizedPnl") or 0) - float(fill.get("fee") or 0)
    return total


def position_name(position, fallback=""):
    for field in ("symbol", "market"):
        value = position.get(field)
        if value:
            return str(value)
    return fallback


def open_positions(session, market=""):
    found = []
    for position in fetch_positions(session):
        if float(position.get("size") or 0) == 0:
            continue
        name = position_name(position)
        if not market or not name or name == market:
            found.append(position)
    return found


def open_orders(session, market):
    data = session.call("GET", "/v1/me/orders", query=f"?market={market}&limit=50")
    return data.get("items") or []


def armed_triggers(session, market):
    data = session.call("GET", "/v1/me/triggers", query="?status=armed&limit=100")
    found = []
    for trigger in data.get("items") or []:
        name = trigger.get("market") or trigger.get("symbol") or ""
        if not name or name == market:
            found.append(trigger)
    return found


def resting_count(session, market):
    try:
        return len(open_orders(session, market)) + len(armed_triggers(session, market))
    except TitanError:
        return 0


def await_close(session, market):
    last = None
    held_seen = False
    blind = 0
    while True:
        held = open_positions(session, market)
        if held:
            held_seen = True
            blind = 0
            last = held[0]
            live = float(last.get("unrealizedPnl") or 0)
            live_for(market, f"PnL {pnl_figure(live)} on {clean_text(market, 'market')}, the position is still open")
        elif held_seen:
            break
        elif resting_count(session, market):
            blind = 0
        elif blind >= 6:
            break
        else:
            blind += 1
        if wait_flat(5):
            break
    return last


def run_market(session, market, info, config, state, since):
    max_lev = int(info.get("maxLeverage") or 1)
    sz_dec = int(info.get("szDecimals") or 0)
    min_notional = float(info.get("minNotional") or 0)
    position_cap = float(info.get("maxPositionNotional") or 0)

    balance = fetch_balance(session)
    before = float(balance.get("balance") or balance.get("available") or 0)
    if before <= 0:
        log_yellow(f"Empty balance on {clean_text(market, 'market')}, the entry is skipped")
        return False
    log_green(f"Balance {clean_text(f'{before:.2f}', 0)} USDCX, ready to trade")

    set_leverage(session, market, max_lev)
    log_yellow(f"Leverage on {clean_text(market, 'market')} set to {clean_text(max_lev, 1)}x")

    side = random.choice(["buy", "sell"])
    direction = 1 if side == "buy" else -1
    min_profit = float(config.get("min_profit_percent") or 0)
    min_loss = float(config.get("min_loss_percent") or 0)
    entry = None
    attempt = 0
    while entry is None:
        if STOP_EVENT.is_set():
            raise KeyboardInterrupt
        attempt += 1
        mark = fetch_mark(session, market)
        reference = float((mark or {}).get("markPrice") or 0)
        if reference <= 0:
            live_warn(market, f"No mark price for {clean_text(market, 'market')}, retrying the entry")
            wait_flat(SLEEP_SECONDS)
            continue
        cap_price = slip_price(reference, side, 0.0002, sz_dec)
        if not cap_price:
            live_warn(market, f"No slippage price for {clean_text(market, 'market')}, retrying the entry")
            wait_flat(SLEEP_SECONDS)
            continue

        try:
            sizing = fetch_sizing(session, market, cap_price)
        except TitanError:
            sizing = {}
        key = "maxBuySize" if side == "buy" else "maxSellSize"
        server_size = float(sizing.get(key) or 0)
        cap_size = position_cap / cap_price if position_cap > 0 else 0
        if server_size > 0:
            size = min(server_size, cap_size) if cap_size > 0 else server_size
        else:
            size = cap_size if cap_size > 0 else (before * max_lev) / cap_price
        size = math.floor(size * (10 ** sz_dec)) / (10 ** sz_dec)
        if size <= 0 or size * reference < min_notional:
            live_warn(market, f"Balance is below the smallest order size on {clean_text(market, 'market')}, retrying the entry")
            wait_flat(SLEEP_SECONDS)
            continue

        take_profit = None
        stop_loss = None
        guard = max(tick_step(reference) * 3, reference * 0.0005 * (3 ** (min(attempt, 3) - 1)))
        if min_profit > 0:
            level = slip_price(reference * (1 + direction * min_profit / 100 / max_lev), side, 0, sz_dec)
            if level:
                level = grid_trigger(level, cap_price, reference, guard, side == "buy")
            take_profit = {"trigger": size_str(level)} if level else None
        if min_loss > 0:
            level = slip_price(reference * (1 - direction * min_loss / 100 / max_lev), side, 0, sz_dec)
            if level:
                level = grid_trigger(level, cap_price, reference, guard, side == "sell")
            stop_loss = {"trigger": size_str(level)} if level else None

        try:
            order = place_order(session, market, side, size, cap_price, "ioc", False, take_profit, stop_loss, leverage=max_lev)
        except TitanError as error:
            if error.status in (401, 403):
                raise error
            live_warn(market, f"Entry on {clean_text(market, 'market')} was refused, retrying with room to spare")
            wait_flat(SLEEP_SECONDS)
            continue
        if order.get("ok") and order.get("fills") and not order.get("resting"):
            entry = order
            break
        if attempt % 3 == 0:
            live_warn(market, f"Entry on {clean_text(market, 'market')} did not fill after three tries, opening a fresh entry")
        else:
            live_warn(market, f"Entry on {clean_text(market, 'market')} did not fill, retrying at a fresh price")
        wait_flat(SLEEP_SECONDS)

    fill = 0.0
    for field in ("avgPrice", "avgFillPrice", "fillPrice", "price"):
        try:
            fill = float(entry.get(field) or 0)
        except (TypeError, ValueError):
            fill = 0.0
        if fill > 0:
            break
    shown = fill or cap_price
    tp_text = size_str(take_profit["trigger"]) if take_profit else "off"
    sl_text = size_str(stop_loss["trigger"]) if stop_loss else "off"
    log_green(f"Entry filled: {clean_text(side, 'side')} {clean_text(size_str(size), 0)} {clean_text(market, 'market')} at price {clean_text(size_str(shown), 0)}")
    log_yellow(f"Take profit at {clean_text(tp_text, 0)} and stop loss at {clean_text(sl_text, 0)}, both resting on the exchange")

    last = await_close(session, market)
    if STOP_EVENT.is_set():
        return False

    total_closed = closed_realized(session, market, since)
    realized = total_closed - float(state["seen"].get(market) or 0)
    state["seen"][market] = total_closed
    with state["lock"]:
        state["pnl"]["total"] += realized
    exit_price = size_str(last.get("markPrice")) if last else size_str(reference)
    log_yellow(f"Closed {clean_text(market, 'market')} at exit price {clean_text(exit_price, 0)} with realized {pnl_figure(realized)}")
    return True


def run_account(wallet_key, proxy, config):
    session_key = Ed25519PrivateKey.generate()
    account = Account.from_key(wallet_key)
    auth = authorize(wallet_key, session_key, proxy)
    session_id = auth.get("sessionId")
    if not session_id:
        log_red("Session refused by the server, this account is skipped")
        return
    session = Session(session_id, session_key, proxy)
    log_green(f"Signed in account {clean_text(account.address, 'wallet')}")
    if proxy:
        log_yellow(f"Proxy {mask_proxy(proxy)}")

    if not account_party(session):
        log_yellow("No Canton party is bound to this wallet yet, the account needs onboarding before any trade")
        return

    markets = fetch_markets(proxy)
    listing = markets.get("markets") or markets.get("items") or []
    meta = {m.get("market"): m for m in listing if m.get("market")}
    wanted = [name for name, on in (config.get("pairs") or {}).items() if on and name in meta]
    if not wanted:
        log_red("No enabled pair matched the live markets, this account is skipped")
        return

    claim_faucet(session)
    limit = int(config.get("max_pairs") or len(wanted))
    selected = wanted[:limit] if limit > 0 else wanted
    log_yellow(f"Entry opens on {clean_text(len(selected), 0)} pairs at the same time")
    state = {
        "session": session,
        "seen": {},
        "pnl": {"total": 0.0},
        "reopens": 0,
        "stop": False,
        "lock": threading.Lock(),
        "print_lock": threading.Lock(),
    }
    since = now_ms()
    workers = []
    for market in selected:
        worker = threading.Thread(target=run_pair, args=(market, meta[market], config, state, wallet_key, proxy, since), daemon=True)
        worker.start()
        workers.append(worker)
    for worker in workers:
        while worker.is_alive():
            if STOP_EVENT.is_set():
                return
            worker.join(timeout=0.5)


def run_pair(market, info, config, state, wallet_key, proxy, since):
    while not state["stop"]:
        if STOP_EVENT.is_set():
            return
        session = state["session"]
        reclaim_faucet(session)
        try:
            closed = run_market(session, market, info, config, state, since)
        except KeyboardInterrupt:
            return
        except TitanError as error:
            if error.status in (401, 403) and str(error.code) in ("unauthorized", "engine_session_rejected", "authentication_required"):
                if not reopen_session(state, wallet_key, proxy):
                    return
                continue
            log_red(f"Exchange refused the request because {failure_sentence(error)}")
            continue
        if closed:
            with state["print_lock"]:
                log_yellow(f"Total realized {pnl_figure(state['pnl']['total'])}")


def reopen_session(state, wallet_key, proxy):
    with state["lock"]:
        session_key = Ed25519PrivateKey.generate()
        auth = authorize(wallet_key, session_key, proxy) if state["reopens"] < 3 else {}
        session_id = auth.get("sessionId")
        if not session_id:
            state["stop"] = True
            log_yellow("No trading account is open for this wallet yet, the entry waits")
            return False
        state["session"] = Session(session_id, session_key, proxy)
        state["reopens"] += 1
        log_yellow("The trading session expired, signing in again")
        return True


def main():
    global SLEEP_SECONDS
    install_interrupt_handler()
    show_banner(MY_PROJECT)
    config = load_config()
    wallet_key = load_private_key()
    proxy_url = get_proxy(load_proxies(), 0)
    if not wallet_key:
        log_red("File .env has no PRIVATEKEY entry, the bot stops here")
        return
    SLEEP_SECONDS = int((config.get("settings") or {}).get("sleep_seconds") or 20)
    cycle = 0
    while not STOP_EVENT.is_set():
        cycle += 1
        log_yellow(f"Starting automation cycle number {clean_text(cycle, 1)}")
        try:
            run_account(wallet_key, proxy_url, config)
        except KeyboardInterrupt:
            break
        except TitanError as error:
            log_red(f"Account run failed because {failure_sentence(error)}")
        except Exception as error:
            log_red(f"Account run failed with {clean_text(type(error).__name__, 'error')}")
        if STOP_EVENT.is_set():
            break
        log_green("This wallet was processed and the run is complete")
        countdown(SLEEP_SECONDS, "Next cycle starts in")
        if not STOP_EVENT.is_set():
            show_banner(MY_PROJECT)
    announce_stopped()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        announce_stopped()
        sys.exit(0)

