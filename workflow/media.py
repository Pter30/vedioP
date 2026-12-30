"""质检与合成（全部走 ffmpeg）。"""
import array, difflib, hashlib, json, math, re, subprocess
from pathlib import Path
from PIL import Image
from planner import chars, path

W, H, FPS = 1080, 1920, 30


def ff(*a):
    r = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-nostats", *map(str, a)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("ffmpeg 失败: " + r.stderr[-800:])
    return r.stderr


def probe(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
                       capture_output=True, text=True, check=True)
    d = json.loads(r.stdout)
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    return dict(w=v["width"], h=v["height"], dur=float(d["format"]["duration"]),
                audio=any(s["codec_type"] == "audio" for s in d["streams"]))


def speech_span(p, dur):
    """人声起止时间，用来剪气口和给字幕对时。按 50ms 能量判断，阈值相对人声音量，不怕环境底噪。"""
    pcm = array.array("h", subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(p), "-af", "highpass=f=150", "-ar", "8000", "-ac", "1", "-f", "s16le", "-"],
        capture_output=True, check=True).stdout)
    n, db = 400, []
    for i in range(0, len(pcm) - n + 1, n):
        db.append(20 * math.log10(math.sqrt(sum(x * x for x in pcm[i:i + n]) / n) / 32768 + 1e-6))
    if not db:
        return None
    loud = sorted(db)[int(len(db) * 0.8)]
    on = [i for i, v in enumerate(db) if v > loud - 14]
    if loud < -45 or len(on) < 10:
        return None
    return on[0] * 0.05, min(dur, (on[-1] + 1) * 0.05)


_asr = None


def transcribe(p, model_dir):
    global _asr
    import numpy as np, sherpa_onnx
    if _asr is None:
        d = Path(model_dir)
        _asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(d / "model.int8.onnx"), tokens=str(d / "tokens.txt"), language="zh", use_itn=False)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    st = _asr.create_stream()
    st.accept_waveform(16000, np.frombuffer(raw, dtype=np.float32))
    _asr.decode_stream(st)
    return st.result


def qc(p, shot, cfg):
    """只查机器能可靠判断的项；像不像同一个人、手指、表情交给人工挑片。"""
    i, bad = probe(p), []
    if i["h"] <= i["w"]:
        bad.append("不是竖屏")
    if i["dur"] < shot["duration"] - 0.6:
        bad.append(f"时长不足 {i['dur']:.1f}s")
    if not i["audio"]:
        return dict(ok=False, issues=bad + ["没有声音"], span=None, match=None)
    span = speech_span(p, i["dur"])
    if not span:
        bad.append("没有检测到人声")
    log = ff("-i", p, "-vf", "blackdetect=d=0.2,freezedetect=n=0.0005:d=1", "-an", "-f", "null", "-")
    if "black_start" in log:
        bad.append("有黑屏")
    if "freeze_start" in log:
        bad.append("画面卡住超过1秒")
    match = None
    if cfg["qc"]["asr_model_dir"] and shot["provider"] != "mock":
        from pypinyin import lazy_pinyin  # 按读音比较：品牌名常被识别成同音字
        clean = lambda s: lazy_pinyin(re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s).lower())
        res = transcribe(p, cfg["qc"]["asr_model_dir"])
        heard, want = res.text, clean(shot["spoken"])
        toks = [(clean(k), t) for k, t in zip(res.tokens, res.timestamps) if clean(k)]
        n = len(want)
        # 模型说完台词后偶尔会自己加话：台词逐字念对时，在多余内容开始前剪断
        if span and len(toks) > n and [y for k, _ in toks[:n] for y in k] == want:
            cut = min(toks[n][1] - 0.13, toks[n - 1][1] + 0.35)  # 合成时会再留 0.12 秒尾巴
            span, heard = (span[0], max(cut, toks[n - 1][1])), shot["spoken"]
        match = round(difflib.SequenceMatcher(None, want, clean(heard)).ratio(), 3)
        if match < cfg["qc"]["min_text_match"]:
            bad.append(f"台词不符（{match}）：{heard}")
    return dict(ok=not bad, issues=bad, span=span, match=match)


def _ts(t):
    cs = round(max(t, 0) * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass(events, font):
    st = lambda n, size, colour, al, mv, it: (f"Style: {n},{font},{size},{colour},&H00FFFFFF,&H00202020,&H80000000,"
                                              f"-1,{it},0,0,100,100,1,0,1,4,3,{al},60,60,{mv},1")
    return "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 2", "", "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,"
        "StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding",
        st("Sub", 74, "&H00FFFFFF", 5, 0, -1), st("Date", 78, "&H00FFFFFF", 8, 210, -1),
        st("Label", 32, "&H30FFFFFF", 7, 70, 0), "", "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text", *events, ""])


def _sticker(src, dst, box):
    im = Image.open(src).convert("RGBA")
    im = im.crop(im.getbbox())
    k = min(box[0] / im.width, box[1] / im.height)
    im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS).save(dst)


def compose(video, plan, picks, cfg, work, clip_cache, out):
    """picks: {镜头: (视频文件, 人声区间)}"""
    c, work = cfg["compose"], Path(work)
    work.mkdir(parents=True, exist_ok=True)
    clips, events, stickers, t0 = [], [], [], 0.0
    for n, key in enumerate(video["shots"]):
        shot, (src, span) = plan["shots"][key], picks[key]
        dur = probe(src)["dur"]
        a, b = max(0, span[0] - 0.1), min(dur, span[1] + 0.12)
        # 归一化后的镜头跨成片复用：同一镜头只转码一次
        tag = hashlib.sha256(f"{src}|{Path(src).stat().st_mtime_ns}|{a:.3f}|{b:.3f}|{c['speed']}|{shot['flip']}".encode()).hexdigest()[:16]
        clip = Path(clip_cache) / f"{tag}.mov"
        if not clip.exists():
            clip.parent.mkdir(parents=True, exist_ok=True)
            part = clip.with_suffix(".part.mov")
            ff("-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", src, "-vf",
               f"setpts=(PTS-STARTPTS)/{c['speed']},scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,"
               f"crop={W}:{H},fps={FPS},setsar=1,format=yuv420p" + (",hflip" if shot["flip"] else ""),
               "-af", f"asetpts=PTS-STARTPTS,atempo={c['speed']},loudnorm=I=-16:TP=-1.5,aresample=48000,apad",
               "-t", f"{(b - a) / c['speed']:.3f}", "-ac", 2,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 14, "-c:a", "pcm_s16le", part)
            part.replace(clip)
        length = probe(clip)["dur"]
        clips.append(clip)
        # 按字数把字幕分配到人声区间内
        phrases = shot["subtitle"].split("|")
        s0, s1 = t0 + (span[0] - a) / c["speed"], t0 + (span[1] - a) / c["speed"]
        total, acc, begins = sum(map(chars, phrases)) or 1, 0, []
        for p in phrases:
            begins.append(s0 + (s1 - s0) * acc / total)
            acc += chars(p)
        items = [x for x in shot["overlay"].split(";") if x]
        y = 1130 if items else 1330
        for i, p in enumerate(phrases):
            end = begins[i + 1] if i + 1 < len(phrases) else t0 + length
            safe = re.sub(r"[{}\\]", "", p)
            # 强调词：放大 + 黄色
            txt = re.sub(r"\*(.+?)\*", r"{\\c&H3CE6FF&\\fs96}\1{\\c&HFFFFFF&\\fs74}", safe)
            events.append(f"Dialogue: 1,{_ts(begins[i])},{_ts(end)},Sub,,0,0,0,,"
                          f"{{\\an5\\pos({W // 2},{y})\\fscx70\\fscy70\\t(0,110,\\fscx104\\fscy104)\\t(110,180,\\fscx100\\fscy100)}}{txt}")
        pops = [(x.split("@")[0], begins[int(x.split("@")[1])]) for x in items if "@" in x]
        for i, (name, at) in enumerate(pops):
            stickers.append((name, at, pops[i + 1][1] if i + 1 < len(pops) else t0 + length, (560, 480), 1240))
        if "mechanism" in items:
            prev = stickers and stickers[-1][0] == "mechanism" and abs(stickers[-1][2] - t0) < 0.05
            if prev:  # 相邻镜头连续展示，不重复弹出
                stickers[-1] = (*stickers[-1][:2], t0 + length, *stickers[-1][3:])
            else:
                stickers.append(("mechanism", t0 + 0.15, t0 + length, (980, 480), 1230))
        if "date" in items:
            events.append(f"Dialogue: 1,{_ts(t0)},{_ts(t0 + length)},Date,,0,0,0,,"
                          + re.sub(r"[{}\\]", "", cfg["vars"]["live_date_text"] or "【live_date_text】"))
        t0 += length
    label = c["ai_label"] + ("  ·  占位预览" if any(plan["shots"][k]["provider"] == "mock" for k in video["shots"]) else "")
    events.append(f"Dialogue: 2,{_ts(0)},{_ts(t0)},Label,,0,0,0,,{label}")
    (work / "sub.ass").write_text(_ass(events, c["font"]), encoding="utf-8")

    args = [x for p in clips for x in ("-i", p)]
    n = len(clips)
    fc = ["".join(f"[{i}:v][{i}:a]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v0][a0]",
          f"[v0]eq=contrast=1.02:saturation=1.03,noise=alls={int(c['grain'])}:allf=t[b0]"]
    for i, (name, a, b, box, y) in enumerate(stickers):
        png = work / f"st{i}.png"
        _sticker(path(cfg["_overlays"][name]), png, box)
        args += ["-i", png]  # 单帧图由 overlay 自动保持，比循环解码快得多
        # 从下方弹入，0.2 秒减速到位
        fc.append(f"[b{i}][{n + i}:v]overlay=x=(W-w)/2:y='{y}+({box[1]}-h)/2+90*pow(max(0,1-(t-{a:.3f})/0.2),3)'"
                  f":enable='between(t,{a:.3f},{b:.3f})':eval=frame[b{i + 1}]")
    esc = str((work / "sub.ass").resolve()).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    fc.append(f"[b{len(stickers)}]ass='{esc}',format=yuv420p[v]")
    amap = "[a0]"
    if c["bgm"]:
        args += ["-stream_loop", -1, "-i", path(c["bgm"])]
        fc += [f"[{n + len(stickers)}:a]aresample=48000,volume=0.12[m]",
               "[a0][m]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]"]
        amap = "[a]"
    tmp = Path(out).with_suffix(".part.mp4")
    ff(*args, "-filter_complex", ";".join(fc), "-map", "[v]", "-map", amap, "-t", f"{t0:.3f}",
       "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, "-maxrate", "8M", "-bufsize", "16M", "-c:a", "aac",
       "-b:a", "160k", "-metadata", "comment=AI-generated content", "-movflags", "+faststart", tmp)
    tmp.replace(out)
    return t0
