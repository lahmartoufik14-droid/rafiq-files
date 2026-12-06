#!/usr/bin/env python3
"""دماج — «ريلز القرآن»: إضافة المقاطع الجديدة من القنوات تلقائياً (يعمل يومياً على GitHub Actions، أو يدوياً).
  python3 tools/reels_update.py [--root .] [--per 40] [--max 150]
- يقرأ reels/list.json (المقاطع المعروضة) و reels/seen.json (كل ما فُحص قبلُ، المقبول والمرفوض)
- يجلب آخر المقاطع القصيرة من كل قناة (yt-dlp)، ويستبعد الأناشيد والفتاوى والدروس (من العنوان)
- يفحص كل مقطع جديد إطاراً كل ثانية: إن ظهر فيه إنسان أو وجه أو حيوان أو طائر لا يُضاف (إخفاء ذوات الأرواح آلياً)
- يكتب list.json و seen.json؛ والتطبيق يقرأ list.json بلا تحديث.
يحتاج: yt-dlp mediapipe opencv-python-headless + نموذجي mediapipe في ~/.cache/mp (الخطوة في ملف العمل تنزّلهما).
"""
import json, os, re, sys, glob, subprocess, tempfile, time

args = sys.argv[1:]
ROOT = args[args.index('--root') + 1] if '--root' in args else '.'
PER = int(args[args.index('--per') + 1]) if '--per' in args else 40
MAX = int(args[args.index('--max') + 1]) if '--max' in args else 150   # حدّ الفحص في المرة الواحدة (الباقي في اليوم التالي)
LIST = os.path.join(ROOT, 'reels', 'list.json')
SEEN = os.path.join(ROOT, 'reels', 'seen.json')
MP = os.path.expanduser(os.environ.get('MP_DIR', '~/.cache/mp'))

QW = re.compile(r'(تلاو|قرآن|قران|القرآن|القران|سور[ةه]|﴿|quran|qur|surah|sura|recit|القارئ|قارئ|القارى|ترتيل|الآي[ةه]|الاي[ةه]|آي[ةه])', re.I)
BAD = re.compile(r'(منشد|نشيد|انشود|أنشود|تكبيرات|حكم |#حكم|فتوى|فتوي|شرح|خطب[ةه]|أذكار|اذكار|يتحدث|يوضح|نصيحة|حكاية|مقتطفات|علامات الساعة|الطب_النبوي|بديل شات|التطبيق|أقوال|اقوال|درس|كرومات اسلامية|music|موسيقى)', re.I)
QURAN_ONLY = {'elmanhaj_elsalafi'}   # قناة فيها فتاوى أيضاً: التلاوات فقط
TH_PERSON, TH_FACE, TH_ANIM = 0.3, 0.6, 0.3
ANIMALS = ['bird', 'cat', 'dog', 'horse', 'sheep', 'cow', 'elephant', 'bear', 'zebra', 'giraffe']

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

_det = None
def detectors():
    global _det
    if _det is None:
        from mediapipe.tasks import python as mpt
        from mediapipe.tasks.python import vision
        od = vision.ObjectDetector.create_from_options(vision.ObjectDetectorOptions(
            base_options=mpt.BaseOptions(model_asset_path=os.path.join(MP, 'det.tflite')),
            score_threshold=0.25, category_allowlist=['person'] + ANIMALS, max_results=5))
        fd = vision.FaceDetector.create_from_options(vision.FaceDetectorOptions(
            base_options=mpt.BaseOptions(model_asset_path=os.path.join(MP, 'face.tflite')), min_detection_confidence=0.5))
        _det = (od, fd)
    return _det

def scan(path):
    import cv2, mediapipe as mp
    od, fd = detectors()
    cap = cv2.VideoCapture(path); fps = cap.get(cv2.CAP_PROP_FPS) or 25
    step = max(1, int(fps)); person = face = anim = 0.0; i = 0; n = 0
    while cap.grab():
        if i % step == 0:
            ok, fr = cap.retrieve()
            if ok:
                n += 1
                im = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
                for d in od.detect(im).detections:
                    c = d.categories[0]
                    if c.category_name == 'person': person = max(person, c.score)
                    else: anim = max(anim, c.score)
                for d in fd.detect(im).detections: face = max(face, d.categories[0].score)
                if person >= TH_PERSON or face >= TH_FACE or anim >= TH_ANIM: break
        i += 1
    cap.release()
    return round(person, 2), round(face, 2), round(anim, 2), n

def check(vid):
    """True = مقبول · False = مرفوض · None = تعذّر (يُعاد في المرة القادمة)"""
    with tempfile.TemporaryDirectory() as td:
        r = ytdlp('-q', '-f', 'bv*[width<=360][ext=mp4]/bv*[height<=360]/worst', '--print-to-file', '%(playable_in_embed)s\t%(duration)s', td + '/m.txt',
                  '-o', td + '/v.%(ext)s', 'https://www.youtube.com/shorts/' + vid)
        m = open(td + '/m.txt').read().split('\t') if os.path.exists(td + '/m.txt') else []
        vf = glob.glob(td + '/v.*')
        if not vf or not m: print('  تعذّر', vid, (r.stderr or '')[-200:], flush=True); return None, {}
        info = {'emb': m[0].strip(), 'dur': m[1].strip() if len(m) > 1 else ''}
        if info['emb'] != 'True': return False, info
        try:
            if int(float(info['dur'] or 0)) > 180: return False, info
        except Exception: pass
        p, f, a, n = scan(vf[0]); info.update(person=p, face=f, anim=a, fr=n)
        return (p < TH_PERSON and f < TH_FACE and a < TH_ANIM and n > 0), info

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
            ok, info = check(vid); checked += 1
            print(' ', 'مقبول' if ok else ('تعذّر' if ok is None else 'مرفوض'), vid, info, flush=True)
            if ok is None: continue
            seen.add(vid)
            if ok:
                L['I'].insert(0, [vid, ci, title, max(views, 1)]); added += 1
            time.sleep(1)
    L['up'] = time.strftime('%Y-%m-%d')
    json.dump(L, open(LIST, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    json.dump(sorted(seen), open(SEEN, 'w'), separators=(',', ':'))
    print(f'فُحص {checked} · أُضيف {added} · المجموع {len(L["I"])}', flush=True)

if __name__ == '__main__':
    main()
