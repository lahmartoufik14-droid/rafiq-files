#!/usr/bin/env python3
"""دماج — «ريلز القرآن»: إضافة المقاطع الجديدة من القنوات تلقائياً (يعمل يومياً على GitHub Actions، أو يدوياً).
  python3 tools/reels_update.py [--root .] [--per 40] [--max 150]
- يقرأ reels/list.json (المقاطع المعروضة) و reels/seen.json (كل ما فُحص قبلُ، المقبول والمرفوض)
- يجلب آخر المقاطع القصيرة من كل قناة (yt-dlp)، ويستبعد الأناشيد والفتاوى والدروس (من العنوان)
- يفحص كل مقطع جديد (tools/fctrack.py، 5 لقطات في الثانية): بلا ذوات أرواح → يُضاف؛ فيه إنسان/حيوان مؤكَّد →
  يُضاف مع «تغطية الوجوه» (reels/fc/<id>.json يضع التطبيق منه غطاءً فوق كل وجه)؛ أثر غير مؤكَّد أو غطاء يملأ الشاشة → لا يُضاف
- يكتب list.json و seen.json؛ والتطبيق يقرأ list.json بلا تحديث.
يحتاج: yt-dlp mediapipe opencv-python-headless + det.tflite و yunet.onnx في ~/.cache/mp (الخطوة في ملف العمل تنزّلهما).
"""
import json, os, re, sys, glob, subprocess, tempfile, time

args = sys.argv[1:]
ROOT = args[args.index('--root') + 1] if '--root' in args else '.'
PER = int(args[args.index('--per') + 1]) if '--per' in args else 40
MAX = int(args[args.index('--max') + 1]) if '--max' in args else 150   # حدّ الفحص في المرة الواحدة (الباقي في اليوم التالي)
LIST = os.path.join(ROOT, 'reels', 'list.json')
SEEN = os.path.join(ROOT, 'reels', 'seen.json')
FCD = os.path.join(ROOT, 'reels', 'fc')   # أماكن الوجوه لكل مقطع يُعرض مع التغطية
MP = os.path.expanduser(os.environ.get('MP_DIR', '~/.cache/mp'))

QW = re.compile(r'(تلاو|قرآن|قران|القرآن|القران|سور[ةه]|﴿|quran|qur|surah|sura|recit|القارئ|قارئ|القارى|ترتيل|الآي[ةه]|الاي[ةه]|آي[ةه])', re.I)
BAD = re.compile(r'(منشد|نشيد|انشود|أنشود|تكبيرات|حكم |#حكم|فتوى|فتوي|شرح|خطب[ةه]|أذكار|اذكار|يتحدث|يوضح|نصيحة|حكاية|مقتطفات|علامات الساعة|الطب_النبوي|بديل شات|التطبيق|أقوال|اقوال|درس|كرومات اسلامية|music|موسيقى)', re.I)
QURAN_ONLY = {'elmanhaj_elsalafi'}   # قناة فيها فتاوى أيضاً: التلاوات فقط

def ytdlp(*a, timeout=180):
    return subprocess.run([sys.executable, '-m', 'yt_dlp', '--no-warnings', '--socket-timeout', '20', *a], capture_output=True, text=True, timeout=timeout)

def latest(handle):
    r = ytdlp('--flat-playlist', '--playlist-end', str(PER), '--print', '%(id)s\t%(title)s\t%(view_count)s', f'https://www.youtube.com/@{handle}/shorts')
    out = []
    for ln in r.stdout.splitlines():
        p = ln.split('\t')
        if len(p) >= 2 and re.fullmatch(r'[A-Za-z0-9_-]{11}', p[0]):
            out.append((p[0], p[1], int(p[2]) if len(p) > 2 and p[2].isdigit() else 0))
    if not out: print('  لا نتائج من', handle, (r.stderr or '')[-300:], flush=True)
    return out

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def check(vid):
    """True = بلا ذوات أرواح · 'fc' = يُعرض مع تغطية الوجوه · False = مرفوض · None = تعذّر (يُعاد في المرة القادمة)"""
    import fctrack
    with tempfile.TemporaryDirectory() as td:
        r = ytdlp('-q', '-f', 'bv*[height<=640][ext=mp4]/bv*[height<=640]/worst', '-S', 'res:640', '--print-to-file', '%(playable_in_embed)s\t%(duration)s', td + '/m.txt',
                  '-o', td + '/v.%(ext)s', 'https://www.youtube.com/shorts/' + vid)
        m = open(td + '/m.txt').read().split('\t') if os.path.exists(td + '/m.txt') else []
        vf = glob.glob(td + '/v.*')
        if not vf or not m: print('  تعذّر', vid, (r.stderr or '')[-200:], flush=True); return None, {}, None
        info = {'emb': m[0].strip(), 'dur': m[1].strip() if len(m) > 1 else ''}
        if info['emb'] != 'True': return False, info, None
        try:
            if int(float(info['dur'] or 0)) > 180: return False, info, None
        except Exception: pass
        t = fctrack.track(vf[0]); trk = t.pop('trk', None); info.update(t)
        if t['d'] == 'clean': return True, info, None
        if t['d'] == 'cover' and trk: return 'fc', info, trk
        if t['d'] == 'err': return None, info, None
        return False, info, None   # weak / big

def main():
    L = json.load(open(LIST, encoding='utf-8'))
    seen = set(json.load(open(SEEN))) if os.path.exists(SEEN) else set()
    have = {x[0] for x in L['I']}; seen |= have
    chi = {c[0]: i for i, c in enumerate(L['ch'])}
    added = 0; checked = 0
    for handle, ci in chi.items():
        for vid, title, views in latest(handle):
            if vid in seen: continue
            if checked >= MAX: break
            if BAD.search(title) or (handle in QURAN_ONLY and not QW.search(title)):
                seen.add(vid); continue
            ok, info, trk = check(vid); checked += 1
            print(' ', {True: 'مقبول', 'fc': 'مقبول مع تغطية الوجوه', None: 'تعذّر'}.get(ok, 'مرفوض'), vid, info, flush=True)
            if ok is None: continue
            seen.add(vid)
            if ok == 'fc':
                os.makedirs(FCD, exist_ok=True)
                json.dump(trk, open(os.path.join(FCD, vid + '.json'), 'w'), separators=(',', ':'))
                L['I'].insert(0, [vid, ci, title, max(views, 1), 1]); added += 1
            elif ok:
                L['I'].insert(0, [vid, ci, title, max(views, 1)]); added += 1
            time.sleep(1)
    L['up'] = time.strftime('%Y-%m-%d')
    json.dump(L, open(LIST, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    json.dump(sorted(seen), open(SEEN, 'w'), separators=(',', ':'))
    print(f'فُحص {checked} · أُضيف {added} · المجموع {len(L["I"])}', flush=True)

if __name__ == '__main__':
    main()
