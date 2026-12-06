"""تغطية الوجوه في «ريلز القرآن»: يحسب أماكن الوجوه/الرؤوس/الحيوانات في مقطع (5 لقطات في الثانية).
النتيجة تُحفظ في reels/fc/<id>.json ويضع التطبيق غطاءً فوق كل مكان منها أثناء التشغيل.
القرار:
  clean  لا أثر لإنسان ولا حيوان → يُعرض بلا غطاء
  cover  إنسان/حيوان مؤكَّد → يُعرض مع الغطاء
  weak   أثر ضعيف غير مؤكَّد (قد يكون ناراً أو غيماً يشبه الوجه) → لا يُعرض احتياطاً
  big    الغطاء يملأ الشاشة أو الأشخاص كثيرون → لا يُعرض
النماذج: EfficientDet-Lite2 (mediapipe) للأشخاص والحيوانات، و YuNet (OpenCV) للوجوه."""
import os, cv2, mediapipe as mp
from mediapipe.tasks import python as mpt
from mediapipe.tasks.python import vision

M = os.path.expanduser('~/.cache/mp/')
ANIM = ['bird', 'cat', 'dog', 'horse', 'sheep', 'cow', 'elephant', 'bear', 'zebra', 'giraffe']
FPS = 5
_det = _yn = None

def _models():
    global _det, _yn
    if _det is None:
        _det = vision.ObjectDetector.create_from_options(vision.ObjectDetectorOptions(
            base_options=mpt.BaseOptions(model_asset_path=M + 'det.tflite'), score_threshold=0.3,
            category_allowlist=['person'] + ANIM, max_results=10))
        _yn = cv2.FaceDetectorYN.create(M + 'yunet.onnx', '', (320, 320), 0.6, 0.3, 50)
    return _det, _yn

def _inside(f, p):
    cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
    return p[0] <= cx <= p[0] + p[2] and p[1] <= cy <= p[1] + p[3]

def _frame(fr):
    """→ (boxes [x,y,w,h] كنِسَب، أقوى دليل: person, face, anim)"""
    det, yn = _models()
    H, W = fr.shape[:2]
    yn.setInputSize((W, H)); _, F = yn.detect(fr)
    faces = [] if F is None else [((f[0]) / W, (f[1]) / H, f[2] / W, f[3] / H, float(f[-1])) for f in F]
    im = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
    out = [f[:4] for f in faces]; sp = sa = 0.0
    sf = max([f[4] for f in faces], default=0.0)
    for d in det.detect(im).detections:
        b = d.bounding_box; c = d.categories[0]
        p = (b.origin_x / W, b.origin_y / H, b.width / W, b.height / H)
        if c.category_name == 'person':
            sp = max(sp, c.score)
            if any(_inside(f, p) for f in faces): continue
            w = max(p[2] * 0.6, 0.07); h = min(p[3] * 0.35, w * 1.4 * W / H)
            out.append((p[0] + p[2] / 2 - w / 2, p[1] - h * 0.08, w, h))      # الرأس: أعلى الجسم
        else:
            sa = max(sa, c.score); out.append(p)                               # الحيوان كله
    return out, (sp, sf, sa)

def _grow(b, k=1.45):
    x, y, w, h = b; nw, nh = w * k, h * k
    x0, y0 = max(0.0, x + w / 2 - nw / 2), max(0.0, y + h / 2 - nh / 2)
    return [x0, y0, min(1.0, x0 + nw) - x0, min(1.0, y0 + nh) - y0]

def _merge(bs):
    bs = [list(b) for b in bs]; ch = True
    while ch:
        ch = False
        for i in range(len(bs)):
            for j in range(i + 1, len(bs)):
                a, b = bs[i], bs[j]
                iw = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]); ih = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
                if iw > 0 and ih > 0 and iw * ih >= 0.3 * min(a[2] * a[3], b[2] * b[3]):   # نفس الوجه (متحرّكاً) — وجهان مختلفان يبقيان منفصلين
                    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
                    bs[i] = [x0, y0, max(a[0] + a[2], b[0] + b[2]) - x0, max(a[1] + a[3], b[1] + b[3]) - y0]
                    del bs[j]; ch = True; break
            if ch: break
    return bs

def track(path):
    cap = cv2.VideoCapture(path); fps = cap.get(cv2.CAP_PROP_FPS) or 30
    raw, ev, hs = [], [], []; i = 0; nxt = 0.0; W = H = 0
    while True:
        ok = cap.grab()
        if not ok: break
        if i / fps >= nxt - 1e-6:
            ok, fr = cap.retrieve()
            if ok:
                H, W = fr.shape[:2]; bs, e = _frame(fr)
                raw.append([_grow(b) for b in bs]); ev.append(e)
                hh = cv2.calcHist([cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)], [0, 1], None, [24, 16], [0, 180, 0, 256]); cv2.normalize(hh, hh); hs.append(hh)
            nxt += 1 / FPS
        i += 1
    cap.release()
    n = len(raw)
    if not n: return {'d': 'err'}
    strong = sum(1 for sp, sf, sa in ev if sp >= 0.6 or sf >= 0.85 or sa >= 0.6)
    any_ = sum(1 for r in raw if r)
    if not any_: return {'d': 'clean', 'n': n}
    if strong < 3: return {'d': 'weak', 'n': n, 'hit': any_, 'strong': strong}
    # تغيّر المشهد (قطع): لا يمتد الغطاء عبره إلا لقطة واحدة (0.2ث) حتى لا يغطّي الآية في المشهد التالي
    shot = [0] * n
    for t in range(1, n): shot[t] = shot[t - 1] + (1 if cv2.compareHist(hs[t - 1], hs[t], cv2.HISTCMP_CORREL) < 0.5 else 0)
    # سدّ الفجوات داخل المشهد نفسه: إن غاب الكاشف لحظة (حتى ثانيتين) بين لقطتين فيهما غطاء، يبقى الغطاء
    # (لكل وجه على حدة: إن ظهر وجه قبل اللقطة وبعدها في المكان نفسه تقريباً وغاب فيها، يُضاف)
    G = 2 * FPS; g = [list(r) for r in raw]
    def ov(a, b):
        iw = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]); ih = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
        return iw > 0 and ih > 0 and iw * ih >= 0.3 * min(a[2] * a[3], b[2] * b[3])
    for t in range(n):
        for u in range(max(0, t - G), t):
            if shot[u] != shot[t]: continue
            for p in raw[u]:
                if any(ov(p, c) for c in g[t]): continue
                for v in range(t + 1, min(n, t + G + 1)):
                    if shot[v] != shot[t]: break
                    q = next((q for q in raw[v] if ov(p, q)), None)
                    if q: g[t] += [p, q]; break
    # توسيع زمني ±0.6ث (لتأخّر المزامنة في الهاتف) داخل المشهد
    R = 3; f = []
    for t in range(n):
        a = []
        for u in range(max(0, t - R), min(n, t + R + 1)):
            if shot[u] == shot[t] or abs(u - t) <= 1: a += g[u]
        f.append(_merge(a))
    area = [sum(b[2] * b[3] for b in r) for r in f if r]
    mx = max(len(r) for r in f)
    if (sum(area) / len(area)) > 0.5 or mx > 6: return {'d': 'big', 'n': n, 'area': round(float(sum(area) / len(area)), 3), 'mx': mx}
    enc = lambda r: ';'.join(','.join(str(int(round(v * 1000))) for v in b) for b in r)
    return {'d': 'cover', 'n': n, 'hit': any_, 'strong': strong,
            'trk': {'a': round(W / H, 4), 'fps': FPS, 'r': 0, 'f': [enc(r) for r in f]}}

if __name__ == '__main__':
    import sys, json
    r = track(sys.argv[1]); t = r.pop('trk', None)
    print(json.dumps(r), (len(json.dumps(t, separators=(',', ':'))) if t else 0))
    if t and len(sys.argv) > 2: json.dump(t, open(sys.argv[2], 'w'), separators=(',', ':'))
