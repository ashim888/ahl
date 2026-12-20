"""Who is visiting: their real IP address, and whether they are a crawler."""
import re

# Search engines, link previews and monitors name themselves in the User-Agent.
CRAWLER_RE = re.compile(r'bot|crawl|spider|slurp|facebookexternalhit|preview|monitor|curl|wget|python-requests', re.I)

# Where our own nginx connects from ('' is a Unix socket).
LOCAL_PROXY = ('127.0.0.1', '::1', '')


def client_ip(request) -> str:
    """The visitor's IP address. Behind nginx every request arrives from
    127.0.0.1, so nginx passes the real one as X-Real-IP, set from
    $remote_addr (ARCHITECTURE.md §9). A visitor can't fake it, since nginx
    overwrites the header. The header is ignored unless the request came from
    this machine: on a host without nginx in front (cPanel/Passenger) it is
    whatever the visitor typed, and REMOTE_ADDR is already their real address.
    Used for every `ratelimit(key='ip')` (settings.RATELIMIT_IP_META_KEY)."""
    remote = request.META.get('REMOTE_ADDR', '')
    if remote in LOCAL_PROXY:
        return request.META.get('HTTP_X_REAL_IP') or remote
    return remote


def is_crawler(request) -> bool:
    """True for a self-declared bot, so it isn't counted as a reader (article
    views, ad impressions and clicks). Bots that pretend to be browsers still count."""
    return bool(CRAWLER_RE.search(request.META.get('HTTP_USER_AGENT', '')))
