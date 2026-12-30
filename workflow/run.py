#!/usr/bin/env python3
"""批量带货视频工作流：plan → generate → review → compose → report"""
import argparse, csv, html, json, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import media, planner, providers

ROOT = Path(__file__).resolve().parent


def rj(p, default=None):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def wj(p, d):
    p.parent.mkdir(parents=True, exist_ok=True)
    t = p.with_name(p.name + ".tmp")
    t.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    t.replace(p)


class Job:
    def __init__(self, cfg, mock):
        self.cfg, self.mock = cfg, mock
        self.dir = ROOT / "runs" / (cfg["name"] + ("_mock" if mock else ""))
        for w in planner.check(cfg, mock):
            print("! " + w)
        self.plan = planner.build(cfg, "mock" if mock else None)
        self.takes = 1 if mock else cfg["takes"]
        self.lock = threading.Lock()

    def meta(self, key, t):
        return self.dir / "shots" / key / f"take{t}.json"

    def all_takes(self):
        return [(k, t) for k in self.plan["shots"] for t in range(1, self.takes + 1)]

    def spent(self):
        # 统计目录里全部镜头，包括改稿后不再使用的
        return sum(rj(p).get("cost", 0) for p in self.dir.glob("shots/*/take*.json"))

    def save_plan(self):
        wj(self.dir / "plan.json", self.plan)
        with open(self.dir / "plan.csv", "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["成片", "人物", "段落", "台词编号", "场景", "口播", "镜头"])
            for v in self.plan["videos"]:
                for k in v["shots"]:
                    s = self.plan["shots"][k]
                    w.writerow([v["id"], s["persona"], s["segment"], s["line"], s["scene"], s["spoken"], k])
        shots, vids = self.plan["shots"], self.plan["videos"]
        cost = sum(planner.estimate(self.cfg, s) for s in shots.values()) * self.takes
        print(f"成片 {len(vids)} 条 | 独立镜头 {len(shots)} 个 × {self.takes} 条 | "
              f"预计生成费 ¥{cost:.1f}（平均每条 ¥{cost / len(vids):.1f}）| 预算 ¥{self.cfg['budget_yuan']}")
        print(f"排片表: {self.dir / 'plan.csv'}")

    # ---------- 生成 ----------
    def generate(self):
        todo = [(k, t) for t in range(1, self.takes + 1) for k in self.plan["shots"]  # 先保证每个镜头都有一条
                if (rj(self.meta(k, t)) or {}).get("status") != "done"]
        print(f"待生成 {len(todo)} 条，已完成 {len(self.all_takes()) - len(todo)} 条")
        api = {n: providers.get(n, self.cfg["providers"][n]) for n in {s["provider"] for s in self.plan["shots"].values()}}
        bad = 0
        with ThreadPoolExecutor(self.cfg["concurrency"]) as ex:
            for (k, t), r in zip(todo, ex.map(lambda x: self._safe(api, *x), todo)):
                bad += r != "done"
                print(f"  {k} #{t}: {r}")
        print(f"累计费用（估算/用量） ¥{self.spent():.2f}")
        return bad

    def _safe(self, api, k, t):
        try:
            return self._one(api, k, t)
        except Exception as e:  # 单条失败不影响整批
            return f"失败 {e}"

    def _one(self, api, k, t):
        shot, mp, mp4 = self.plan["shots"][k], self.meta(k, t), self.meta(k, t).with_suffix(".mp4")
        a, m = api[shot["provider"]], rj(self.meta(k, t), {})
        mp.parent.mkdir(parents=True, exist_ok=True)
        if shot["provider"] == "mock":
            a.render(shot, mp4, t)
            m = {"cost": 0}
        else:
            if m.get("status") == "submitting":
                return "上次提交结果不明，请到平台控制台核对后删除该 json 再重跑"
            if m.get("status") != "submitted":
                est = planner.estimate(self.cfg, shot)
                with self.lock:  # 先占预算再提交
                    if self.spent() + est > self.cfg["budget_yuan"]:
                        return "跳过：达到预算上限"
                    m = {"status": "submitting", "cost": est}
                    wj(mp, m)
                try:
                    m["task_id"] = a.submit(shot)
                except providers.ProviderError as e:
                    # 网络错误/5xx 时服务端可能已收单，保留占用；其余为明确拒绝，释放预算
                    if "网络错误" not in str(e) and "HTTP 5" not in str(e):
                        wj(mp, {"status": "failed", "cost": 0, "error": str(e)})
                    raise
                m["status"] = "submitted"
                wj(mp, m)
            deadline = time.time() + 3600
            while True:
                st, res, cost = a.poll(m["task_id"])
                if st == "failed":
                    wj(mp, {"status": "failed", "cost": 0, "error": res})
                    raise providers.ProviderError(res)
                if st == "done":
                    break
                if time.time() > deadline:
                    return "等待超时，重跑会继续查询同一任务，不会重复付费"
                time.sleep(10)
            providers.download(res, mp4)
            m["cost"] = cost or m["cost"]
        m["status"] = "done"
        wj(mp, m)
        return "done"

    # ---------- 质检与挑片 ----------
    def review(self):
        rows = []
        for k, t in self.all_takes():
            mp, m = self.meta(k, t), rj(self.meta(k, t), {})
            if m.get("status") != "done":
                continue
            if "qc" not in m or m.get("qc_cfg") != {**self.cfg["qc"], "v": 4}:
                m["qc"], m["qc_cfg"] = media.qc(mp.with_suffix(".mp4"), self.plan["shots"][k], self.cfg), {**self.cfg["qc"], "v": 4}
                wj(mp, m)
            rows.append((k, t, m["qc"]))
        cards = "".join(
            f'<div class="c" data-k="{html.escape(k)}" data-t="{t}"><video src="shots/{k}/take{t}.mp4" controls preload="metadata"></video>'
            f'<b>{html.escape(k)} #{t}</b><p>{html.escape(self.plan["shots"][k]["spoken"])}</p>'
            f'<p class="{"ok" if q["ok"] else "bad"}">{html.escape("自动质检通过" if q["ok"] else "；".join(q["issues"]))}</p>'
            '<button data-v="pick">选用</button><button data-v="reject">淘汰</button></div>' for k, t, q in rows)
        page = """<!doctype html><meta charset=utf-8><title>挑片</title><style>body{font:14px sans-serif;margin:20px;background:#f5f5f5}
#g{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px;margin-top:14px}.c{background:#fff;padding:10px;border-radius:8px;border:3px solid transparent;overflow-wrap:anywhere}
video{width:100%;aspect-ratio:9/16;background:#000}.ok{color:#18794e}.bad{color:#c62828}.pick{border-color:#18794e}.reject{opacity:.4}button{padding:6px 12px;margin-right:6px}</style>
<h2>挑片</h2><p>重点看：是不是同一个人、口型、手指、牙齿、背景人物有没有变形。每个镜头选一条；不选则用自动质检通过的第一条。<br>
选完点导出，把 review.json 放到本页面所在文件夹，再运行 compose。</p><button id=x>导出 review.json</button><div id=g>CARDS</div>
<script>const s=SAVED;const id=c=>c.dataset.k+'#'+c.dataset.t;const cs=[...document.querySelectorAll('.c')];
const draw=()=>cs.forEach(c=>{c.classList.remove('pick','reject');if(s[id(c)])c.classList.add(s[id(c)])});draw();
document.querySelectorAll('.c button').forEach(b=>b.onclick=()=>{const c=b.parentNode,v=b.dataset.v;
if(v=='pick')cs.filter(o=>o.dataset.k==c.dataset.k&&s[id(o)]=='pick').forEach(o=>delete s[id(o)]);s[id(c)]==v?delete s[id(c)]:s[id(c)]=v;draw()});
document.getElementById('x').onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(s,null,1)]));a.download='review.json';a.click()}</script>"""
        saved = json.dumps(rj(self.dir / "review.json", {})).replace("<", "\\u003c")
        (self.dir / "review.html").write_text(page.replace("SAVED", saved).replace("CARDS", cards), encoding="utf-8")
        print(f"质检 {len(rows)} 条，通过 {sum(q['ok'] for *_, q in rows)} 条\n挑片页面: {self.dir / 'review.html'}")

    def picks(self):
        rv, out = rj(self.dir / "review.json", {}), {}
        for k in self.plan["shots"]:
            c = []
            for t in range(1, self.takes + 1):
                m, v = rj(self.meta(k, t), {}), rv.get(f"{k}#{t}")
                q = m.get("qc")
                if m.get("status") == "done" and q and q["span"] and v != "reject" and (v == "pick" or q["ok"]):
                    c.append((v != "pick", -(q["match"] or 0), t, q["span"]))
            if c:
                *_, t, span = min(c)
                out[k] = (self.meta(k, t).with_suffix(".mp4"), span)
        return out

    # ---------- 合成 ----------
    def compose(self):
        picks, miss = self.picks(), 0
        (self.dir / "final").mkdir(parents=True, exist_ok=True)
        # 输入没变就跳过；改字幕、价格图或重新挑片后只重做受影响的成片
        look = [self.cfg["compose"], self.cfg["vars"], {k: planner.file_hash(planner.path(p)) for k, p in self.cfg["_overlays"].items()}]
        for v in self.plan["videos"]:
            lack = [k for k in v["shots"] if k not in picks]
            if lack:
                miss += 1
                print(f"  {v['id']}: 缺少可用镜头 {', '.join(lack)}")
                continue
            out = self.dir / "final" / f"{v['id']}.mp4"
            sig = json.loads(json.dumps([look, [[k, str(picks[k][0].name), picks[k][1], picks[k][0].stat().st_mtime,
                                         self.plan["shots"][k]["subtitle"], self.plan["shots"][k]["overlay"], self.plan["shots"][k]["flip"]] for k in v["shots"]]]))
            if out.exists() and rj(out.with_suffix(".json"), {}).get("sig") == sig:
                continue
            try:
                d = media.compose(v, self.plan, picks, self.cfg, self.dir / "work" / v["id"], self.dir / "clips", out)
            except Exception as e:
                miss += 1
                print(f"  {v['id']}: 合成失败 {e}")
                continue
            wj(out.with_suffix(".json"), {"sig": sig, "duration": round(d, 2)})
            print(f"  {v['id']}: {d:.1f}s")
        return miss

    def report(self):
        """投放数据填进 metrics 列后，可按开头/人物/场景比较效果。"""
        p = self.dir / "report.csv"
        cols = ["曝光", "点击", "3秒完播率", "成交单数"]
        old = {}
        if p.exists():
            with open(p, encoding="utf-8-sig", newline="") as f:
                old = {r["成片"]: r for r in csv.DictReader(f)}
        done = 0
        with open(p, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            segs = [s["id"] for s in self.cfg["segments"]]
            w.writerow(["成片", "状态", "时长", "人物", *segs, *cols])
            for v in self.plan["videos"]:
                m = rj(self.dir / "final" / f"{v['id']}.json", {})
                done += bool(m)
                w.writerow([v["id"], "已合成" if m else "未完成", m.get("duration", ""), v["persona"],
                            *(f"{self.plan['shots'][k]['line']}/{self.plan['shots'][k]['scene']}" for k in v["shots"]),
                            *(old.get(v["id"], {}).get(c, "") for c in cols)])
        ms = [rj(self.meta(k, t), {}) for k, t in self.all_takes()]
        ok, gen = sum(m.get("qc", {}).get("ok", False) for m in ms), sum(m.get("status") == "done" for m in ms)
        print(f"成片 {done}/{len(self.plan['videos'])} | 镜头质检通过 {ok}/{gen} | 累计 ¥{self.spent():.2f}"
              + (f" | 每条 ¥{self.spent() / done:.2f}" if done else "") + f"\n数据表: {p}")


def assets(cfg):
    items = [i for p in cfg["personas"] for i in cfg["_personas"][p]["images"]]
    items += [s["image"] for s in cfg["_scenes"]["scenes"].values() if s.get("image")]
    for i in items:
        dst = planner.path(i["file"])
        if dst.exists() or not i.get("prompt"):
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        providers.make_image(cfg["image"], i["prompt"], [planner.path(r) for r in i.get("refs", [])], dst)
        print(f"已生成 {dst}（请人工确认后再生成视频）")


def cast(cfg, pid):
    """付费：用纯文字生成虚构人物的定妆片段，截出脸部参考图和声音样本。"""
    p = cfg["_personas"][pid]
    c, mp4 = p["cast"], ROOT / "assets" / pid / "cast.mp4"
    if not mp4.exists():
        generate_once(cfg, {"prompt": c["prompt"], "refs": [], "voice": "", "resolution": c["resolution"],
                            "duration": c["duration"]}, mp4.with_suffix(".json"), mp4)
    dur = media.probe(mp4)["dur"]
    for i, im in enumerate(p["images"]):  # 均匀截取正脸和侧脸
        media.ff("-ss", f"{dur * (i + 0.5) / len(p['images']):.2f}", "-i", mp4, "-frames:v", 1, planner.path(im["file"]))
    media.ff("-i", mp4, "-vn", "-ac", 1, "-ar", 24000, planner.path(p["voice"]))
    print(f"人物 {pid} 已就绪，请看一遍 {mp4}；不满意就删除它再重跑")


def ping(cfg):
    pc = cfg["providers"]["happywan"]
    providers.HappyWan(pc).policy()
    print(f"密钥可用：{pc['base_url']}，模型 {pc['model']}（只验证密钥和地址，没有生成视频）")


def try_one(cfg, prompt):
    """付费：不用人物素材，生成一条 3 秒 480P 短片，验证整条链路。"""
    d = ROOT / "runs" / "try"
    generate_once(cfg, {"prompt": prompt, "refs": [], "voice": "", "resolution": "480P", "duration": 3},
                  d / "task.json", lambda tid: d / f"{tid}.mp4")


def generate_once(cfg, shot, mp, out):
    a = providers.HappyWan(cfg["providers"]["happywan"])
    m = rj(mp, {})
    if m.get("task_id"):
        print(f"继续查询上次的任务 {m['task_id']}，不重复提交")
    else:
        m = {"task_id": a.submit(shot)}
        wj(mp, m)
        print(f"已提交 {m['task_id']}，等待生成")
    deadline = time.time() + 3600
    while (r := a.poll(m["task_id"]))[0] == "running":
        if time.time() > deadline:
            raise providers.ProviderError("等待超时，重跑会继续查询同一任务")
        time.sleep(10)
    if r[0] == "failed":
        mp.unlink()
        raise providers.ProviderError(r[1])
    out = out(m["task_id"]) if callable(out) else out
    providers.download(r[1], out)
    mp.unlink()
    print(f"已生成 {out}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("step", choices=["ping", "try", "cast", "assets", "plan", "generate", "review", "compose", "report", "all"])
    ap.add_argument("--mock", action="store_true", help="免费占位预览，不调用 API")
    ap.add_argument("--config", help="另一份 campaign.yaml")
    ap.add_argument("--count", type=int, help="临时改成片数量")
    ap.add_argument("--persona", default="v2", help="仅用于 cast")
    ap.add_argument("--prompt", default="清晨的阳光照进安静的厨房，桌上一杯热咖啡冒着热气，镜头缓慢推近。", help="仅用于 try")
    a = ap.parse_args()
    try:
        cfg = planner.load(a.config)
        if a.count:
            cfg["count"] = a.count
        if a.step == "ping":
            return ping(cfg)
        if a.step == "try":
            return try_one(cfg, a.prompt)
        if a.step == "cast":
            return cast(cfg, a.persona)
        if a.step == "assets":
            return assets(cfg)
        job, bad = Job(cfg, a.mock), 0
        for s in (["plan", "generate", "review", "compose", "report"] if a.step == "all" else [a.step]):
            print(f"== {s}")
            bad += {"plan": job.save_plan}.get(s, getattr(job, s, None))() or 0
        return 1 if bad else 0
    except (planner.ConfigError, providers.ProviderError) as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
