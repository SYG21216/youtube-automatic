#!/usr/bin/env python3
"""make.py - build a vertical Short from a script: Pixabay clips + Google TTS narration + pop captions.

    python3 make.py script.json --sheet DIR   # candidate thumbnails per scene, pick ids into "clips"
    python3 make.py script.json [-o out.mp4]

script.json:
    {"title": "상단 고정 제목\\n*강조*는 노란색",
     "style": "optional "story": 이슈 썰 layout - black screen, Pixabay clips or {"img": url} stills in a middle band, narration captions;
               "pick": 하루한픽 layout - white header/footer, no TTS, original-audio scenes only,
               with "comment" (one reaction line under the video) and "credit" (출처 line);
               "rank": TOP N 랭킹 layout - black screen, yellow/white title with *red* highlight, numbered list
               on the left that fills in as each orig scene plays (scenes carry "rank": 5, "name": "도겸",
               "comment": "한줄평 바 문구"), white-box dialogue captions from "lines", no TTS",
     "voice": "optional Google TTS voice name (default VOICE)",
     "shop": true for product Shorts only - shows the "추천템은 프로필 링크에서!" end note,
     "source": "optional local long-form video; then scenes use "src": [start seconds, ...] instead of query,
                or {"orig": [start, end], "lines": [[start, "도겸", "what they say"], ...]} to play the original
                (any scene may add "label": "삶의 질" - a red keyword box shown during that scene)
                moment with its own sound, captioned per line with the speaker's name ("" when unsure)",
     "scenes": [{"say": "나레이션 문장, *강조 단어*는 노란 자막", "query": "english pixabay search",
                 "clips": [123, 456]}]}   # optional Pixabay ids chosen from --sheet

Reads PIXABAY_API_KEY and GOOGLE_TTS_KEY from the environment. Needs ffmpeg/ffprobe (with libass).
"""
import argparse, base64, json, re, random, os, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from cards import CARD_BG, STYLES as CARD_STYLES, card_lines

VOICE = "ko-KR-Chirp3-HD-Kore"
BRAND = "대신봐드림"  # channel name shown in the pick-style header
FONT_URL = "https://raw.githubusercontent.com/orioncactus/pretendard/main/packages/pretendard/dist/public/static/Pretendard-ExtraBold.otf"
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
MAX_TTS_CHARS = 700  # per Short; keeps Google TTS far inside its free tier
# 16:9 source -> 9:16: sharp picture across the middle, blurred zoomed copy behind it
FIT = ("[0:v]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5,"
       "eq=brightness=-0.12[bg];[b]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,fps=30,setsar=1")
# "pick" style: picture in a 1080x810 band on white, header (brand + title) above, comment + credit below
PICK_TOP = 520
FIT_PICK = (f"[0:v]scale=1080:810:force_original_aspect_ratio=increase,crop=1080:810,setsar=1,"
            f"pad=1080:1920:0:{PICK_TOP}:white,fps=30")
# vertical (phone-shot) source: full-screen picture, white title band over the top
FIT_PICK_V = f"[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,drawbox=0:0:1080:{PICK_TOP - 20}:white:t=fill,fps=30"
# "rank" style (TOP N): black screen, title band on top, picture 1080x1020, comment bar under it
RANK_TOP = 360
RANK_H = 700   # picture height; comment bar ends at y≈1210, well above the Shorts bottom overlay (profile, title, buttons)
FIT_RANK = (f"[0:v]scale=1080:{RANK_H}:force_original_aspect_ratio=increase,crop=1080:{RANK_H},setsar=1,"
            f"pad=1080:1920:0:{RANK_TOP}:black,fps=30")
RANK_COLORS = ["&H3C3CFF&", "&H32C8FF&", "&H5AD25A&", "&H3C96FF&"]  # 1 red, 2 gold, 3 green, 4 orange, rest white
RED = r"{\c&H2A2AE8&}"
# "story" style (이슈 썰): black screen, title on top, picture band in the middle, narration captions under it
STORY_TOP = 500
FIT_STORY = (f"scale=1080:810:force_original_aspect_ratio=increase,crop=1080:810,setsar=1,"
             f"pad=1080:1920:0:{STORY_TOP}:black,fps=30")
# "doc" style (연예인 다큐 롱폼): 1920x1080, full-frame pictures, narration captions at the bottom
FIT_DOC = "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080,fps=30,setsar=1"
MAX_DOC_TTS_CHARS = 6000  # one long-form a day ≈ 190k chars/month, still far inside the 1M free tier
GREEN = r"&H3CFF5A&"  # pick-style speech captions, like the variety-show subtitles viewers know
DRIVE_BGM = "쇼츠BGM"
BGM_LUFS = -32  # background music loudness (narration sits around -16): clearly there, never in the way
BGM_XFADE = 3   # seconds of crossfade where a short track loops back to its start
CUT = 2.5      # seconds per stock clip; fast cuts read as current
CHUNK = 9      # max chars per caption pop
END_NOTE = "추천템은 프로필 링크에서!"  # last seconds of product Shorts ("shop": true); points at the profile affiliate link
CAPTIONS = False  # spoken-line / narration captions; the title (and pick comment/credit) always show
YELLOW = r"{\c&H00E0FF&}"
OLD_ID = 100000  # ponytail: Pixabay ids below this are ~2015-2021 uploads; tune if picks look dated

def get(url, data=None, headers={}):
    # Pixabay 403s the default urllib User-Agent
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "Mozilla/5.0", **headers})
    for wait in (3, 0):  # Pixabay's CDN sometimes answers 429
        try:
            with urllib.request.urlopen(req) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code != 429 or not wait:
                raise
            time.sleep(wait)

def font():
    path = os.path.join(CACHE, "Pretendard-ExtraBold.otf")
    if not os.path.exists(path):
        os.makedirs(CACHE, exist_ok=True)
        open(path, "wb").write(get(FONT_URL))
    return CACHE

def tts(text, out, voice=VOICE):
    # "..." makes Chirp voices stop for ~0.6s mid-sentence; a comma keeps the flow
    text = re.sub(r"\s*(\.{2,}|…)+\s*", ", ", text.replace("*", "")).strip(", ")
    body = {"input": {"text": text}, "voice": {"languageCode": "ko-KR", "name": voice},
            "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 44100, "speakingRate": 1.2}}
    r = get(f"https://texttospeech.googleapis.com/v1/text:synthesize?key={os.environ['GOOGLE_TTS_KEY']}",
            json.dumps(body).encode(), {"Content-Type": "application/json"})
    raw = out + ".raw.wav"
    open(raw, "wb").write(base64.b64decode(json.loads(r)["audioContent"]))
    # each scene is synthesized separately; trim the silence at both ends so scenes join without dead air
    trim = "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.05"
    ff("-i", raw, "-af", f"{trim},areverse,{trim},areverse,apad=pad_dur=0.15", "-ac", "1", "-ar", "44100", out)
    os.remove(raw)

def pixabay(**params):
    q = urllib.parse.urlencode({"key": os.environ["PIXABAY_API_KEY"], "safesearch": "true", **params})
    return json.loads(get(f"https://pixabay.com/api/videos/?{q}"))["hits"]

def pixabay_images(query):
    q = urllib.parse.urlencode({"key": os.environ["PIXABAY_API_KEY"], "q": query, "image_type": "photo", "safesearch": "true", "per_page": 20})
    return json.loads(get(f"https://pixabay.com/api/?{q}"))["hits"]

def drive_bgm(tmp):
    """Random track from the Drive folder 쇼츠BGM (YouTube Audio Library, no attribution needed); story style only."""
    from upload import drive_ls, drive_get
    try:
        tracks = drive_ls(DRIVE_BGM, "audio/")
        calm = [x for x in tracks if not re.search(r"feat|vocal|remix", x["name"], re.I)]  # sung tracks fight the narration
        f = random.choice(calm or tracks)
        print(f"bgm: {f['name']}")
        return drive_get(f["id"], os.path.join(tmp, "bgm.mp3"))
    except Exception as e:  # music is nice-to-have; never block the upload over it
        print(f"warning: drive bgm failed: {e}", file=sys.stderr)

def bgm_bed(path, need, tmp):
    """One track for the whole video: loudness-normalised, looped with crossfades if it is shorter, faded at both ends."""
    d = duration(path)
    n = 1 if d >= need else min(20, int((need - d) // max(1, d - BGM_XFADE)) + 2)
    ins = sum([["-i", path] for _ in range(n)], [])
    chain, last = "", "[0:a]"
    for k in range(1, n):
        chain += f"{last}[{k}:a]acrossfade=d={BGM_XFADE}:c1=tri:c2=tri[x{k}];"
        last = f"[x{k}]"
    out = os.path.join(tmp, "bed.wav")
    ff(*ins, "-filter_complex", f"{chain}{last}loudnorm=I={BGM_LUFS}:TP=-9:LRA=7,atrim=0:{need:.3f},asetpts=PTS-STARTPTS,"
       f"afade=t=in:d=1.5,afade=t=out:st={max(0, need - 2.5):.2f}:d=2.5[m]", "-map", "[m]", "-ar", "44100", "-ac", "2", out)
    return out

def search(query):
    hits = pixabay(q=query, per_page=30, video_type="film")[:12]
    # keep relevance order, but vertical first and the dated-looking early stock (low ids) last
    hits.sort(key=lambda h: (h["id"] < OLD_ID, h["videos"]["medium"]["width"] > h["videos"]["medium"]["height"]))
    return hits

def clip_urls(scene, n, used):
    """Clips the script picked by id (from --sheet), else best search hits."""
    if scene.get("clips"):
        hits = [pixabay(id=i)[0] for i in scene["clips"]]
    else:
        hits = [h for h in search(scene["query"]) if h["id"] not in used]
    if not hits:
        sys.exit(f"no pixabay video for query: {scene['query']!r}")
    picked = [hits[i % len(hits)] for i in range(n)]
    used.update(h["id"] for h in picked)
    return [h["videos"]["medium"]["url"] or h["videos"]["small"]["url"] for h in picked]

def sheet(script, outdir):
    """Contact sheet of the top 8 candidates per scene, labelled 0-7, so a human/Claude can pick clip ids."""
    os.makedirs(outdir, exist_ok=True)
    for i, s in enumerate(script["scenes"]):
        hits = search(s["query"])[:8]
        with tempfile.TemporaryDirectory() as tmp:
            for n, h in enumerate(hits):
                # thumbnails come in mixed formats/sizes; normalise each before tiling
                raw = os.path.join(tmp, f"raw{n}")
                open(raw, "wb").write(get(h["videos"]["medium"]["thumbnail"]))
                ff("-i", raw, "-vf", "scale=360:360:force_original_aspect_ratio=decrease,pad=360:360:(ow-iw)/2:(oh-ih)/2,"
                   f"drawtext=fontfile={os.path.join(font(), 'Pretendard-ExtraBold.otf')}:text='{n}':x=12:y=8:"
                   "fontsize=56:fontcolor=yellow:borderw=4", os.path.join(tmp, f"{n:02d}.png"))
            out = os.path.join(outdir, f"scene_{i}.jpg")
            if hits:
                ff("-i", os.path.join(tmp, "%02d.png"), "-vf", "tile=4x2", "-frames:v", "1", out)
        print(f"scene {i} [{s['query']}] {out if hits else 'NO RESULTS'}  " + " ".join(f"{n}={h['id']}" for n, h in enumerate(hits)))

def snap(span, starts):
    """Widen an original-audio span to whole transcript lines so nobody is cut off mid-sentence:
    start at the line that is playing at `a`, end where the line playing at `b` finishes (= next line's start)."""
    a, b = span
    if not starts:
        return a, b
    a2 = max([t for t in starts if t <= a + 0.3] or [a])
    later = [t for t in starts if t > b - 0.3]
    b2 = later[0] if later else b
    return a2, max(b2, b)

def duration(path):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "csv=p=0", path]).strip())

def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args], check=True)

def chunks(say, limit=CHUNK):
    """Split narration into short caption pops, keeping *highlight* spans across splits."""
    out, cur, hl = [], [], False
    for word in say.split():
        styled = YELLOW if hl else ""  # highlight may continue from the previous chunk
        for ch in word:
            if ch == "*":
                hl = not hl
                styled += YELLOW if hl else r"{\c&HFFFFFF&}"
            else:
                styled += ch
        plain = "".join(w for w, _ in cur) + word.replace("*", "")
        if cur and len(plain) > limit:
            out.append(cur); cur = []
        cur.append((word.replace("*", ""), styled))
    out.append(cur)
    # each chunk: (plain length for timing, styled ASS text that resets colour at the end)
    return [(len("".join(p for p, _ in c)), " ".join(s for _, s in c) + r"{\c&HFFFFFF&}") for c in out]

DOC_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: DTitle,Pretendard ExtraBold,96,&H00FFFFFF,&H00FFFFFF,&H00000000,&HA0000000,0,0,0,0,100,100,0,0,1,8,4,5,120,120,0,1
Style: DLabel,Pretendard ExtraBold,54,&H00FFFFFF,&H00FFFFFF,&H007E2EFF,&H00000000,0,0,0,0,100,100,0,0,3,14,0,7,80,80,70,1
""" + CARD_STYLES + """Style: DCap,Pretendard ExtraBold,58,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,5,2,2,160,160,70,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

def ts(t):
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"

RANK_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: RTitle,Pretendard ExtraBold,88,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,4,0,8,40,40,100,1
Style: RList,Pretendard ExtraBold,56,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,5,0,7,0,0,0,1
Style: RCap,Pretendard ExtraBold,62,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,3,12,0,2,60,60,0,1
Style: RBar,Pretendard ExtraBold,1,&H00FFFFFF,&H00FFFFFF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1
Style: RNote,Pretendard ExtraBold,44,&H00202020,&H00202020,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,4,0,40,0,1
Style: RCredit,Pretendard ExtraBold,30,&H00888888,&H00888888,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

AVATAR = ["&H5A8CFF&", "&HE0A040&", "&H70C070&", "&HC070D0&", "&H40B0E0&", "&HA0A0A0&", "&H8060E0&", "&H60D0C0&"]

def mosaic(rnd, x, y):
    """Blurred-looking commenter: 5x5 pixel avatar in a random colour + a row of grey nickname blocks."""
    base = rnd.choice(AVATAR)
    bb, gg, rr = (int(base[i:i + 2], 16) for i in (2, 4, 6))
    out = []
    for i in range(5):
        for j in range(5):
            if (i, j) in ((0, 0), (0, 4), (4, 0), (4, 4)):
                continue  # cut corners so it reads as a round profile picture
            k = rnd.uniform(0.7, 1.25)
            c = "&H%02X%02X%02X&" % tuple(min(255, int(v * k)) for v in (bb, gg, rr))
            out.append(f"{{\\pos({x + j * 18},{y + i * 18})\\c{c}\\p1}}m 0 0 l 18 0 18 18 0 18{{\\p0}}")
    for j in range(rnd.randint(5, 9)):
        g = rnd.randint(0xB0, 0xD8)
        out.append(f"{{\\pos({150 + j * 16},{y + 6})\\c&H{g:02X}{g:02X}{g:02X}&\\p1}}m 0 0 l 16 0 16 22 0 22{{\\p0}}")
    return out

def rank_ass(title, timeline, entries, credit, end):
    """TOP N layout. entries: [(start, end, rank, name, comment)] in play order (usually N..1)."""
    first, _, rest = title.replace("\\n", "\n").partition("\n")
    t = YELLOW + first + r"{\c&HFFFFFF&}" + (r"\N" + rest if rest else "")
    while "*" in t:
        t = t.replace("*", RED, 1).replace("*", r"{\c&HFFFFFF&}", 1)
    n = max((e[2] for e in entries), default=0)
    bar_y = RANK_TOP + RANK_H
    rnd = random.Random(title)  # same video -> same fake commenters on re-render
    lines = [f"Dialogue: 1,{ts(0)},{ts(end)},RTitle,,0,0,0,,{t}",
             f"Dialogue: 0,{ts(0)},{ts(end)},RBar,,0,0,0,,{{\\pos(0,{bar_y})\\p1}}m 0 0 l 1080 0 1080 150 0 150{{\\p0}}",
             f"Dialogue: 1,{ts(0)},{ts(end)},RCredit,,0,0,0,,{{\\pos(40,{bar_y + 162})}}{credit}"]
    for a, b, _, _, c in entries:  # each moment gets its own commenter: mosaic avatar + mosaic nickname
        lines += [f"Dialogue: 1,{ts(a)},{ts(b)},RBar,,0,0,0,,{d}" for d in mosaic(rnd, 40, bar_y + 35)]
        if c:
            fs = min(100, 1500 // max(len(c), 1))  # long comments shrink instead of running under the like/share buttons
            lines.append(f"Dialogue: 2,{ts(a)},{ts(b)},RNote,,0,0,0,,{{\\pos(150,{bar_y + 98})\\fscx{fs}\\fscy{fs}\\fad(150,0)}}{c}")
    for k in range(1, n + 1):
        y, c = RANK_TOP + 30 + (k - 1) * 72, RANK_COLORS[k - 1] if k <= len(RANK_COLORS) else "&HFFFFFF&"
        lines.append(f"Dialogue: 2,{ts(0)},{ts(end)},RList,,0,0,0,,{{\\pos(50,{y})\\c{c}}}{k}.")
        for a, b, r, name, _ in entries:
            if r == k:  # the name stays once its moment has played
                lines.append(f"Dialogue: 2,{ts(a)},{ts(end)},RList,,0,0,0,,{{\\pos(118,{y})\\c{c}\\fscx70\\fscy70"
                             f"\\t(0,150,\\fscx110\\fscy110)\\t(150,250,\\fscx100\\fscy100)}}{name}")
    lines += [f"Dialogue: 3,{ts(a)},{ts(b)},RCap,,0,0,0,,{{\\pos(540,{bar_y - 60})}}{text}" for a, b, text in timeline]
    return RANK_HEAD + "\n".join(lines) + "\n"

def ass(title, timeline, cap_y=1180, pick=None, labels=(), captions=CAPTIONS, shop=False, total=0, doc=False, cards=()):
    head = DOC_HEAD if doc else """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Title,Pretendard ExtraBold,88,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,7,0,8,60,60,230,1
Style: Cap,Pretendard ExtraBold,96,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,9,5,5,70,70,0,1
Style: PTitle,Pretendard ExtraBold,80,&H00000000,&H00000000,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,2,60,60,1430,1
Style: PBrand,Pretendard ExtraBold,50,&H007E2EFF,&H007E2EFF,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,8,60,60,190,1
Style: PCap,Pretendard ExtraBold,72,&H005AFF3C,&H005AFF3C,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,7,0,5,60,60,0,1
Style: PNote,Pretendard ExtraBold,66,&H00000000,&H00000000,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,8,60,60,1385,1
Style: PCredit,Pretendard ExtraBold,44,&H00777777,&H00777777,&H00FFFFFF,&H00000000,0,0,0,0,100,100,0,0,1,0,0,2,60,60,150,1
Style: PNoteV,Pretendard ExtraBold,58,&H005AFF3C,&H005AFF3C,&H00000000,&H00000000,0,0,0,0,100,100,0,0,3,14,0,8,60,60,540,1
Style: Label,Pretendard ExtraBold,64,&H00FFFFFF,&H00FFFFFF,&H002A2AE8,&H00000000,0,0,0,0,100,100,0,0,3,14,0,5,60,60,0,1
Style: End,Pretendard ExtraBold,58,&H00FFFFFF,&H00FFFFFF,&H007E2EFF,&H00000000,0,0,0,0,100,100,0,0,3,16,0,5,60,60,0,1
Style: PCreditV,Pretendard ExtraBold,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,4,0,2,60,60,120,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    end = total or (timeline[-1][1] if timeline else 0)  # captionless Shorts (live clips) still need the header for the whole video
    t = title.replace("\\n", "\n").replace("\n", r"\N")
    hl, base = (r"{\c&H7E2EFF&}", r"{\c&H000000&}") if pick else (YELLOW, r"{\c&HFFFFFF&}")
    while "*" in t:
        t = t.replace("*", hl, 1).replace("*", base, 1)
    if doc:  # title card only at the start; chapters come in as labels, narration as captions
        lines = [f"Dialogue: 1,{ts(0)},{ts(min(6, end))},DTitle,,0,0,0,,{{\\fad(300,500)}}{t}"] if t else []
        lines += [f"Dialogue: 1,{ts(a)},{ts(min(b, a + 4))},DLabel,,0,0,0,,{{\\fad(200,300)}}{text}" for a, b, text in labels]
        lines += [f"Dialogue: 0,{ts(a)},{ts(b)},DCap,,0,0,0,,{text}" for a, b, text in timeline]
        lines += list(cards)
        return head + "\n".join(lines) + "\n"
    if pick:
        v = "V" if pick.get("vertical") else ""
        note = f"* {pick['comment']} *" if v and pick.get("comment") else pick.get("comment", "")
        lines = [f"Dialogue: 1,{ts(0)},{ts(end)},PBrand,,0,0,0,,{BRAND}",
                 f"Dialogue: 1,{ts(0)},{ts(end)},PTitle,,0,0,0,,{t}",
                 f"Dialogue: 1,{ts(0)},{ts(end)},PNote{v},,0,0,0,,{note}",
                 f"Dialogue: 1,{ts(0)},{ts(end)},PCredit{v},,0,0,0,,{pick.get('credit', '')}"]
    else:
        lines = [f"Dialogue: 1,{ts(0)},{ts(end)},Title,,0,0,0,,{t}"]
    pop = r"{\pos(540,%d)\fscx75\fscy75\t(0,90,\fscx105\fscy105)\t(90,160,\fscx100\fscy100)}" % cap_y
    if shop and END_NOTE and end > 3:
        lines.append(f"Dialogue: 2,{ts(end - 2.5)},{ts(end)},End,,0,0,0,,{{\\pos(540,1660)\\fad(200,0)}}{END_NOTE}")
    # per-scene keyword label (꿀템 style: one red box per item)
    lines += [f"Dialogue: 1,{ts(a)},{ts(b)},Label,,0,0,0,,{{\\pos(540,{cap_y})}}{text}" for a, b, text in labels]
    if captions:
        lines += [f"Dialogue: 0,{ts(a)},{ts(b)},{'PCap' if pick else 'Cap'},,0,0,0,,{pop}{text}" for a, b, text in timeline]
    return head + "\n".join(lines) + "\n"

def make(script, out):
    with tempfile.TemporaryDirectory() as tmp:
        used, fontsdir, t = set(), font(), 0.0
        pick = script if script.get("style") == "pick" else None
        if pick:
            w, h = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                            "stream=width,height", "-of", "csv=p=0", script["source"]]).decode().split(",")[:2]
            pick = {**pick, "vertical": int(h) > int(w)}
        story = script.get("style") == "story"
        doc = script.get("style") == "doc"
        rank = script.get("style") == "rank"
        reset = "{\\c%s}" % GREEN if pick else "{\\c&HFFFFFF&}"
        vparts, aparts, timeline, labels, cards, entries = [], [], [], [], [], []
        tr = os.path.join(os.path.dirname(script.get("source", "")), "transcript.txt")
        starts = sorted(float(l.split()[0]) for l in open(tr) if l.strip()) if script.get("source") and os.path.exists(tr) else []
        for i, s in enumerate(script["scenes"]):
            wav = os.path.join(tmp, f"{i}.wav")
            source = s.get("source", script.get("source"))  # a doc can mix several CC source videos
            if source != script.get("source"):
                tr2 = os.path.join(os.path.dirname(source or ""), "transcript.txt")
                starts_s = sorted(float(l.split()[0]) for l in open(tr2) if l.strip()) if source and os.path.exists(tr2) else []
            else:
                starts_s = starts
            if s.get("orig"):
                # the people's own voices: play the source moment with its sound, captioned
                a, b = snap(s["orig"], starts_s)
                ff("-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", source, "-vn",
                   "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", wav)
                if s.get("lines"):
                    # [[start sec, speaker or "", text], ...] -> one caption per line, speaker name in pink
                    d = b - a
                    for k, (lt, who, text) in enumerate(s["lines"]):
                        end = s["lines"][k + 1][0] if k + 1 < len(s["lines"]) else b
                        name = f"{{\\c&H7E2EFF&}}{who}{reset} " if who and not rank else ""
                        timeline.append((t + max(lt - a, 0), t + min(end, b) - a, name + text))
                    s = {**s, "say": "", "src": [a]}
                else:
                    s = {**s, "say": s.get("caption", ""), "src": [a]}
            else:
                tts(s["say"], wav, script.get("voice", VOICE))
            d = duration(wav)
            if rank:
                entries.append((t, t + d, s["rank"], s["name"], s.get("comment", "")))
            if s.get("label"):
                labels.append((t, t + d, s["label"]))
            aparts.append(wav)
            # captions: spread over the scene by character count
            cs = chunks(s["say"], 24 if doc else CHUNK) if s["say"] else []; total = sum(n for n, _ in cs) or 1; c = t
            for n, text in cs:
                timeline.append((c, c + d * n / total, text)); c += d * n / total
            if s.get("src"):
                # review mode: cuts of the source video at the given start times, fitted over a blurred copy
                cuts = s["src"]  # not `starts`: that name holds the transcript line starts used by snap()
                for j, st in enumerate(cuts):
                    seg = os.path.join(tmp, f"{i}_{j}.mp4")
                    ff("-ss", f"{st:.2f}", "-i", source, "-t", f"{d / len(cuts):.3f}", "-an",
                       "-filter_complex", "[0:v]" + FIT_DOC if doc else FIT_RANK if rank else (FIT_PICK_V if pick["vertical"] else FIT_PICK) if pick else FIT, "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", seg)
                    vparts.append(seg)
                t += d
                continue
            if s.get("card"):
                # motion-graphics card: plain background here, the drawing goes into the subtitle layer
                seg = os.path.join(tmp, f"{i}.mp4")
                ff("-f", "lavfi", "-i", f"color=c={CARD_BG}:s={'1920x1080' if doc else '1080x1920'}:r=30", "-t", f"{d:.3f}",
                   "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", seg)
                vparts.append(seg)
                cards += card_lines(s["card"], t, t + d)
                t += d
                continue
            if s.get("img"):
                # still pictures (Pixabay / Wikimedia Commons, see source.py images), slow zoom so they don't look frozen
                imgs = s["img"] if isinstance(s["img"], list) else [s["img"]]
                for j, im in enumerate(imgs):
                    src, seg = os.path.join(tmp, f"{i}_{j}.img"), os.path.join(tmp, f"{i}_{j}.mp4")
                    open(src, "wb").write(get(im) if im.startswith("http") else open(im, "rb").read())
                    ff("-loop", "1", "-i", src, "-t", f"{d / len(imgs):.3f}", "-vf",
                       ("scale=2300:1294:force_original_aspect_ratio=increase,crop=2300:1294,zoompan=z='1+0.0006*on':d=1:s=1920x1080:fps=30,setsar=1" if doc else
                        "scale=1300:975:force_original_aspect_ratio=increase,crop=1300:975,"
                        f"zoompan=z='1+0.0008*on':d=1:s=1080x810:fps=30,{FIT_STORY if story else 'pad=1080:1920:0:555:black'}"),
                       "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", seg)
                    vparts.append(seg)
                t += d
                continue
            # video: cut the scene into ~CUT-second stock clips
            k = max(1, round(d / CUT))
            for j, url in enumerate(clip_urls(s, k, used)):
                src, seg = os.path.join(tmp, f"{i}_{j}.src.mp4"), os.path.join(tmp, f"{i}_{j}.mp4")
                try:
                    data = get(url)
                except urllib.error.HTTPError:  # ponytail: one fallback clip when the CDN refuses this one
                    data = get(clip_urls({"query": s.get("query", "")}, 1, used)[0])
                open(src, "wb").write(data)
                ff("-stream_loop", "-1", "-i", src, "-t", f"{d / k:.3f}", "-an", "-vf",
                   FIT_DOC if doc else FIT_STORY if story else "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,"
                   "eq=saturation=1.15:contrast=1.05,setsar=1",
                   "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", seg)
                vparts.append(seg)
            t += d
        lst = lambda name, parts: (open(os.path.join(tmp, name), "w").write("".join(f"file '{p}'\n" for p in parts)), os.path.join(tmp, name))[1]
        ff("-f", "concat", "-safe", "0", "-i", lst("v.txt", vparts), "-c", "copy", os.path.join(tmp, "v.mp4"))
        ff("-f", "concat", "-safe", "0", "-i", lst("a.txt", aparts), "-c", "copy", os.path.join(tmp, "a.wav"))
        sub = os.path.join(tmp, "s.ass")
        cap_y = (1480 if pick["vertical"] else PICK_TOP + 700) if pick else STORY_TOP + 930 if story else 1440 if script.get("source") else 1180
        # a card-first doc opens on its own headline card, so skip the separate title card
        shown_title = "" if doc and script["scenes"][0].get("card") else script.get("title", "")
        open(sub, "w").write(rank_ass(script["title"], timeline, entries, script.get("credit", ""), t) if rank else
                             ass(shown_title, timeline, cap_y, pick, labels, CAPTIONS or story, script.get("shop", False), t, doc, cards))
        # background music only for story style (others keep the original voices clean)
        bgm = drive_bgm(tmp) if story or doc else None
        mus = ["-i", bgm_bed(bgm, t, tmp)] if bgm else []
        amix = ("[1:a]aformat=channel_layouts=stereo[nar];[nar][2:a]amix=inputs=2:duration=first:normalize=0[a]"
                if bgm else "[1:a]anull[a]")
        ff("-i", os.path.join(tmp, "v.mp4"), "-i", os.path.join(tmp, "a.wav"), *mus,
           "-filter_complex", f"[0:v]subtitles={sub}:fontsdir={fontsdir}[v];{amix}", "-map", "[v]", "-map", "[a]", "-t", f"{t:.3f}",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", out)
    return out

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("script"); p.add_argument("-o", "--out", default="short.mp4"); p.add_argument("--sheet")
    a = p.parse_args()
    script = json.load(open(a.script))
    says = [i for i, s in enumerate(script["scenes"]) if s.get("say")]
    if script.get("style") in ("pick", "rank") and says: sys.exit(f"{script['style']} style has no narration: use orig scenes only")
    if script.get("style") == "rank" and any(not (s.get("orig") and s.get("rank") and s.get("name")) for s in script["scenes"]):
        sys.exit("rank style: every scene needs orig, rank and name")
    # review style: narration only as the opening hook and the closing line; the middle is the people themselves
    if script.get("source") and script.get("style") != "doc" and set(says) - {0, len(script["scenes"]) - 1}:
        sys.exit("narration only in the first and last scene; middle scenes must be orig")
    need = (["GOOGLE_TTS_KEY"] if says else []) + ([] if script.get("source") else ["PIXABAY_API_KEY"])
    missing = [k for k in need if not os.environ.get(k)]
    if missing: sys.exit(f"missing env: {', '.join(missing)}")
    if a.sheet:
        sheet(script, a.sheet); sys.exit()
    chars = sum(len(s.get("say", "")) for s in script["scenes"])
    # free-tier guard: 1M TTS chars/month free; 9 shorts/day x 700 x 31 = ~20% of it
    cap = MAX_DOC_TTS_CHARS if script.get("style") == "doc" else MAX_TTS_CHARS
    if chars > cap: sys.exit(f"script too long for the free TTS budget: {chars} > {cap} chars")
    out = make(script, a.out)
    d = duration(out)
    print(f"{out} ({d:.1f}s)")
    if d > 179 and script.get("style") != "doc": print("warning: over 3 minutes - YouTube will not treat it as a Short", file=sys.stderr)
