"""媒体管线冒烟测试：上传压缩 / WebP 派生图 / 视频转码 / 封面 / 大文件清单。

在**隔离目录**（系统临时目录）启动一份独立实例测试：只复制代码与静态资源，
uploads 为空目录，因此完全不碰真实数据库与媒体文件。

用法：
    .venv\\Scripts\\python.exe tools/smoke_media_test.py

覆盖：
1. 上传大图 → 自动压缩到长边 ≤2000px，且体积明显变小
2. /media-thumb → WebP、长边 ≤320
3. /media-mid   → WebP、长边 ≤1280
4. /media-poster 对图片应 404（只服务视频）
5. 上传 1080p 测试视频 → 后台转码到 720p + 生成首帧封面
6. /api/media/large → 能列出刚上传的文件

退出码非 0 表示存在 FAIL 项。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
if not os.path.isfile(PY):
    PY = sys.executable
PORT = 8077
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'} | {name:<38} | {detail}", flush=True)
    return ok


def hit(path, data=None, token=None, timeout=20, method=None, headers=None, raw=False):
    url = f"http://127.0.0.1:{PORT}{path}"
    req_headers = dict(headers or {})
    if token:
        req_headers["X-Token"] = token
    body = None
    if data is not None:
        body = data.encode() if isinstance(data, str) else data
        if isinstance(data, str) and not req_headers.get("Content-Type"):
            req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=req_headers,
                                 method=method or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if raw:
                return r.status, r.read(), r.headers
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def post_multipart(path, fields: dict, file_field: str, filename: str, content: bytes, token=None):
    b = "----smoke" + uuid.uuid4().hex
    body = b""
    for k, v in fields.items():
        body += (f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    body += (f"--{b}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
             f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += content + b"\r\n"
    body += f"--{b}--\r\n".encode()
    return hit(path, body, token=token, headers={"Content-Type": f"multipart/form-data; boundary={b}"})


def wait_up(deadline=90):
    t0 = time.time()
    while time.time() - t0 < deadline:
        try:
            c, _, _ = hit("/api/config", timeout=3)
            if c == 200:
                return True
        except Exception:
            pass
        time.sleep(1)
    return False


def make_test_image(tmpdir: str, w=4000, h=3000) -> bytes:
    """生成一张足够大的测试 JPEG（触发上传压缩）。"""
    from PIL import Image, ImageDraw
    p = os.path.join(tmpdir, "big.jpg")
    img = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(img)
    for i in range(0, w, 40):
        d.rectangle([i, 0, i + 20, h], fill=(i % 255, (i * 3) % 255, (i * 7) % 255))
    img.save(p, "JPEG", quality=95)
    with open(p, "rb") as f:
        return f.read()


def make_test_video(ff: str, tmpdir: str) -> bytes:
    """用 ffmpeg 生成 3 秒 1920x1080 测试视频。"""
    p = os.path.join(tmpdir, "clip.mp4")
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=1920x1080:rate=25:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", p], check=False, timeout=300)
    with open(p, "rb") as f:
        return f.read()


def find_ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or ""


def main() -> int:
    tmp = os.path.join(tempfile.gettempdir(), "baoji_media_smoke")
    if os.path.isdir(tmp):
        shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)

    # 复制代码 + 静态资源（不含 uploads / data）
    for name in ("main.py", "database.py", "schemas.py", "requirements.txt"):
        shutil.copy2(os.path.join(ROOT, name), os.path.join(tmp, name))
    shutil.copytree(os.path.join(ROOT, "static"), os.path.join(tmp, "static"),
                    ignore=shutil.ignore_patterns("uploads"))
    os.makedirs(os.path.join(tmp, "static", "uploads"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
    with open(os.path.join(tmp, ".env"), "w", encoding="utf-8") as f:
        f.write("BABYWEB_PASSWORD=smoke_pwd_1234\n")

    pwd = os.environ.get("BABYWEB_PASSWORD") or "smoke_pwd_1234"
    proc = subprocess.Popen([PY, "main.py", "--port", str(PORT), "--host", "127.0.0.1"],
                            cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace",
                            env={**os.environ, "BABYWEB_PASSWORD": pwd})
    try:
        if not check("服务启动", wait_up(), f"port={PORT}"):
            print(proc.stdout.read()[:1500] if proc.stdout else "")
            return 1

        c, body, _ = hit("/api/login", f"password={pwd}")
        tok = json.loads(body).get("token", "") if c == 200 else ""
        if not check("登录获取 token", bool(tok), f"status={c}"):
            return 1

        # ---- 1) 上传大图 → 自动压缩 ----
        img_bytes = make_test_image(tmp)
        c, body, _ = post_multipart("/api/photos", {"caption": "smoke"}, "file",
                                    "big.jpg", img_bytes, token=tok)
        check("上传大图", c == 200, f"status={c} 原图 {len(img_bytes) / 1024 / 1024:.1f}MB")
        rel = json.loads(body).get("filename", "") if c == 200 else ""
        saved = os.path.join(tmp, "static", "uploads", rel.replace("/", os.sep)) if rel else ""
        if rel:
            try:
                from PIL import Image
                with Image.open(saved) as im:
                    w, h = im.size
                new_size = os.path.getsize(saved)
                check("图片已压缩（长边≤2000）", max(w, h) <= 2000, f"{w}x{h}")
                check("图片体积下降", new_size < len(img_bytes) * 0.9,
                      f"{len(img_bytes) / 1024:.0f}KB → {new_size / 1024:.0f}KB")

                # ---- 2) /media-thumb 与 /media-mid（WebP） ----
                for kind, path, bound in (("thumb", "/media-thumb", 320), ("mid", "/media-mid", 1280)):
                    c, data, hh = hit(f"{path}?f={urllib.parse.quote(rel)}", raw=True)
                    ct = hh.get("Content-Type", "")
                    ok = c == 200 and "webp" in ct
                    size_txt = ""
                    if ok:
                        tp = os.path.join(tmp, f"_probe_{kind}.webp")
                        with open(tp, "wb") as f:
                            f.write(data)
                        with Image.open(tp) as im2:
                            size_txt = f"{im2.size[0]}x{im2.size[1]} {len(data) / 1024:.0f}KB"
                            ok = max(im2.size) <= bound
                    check(f"{path} → WebP ≤{bound}", ok, f"{ct} {size_txt}")
            except Exception as e:
                check("图片压缩检查", False, f"{e!r}")

            # ---- 4) poster 只服务视频 ----
            c, _, _ = hit(f"/media-poster?f={urllib.parse.quote(rel)}")
            check("图片请求 /media-poster → 404", c == 404, f"status={c}")

        # ---- 5) 视频上传 → 后台转码 ----
        ff = find_ffmpeg()
        if not ff:
            check("视频转码（跳过）", True, "未找到 ffmpeg")
        else:
            vid = make_test_video(ff, tmp)
            c, body, _ = post_multipart("/api/photos", {"caption": "smoke-vid"}, "file",
                                        "clip.mp4", vid, token=tok)
            check("上传视频", c == 200, f"status={c} {len(vid) / 1024 / 1024:.1f}MB")
            vrel = json.loads(body).get("filename", "") if c == 200 else ""
            vpath = os.path.join(tmp, "static", "uploads", vrel.replace("/", os.sep)) if vrel else ""
            if vrel:
                # 后台转码需要时间：轮询到尺寸变小或超时
                t0, done = time.time(), False
                while time.time() - t0 < 120:
                    time.sleep(3)
                    try:
                        if os.path.getsize(vpath) < len(vid) * 0.95:
                            done = True
                            break
                    except OSError:
                        pass
                check("视频已后台转码变小", done,
                      f"{len(vid) / 1024:.0f}KB → {os.path.getsize(vpath) / 1024 if os.path.exists(vpath) else 0:.0f}KB")
                poster = os.path.join(tmp, "static", "uploads", ".posters",
                                      os.path.splitext(vrel)[0] + ".jpg")
                check("生成首帧封面", os.path.isfile(poster) and os.path.getsize(poster) > 0,
                      f"{os.path.getsize(poster) / 1024:.0f}KB" if os.path.isfile(poster) else "无")
                c, data, hh = hit(f"/media-poster?f={urllib.parse.quote(vrel)}", raw=True)
                check("/media-poster → 视频封面 200", c == 200 and len(data) > 0,
                      f"{hh.get('Content-Type', '')} {len(data) / 1024:.0f}KB")

        # ---- 6) 大文件清单 ----
        c, body, _ = hit("/api/media/large?limit=5", token=tok)
        info = json.loads(body) if c == 200 else {}
        items = info.get("items", [])
        check("/api/media/large", c == 200 and len(items) >= 1,
              f"{info.get('total_count', 0)} 个 / {info.get('total_size', 0) / 1024:.0f}KB")
        check("清单含 photo_id", all("photo_id" in it for it in items),
              ",".join(str(it.get("photo_id")) for it in items[:3]))

        # ---- 7) 启动日志无 ERROR ----
        time.sleep(1)
        proc.terminate()
        try:
            out = proc.stdout.read() or ""
        except Exception:
            out = ""
        errs = [l for l in out.splitlines() if " ERROR " in l or "Traceback" in l]
        check("运行期无 ERROR/异常", not errs, errs[0][:100] if errs else "0 条")
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=15)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in results if not r[1]]
    print(f"\n合计 {len(results)} 项，PASS {len(results) - len(failed)}，FAIL {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
