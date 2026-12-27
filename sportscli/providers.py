"""Discover event listings and resolve selected public player pages without a browser."""
from __future__ import annotations
import base64
import datetime as dt
import gzip
import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

try:
    from curl_cffi import requests as _cffi_requests
except ImportError:
    _cffi_requests = None

UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'
MONSTER = 'https://nbamonster.com'
SF_ROOT = 'https://streamfree.top'
ROXIE = 'https://roxiestreams.su'
SPORTSBITE = 'https://sportsbite.org'
PITSPORT = 'https://pitsport.st'
EMBD = 'https://api.embdlol.st'
ROXIE_PAGES = {'nba':'nba', 'nhl':'nhl', 'mlb':'mlb', 'nfl':'nfl', 'ncaaf':'nfl', 'mls':'soccer', 'epl':'soccer',
               'laliga':'soccer', 'bundesliga':'soccer', 'seriea':'soccer', 'ligue1':'soccer', 'ligamx':'soccer', 'ucl':'soccer'}
# Pitsport names its competitions with slugs that often differ from ours.
PITSPORT_PAGES = {'nba':'nba', 'nfl':'nfl', 'mlb':'mlb', 'epl':'premier-league', 'laliga':'laliga-ea-sports',
                  'bundesliga':'bundesliga', 'seriea':'serie-a', 'ligue1':'ligue-1', 'ucl':'uefa-champions-league'}


_NAT64 = (ipaddress.IPv6Network('64:ff9b::/96'), ipaddress.IPv6Network('64:ff9b:1::/48'))


def is_public_ip(address):
    """True only for globally routable unicast IP addresses."""
    if not address or '%' in str(address):
        return False
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in _NAT64):
            return False
    return (ip.is_global and not ip.is_private and not ip.is_loopback
            and not ip.is_link_local and not ip.is_multicast
            and not ip.is_reserved and not ip.is_unspecified)


def public_url(url, any_port=False, *, resolve=True, require_dns=False):
    """A public http(s) URL. Pages must use the standard ports; media streams on a public
    host may use any port (free playlists often serve on 8080 and the like)."""
    try:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ('http','https') or not u.hostname or u.username or u.password: return False
        name = u.hostname.lower().rstrip('.')
        if '%' in name or name in ('localhost','metadata.google.internal') or name.endswith(('.localhost','.local','.internal')): return False
        if not any_port and u.port is not None and u.port not in (80, 443): return False
        try:
            ipaddress.ip_address(name)
        except ValueError:
            if '.' not in name: return False
            if not resolve: return True
            port = u.port or (443 if u.scheme == 'https' else 80)
            try:
                infos = socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)
            except OSError:
                return not require_dns
            addresses = [info[4][0] for info in infos if info[4]]
            return bool(addresses) and all(is_public_ip(addr) for addr in addresses)
        return is_public_ip(name)
    except ValueError: return False


class PublicRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl, require_dns=True): raise ValueError('private redirect rejected')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _cffi_get_bytes(url, headers, limit, timeout):
    """Fetch a public URL using Chrome TLS impersonation, validating every redirect hop."""
    current = url
    for _ in range(6):
        if not public_url(current, require_dns=True):
            raise ValueError('private redirect rejected')
        response = _cffi_requests.get(
            current,
            headers=headers,
            impersonate='chrome',
            allow_redirects=False,
            timeout=timeout,
            stream=True,
        )
        try:
            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                location = response.headers.get('location')
                if not location:
                    raise urllib.error.HTTPError(current, status, f'HTTP {status}', None, None)
                current = urllib.parse.urljoin(current, location)
                continue
            if status >= 400:
                raise urllib.error.HTTPError(current, status, f'HTTP {status}', None, None)
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                chunks.extend(chunk)
                if len(chunks) > limit:
                    raise ValueError('response too large')
            return bytes(chunks), current
        finally:
            response.close()
    raise ValueError('too many redirects')


def fetch_html(url, referer=None, limit=1_500_000, timeout=15):
    if not public_url(url, require_dns=True): raise ValueError('invalid public URL')
    headers = {'User-Agent':UA, 'Accept':'text/html,application/xhtml+xml,*/*'}
    if referer: headers['Referer'] = referer
    opener = urllib.request.build_opener(PublicRedirect())
    try:
        with opener.open(urllib.request.Request(url,headers=headers),timeout=timeout) as r:
            data = r.read(limit+1); final = r.url
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429, 503) and _cffi_requests is not None:
            data, final = _cffi_get_bytes(url, headers, limit + 1, timeout)
        else:
            raise
    if len(data) > limit: raise ValueError('page too large')
    return data.decode('utf8','replace'), final


def fetch_json(url, referer=None, limit=2_000_000, timeout=15):
    """A public JSON document. Some providers gzip it even though no Accept-Encoding was sent."""
    if not public_url(url, require_dns=True): raise ValueError('invalid public URL')
    headers = {'User-Agent': UA, 'Accept': 'application/json,*/*'}
    if referer: headers['Referer'] = referer
    opener = urllib.request.build_opener(PublicRedirect())
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
            data = response.read(limit + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429, 503) and _cffi_requests is not None:
            data, _ = _cffi_get_bytes(url, headers, limit + 1, timeout)
        else:
            raise
    if len(data) > limit: raise ValueError('response too large')
    if data[:2] == b'\x1f\x8b':
        try: data = gzip.decompress(data)
        except OSError: raise ValueError('invalid gzip response') from None
    return json.loads(data.decode('utf8', 'replace'))


def sportsbite_stream_url(manifest_url):
    """SportsBite's embed pages carry their own playlist: /selfhost/embed/s-<id> and /247-embed/embed/<slug>.
    The page is read on selection, which is where the current playlist token now lives."""
    own = re.search(r'/selfhost/embed/(s-[A-Za-z0-9_-]+)', str(manifest_url))
    if own: return f'{SPORTSBITE}/selfhost/embed/{own.group(1)}'
    channel = re.search(r'/247-embed/embed/([A-Za-z0-9_/-]+)', str(manifest_url))
    if channel: return f'{SPORTSBITE}/247/{channel.group(1)}'
    return ''


def sportsbite_entries(game, title_matches):
    """Live event streams from SportsBite's public match API, its own HLS before the channel mirrors."""
    data = fetch_json(SPORTSBITE + '/api/forestgump/matches', SPORTSBITE + '/', timeout=10)
    days = data.get('days', []) if isinstance(data, dict) else []
    entries, seen = [], set()
    for day in days if isinstance(days, list) else []:
        events = day.get('events') if isinstance(day, dict) else None
        for event in events if isinstance(events, list) else []:
            if not isinstance(event, dict): continue
            try:
                start = dt.datetime.fromisoformat(str(event.get('start', '')).replace('Z', '+00:00'))
            except ValueError:
                continue
            # A timestamp without a zone is not safe to match to an ESPN kickoff.
            if start.utcoffset() is None or abs((start - game.start).total_seconds()) > 6 * 3600: continue
            # A finished match keeps listing its mirrors for a while, and they no longer play.
            if event.get('is_finished') and not event.get('is_live'): continue
            if not title_matches(str(event.get('title', '')), game): continue
            streams = event.get('streams')
            for stream in streams if isinstance(streams, list) else []:
                if not isinstance(stream, dict): continue
                url = sportsbite_stream_url(stream.get('manifest_url', ''))
                if not url or url in seen: continue
                seen.add(url)
                entries.append({'name': ' '.join(str(stream.get('name') or stream.get('label') or 'Stream').split()),
                                'quality': ' '.join(str(stream.get('quality') or '').split()),
                                'group': str(stream.get('stream_group') or ''),
                                'url': url})
    entries.sort(key=lambda item: item['group'] != 'hd')
    return entries


def vidara_stream(page, player_url, *, timeout=15):
    """Use the replay player's own JSON endpoint when its page advertises it."""
    parts = urllib.parse.urlsplit(player_url)
    match = re.fullmatch(r'/e/([A-Za-z0-9_-]+)', parts.path)
    if not match or '/api/stream' not in page or 'streaming_url' not in page:
        return None
    api = urllib.parse.urljoin(player_url, '/api/stream')
    if not public_url(api):
        raise ValueError('invalid player API URL')
    origin = f'{parts.scheme}://{parts.netloc}'
    payload = json.dumps({'filecode':match.group(1), 'device':'web', 'codecs':[]}).encode()
    req = urllib.request.Request(api, data=payload, headers={'User-Agent':UA,
        'Content-Type':'application/json', 'Accept':'application/json', 'Referer':player_url, 'Origin':origin})
    with urllib.request.build_opener(PublicRedirect()).open(req, timeout=timeout) as response:
        raw = response.read(500_001)
    if len(raw) > 500_000: raise ValueError('player API response too large')
    media = json.loads(raw).get('streaming_url', '')
    if not public_url(media): raise ValueError('player did not return a public media URL')
    return {'kind':'direct', 'url':media, 'referer':player_url}


def roxie_entries(game, title_matches, *, max_domains=2):
    """Plain HLS from RoxieStreams: its league page lists events, each event page names the
    playlist (`getRandomStream('nba6.m3u8','admin2')`) and a text file lists the hosts serving it."""
    section = ROXIE_PAGES.get(game.league)
    if not section: return []
    page, _ = fetch_html(f'{ROXIE}/{section}', timeout=8)
    links = re.findall(r'<a\s+href="(/[a-z]+-streams-\d+)"[^>]*>\s*([^<]+?)\s*</a>', page)
    matching = [href for href, title in links if title_matches(html.unescape(title), game)]
    if section == 'soccer':
        # The shared soccer listing can assign one path to two different matches.
        # Never offer that path as a source for either match.
        conflicting = {href for href, title in links if not title_matches(html.unescape(title), game)}
        matching = [href for href in matching if href not in conflicting]
    path = next(iter(matching), None)
    if not path: return []
    event, _ = fetch_html(ROXIE+path, ROXIE+'/', timeout=8)
    streams = re.findall(r'getRandomStream\(\s*\'([\w.-]+\.m3u8)\'(?:\s*,\s*\'(\w+)\')?\s*\)\)"[^>]*>\s*([^<]*?)\s*</button>', event)
    if not streams: return []
    default = re.search(r"var\s+subdomain\s*=\s*'(\w+)'", event)
    names = re.search(r"fetch\('(domains[\w.-]*\.txt)'\)", event)
    listing, _ = fetch_html(f'{ROXIE}/{names.group(1) if names else "domainsz77.txt"}', ROXIE+'/', limit=20_000, timeout=8)
    hosts = [h for h in listing.split() if re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', h)][:max_domains]
    entries = []
    for number, (playlist, sub, label) in enumerate(streams[:6], 1):
        sub = sub or (default.group(1) if default else 'admin2')
        for mirror, host in enumerate(hosts, 1):
            url = f'https://{sub}.{host}/{playlist}'
            if not public_url(url): continue
            name = label or f'Stream {number}'
            entries.append({'name':name if mirror == 1 else f'{name} | mirror {mirror}', 'url':url})
    return entries


def monster_entries(game):
    page, _ = fetch_html(MONSTER+'/')
    pattern=r'href=["\'](/matches/[^"\']*?-'+re.escape(game.id)+r')["\']'
    match=re.search(pattern,page,re.I)
    if not match: return []
    event_url=urllib.parse.urljoin(MONSTER,match.group(1))
    page, _=fetch_html(event_url,MONSTER+'/')
    pattern=r'<iframe\s+[^>]*src=["\'](https://piratecat\.store/smartplayer\.php\?[^"\']+)["\']'
    urls=list(dict.fromkeys(html.unescape(u) for u in re.findall(pattern,page,re.I)))
    return [{'name':f'Server {i}', 'url':u} for i,u in enumerate(urls[:20],1)]


def pitsport_entries(game, title_matches):
    """Pitsport's public JSON API names one 1080p HLS feed per event, behind a small player page.
    Leagues are listed once, then a competition's programs; match on both teams and start time."""
    section = PITSPORT_PAGES.get(game.league)
    if not section: return []
    def document(url):
        data = fetch_json(url, timeout=10)
        return data if isinstance(data, dict) else {}
    competitions = document(PITSPORT + '/api/v1/competitions').get('data') or []
    competition = next((item for item in competitions if isinstance(item, dict) and item.get('slug') == section), None)
    if not competition: return []
    programs = document(f"{PITSPORT}/api/v1/competitions/{competition['competitionId']}/programs").get('data') or []
    def same_event(item):
        try: start = int(item.get('sessionStart') or 0)
        except (TypeError, ValueError): return False
        return (isinstance(item, dict) and title_matches(str(item.get('titleText', '')), game)
                and abs(start - game.start.timestamp()) <= 6 * 3600)
    program = next((item for item in programs if isinstance(item, dict) and same_event(item)), None)
    if not program: return []
    play = document(f"{PITSPORT}/api/v1/programs/{program['programId']}/play").get('data') or {}
    if not isinstance(play, dict): return []
    videos = [item for item in (play.get('videos') or []) if isinstance(item, dict)]
    if not videos and isinstance(play.get('video'), dict): videos = [play['video']]
    entries, seen = [], set()
    for video in videos:
        url = video.get('embedUrl')
        if not isinstance(url, str) or url in seen or not public_url(url): continue
        seen.add(url)
        label = ' '.join(str(video.get('label') or '').split()) or 'Main feed'
        entries.append({'name': label, 'url': url, 'origin': str(video.get('origin') or '')})
    return entries


def embed_watch(embed_url, *, timeout=15):
    """Ask an embdlol player page's own API for its media URL and short-lived token."""
    match = re.search(r'/embed/([A-Za-z0-9-]+)', urllib.parse.urlsplit(embed_url).path)
    if not match: raise ValueError('unsupported player page')
    api = EMBD + '/watch'
    if not public_url(api): raise ValueError('invalid player API URL')
    payload = json.dumps({'watchId': match.group(1)}).encode()
    request = urllib.request.Request(api, data=payload, headers={
        'User-Agent': UA, 'Content-Type': 'application/json', 'Accept': 'application/json',
        'Referer': embed_url, 'Origin': 'https://embdlol.st'})
    with urllib.request.build_opener(PublicRedirect()).open(request, timeout=timeout) as response:
        raw = response.read(200_001)
    if len(raw) > 200_000: raise ValueError('player API response too large')
    data = json.loads(raw)
    if not isinstance(data, dict): raise ValueError('unexpected player response')
    url = data.get('url')
    if not isinstance(url, str) or not public_url(url):
        raise ValueError('player did not return a public media URL')
    token = data.get('hmk-token')
    return {'url': url, 'token': token if isinstance(token, str) else ''}


def media_variant(url, headers, *, timeout=10):
    """The highest-resolution playlist a master playlist names, or the URL when it is already media."""
    text, final = fetch_html(url, headers.get('Referer'), limit=500_000, timeout=timeout)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not any(line.startswith('#EXT-X-STREAM-INF') for line in lines): return final
    variants = []
    for index, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF'): continue
        size = re.search(r'RESOLUTION=(\d+)x(\d+)', line, re.I)
        rate = re.search(r'BANDWIDTH=(\d+)', line, re.I)
        if index + 1 < len(lines) and not lines[index + 1].startswith('#'):
            variants.append((int(size.group(2)) if size else 0, int(rate.group(1)) if rate else 0, lines[index + 1]))
    if not variants: return final
    return urllib.parse.urljoin(final, max(variants)[2])


def pitsport_stream(embed_url, *, timeout=15):
    """Resolve a Pitsport player page to its media playlist; `renew` fetches a fresh playlist and token."""
    watch = embed_watch(embed_url, timeout=timeout)
    headers = {'Referer': embed_url, 'Origin': 'https://embdlol.st', 'User-Agent': UA}
    media = media_variant(watch['url'], headers, timeout=timeout)
    def renew():
        fresh = embed_watch(embed_url, timeout=timeout)
        return media_variant(fresh['url'], headers, timeout=timeout), headers
    return media, headers, renew


class EmbedParser(HTMLParser):
    def __init__(self): super().__init__(); self.urls=[]
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag in ('iframe','video','source'):
            u=a.get('src') or a.get('data-src')
            if u: self.urls.append(u)
        if a.get('data-embed-url'): self.urls.append(a['data-embed-url'])
        if tag == 'script' and a.get('src','').startswith('https://watchfa.st/player-js/player.js'):
            ident = a.get('data-id','')
            if re.fullmatch(r'\d{1,3}',ident): self.urls.append('https://watchfa.st/player-js/frame.php?id='+ident)


def extract_player(start_url, max_pages=8, referer=None, *, timeout=15):
    """Follow player iframes and return a supported media source. No scripts are executed."""
    queue=[(start_url, referer or urllib.parse.urljoin(start_url, '/'))]; seen=set(); errors=[]
    while queue and len(seen)<max_pages:
        url, referer=queue.pop(0)
        if url in seen or not public_url(url): continue
        seen.add(url)
        host=urllib.parse.urlsplit(url).hostname or ''
        path=urllib.parse.urlsplit(url).path
        sf_match=re.fullmatch(r'/embed/(basketball|football|soccer|baseball|hockey)/([^/]+)',path)
        if host in ('streamfree.top','strmfree.st') and sf_match:
            category,variant=sf_match.groups()
            match=re.fullmatch(r'(.+?)(\d{3,4}p)(\d*)',variant)
            if match:
                key,quality,_=match.groups()
                return {'kind':'sf','url':SF_ROOT+'/embed/'+category+'/'+variant,'key':key,'quality':quality,'variant':variant,'category':category}
        if host in ('taifood-blog.asia','embedindia.st') and '/embed/' in url:
            return {'kind':'ppv','url':url}
        try: page, final = fetch_html(url,referer,timeout=timeout)
        except (OSError,ValueError) as exc:
            errors.append(type(exc).__name__); continue
        try:
            replay = vidara_stream(page, final, timeout=timeout)
            if replay: return replay
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(type(exc).__name__)
        # SportsBite's selfhost page keeps its current playlist in window.atob("...").
        encoded = re.search(r'\bvar\s+source\s*=\s*window\.atob\("([A-Za-z0-9+/=]+)"\)', page)
        if encoded:
            try: target = base64.b64decode(encoded.group(1)).decode('utf8', 'replace').strip()
            except ValueError: target = ''
            candidate = urllib.parse.urljoin(final, target) if target else ''
            if target and public_url(candidate):
                return {'kind':'direct', 'url':candidate, 'referer':final}
        # This player's playlists expire quickly and segments are wrapped in images.
        src=re.search(r'\bconst\s+SRC\s*=\s*["\']([^"\']+)["\']',page)
        edge=re.search(r'\bconst\s+EDGE\s*=\s*["\']([^"\']+)["\']',page)
        channel=re.search(r'\bconst\s+CHANNEL\s*=\s*["\']([\w-]+)["\']',page)
        if src and edge and channel and public_url(src.group(1)) and public_url(edge.group(1)) and '/api/playlist-token' in page:
            return {'kind':'relay','url':src.group(1),'edge':edge.group(1),'channel':channel.group(1),'referer':final}
        cleaned=html.unescape(page.replace('\\/','/'))
        # JSON player options escape '&' as \u0026; keep the query intact.
        cleaned=re.sub(r'\\u00([0-9a-fA-F]{2})',lambda m: chr(int(m.group(1),16)),cleaned)
        for m in re.finditer(r'unescape\(["\']([^"\']+)["\']\)',cleaned):
            cleaned += '\n'+urllib.parse.unquote(m.group(1))
        for m in re.finditer(r'(?:(?:https?:)?//)[a-zA-Z0-9][^\s"\'<>\\]*?\.m3u8(?:\?[^\s"\'<>\\]*)?',cleaned,re.I):
            candidate=urllib.parse.urljoin(final,m.group(0))
            if public_url(candidate):
                return {'kind':'direct','url':candidate,'referer':final}
        if re.search(r'<script[^>]+src=["\'][^"\']*/match\.js',page):
            # This player's match.js asks /api.php for the event's streams; ask it the same way.
            ident=urllib.parse.parse_qs(urllib.parse.urlsplit(final).query).get('id',[''])[0]
            if ident:
                try:
                    body,_=fetch_html(urllib.parse.urljoin(final,'/api.php?action=event&id='+urllib.parse.quote(ident)),final,timeout=timeout)
                    streams=json.loads(body).get('streams') or []
                    queue+=[(item['url'],final) for item in streams[:6] if isinstance(item,dict) and isinstance(item.get('url'),str)]
                except (OSError,ValueError,AttributeError) as exc:
                    errors.append(type(exc).__name__)
        parser=EmbedParser(); parser.feed(page)
        for child in parser.urls[:12]:
            target=urllib.parse.urljoin(final, html.unescape(child))
            if public_url(target) and urllib.parse.urlsplit(target).hostname not in ('www.youtube.com','youtube.com'):
                queue.append((target,final))
    detail = ', '.join(sorted(set(errors))) if errors else 'unsupported or unavailable player'
    raise ValueError('Could not extract a playable stream ('+detail+')')
