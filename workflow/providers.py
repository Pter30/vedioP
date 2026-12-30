"""视频模型适配层：submit() 返回任务号，poll() 返回 (状态, 视频地址, 实际费用)。"""
import base64, mimetypes, os, re, subprocess, threading, time, uuid
from pathlib import Path
import requests


class ProviderError(Exception):
    pass


def _key(name):
    v = os.environ.get(name)
    if not v:
        raise ProviderError(f"缺少环境变量 {name}")
    return v


def _json(r):
    try:
        body = r.json()
    except ValueError:
        body = {}
    if not r.ok:
        raise ProviderError(f"HTTP {r.status_code}: {str(body or r.text)[:400]}")
    return body


def _request(method, url, retry=True, **kw):
    """限流总是可重试；网络中断/5xx 只在 retry=True 时重试，避免付费任务重复提交。"""
    for i in range(6):
        try:
            r = requests.request(method, url, timeout=120, **kw)
        except requests.RequestException as e:
            if not retry or i == 5:
                raise ProviderError(f"网络错误: {type(e).__name__}") from e
        else:
            if not (r.status_code == 429 or (retry and r.status_code >= 500)) or i == 5:
                return _json(r)
        time.sleep(min(60, 3 * 2 ** i))


def data_uri(p):
    mime = {".wav": "audio/wav", ".mp3": "audio/mpeg"}.get(Path(p).suffix.lower()) or mimetypes.guess_type(p)[0]
    return f"data:{mime};base64," + base64.b64encode(Path(p).read_bytes()).decode()


def download(url, dst):
    tmp = Path(dst).with_suffix(".part")
    for i in range(4):
        try:
            with requests.get(url, stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for b in r.iter_content(1 << 20):
                        f.write(b)
            tmp.replace(dst)
            return
        except requests.RequestException as e:
            if i == 3:
                raise ProviderError(f"下载失败: {type(e).__name__}") from e
            time.sleep(3 * 2 ** i)


class HappyWan:
    def __init__(self, pc):
        self.pc, self.base = pc, pc["base_url"].rstrip("/")
        self.auth = {"Authorization": f"Bearer {_key('DASHSCOPE_API_KEY')}"}
        self.cache, self.lock = {}, threading.Lock()

    def _url(self, p):
        with self.lock:  # 同一素材本次运行只传一次
            if p not in self.cache:
                self.cache[p] = data_uri(p) if self.pc.get("inline_media") else self._upload(p)
            return self.cache[p]

    def policy(self):
        """获取上传凭证。免费，也用来检查密钥和地址是否可用。"""
        return _request("GET", f"{self.base}/api/v1/uploads", headers=self.auth,
                        params={"action": "getPolicy", "model": self.pc["model"]})["data"]

    def _upload(self, p):
        """传到百炼临时存储，得到 oss:// 地址（官方说明有效期 48 小时）。"""
        d = self.policy()
        # 用 ASCII 文件名，避免中文名带来的签名和表单编码问题
        key = f"{d['upload_dir']}/{uuid.uuid4().hex}{Path(p).suffix.lower()}"
        form = {"OSSAccessKeyId": d["oss_access_key_id"], "Signature": d["signature"], "policy": d["policy"],
                "x-oss-object-acl": d["x_oss_object_acl"], "x-oss-forbid-overwrite": d["x_oss_forbid_overwrite"],
                "key": key, "success_action_status": "200"}
        r = requests.post(d["upload_host"], data=form, files={"file": Path(p).read_bytes()}, timeout=120)
        if r.status_code != 200:
            raise ProviderError(f"素材上传失败 HTTP {r.status_code}: {r.text[:200]}")
        return f"oss://{key}"

    def submit(self, shot):
        media = [{"type": "reference_image", "url": self._url(p)} for p in shot["refs"]]
        if shot["voice"]:
            media.append({"type": "reference_audio", "url": self._url(shot["voice"])})
        # 官方提示词指南用 @图1、@音频1 引用素材；没有素材时是文生视频，类型必须为 auto
        prompt = re.sub(r"(?<!@)(图|音频)(?=\d)", r"@\1", shot["prompt"]) if media else shot["prompt"]
        body = {"model": self.pc["model"], "input": {"prompt": prompt, **({"media": media} if media else {})},
                "parameters": {"reference_task_type": "reference" if media else "auto",
                               "resolution": shot["resolution"], "ratio": "9:16", "duration": shot["duration"],
                               "audio": True, "watermark": False}}
        r = _request("POST", f"{self.base}/api/v1/services/aigc/video-generation/video-synthesis", retry=False,
                     headers={**self.auth, "X-DashScope-Async": "enable",
                              "X-DashScope-OssResourceResolve": "enable"}, json=body)
        return r["output"]["task_id"]

    def poll(self, task_id):
        o = _request("GET", f"{self.base}/api/v1/tasks/{task_id}", headers=self.auth)["output"]
        st = o["task_status"]
        if st == "SUCCEEDED":
            return "done", o["video_url"], None
        if st in ("PENDING", "RUNNING"):
            return "running", None, None
        return "failed", f"{o.get('code', st)}: {o.get('message', '')}", None


class Seedance:
    def __init__(self, pc):
        self.pc, self.url = pc, pc["base_url"].rstrip("/") + "/api/v3/contents/generations/tasks"
        self.auth = {"Authorization": f"Bearer {_key('ARK_API_KEY')}"}

    def submit(self, shot):
        content = [{"type": "text", "text": shot["prompt"]}]
        content += [{"type": "image_url", "image_url": {"url": data_uri(p)}, "role": "reference_image"} for p in shot["refs"]]
        if shot["voice"]:
            content.append({"type": "audio_url", "audio_url": {"url": data_uri(shot["voice"])}, "role": "reference_audio"})
        return _request("POST", self.url, retry=False, headers=self.auth, json={
            "model": self.pc["model"], "content": content, "generate_audio": True, "ratio": "9:16",
            "resolution": shot["resolution"], "duration": shot["duration"], "watermark": False})["id"]

    def poll(self, task_id):
        r = _request("GET", f"{self.url}/{task_id}", headers=self.auth)
        if r["status"] == "succeeded":
            tokens = (r.get("usage") or {}).get("completion_tokens")
            return "done", r["content"]["video_url"], tokens and tokens * self.pc["yuan_per_million_tokens"] / 1e6
        if r["status"] in ("queued", "running"):
            return "running", None, None
        return "failed", str(r.get("error") or r["status"]), None


class Mock:
    """免费占位：用人物静图缓慢推近，仅用于检查排版、节奏和组合。"""
    def __init__(self, pc):
        pass

    def render(self, shot, dst, take):
        d, ref = shot["duration"], shot["refs"][(sum(map(ord, shot["segment"] + shot["line"])) + take) % len(shot["refs"])]
        vf = ("scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
              f"zoompan=z='1+0.0008*on':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/3':d={d * 24}:s=720x1280:fps=24")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", ref, "-f", "lavfi", "-i",
                        f"sine=f=180:d={d}", "-filter_complex",
                        f"[0:v]{vf}[v];[1:a]volume='if(between(t,0.35,{d - 0.4}),0.25,0)':eval=frame[a]",
                        "-map", "[v]", "-map", "[a]", "-t", str(d), "-c:v", "libx264", "-preset", "veryfast",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", str(dst)], check=True)


def get(name, pc):
    return {"happywan": HappyWan, "seedance": Seedance, "mock": Mock}[name](pc)


def make_image(ic, prompt, refs, dst):
    body = {"model": ic["model"], "prompt": prompt, "size": "2K", "response_format": "url", "watermark": False}
    if refs:
        body["image"] = [data_uri(r) for r in refs]
    r = _request("POST", ic["base_url"].rstrip("/") + "/api/v3/images/generations", retry=False,
                 headers={"Authorization": f"Bearer {_key('ARK_API_KEY')}"}, json=body)
    download(r["data"][0]["url"], dst)
