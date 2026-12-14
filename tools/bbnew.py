#!/usr/bin/env python3
"""دماج — الفتاوى الجديدة من موقع الشيخ ابن باز رحمه الله (تحديث تلقائي).
يعمل يومياً على GitHub Actions (أو يدوياً) داخل مجلد المستودع rafiq-files:
  python3 tools/bbnew.py [--full] [--dry-run] [--root .]
- يقرأ packs/binbaz/base-ids.json.gz  (فتاوى النسخة المدمجة في التطبيق v1)
- يقرأ packs/binbaz/new-latest.json   (المؤشّر) و packs/binbaz/new/new-vN.json.gz (الفتاوى المضافة)
- يبحث عن الجديد: أرقام بعد آخر رقم + آخر صفحات كل نوع + فحص كامل للفجوات إذا تغيّر عدد فتاوى الموقع
- إن وُجد جديد: يكتب new-v(N+1).json.gz ويحدّث المؤشّر (التطبيق يقرأ المؤشّر ثم الملف)
بلطف مع الموقع: 3 طلبات متوازية وتأخير بسيط.
"""
import json, os, re, sys, time, html, gzip, hashlib, threading, datetime
from concurrent.futures import ThreadPoolExecutor
import requests
from bs4 import BeautifulSoup

BASE = 'https://binbaz.org.sa'
UA = {'User-Agent': 'Mozilla/5.0 (Dammaj app updater; non-commercial; credits binbaz.org.sa)'}
WORKERS, DELAY = 3, 0.3
AUDIO_PREFIX = 'https://files.zadapps.info/binbaz.org.sa/fatawa/'
args = sys.argv[1:]
ROOT = args[args.index('--root') + 1] if '--root' in args else '.'
FULL = '--full' in args
DRY = '--dry-run' in args
P = lambda *a: os.path.join(ROOT, 'packs', 'binbaz', *a)
sess = threading.local()

class FetchError(RuntimeError):
    """A source request/shape failed.  Never advance the published pointer."""

def S():
    if not hasattr(sess, 's'):
        sess.s = requests.Session(); sess.s.headers.update(UA)
    return sess.s

def get(url, tries=4):
    """Return only a verified source response; a network/5xx failure is fatal.

    `None` is reserved for an ordinary missing numeric item.  Listing/stats
    callers reject it, while the high-ID probe can safely ignore it.
    """
    last = None
    for t in range(tries):
        try:
            r = S().get(url, timeout=30)
            if r.status_code == 200 and r.text: return r.text
            if r.status_code in (404, 410): return None
            last = f'HTTP {r.status_code}'
        except Exception as e:
            last = repr(e)
        if t + 1 < tries: time.sleep(2 + t * 4)
    raise FetchError(f'failed source request {url}: {last}')

def clean_inline(el):
    for s in el.select('sup'): s.decompose()
    for s in el.select('section.footnotes'): s.decompose()
    for s in el.select('span.aaya'): s.replace_with('﴿' + s.get_text().strip() + '﴾')
    for s in el.select('span.hadith'):
        t = s.get_text().strip()
        s.replace_with(t if t.startswith('«') else '«' + t + '»')
    for s in el.select('span.arabisque'): s.replace_with('')
    for br in el.select('br'): br.replace_with('\n')
    for b in el.select('div, p, li'): b.insert_after('\n')
    t = el.get_text().replace('\xa0', ' ')
    t = re.sub(r'[ \t]+', ' ', t); t = re.sub(r' *\n *', '\n', t)
    return re.sub(r'\n{2,}', '\n', t).strip()

KIND_BY_NAME = {'مجموع الفتاوى': 1, 'نور على الدرب': 2, 'فتاوى الدروس': 3, 'فتاوى الجامع الكبير': 4}

def parse(h, fid):
    soup = BeautifulSoup(h, 'html.parser')
    h1 = soup.select_one('h1.article-title')
    if not h1: return None
    title = h1.get_text(' ', strip=True)
    q = soup.select_one('h2.article-title__question')
    question = re.sub(r'^(السؤال\s*:|س\s*:)\s*', '', clean_inline(q) if q else '').strip()
    body = soup.select_one('div.article-content')
    refs, answer = [], ''
    if body:
        refs = list(dict.fromkeys(r for r in (c.get_text(' ', strip=True) for c in body.select('section.footnotes cite, section.footnotes li')) if r))
        answer = re.sub(r'^(الجواب\s*:|ج\s*:)\s*', '', clean_inline(body)).strip()
    if not answer: return None
    audio = ''
    m = re.search(r'https:\\?/\\?/files\.zadapps\.info[^"&]*?\.mp3', h)
    if m: audio = m.group(0).replace('\\/', '/')
    i = h.find('<h1 class="article-title'); j = h.find('box__body__element', i)
    seg = h[i:j if j > 0 else i + 200000]
    tags = list(dict.fromkeys(html.unescape(t).strip() for t in re.findall(r'class="categories__item">([^<]+)<', seg)))
    kind = 0
    bc = soup.select_one('.breadcrumb, nav[aria-label=breadcrumb], ol.breadcrumb')
    if bc:
        for n, k in KIND_BY_NAME.items():
            if n in bc.get_text(' '): kind = k
    if not kind:
        for n, k in KIND_BY_NAME.items():
            if n in ' '.join(refs) or (n == 'مجموع الفتاوى' and 'مجموع فتاوى' in ' '.join(refs)): kind = k
    return [int(fid), kind, title, ' | '.join(refs), tags, audio, question, answer]

def site_count():
    h = get(f'{BASE}/stats')
    if h is None: raise FetchError('official stats endpoint unexpectedly returned 404')
    t = html.unescape(re.sub(r'<[^>]+>', ' ', h))
    m = re.search(r'فتاوى\s+(\d+)', re.sub(r'\s+', ' ', t))
    if not m: raise FetchError('could not validate official fatwa count')
    return int(m.group(1))

def listing_ids(kind, page):
    h = get(f'{BASE}/fatwas/kind/{kind}?page={page}') if page else get(f'{BASE}/fatwas/kind/{kind}')
    if h is None: raise FetchError(f'official listing kind {kind} page {page} unexpectedly returned 404')
    ids = {int(x) for x in re.findall(r'https://binbaz\.org\.sa/fatwas/(\d+)/', h)}
    pages = [int(x) for x in re.findall(rf'fatwas/kind/{kind}\?page=(\d+)', h)]
    if not ids: raise FetchError(f'official listing kind {kind} page {page} had no recognizable fatwa IDs')
    return ids, max(pages) if pages else 1

def main():
    base = set(json.load(gzip.open(P('base-ids.json.gz'), 'rt')))
    ptr = json.load(open(P('new-latest.json'))) if os.path.exists(P('new-latest.json')) else {'v': 0}
    docs = []
    if ptr.get('v'):
        docs = json.load(gzip.open(P('new', f"new-v{ptr['v']}.json.gz"), 'rt'))['docs']
    have = {d[0] for d in docs}
    known = base | have
    mx = max(known)
    C = site_count()
    print('base', len(base), 'new', len(have), 'max', mx, 'site', C, 'last site', ptr.get('siteCount'), flush=True)

    cand = set(range(mx + 1, mx + 301))                      # الأرقام بعد آخر فتوى
    for k in (1, 2, 3, 4):                                   # آخر صفحات كل نوع
        ids, last = listing_ids(k, 0); cand |= ids
        for p in range(max(1, last - 2), last + 1):
            ids, _ = listing_ids(k, p); cand |= ids
            time.sleep(DELAY)
    full = FULL or (C is not None and C != ptr.get('siteCount'))
    if full:                                                  # فحص كامل للفجوات
        cand |= set(range(1, mx + 1))
    cand -= known
    print('probe', len(cand), 'full' if full else '', flush=True)

    found, fatal, lock, cnt = [], [], threading.Lock(), [0]
    def work(fid):
        try:
            h = get(f'{BASE}/fatwas/{fid}/x')
            time.sleep(DELAY)
            with lock:
                cnt[0] += 1
                if cnt[0] % 500 == 0: print(time.strftime('%H:%M:%S'), cnt[0], '/', len(cand), 'found', len(found), flush=True)
            if h is None: return                         # ordinary unused numeric ID
            rec = parse(h, fid)
            if rec:
                with lock: found.append(rec)
        except Exception as e:
            with lock: fatal.append((fid, repr(e)))
    with ThreadPoolExecutor(WORKERS) as ex: list(ex.map(work, sorted(cand)))
    if fatal:
        # The entire run is rejected.  Do not publish a subset while a request
        # or parser failure leaves unknown gaps in the claimed update.
        raise FetchError(f'{len(fatal)} candidate failures; first={fatal[0]}')
    print('found', len(found), 'candidate failures', len(fatal), flush=True)

    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    today = now[:10]
    if found:
        for r in found: r.append(today)                      # تاريخ الإضافة
        docs = sorted(docs + found, key=lambda d: d[0])
        v = ptr.get('v', 0) + 1
        os.makedirs(P('new'), exist_ok=True)
        raw = json.dumps({'v': v, 'base': 'binbaz-v1', 'audioPrefix': AUDIO_PREFIX,
                          'cols': ['id', 'kind', 'title', 'ref', 'tags', 'audio', 'q', 'a', 'added'], 'docs': docs},
                         ensure_ascii=False, separators=(',', ':')).encode()
        gz = gzip.compress(raw, 9, mtime=0)
        if not DRY:
            open(P('new', f'new-v{v}.json.gz'), 'wb').write(gz)
            for f in os.listdir(P('new')):                    # يبقى الإصدار السابق فقط احتياطاً
                m = re.match(r'new-v(\d+)\.json\.gz$', f)
                if m and int(m.group(1)) < v - 1: os.remove(P('new', f))
        ptr = {'v': v, 'n': len(docs), 'added': len(found), 'file': f'packs/binbaz/new/new-v{v}.json.gz',
               'size': len(gz), 'sha256': hashlib.sha256(gz).hexdigest(), 'updated': now}
    ptr['checked'] = now
    ptr['siteCount'] = C
    old = open(P('new-latest.json')).read() if os.path.exists(P('new-latest.json')) else ''
    lastchk = json.loads(old).get('checked', '') if old else ''
    # A dry run may build and validate a prospective version, but it never
    # changes either the content file or the pointer consumed by the app.
    if DRY:
        print('dry run: verified', len(found), 'new fatwas; no files written')
        return
    # بلا جديد: لا نكتب إلا مرة في الأسبوع (ليبقى الجدول اليومي فعّالاً على GitHub)
    if found or not old or today >= (lastchk[:10] and (datetime.date.fromisoformat(lastchk[:10]) + datetime.timedelta(days=6)).isoformat()) \
            or ptr.get('siteCount') != json.loads(old).get('siteCount'):
        json.dump(ptr, open(P('new-latest.json'), 'w'), ensure_ascii=False, indent=1)
        print('wrote pointer v', ptr['v'], 'docs', ptr.get('n', 0))
    else:
        print('no change')

if __name__ == '__main__':
    main()
