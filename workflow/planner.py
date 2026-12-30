"""把脚本、人物、场景排成镜头库，再组合成 N 条互不雷同的成片。"""
import csv, hashlib, itertools, json, math, random, re
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parent


class ConfigError(Exception):
    pass


def load(campaign=None):
    c = ROOT / "config"
    read = lambda p: yaml.safe_load(Path(p).read_text(encoding="utf-8"))
    cfg = read(campaign or c / "campaign.yaml")
    cfg["_personas"], cfg["_scenes"], cfg["_overlays"] = (
        read(c / f"{n}.yaml") for n in ("personas", "scenes", "overlays"))
    with open(c / "scripts.csv", encoding="utf-8-sig", newline="") as f:
        cfg["_scripts"] = list(csv.DictReader(f))
    return cfg


def path(rel):
    return (ROOT / rel).resolve()


def chars(s):
    return len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", s))


def file_hash(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()[:16]


def check(cfg, mock):
    """上线前检查：有错直接抛出，返回提醒列表。"""
    errors, warnings = [], []
    segs = set(cfg["_scenes"]["segments"])
    for row in cfg["_scripts"]:
        where = f"scripts.csv {row['id']}"
        if row["segment"] not in segs:
            errors.append(f"{where}: 未知段落 {row['segment']}")
        plain = re.sub(r"[|*，。！？、\s]", "", row["subtitle"] + "\n" + row["spoken"])
        for w in cfg.get("allowed", []):
            plain = plain.replace(w, "\n")
        errors += [f"{where}: 命中禁用词「{w}」" for w in cfg["banned"] if w in plain]
        for item in filter(None, (row["overlay"] or "").split(";")):
            name = item.split("@")[0]
            if name != "date" and name not in cfg["_overlays"]:
                errors.append(f"{where}: 未知贴图 {name}")
            if "@" in item and int(item.split("@")[1]) >= len(row["subtitle"].split("|")):
                errors.append(f"{where}: 贴图 {item} 超出字幕句数")
    errors += [f"贴图不存在: {p}" for p in cfg["_overlays"].values() if not path(p).exists()]
    if not cfg["compose"].get("ai_label"):
        errors.append("compose.ai_label 不能为空：AI 合成内容需要标识")
    used = "".join(r["subtitle"] + r["spoken"] + ("{live_date_text}" if "date" in (r["overlay"] or "") else "")
                   for s in cfg["segments"] for r in lines_of(cfg, s))
    for k, v in cfg["vars"].items():
        if not v and "{%s}" % k in used:
            (warnings if mock else errors).append(f"campaign.yaml vars.{k} 未填写")
    for pid in cfg["personas"]:
        p = cfg["_personas"].get(pid)
        if not p:
            errors.append(f"人物 {pid} 不存在")
            continue
        if not p["cleared"]:
            (warnings if mock else errors).append(f"人物 {pid} 未确认肖像/声音授权（cleared: false）")
        for im in p["images"]:
            if not path(im["file"]).exists():
                errors.append(f"人物图不存在: {im['file']}（有 prompt 的可先运行 assets）")
        if p["voice"] and not path(p["voice"]).exists():
            errors.append(f"声音样本不存在: {p['voice']}")
        elif not p["voice"]:
            warnings.append(f"人物 {pid} 没有声音样本，不同镜头的音色可能不一致")
    if errors:
        raise ConfigError("\n".join("✗ " + e for e in errors))
    return warnings


def fill(text, vars_):
    return re.sub(r"\{(\w+)\}", lambda m: vars_.get(m[1]) or f"【{m[1]}】", text)


def lines_of(cfg, seg):
    rows = [r for r in cfg["_scripts"] if r["segment"] == seg["id"]]
    want = seg.get("lines")
    if want:
        by = {r["id"]: r for r in rows}
        if set(want) - set(by):
            raise ConfigError(f"✗ {seg['id']}.lines 有不存在的台词: {set(want) - set(by)}")
        rows = [by[i] for i in want]
    return rows


def prompt_for(look, scene, action, spoken, n_img, has_scene_img, has_voice, product=None):
    who = "、".join(f"图{i + 1}" for i in range(n_img))
    out = [f"{who}是同一位女性，全程保持五官、脸型和年龄感与参考图一致，只参考长相，不参考其服装和背景。"]
    if has_scene_img:
        out.append(f"场景参考图{n_img + 1}。")
    if product:
        out.append(f"手里的产品是图{n_img + has_scene_img + 1}中的{product}，外形、比例和颜色与参考图一致，全程自然握持，不变形，标签不正对镜头。")
    out += [
        f"服装造型：{look}。", f"场景：{scene}。", f"动作：{action}。",
        f"她看着镜头用普通话说：“{spoken}”。只说这一句，口型与台词同步，语速偏快，像日常说话，不是播音腔。",
    ]
    if has_voice:
        out.append("声音音色参考音频1，只参考音色，不复述音频1的内容。")
    out.append("竖屏，朋友用手机后置镜头在对面拍摄，画面不镜像，腰部以上中景，单镜头不切换，轻微手持晃动，现场混合光，"
               "皮肤保留毛孔、细纹和碎发，有自然眨眼和重心变化，只有轻微环境底噪，没有背景音乐。"
               "画面中不要出现任何文字、字幕、标志、价格" + ("。" if product else "或产品包装。"))
    return "".join(out)


def build(cfg, provider=None):
    rng = random.Random(cfg["seed"])
    sc = cfg["_scenes"]
    shots, pools = {}, {}
    for pid in cfg["personas"]:
        persona = cfg["_personas"][pid]
        imgs = [str(path(i["file"])) for i in persona["images"]]
        voice = str(path(persona["voice"])) if persona["voice"] else ""
        for seg in cfg["segments"]:
            sid = seg["id"]
            lines = lines_of(cfg, seg)
            staging = sc["segments"][seg.get("staging", sid)]
            scenes, product = seg.get("scenes") or staging["scenes"], staging.get("product")
            # 先让每句台词都用上，再用其他场景补足
            pairs = [(ln, scenes[(i + k) % len(scenes)])
                     for k in range(len(scenes)) for i, ln in enumerate(lines)]
            if len(pairs) < seg["pool"]:
                raise ConfigError(f"✗ {sid} 只有 {len(pairs)} 个台词×场景组合，达不到 pool={seg['pool']}")
            prov = provider or cfg["provider_by_segment"].get(sid) or cfg["provider"]
            pc = cfg["providers"][prov]
            pools[pid, sid] = []
            for ln, scene in pairs[:seg["pool"]]:
                spoken = fill(ln["spoken"], cfg["vars"])
                s = sc["scenes"][scene]
                sfile = path(s["image"]["file"]) if s.get("image") else None
                refs = imgs + ([str(sfile)] if sfile and sfile.exists() else [])
                n_refs = len(refs)
                if product:
                    refs.append(str(path(product["file"])))
                dur = max(pc["min_duration"], math.ceil(chars(spoken) / cfg["compose"]["chars_per_second"] + 0.6))
                shot = dict(
                    persona=pid, segment=sid, line=ln["id"], scene=scene, provider=prov,
                    model=pc.get("model", "mock"), resolution=seg.get("resolution") or pc["resolution"], duration=dur,
                    spoken=spoken, refs=refs, voice=voice,
                    prompt=prompt_for(sc["looks"][seg["look"]], s["desc"], staging["action"],
                                      spoken, len(imgs), n_refs > len(imgs), bool(voice), product and product["desc"]))
                # 按素材内容而非路径算指纹：改字幕样式不会触发重新付费
                ident = {**shot, "refs": [file_hash(r) for r in refs], "voice": file_hash(voice) if voice else ""}
                digest = hashlib.sha256(json.dumps(ident, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
                key = f"{pid}_{sid}_{ln['id']}_{scene}_{digest}"
                shots[key] = {**shot, "subtitle": fill(ln["subtitle"], cfg["vars"]), "overlay": ln["overlay"] or "", "flip": bool(seg.get("flip"))}
                pools[pid, sid].append(key)

    videos, order = [], [s["id"] for s in cfg["segments"]]
    quota = {p: cfg["count"] // len(cfg["personas"]) + (i < cfg["count"] % len(cfg["personas"]))
             for i, p in enumerate(cfg["personas"])}
    for pid, want in quota.items():
        combos = list(itertools.product(*(pools[pid, s] for s in order)))
        rng.shuffle(combos)
        chosen, used = [], {}
        while len(chosen) < want:
            ok = [c for c in combos if all(sum(a != b for a, b in zip(c, d)) >= cfg["min_diff"] for d in chosen)]
            if not ok:
                raise ConfigError(f"✗ 人物 {pid} 按 min_diff={cfg['min_diff']} 只能排出 {len(chosen)} 条，需要 {want} 条；请增加 pool、台词或人物")
            best = min(ok, key=lambda c: (used.get(c[0], 0), sum(used.get(k, 0) for k in c)))
            chosen.append(best)
            combos.remove(best)
            for k in best:
                used[k] = used.get(k, 0) + 1
        videos += [{"persona": pid, "shots": list(c)} for c in chosen]
    for i, v in enumerate(videos, 1):
        v["id"] = f"{cfg['name']}_{i:03d}"
    needed = {k for v in videos for k in v["shots"]}
    return {"shots": {k: s for k, s in shots.items() if k in needed}, "videos": videos}


def estimate(cfg, shot):
    pc = cfg["providers"][shot["provider"]]
    if "yuan_per_second" in pc:
        return shot["duration"] * pc["yuan_per_second"][shot["resolution"]]
    if "yuan_per_million_tokens" in pc:
        w, h = {"480p": (480, 864), "720p": (720, 1280), "1080p": (1080, 1920)}[shot["resolution"]]
        return w * h * 24 * shot["duration"] / 1024 * pc["yuan_per_million_tokens"] / 1e6
    return 0.0
