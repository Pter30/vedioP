"""用本地假服务器验证付费链路。运行：python3 -m unittest -v"""
import copy, json, os, shutil, subprocess, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
import planner, providers, run


class Fake(BaseHTTPRequestHandler):
    log, mp4, fail = [], b"", None

    def log_message(self, *a):
        pass

    def send(self, d, code=200):
        b = d if isinstance(d, bytes) else json.dumps(d).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/oss":
            return self.send(b"")
        Fake.log.append((self.path, json.loads(body), dict(self.headers)))
        if Fake.fail:
            return self.send({"code": "X"}, Fake.fail)
        self.send({"id": "t1", "output": {"task_id": "t1"}})

    def do_GET(self):
        u = f"http://127.0.0.1:{self.server.server_port}"
        if self.path.startswith("/v.mp4"):
            return self.send(Fake.mp4)
        if "uploads" in self.path:
            return self.send({"data": dict(upload_dir="d", oss_access_key_id="a", signature="s", policy="p",
                             x_oss_object_acl="private", x_oss_forbid_overwrite="true", upload_host=u + "/oss")})
        self.send({"status": "succeeded", "content": {"video_url": u + "/v.mp4"}, "usage": {"completion_tokens": 100000},
                   "output": {"task_status": "SUCCEEDED", "video_url": u + "/v.mp4"}})


class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=90x160:d=4", "-f", "lavfi", "-i",
                        "sine=d=4", str(cls.tmp / "v.mp4")], check=True)
        (cls.tmp / "voice.wav").write_bytes(b"RIFF")
        Fake.mp4 = (cls.tmp / "v.mp4").read_bytes()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.env = mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k", "ARK_API_KEY": "k", "NO_PROXY": "127.0.0.1"})
        cls.env.start()
        cls.sleep = mock.patch.object(providers.time, "sleep")
        cls.sleep.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.env.stop()
        cls.sleep.stop()
        shutil.rmtree(cls.tmp)

    def job(self, provider="happywan", **kw):
        cfg = copy.deepcopy(planner.load())
        cfg["providers"]["happywan"]["inline_media"] = False
        cfg["personas"] = ["p1"]
        cfg.update(name="t", count=4, takes=1, provider=provider, **kw)
        cfg["vars"] = {k: "一月八号" for k in cfg["vars"]}
        cfg["_personas"]["p1"].update(cleared=True, voice=str(self.tmp / "voice.wav"))
        for p in ("happywan", "seedance"):
            cfg["providers"][p]["base_url"] = f"http://127.0.0.1:{self.srv.server_port}"
        Fake.log, Fake.fail = [], None
        j = run.Job(cfg, False)
        j.dir = Path(tempfile.mkdtemp(dir=self.tmp))
        return j

    def test_happywan_request_and_no_double_pay(self):
        j = self.job()
        self.assertEqual(j.generate(), 0)
        n = len(j.plan["shots"])
        self.assertEqual(len(Fake.log), n)
        _, body, head = Fake.log[0]
        self.assertEqual([m["type"] for m in body["input"]["media"]], ["reference_image"] * 3 + ["reference_audio"])
        self.assertTrue(body["input"]["media"][0]["url"].startswith("oss://"))
        self.assertEqual(head["X-DashScope-Async"], "enable")
        self.assertIn("@图1、@图2", body["input"]["prompt"])
        self.assertIn("@音频1", body["input"]["prompt"])
        self.assertNotIn("@@", body["input"]["prompt"])
        self.assertIs(body["parameters"]["watermark"], False)
        j.generate()
        self.assertEqual(len(Fake.log), n)

    def test_ping_and_try(self):
        cfg = self.job().cfg
        with mock.patch.object(run, "ROOT", self.tmp):
            run.ping(cfg)
            self.assertEqual(Fake.log, [])  # ping 不提交付费任务
            run.try_one(cfg, "图1")
            body = Fake.log[0][1]
            self.assertEqual(body["parameters"]["reference_task_type"], "auto")
            self.assertEqual(body["input"], {"prompt": "图1"})
            self.assertTrue((self.tmp / "runs/try/t1.mp4").exists())
            run.wj(self.tmp / "runs/try/task.json", {"task_id": "old"})
            run.try_one(cfg, "x")
            self.assertEqual(len(Fake.log), 1)  # 中断后续查，不重复付费

    def test_seedance_uses_reported_tokens(self):
        j = self.job("seedance")
        self.assertEqual(j.generate(), 0)
        self.assertEqual({c.get("role") for c in Fake.log[0][1]["content"]}, {None, "reference_image", "reference_audio"})
        self.assertAlmostEqual(j.spent(), 4.6 * len(j.plan["shots"]))

    def test_budget_stops_submission(self):
        j = self.job(budget_yuan=5)
        self.assertGreater(j.generate(), 0)
        self.assertLessEqual(j.spent(), 5)

    def test_resume_polls_existing_task(self):
        j = self.job()
        k = next(iter(j.plan["shots"]))
        run.wj(j.meta(k, 1), {"status": "submitted", "task_id": "old", "cost": 1})
        j.generate()
        self.assertEqual(len(Fake.log), len(j.plan["shots"]) - 1)

    def test_rejected_frees_budget_but_unknown_is_held(self):
        for code, held in ((400, False), (500, True)):
            j = self.job()
            Fake.fail = code
            j.generate()
            n = len(Fake.log)
            self.assertEqual(n, len(j.plan["shots"]))  # 提交不自动重试
            self.assertEqual(j.spent() > 0, held)
            Fake.fail = None
            j.generate()
            self.assertEqual(len(Fake.log) - n, 0 if held else n)

    def test_gates_and_diversity(self):
        cfg = planner.load()
        cfg["personas"] = ["p1"]
        with self.assertRaises(planner.ConfigError):
            planner.check(cfg, False)
        vs = planner.build(cfg, "mock")["videos"]
        self.assertEqual(len(vs), 20)
        for i, a in enumerate(vs):
            for b in vs[:i]:
                self.assertGreaterEqual(sum(x != y for x, y in zip(a["shots"], b["shots"])), cfg["min_diff"])
        cfg["_scripts"][0]["spoken"] = "全网最低"
        with self.assertRaises(planner.ConfigError):
            planner.check(cfg, True)


if __name__ == "__main__":
    unittest.main()
