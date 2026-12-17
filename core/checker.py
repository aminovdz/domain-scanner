"""
Domain Checker Core Engine
Performs multi-tiered asynchronous checks:
1. Fast Async DNS resolution (A, AAAA, NS, MX, SOA with authoritative NXDOMAIN detection)
2. Authoritative ICANN RDAP query
3. WHOIS fallback
4. Direct registrar purchase links & monetization upsells
"""

import asyncio
import json
import os
import re
import socket
import ssl
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional
from urllib.parse import quote, urlparse

import aiohttp
import certifi
import dns.asyncresolver
import dns.resolver

try:
    from config import AFFILIATE_LINKS
except ImportError:
    AFFILIATE_LINKS = {}

class DomainStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    TAKEN = "TAKEN"
    UNKNOWN = "UNKNOWN"
    INVALID = "INVALID"

@dataclass
class CheckResult:
    domain: str
    status: DomainStatus
    reason: str
    stage: str
    duration: float
    buy_links: Dict[str, str] = field(default_factory=dict)

    def is_available(self) -> bool:
        return self.status == DomainStatus.AVAILABLE

def generate_buy_links(domain: str) -> Dict[str, str]:
    """
    Generate 1-click links for:
    - Domain Registrars (Porkbun, Namecheap, GoDaddy, Papaki for .gr)
    - Web Hosting Upsell (Hostinger)
    - Website Builders (Shopify, Wix) & Logo (Looka)
    """
    q_domain = quote(domain)
    sld = domain.split(".")[0]

    links = {}

    # Check if custom affiliate links are in config
    if AFFILIATE_LINKS:
        for k, v in AFFILIATE_LINKS.items():
            links[k] = v.format(domain=q_domain, domain_name=sld)
    else:
        # Defaults
        links["Porkbun"] = f"https://porkbun.com/checkout/search?q={q_domain}"
        links["Namecheap"] = f"https://www.namecheap.com/domains/registration/results/?domain={q_domain}"
        links["GoDaddy"] = f"https://www.godaddy.com/domainsearch/find?checkAvail=1&domainToCheck={q_domain}"
        links["Hostinger"] = f"https://www.hostinger.com/web-hosting?domain={q_domain}"
        links["Shopify"] = f"https://www.shopify.com/free-trial?ref=domain-scanner&domain={q_domain}"
        links["Wix"] = f"https://www.wix.com/?domain={q_domain}"
        links["Looka"] = f"https://looka.com/logo-maker/?company_name={sld}"

    # For .gr Greek domains, ensure Papaki is available
    if domain.endswith(".gr"):
        links["Papaki"] = f"https://www.papaki.com/en/domain-names-search.htm?domain={q_domain}"

    return links

def clean_domain(raw: str) -> Optional[str]:
    """Clean and normalize domain input."""
    if not raw or not isinstance(raw, str):
        return None
    d = raw.strip().lower()
    if "://" in d:
        parsed = urlparse(d)
        d = parsed.netloc or parsed.path
    d = d.split("/")[0].split("?")[0].split("#")[0].strip()
    d = d.split(":")[0].strip(".-")

    domain_regex = r"^([a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$"
    if not re.match(domain_regex, d):
        return None
    return d

WHOIS_AVAILABLE_INDICATORS = [
    "no match",
    "not found",
    "is free",
    "status: free",
    "status: available",
    "available for registration",
    "no data found",
    "no entries found",
    "domain not found",
    "nothing found",
    "not registered",
    "object does not exist",
    "no such domain",
    "domain unknown",
    "no information available",
    "is available for purchase",
]

WHOIS_RESERVED_INDICATORS = [
    "reserved by registry",
    "not available for registration",
    "prohibited string",
    "blocked by registry",
]

WHOIS_TAKEN_INDICATORS = [
    "registrar:",
    "creation date:",
    "registry domain id:",
    "domain status:",
    "nserver:",
    "name server:",
    "status: connect",
    "status: active",
    "registered on:",
]

RDAP_BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
RDAP_BOOTSTRAP_CACHE = "/tmp/.rdap_bootstrap.json"
RDAP_CACHE_TTL = 86400  # 24 hours
NO_WHOIS_CCTLDS = {"gr", "al", "cy", "bg"}


class DomainChecker:
    def __init__(
        self,
        dns_concurrency: int = 30,
        rdap_concurrency: int = 8,
        whois_concurrency: int = 4,
        timeout: float = 4.0,
        verify_ping: bool = True,
    ):
        self.dns_concurrency = dns_concurrency
        self.rdap_concurrency = rdap_concurrency
        self.whois_concurrency = whois_concurrency
        self.timeout = timeout
        self.verify_ping = verify_ping
        self.dns_semaphore = asyncio.Semaphore(dns_concurrency)
        self.rdap_semaphore = asyncio.Semaphore(rdap_concurrency)
        self.whois_semaphore = asyncio.Semaphore(whois_concurrency)

        self._rdap_map: Optional[Dict[str, str]] = None
        self._rdap_lock = asyncio.Lock()

        self.ssl_context = ssl.create_default_context(cafile=certifi.where())
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/rdap+json, application/json, text/plain, */*",
        }

    def _build_resolver(self, nameservers: Optional[List[str]] = None) -> dns.asyncresolver.Resolver:
        """Create an async DNS resolver pinned to fast public anycast resolvers."""
        try:
            resolver = dns.asyncresolver.Resolver(configure=False)
            resolver.nameservers = nameservers or ["1.1.1.1", "8.8.8.8", "9.9.9.9"]
        except Exception:
            resolver = dns.asyncresolver.Resolver()
        resolver.timeout = self.timeout
        resolver.lifetime = self.timeout
        return resolver

    async def _load_rdap_bootstrap(self, session: aiohttp.ClientSession) -> Dict[str, str]:
        """Load and cache IANA RDAP bootstrap map (TLD -> direct registry RDAP URL)."""
        if self._rdap_map is not None:
            return self._rdap_map

        async with self._rdap_lock:
            if self._rdap_map is not None:
                return self._rdap_map

            raw_data = None
            # Try local cache first
            try:
                if os.path.exists(RDAP_BOOTSTRAP_CACHE):
                    age = time.time() - os.path.getmtime(RDAP_BOOTSTRAP_CACHE)
                    if age < RDAP_CACHE_TTL:
                        with open(RDAP_BOOTSTRAP_CACHE, "r", encoding="utf-8") as f:
                            raw_data = json.load(f)
            except Exception:
                raw_data = None

            # Fetch fresh IANA bootstrap JSON
            if raw_data is None:
                try:
                    async with session.get(
                        RDAP_BOOTSTRAP_URL,
                        headers=self.headers,
                        timeout=aiohttp.ClientTimeout(total=6.0),
                    ) as resp:
                        if resp.status == 200:
                            raw_data = await resp.json()
                            try:
                                with open(RDAP_BOOTSTRAP_CACHE, "w", encoding="utf-8") as f:
                                    json.dump(raw_data, f)
                            except Exception:
                                pass
                except Exception:
                    raw_data = None

            tld_map: Dict[str, str] = {}
            if raw_data and isinstance(raw_data, dict):
                for entry in raw_data.get("services", []):
                    if len(entry) >= 2 and entry[1]:
                        base_url = entry[1][0].rstrip("/")
                        for tld in entry[0]:
                            tld_map[tld.lower().lstrip(".")] = base_url

            self._rdap_map = tld_map
            return self._rdap_map

    async def _check_dns(self, domain: str) -> tuple[Optional[bool], str]:
        """
        Check DNS records across standard and ccTLD extensions (.gr, .de, .com, etc.).
        Returns:
            (True, reason) -> TAKEN (active DNS found)
            (False, "NXDOMAIN") -> Non-existent domain at TLD level
            (False, reason) -> No active DNS records
        """
        async with self.dns_semaphore:
            resolver = self._build_resolver(["1.1.1.1", "8.8.8.8", "9.9.9.9"])

            # Check NS first (fastest indicator of delegation), then A/AAAA/MX/CNAME/SOA
            for rtype in ["NS", "A", "AAAA", "MX", "CNAME", "SOA"]:
                try:
                    answers = await resolver.resolve(domain, rtype)
                    if answers:
                        return True, f"Active DNS ({rtype}: {str(answers[0])})"
                except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
                    continue
                except dns.resolver.NXDOMAIN:
                    # Double-check NXDOMAIN against a second independent resolver
                    try:
                        backup_resolver = self._build_resolver(["8.8.8.8", "9.9.9.9"])
                        await backup_resolver.resolve(domain, "NS")
                        return True, "Active DNS (NS confirmed on backup resolver)"
                    except dns.resolver.NXDOMAIN:
                        return False, "NXDOMAIN"
                    except (dns.resolver.NoAnswer, dns.resolver.NoNameservers):
                        return False, "NXDOMAIN"
                    except Exception:
                        return False, "NXDOMAIN"
                except Exception:
                    continue

            return False, "No active DNS records found"

    async def _check_ping_reachability(self, domain: str) -> tuple[bool, str]:
        """
        Verify whether the domain (or www.domain) resolves via OS socket,
        accepts TCP connections on port 443/80, or responds to ICMP ping.
        """
        loop = asyncio.get_running_loop()

        # 1. OS socket resolution check (apex and www)
        resolved_ip = None
        for host in (domain, f"www.{domain}"):
            try:
                infos = await asyncio.wait_for(
                    loop.getaddrinfo(host, None, type=socket.SOCK_STREAM),
                    timeout=min(2.0, self.timeout),
                )
                if infos:
                    resolved_ip = infos[0][4][0]
                    break
            except Exception:
                continue

        if resolved_ip:
            # Check TCP 443/80 reachability for richer detail
            for port in (443, 80):
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_connection(resolved_ip, port),
                        timeout=1.5,
                    )
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
                    return True, f"Live Host Reachable (IP {resolved_ip}, TCP:{port})"
                except Exception:
                    continue
            return True, f"OS DNS Resolved (IP {resolved_ip})"

        # 2. ICMP ping fallback
        try:
            def run_ping():
                return subprocess.run(
                    ["ping", "-c", "1", "-W", "1", domain],
                    capture_output=True,
                    text=True,
                    timeout=2.5,
                )

            ping_res = await loop.run_in_executor(None, run_ping)
            if ping_res.returncode == 0:
                return True, "Live Host Responded to ICMP Ping"
        except Exception:
            pass

        return False, "No ping or live host response"

    async def _check_rdap(self, session: aiohttp.ClientSession, domain: str) -> tuple[Optional[DomainStatus], str]:
        """Query direct authoritative registry RDAP service via IANA bootstrap."""
        rdap_map = await self._load_rdap_bootstrap(session)
        tld = domain.rsplit(".", 1)[-1].lower()
        base_url = rdap_map.get(tld)

        # Never fall back to rdap.org for unsupported TLDs because rdap.org returns HTTP 404
        # for unsupported ccTLDs (e.g. .de, .gr), which would falsely look like AVAILABLE.
        if not base_url:
            return None, f"RDAP: Not supported for .{tld}"

        url = f"{base_url}/domain/{domain}"

        async with self.rdap_semaphore:
            for attempt in range(2):
                try:
                    async with session.get(
                        url,
                        headers=self.headers,
                        timeout=aiohttp.ClientTimeout(total=self.timeout),
                        allow_redirects=True,
                    ) as resp:
                        if resp.status == 404:
                            return DomainStatus.AVAILABLE, "RDAP: 404 Not Found (Available)"
                        elif resp.status == 200:
                            data = await resp.json(content_type=None)
                            handle = data.get("handle") or data.get("ldhName") or "Registered"
                            statuses = [str(s).lower() for s in data.get("status", [])]
                            if any("pending delete" in s or "pendingdelete" in s for s in statuses):
                                return DomainStatus.TAKEN, "RDAP: Pending Delete (Dropping soon)"
                            if any("redemption" in s for s in statuses):
                                return DomainStatus.TAKEN, "RDAP: Redemption Period (Expired)"
                            return DomainStatus.TAKEN, f"RDAP: Registered ({handle})"
                        elif resp.status == 429:
                            if attempt == 0:
                                await asyncio.sleep(0.8)
                                continue
                            return None, "RDAP: Rate limited (429)"
                        else:
                            return None, f"RDAP HTTP status {resp.status}"
                except Exception as e:
                    if attempt == 0:
                        await asyncio.sleep(0.3)
                        continue
                    return None, f"RDAP lookup failed: {type(e).__name__}"

        return None, "RDAP lookup failed"

    async def _check_whois(self, domain: str) -> tuple[DomainStatus, str]:
        """Rate-limited WHOIS fallback check with reserved & ccTLD handling."""
        loop = asyncio.get_running_loop()
        async with self.whois_semaphore:
            for attempt in range(2):
                try:
                    def run_whois():
                        return subprocess.run(
                            ["whois", domain],
                            capture_output=True,
                            text=True,
                            timeout=self.timeout + 2.0,
                        )

                    res = await loop.run_in_executor(None, run_whois)
                    out = res.stdout.lower()

                    # Ignore raw IANA TLD-only responses (e.g. .gr has no public port-43 WHOIS)
                    if "% iana whois server" in out and "refer:\n" in out:
                        return DomainStatus.UNKNOWN, "WHOIS: Registry has no public WHOIS server"

                    if any(r in out for r in ["rate limit", "too many requests", "quota exceeded", "try again later"]):
                        if attempt == 0:
                            await asyncio.sleep(1.0)
                            continue
                        return DomainStatus.UNKNOWN, "WHOIS: Rate limited"

                    for res_ind in WHOIS_RESERVED_INDICATORS:
                        if res_ind in out:
                            return DomainStatus.TAKEN, f"WHOIS: Reserved/Restricted ({res_ind})"

                    for indicator in WHOIS_AVAILABLE_INDICATORS:
                        if indicator in out:
                            return DomainStatus.AVAILABLE, f"WHOIS: '{indicator}' matched"

                    if "pendingdelete" in out or "pending delete" in out:
                        return DomainStatus.TAKEN, "WHOIS: Pending Delete (Dropping soon)"
                    if "redemption" in out:
                        return DomainStatus.TAKEN, "WHOIS: Redemption Period (Expired)"

                    if any(k in out for k in WHOIS_TAKEN_INDICATORS):
                        return DomainStatus.TAKEN, "WHOIS: Registration record found"

                    if not out.strip():
                        return DomainStatus.UNKNOWN, "WHOIS: Empty response"

                    return DomainStatus.UNKNOWN, "WHOIS: Ambiguous response"
                except subprocess.TimeoutExpired:
                    if attempt == 0:
                        continue
                    return DomainStatus.UNKNOWN, "WHOIS: Timeout"
                except FileNotFoundError:
                    try:
                        import whois
                        w = await loop.run_in_executor(None, lambda: whois.whois(domain))
                        if w and w.domain_name:
                            return DomainStatus.TAKEN, "WHOIS: Registration record found"
                        return DomainStatus.AVAILABLE, "WHOIS: Domain not found (Available)"
                    except Exception as pe:
                        err_str = str(pe).lower()
                        if any(ind in err_str for ind in ["no match", "not found", "not registered"]):
                            return DomainStatus.AVAILABLE, "WHOIS: Not registered (Available)"
                        return DomainStatus.UNKNOWN, f"WHOIS unavailable: {type(pe).__name__}"
                except Exception as e:
                    return DomainStatus.UNKNOWN, f"WHOIS error: {str(e)}"
        return DomainStatus.UNKNOWN, "WHOIS: Rate limited"

    async def check_single(self, session: aiohttp.ClientSession, raw_domain: str) -> CheckResult:
        """Check domain across DNS -> Direct RDAP -> WHOIS pipeline."""
        start_t = time.perf_counter()
        domain = clean_domain(raw_domain)

        if not domain:
            return CheckResult(
                domain=raw_domain.strip(),
                status=DomainStatus.INVALID,
                reason="Invalid domain format (e.g. example.com or example.gr)",
                stage="Validation",
                duration=time.perf_counter() - start_t,
            )

        # 1. DNS Resolution (Handles active domains & dual-resolver ccTLD NXDOMAIN)
        dns_taken, dns_reason = await self._check_dns(domain)
        if dns_taken:
            return CheckResult(
                domain=domain,
                status=DomainStatus.TAKEN,
                reason=dns_reason,
                stage="DNS",
                duration=time.perf_counter() - start_t,
                buy_links=generate_buy_links(domain),
            )

        # 1b. Live Ping / Socket / TCP Reachability Check
        if self.verify_ping:
            ping_taken, ping_reason = await self._check_ping_reachability(domain)
            if ping_taken:
                return CheckResult(
                    domain=domain,
                    status=DomainStatus.TAKEN,
                    reason=ping_reason,
                    stage="Ping/TCP",
                    duration=time.perf_counter() - start_t,
                    buy_links=generate_buy_links(domain),
                )

        # 2. Direct Registry RDAP Query (when supported by TLD)
        rdap_status, rdap_reason = await self._check_rdap(session, domain)
        if rdap_status is not None:
            return CheckResult(
                domain=domain,
                status=rdap_status,
                reason=rdap_reason,
                stage="RDAP",
                duration=time.perf_counter() - start_t,
                buy_links=generate_buy_links(domain),
            )

        # 3. WHOIS Fallback (skip if TLD has no public port-43 WHOIS)
        tld = domain.rsplit(".", 1)[-1].lower()
        if tld in NO_WHOIS_CCTLDS and dns_reason == "NXDOMAIN":
            return CheckResult(
                domain=domain,
                status=DomainStatus.AVAILABLE,
                reason="DNS: Dual-resolver NXDOMAIN at registry (verify reserved/premium on registrar)",
                stage="DNS",
                duration=time.perf_counter() - start_t,
                buy_links=generate_buy_links(domain),
            )

        whois_status, whois_reason = await self._check_whois(domain)
        if whois_status != DomainStatus.UNKNOWN:
            return CheckResult(
                domain=domain,
                status=whois_status,
                reason=whois_reason,
                stage="WHOIS",
                duration=time.perf_counter() - start_t,
                buy_links=generate_buy_links(domain),
            )

        # Do NOT mark gTLDs/RDAP-supported domains as AVAILABLE solely on NXDOMAIN when RDAP/WHOIS failed
        return CheckResult(
            domain=domain,
            status=DomainStatus.UNKNOWN,
            reason=f"{dns_reason}; {rdap_reason}; {whois_reason}",
            stage="Verification",
            duration=time.perf_counter() - start_t,
            buy_links=generate_buy_links(domain),
        )

    async def check_all(
        self,
        domain_list: List[str],
        on_progress: Optional[Callable[[CheckResult, int, int], None]] = None,
    ) -> List[CheckResult]:
        """Check a list of domains concurrently."""
        connector = aiohttp.TCPConnector(ssl=self.ssl_context, limit=self.dns_concurrency)
        async with aiohttp.ClientSession(connector=connector) as session:
            total = len(domain_list)
            completed = 0

            async def wrapped_check(d: str) -> CheckResult:
                nonlocal completed
                res = await self.check_single(session, d)
                completed += 1
                if on_progress:
                    on_progress(res, completed, total)
                return res

            tasks = [asyncio.create_task(wrapped_check(d)) for d in domain_list]
            return await asyncio.gather(*tasks)
