"""Shared networking for every Dragon module.

Two ways to reach GMGN:

* ``GmgnOpenApi``: GMGN's official API (https://openapi.gmgn.ai). It needs a
  free API key (``GMGN_API_KEY``), is not behind Cloudflare and returns the
  same data GMGN shows on the site. When a key is set, the modules that the
  official API covers use it first.
* ``GmgnScraper``: the website's own JSON endpoints, reached with a browser
  TLS fingerprint. This is what Dragon has always done.

Both share one cooldown, so a 429 pauses every thread once instead of each
thread hammering the site and extending the ban.
"""

import os
import re
import json
import time
import uuid
import random
import threading
from typing import Any, Dict, Iterable, List, Optional

import requests

try:
    import tls_client
except ImportError:  # pragma: no cover - tls_client is in requirements.txt
    tls_client = None


PROXY_FILE = os.path.join("Dragon", "data", "Proxies", "proxies.txt")
ENV_FILE = ".env"

SOLANA_ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def log(message: str) -> None:
    print(f"[🐲] {message}")


def shorten(value: str) -> str:
    return f"{value[:4]}...{value[-5:]}" if len(value) >= 9 else value


def isValidAddress(address: str, chain: str) -> bool:
    if chain == "sol":
        return bool(SOLANA_ADDRESS.match(address))
    return bool(EVM_ADDRESS.match(address))


def cleanAddresses(addresses: Iterable[str], chain: str) -> List[str]:
    """Strip, de-duplicate (keeping order) and drop malformed addresses.

    Duplicates used to be fetched twice and blank lines or headers were sent
    to the API, which wasted requests and produced empty rows.
    """
    seen = set()
    cleaned = []
    invalid = 0
    for raw in addresses:
        address = (raw or "").strip()
        if not address:
            continue
        key = address.lower() if chain != "sol" else address
        if key in seen:
            continue
        if not isValidAddress(address, chain):
            invalid += 1
            continue
        seen.add(key)
        cleaned.append(address)
    if invalid:
        log(f"Ignored {invalid} line(s) that are not valid {chain.upper()} addresses.")
    return cleaned


def toFloat(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def usd(value: Any) -> str:
    number = toFloat(value)
    return f"${number:,.2f}" if number is not None else "?"


def percent(ratio: Any) -> str:
    number = toFloat(ratio)
    return f"{number * 100:.2f}%" if number is not None else "?"


def ensureDir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def loadEnvFile(path: str = ENV_FILE) -> None:
    """Load GMGN_* settings from a local .env file without overriding the shell."""
    try:
        with open(path, "r", encoding="utf-8") as fileObj:
            lines = fileObj.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("GMGN_") and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


# --------------------------------------------------------------------------
# Proxies
# --------------------------------------------------------------------------

def formatProxy(line: str) -> Optional[str]:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        return line
    if "@" in line:
        return f"http://{line}"
    parts = line.split(":")
    if len(parts) == 4:
        ip, port, username, password = parts
        return f"http://{username}:{password}@{ip}:{port}"
    return f"http://{line}"


class ProxyPool:
    """Reads proxies.txt once and hands them out round-robin, thread-safely.

    The old code re-read the proxy file on every single request.
    """

    def __init__(self, path: str = PROXY_FILE):
        self.lock = threading.Lock()
        self.position = 0
        try:
            with open(path, "r", encoding="utf-8") as fileObj:
                self.proxies = [p for p in (formatProxy(l) for l in fileObj) if p]
        except OSError:
            self.proxies = []

    def __bool__(self) -> bool:
        return bool(self.proxies)

    def next(self) -> Optional[str]:
        if not self.proxies:
            return None
        with self.lock:
            proxy = self.proxies[self.position % len(self.proxies)]
            self.position += 1
        return proxy


# --------------------------------------------------------------------------
# Shared cooldown
# --------------------------------------------------------------------------

class Cooldown:
    """One pause shared by every thread after a rate limit."""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0

    def trigger(self, seconds: float) -> None:
        with self.lock:
            target = time.monotonic() + max(seconds, 0.0)
            if target > self.until:
                self.until = target
                log(f"Rate limited, pausing all threads for {seconds:.1f}s.")

    def wait(self) -> None:
        while True:
            remaining = self.until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 1.0))


COOLDOWN = Cooldown()


def backoff(attempt: int, base: float = 0.75, cap: float = 8.0) -> float:
    """Exponential backoff with jitter, so retries spread out instead of stampeding."""
    return min(cap, base * (2 ** attempt)) * random.uniform(0.5, 1.0)


# --------------------------------------------------------------------------
# Browser fingerprints for the website scraper
# --------------------------------------------------------------------------

# Each TLS fingerprint is paired with the matching browser's User-Agent.
# The old code paired a random TLS fingerprint (often Chrome 103) with a random,
# unrelated User-Agent, which is an easy bot signal for Cloudflare.
BROWSER_PROFILES = [
    ("chrome_133", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
     '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"'),
    ("chrome_131", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"'),
    ("chrome_124", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
     '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"'),
    ("chrome_120", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
     '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"'),
    ("firefox_135", "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0", None),
    ("firefox_133", "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0", None),
    ("firefox_123", "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:123.0) Gecko/20100101 Firefox/123.0", None),
    ("safari_ios_18_0", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1", None),
    ("safari_ios_17_0", "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1", None),
]


def availableProfiles():
    if tls_client is None:
        return []
    try:
        supported = set(tls_client.settings.ClientIdentifiers.__args__)
    except AttributeError:
        supported = set()
    profiles = [p for p in BROWSER_PROFILES if not supported or p[0] in supported]
    return profiles or [("chrome_120", BROWSER_PROFILES[3][1], BROWSER_PROFILES[3][2])]


class BlockedError(Exception):
    pass


class GmgnScraper:
    """Fetches GMGN website JSON with connection reuse and bounded retries.

    * Each worker thread keeps one TLS session and reuses its connection
      (the old code opened a brand-new session for every request).
    * A session is only replaced when Cloudflare blocks it.
    * Retries are bounded, so a dead wallet or token can no longer loop forever.
    """

    def __init__(self, useProxies: bool = False, retries: int = 4, timeout: int = 25,
                 chain: str = "sol"):
        self.useProxies = useProxies
        self.retries = retries
        self.timeout = timeout
        self.chain = chain
        self.proxies = ProxyPool() if useProxies else None
        self.local = threading.local()
        self.profiles = availableProfiles()

    # -- session handling ---------------------------------------------------
    def newSession(self):
        identifier, userAgent, secChUa = random.choice(self.profiles)
        session = tls_client.Session(client_identifier=identifier, random_tls_extension_order=True)
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "en-US,en;q=0.9",
            "referer": f"https://gmgn.ai/?chain={self.chain}",
            "origin": "https://gmgn.ai",
            "user-agent": userAgent,
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
        }
        if secChUa:
            headers["sec-ch-ua"] = secChUa
            headers["sec-ch-ua-mobile"] = "?0"
            headers["sec-ch-ua-platform"] = '"macOS"' if "Macintosh" in userAgent else '"Windows"'
        self.local.session = session
        self.local.headers = headers
        self.local.proxy = self.proxies.next() if self.proxies else None
        return session

    def session(self):
        if getattr(self.local, "session", None) is None:
            self.newSession()
        return self.local.session

    def rotate(self) -> None:
        self.local.session = None

    # -- requests -----------------------------------------------------------
    def getJson(self, url: str, params: Optional[Dict[str, Any]] = None,
                retries: Optional[int] = None, quiet: bool = False) -> Optional[Dict[str, Any]]:
        attempts = retries if retries is not None else self.retries
        lastProblem = "no response"
        for attempt in range(attempts):
            COOLDOWN.wait()
            session = self.session()
            try:
                response = session.get(
                    url,
                    params=params,
                    headers=self.local.headers,
                    proxy=self.local.proxy,
                    timeout_seconds=self.timeout,
                    allow_redirects=True,
                )
            except Exception as error:  # network error, bad proxy, timeout
                lastProblem = f"network error: {error}"
                self.rotate()
                time.sleep(backoff(attempt))
                continue

            status = response.status_code
            if status == 429:
                retryAfter = toFloat(response.headers.get("Retry-After")) if response.headers else None
                COOLDOWN.trigger(retryAfter or backoff(attempt + 2, base=2.0, cap=30.0))
                lastProblem = "rate limited (429)"
                continue

            body = response.text or ""
            if status in (403, 503) or body.lstrip().startswith("<"):
                # Cloudflare challenge page: new fingerprint and proxy.
                lastProblem = f"blocked by Cloudflare (HTTP {status})"
                self.rotate()
                time.sleep(backoff(attempt))
                continue

            if status != 200:
                lastProblem = f"HTTP {status}"
                time.sleep(backoff(attempt))
                continue

            try:
                return json.loads(body)
            except ValueError:
                lastProblem = "response was not JSON"
                self.rotate()
                time.sleep(backoff(attempt))

        if not quiet:
            log(f"Gave up on {url.split('?')[0]} after {attempts} tries ({lastProblem}).")
        return None

    def getData(self, url: str, params: Optional[Dict[str, Any]] = None, **kwargs) -> Optional[Any]:
        """Return the ``data`` field of a successful GMGN response, else None."""
        payload = self.getJson(url, params=params, **kwargs)
        if not isinstance(payload, dict):
            return None
        code = payload.get("code")
        if code not in (None, 0, "0") and payload.get("msg") not in ("success", "ok"):
            return None
        return payload.get("data")


# --------------------------------------------------------------------------
# Official GMGN API
# --------------------------------------------------------------------------

class GmgnApiError(Exception):
    def __init__(self, message: str, code: Any = None, error: str = "", resetAt: Optional[float] = None):
        super().__init__(message)
        self.code = code
        self.error = error
        self.resetAt = resetAt


class LeakyBucket:
    """Client-side limiter matching GMGN's plan buckets (rate/capacity per second)."""

    def __init__(self, rate: float):
        self.rate = max(rate, 0.1)
        self.capacity = max(rate, 1.0)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, weight: float) -> None:
        weight = min(weight, self.capacity)
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= weight:
                    self.tokens -= weight
                    return
                wait = (weight - self.tokens) / self.rate
            time.sleep(wait)


class GmgnOpenApi:
    HOST = "https://openapi.gmgn.ai"

    # Rate-limit weight of each route, from GMGN's published docs.
    WEIGHTS = {
        "/v1/market/token_top_traders": 5,
        "/v1/market/token_top_holders": 5,
        "/v1/user/wallet_stats": 3,
        "/v1/user/wallet_profits": 3,
        "/v1/user/wallet_activity": 3,
        "/v1/user/smartmoney": 1,
        "/v1/user/kol": 1,
        "/v1/token/info": 1,
    }

    def __init__(self, apiKey: str, rate: float = 5.0, host: Optional[str] = None):
        self.apiKey = apiKey
        self.host = (host or self.HOST).rstrip("/")
        self.bucket = LeakyBucket(rate)
        self.http = requests.Session()
        self.http.headers.update({
            "X-APIKEY": apiKey,
            "Content-Type": "application/json",
            "User-Agent": "dragon/2.0",
        })
        self.disabled = False

    @classmethod
    def fromEnv(cls) -> Optional["GmgnOpenApi"]:
        loadEnvFile()
        apiKey = os.environ.get("GMGN_API_KEY", "").strip()
        if not apiKey:
            return None
        rate = toFloat(os.environ.get("GMGN_RATE_LIMIT")) or 5.0
        return cls(apiKey, rate=rate)

    def call(self, method: str, path: str, query: Optional[Dict[str, Any]] = None,
             body: Any = None, retries: int = 3) -> Any:
        if self.disabled:
            raise GmgnApiError("GMGN API disabled for this run", error="DISABLED")
        weight = self.WEIGHTS.get(path, 1)
        for attempt in range(retries):
            COOLDOWN.wait()
            self.bucket.acquire(weight)
            params = dict(query or {})
            params["timestamp"] = int(time.time())
            params["client_id"] = str(uuid.uuid4())
            try:
                response = self.http.request(method, f"{self.host}{path}", params=params,
                                             data=json.dumps(body) if body is not None else None,
                                             timeout=30)
            except requests.RequestException as error:
                if attempt == retries - 1:
                    raise GmgnApiError(f"network error: {error}")
                time.sleep(backoff(attempt))
                continue

            try:
                payload = response.json()
            except ValueError:
                if attempt == retries - 1:
                    raise GmgnApiError(f"HTTP {response.status_code}, not JSON")
                time.sleep(backoff(attempt))
                continue

            if payload.get("code") in (0, "0"):
                return payload.get("data")

            error = str(payload.get("error") or "")
            resetAt = toFloat(payload.get("reset_at")) or toFloat(response.headers.get("X-RateLimit-Reset"))
            if error.startswith("RATE_LIMIT"):
                if error == "RATE_LIMIT_BANNED_MAX":
                    # Any further call during the ban resets it to 5 minutes.
                    self.disabled = True
                    raise GmgnApiError("GMGN API ban reached its 5 minute limit; stopping API calls.",
                                       payload.get("code"), error, resetAt)
                wait = (resetAt - time.time() + 1) if resetAt else backoff(attempt + 2, base=2.0, cap=30.0)
                COOLDOWN.trigger(min(max(wait, 1.0), 60.0))
                continue
            if error in ("PLAN_UPGRADE_REQUIRED", "UNAUTHORIZED", "INVALID_API_KEY") or response.status_code in (401, 403):
                self.disabled = True
            raise GmgnApiError(payload.get("message") or error or f"HTTP {response.status_code}",
                               payload.get("code"), error, resetAt)
        raise GmgnApiError("gave up after rate limits", error="RATE_LIMIT")

    @staticmethod
    def rows(data: Any) -> List[Dict[str, Any]]:
        if isinstance(data, dict) and "data" in data and not ("list" in data):
            data = data["data"]
        if isinstance(data, dict):
            data = data.get("list", [])
        return data if isinstance(data, list) else []

    def topTraders(self, chain: str, address: str, limit: int = 100, orderBy: str = "profit", tag: str = ""):
        query = {"chain": chain, "address": address, "limit": limit, "order_by": orderBy, "direction": "desc"}
        if tag:
            query["tag"] = tag
        return self.rows(self.call("GET", "/v1/market/token_top_traders", query))

    def topHolders(self, chain: str, address: str, limit: int = 100, orderBy: str = "amount_percentage"):
        query = {"chain": chain, "address": address, "limit": limit, "order_by": orderBy, "direction": "desc"}
        return self.rows(self.call("GET", "/v1/market/token_top_holders", query))

    def walletStats(self, chain: str, wallet: str, period: str = "7d") -> Dict[str, Any]:
        data = self.call("GET", "/v1/user/wallet_stats", {"chain": chain, "wallet_address": wallet, "period": period})
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        return data if isinstance(data, dict) else {}

    def walletProfits(self, chain: str, wallets: List[str], period: str = "7d") -> List[Dict[str, Any]]:
        body = {"chain": chain, "period": period, "wallet_addresses": wallets}
        return self.rows(self.call("POST", "/v1/user/wallet_profits", body=body))

    def walletActivity(self, chain: str, wallet: str, limit: int = 100) -> List[Dict[str, Any]]:
        """Most recent buys and sells of a wallet (one page)."""
        data = self.call("GET", "/v1/user/wallet_activity",
                         {"chain": chain, "wallet_address": wallet, "limit": limit})
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        if isinstance(data, dict):
            data = data.get("activities", data.get("list", []))
        return data if isinstance(data, list) else []

    def smartMoneyTrades(self, chain: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Recent trades by wallets GMGN tags as smart money."""
        return self.rows(self.call("GET", "/v1/user/smartmoney", {"chain": chain, "limit": limit}))

    def kolTrades(self, chain: str, limit: int = 200) -> List[Dict[str, Any]]:
        """Recent trades by wallets GMGN tags as KOLs."""
        return self.rows(self.call("GET", "/v1/user/kol", {"chain": chain, "limit": limit}))


_API_SINGLETON: Dict[str, Optional[GmgnOpenApi]] = {}


def officialApi() -> Optional[GmgnOpenApi]:
    """The shared official API client, or None when no GMGN_API_KEY is set."""
    if "api" not in _API_SINGLETON:
        _API_SINGLETON["api"] = GmgnOpenApi.fromEnv()
        if _API_SINGLETON["api"]:
            log("Using the official GMGN API (GMGN_API_KEY found).")
    api = _API_SINGLETON["api"]
    return api if api and not api.disabled else None
