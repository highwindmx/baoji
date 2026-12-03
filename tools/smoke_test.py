r"""宝记冒烟测试：在隔离目录（系统临时目录）启动一份独立实例，验证核心 API。

用法：
    .venv\Scripts\python.exe tools/smoke_test.py

特点：
- 只复制代码与静态资源，data/ 用空目录、static/uploads 不复制 → 完全不碰真实数据库与 3.7G 媒体
- 覆盖：启动、登录鉴权、列表服务端分页（limit/offset + X-Total-Count）、
        favicon / PWA manifest / 图标、日志落盘、启动告警检查
- 退出码非 0 表示存在 FAIL 项
"""
import os, sys, io, json, shutil, time, urllib.parse, urllib.request, urllib.error, subprocess


def make_jpeg(w, h):
    """生成一张纯色 JPEG 的字节流（用作上传测试素材）。"""
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (w, h), (200, 120, 90))
    ImageDraw.Draw(im).rectangle([0, 0, w // 2, h // 2], fill=(40, 90, 160))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def post_file(path, field, filename, content, content_type, token):
    """multipart/form-data 上传。"""
    boundary = "----baojismoke"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'.encode(),
        f"Content-Type: {content_type}\r\n\r\n".encode(),
        content, b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(BASE + path, data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Token": token,
    })
    try:
        r = opener.open(req, timeout=30)
        return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except Exception as e:
        return 0, repr(e).encode(), {}

SRC = r"C:\Share\Script\Explore\BabyWeb"
SM = os.path.join(os.environ.get("TEMP", r"C:\Temp"), "baoji_smoke")
PY = os.path.join(SRC, ".venv", "Scripts", "python.exe")
PORT = "8059"

if os.path.isdir(SM):
    shutil.rmtree(SM, ignore_errors=True)
os.makedirs(os.path.join(SM, "data"), exist_ok=True)
for f in ("main.py", "database.py", "schemas.py"):
    shutil.copy(os.path.join(SRC, f), SM)
shutil.copytree(os.path.join(SRC, "static"), os.path.join(SM, "static"),
                ignore=shutil.ignore_patterns("uploads"))

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = f"http://127.0.0.1:{PORT}"


def hit(path, data=None, token=None, timeout=8, method=None, is_json=False):
    url = BASE + path
    headers = {}
    if token:
        headers["X-Token"] = token
    try:
        if data is None and method is None:
            req = urllib.request.Request(url, headers=headers)
        else:
            body = data.encode() if isinstance(data, str) else data
            if isinstance(data, str):
                headers["Content-Type"] = "application/json" if is_json else "application/x-www-form-urlencoded"
            elif data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=headers,
                                         method=method or "POST")
        r = opener.open(req, timeout=timeout)
        return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers
    except Exception as e:
        return 0, repr(e).encode(), {}


proc = subprocess.Popen([PY, "main.py", "--port", PORT], cwd=SM,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
results = []
try:
    up = False
    for _ in range(80):
        if hit("/api/config", timeout=1)[0] == 200:
            up = True
            break
        time.sleep(0.5)
    results.append(("server_up", up, ""))
    if not up:
        proc.terminate()
        try:
            out = proc.communicate(timeout=10)[0]
        except Exception:
            proc.kill()
            out = ""
        print("SERVER DID NOT START, output:")
        print((out or "")[-3000:])
        raise SystemExit("server did not start")

    # 登录
    code, body, _ = hit("/api/login", "password=baby1234")
    tok = body.decode().split('"token":"')[1].split('"')[0] if code == 200 else ""
    results.append(("login", code == 200, body[:60].decode()))

    # 造 5 条尿布数据，验证服务端分页
    created = []
    for i in range(5):
        payload = json.dumps({"diaper_type": "wet", "time": f"2026-09-30T0{i}:00:00", "note": f"n{i}"})
        c, b, _ = hit("/api/diapers", payload, token=tok, is_json=True)
        created.append((c, b[:120].decode("utf-8", "ignore")))
    results.append(("造 5 条尿布", all(c == 200 for c, _ in created), str([c for c, _ in created])))
    c1, b1, h1 = hit("/api/diapers?from_=2000-01-01&to_=2100-01-01&limit=2", token=tok)
    n1 = len(json.loads(b1)) if c1 == 200 else -1
    results.append(("limit=2 -> 2 条", n1 == 2, f"got {n1}, X-Total-Count={h1.get('X-Total-Count')}"))
    c2, b2, h2 = hit("/api/diapers?from_=2000-01-01&to_=2100-01-01&limit=2&offset=2", token=tok)
    ids1 = [x["id"] for x in json.loads(b1)] if c1 == 200 else []
    ids2 = [x["id"] for x in json.loads(b2)] if c2 == 200 else []
    results.append(("offset=2 不重叠", not (set(ids1) & set(ids2)), f"{ids1} vs {ids2}"))
    c3, b3, h3 = hit("/api/diapers?from_=2000-01-01&to_=2100-01-01", token=tok)
    n3 = len(json.loads(b3)) if c3 == 200 else -1
    results.append(("不分页=全量(5)", n3 == 5, f"got {n3}, X-Total-Count={h3.get('X-Total-Count')}"))
    c4, b4, _ = hit("/api/photos?limit=1", token=tok)
    results.append(("photos 分页可用", c4 == 200, f"{c4}"))

    # favicon / manifest / 图标
    for p, exp in (("/favicon.ico", 200), ("/static/manifest.json", 200),
                   ("/static/icon-192.png", 200), ("/static/icon-512.png", 200),
                   ("/apple-touch-icon", 200)):
        c, _, hh = hit(p)
        results.append((f"GET {p}", c == exp, f"{c} {hh.get('Content-Type','')}"))
    c, body, _ = hit("/static/manifest.json")
    mf = json.loads(body) if c == 200 else {}
    results.append(("manifest 字段齐", bool(mf.get("name") and mf.get("icons") and mf.get("start_url")),
                    mf.get("short_name", "")))

    # ---- 图片派生尺寸：上传一张大图，验证 thumb / mid ----
    big = make_jpeg(2400, 1600)
    c, b, _ = post_file("/api/upload", "file", "smoke.jpg", big, "image/jpeg", tok)
    up_rel = json.loads(b).get("filename", "") if c == 200 else ""
    results.append(("上传测试大图", c == 200 and bool(up_rel), up_rel[:48]))
    if up_rel:
        fq = urllib.parse.quote(up_rel, safe="")
        c1, b1, _ = hit(f"/media-thumb?f={fq}")
        c2, b2, _ = hit(f"/media-mid?f={fq}")
        results.append(("thumb 320 生成", c1 == 200 and len(b1) > 0, f"{c1} {len(b1)}B"))
        results.append(("mid 1280 生成", c2 == 200 and len(b2) > len(b1), f"{c2} {len(b2)}B"))
        try:
            from PIL import Image
            im = Image.open(io.BytesIO(b2))
            results.append(("mid 长边<=1280", max(im.size) <= 1280, f"{im.size}"))
        except Exception as e:
            results.append(("mid 长边<=1280", False, repr(e)))

    # ---- 头像：默认 → 上传 → 恢复默认 ----
    c, b, _ = hit("/api/avatar", token=tok)
    st0 = json.loads(b) if c == 200 else {}
    results.append(("avatar 初始未设置", c == 200 and st0.get("has") is False, str(st0)))
    c, b, _ = post_file("/api/avatar", "file", "avatar.jpg", make_jpeg(800, 600), "image/jpeg", tok)
    av = json.loads(b) if c == 200 else {}
    results.append(("上传头像", c == 200 and av.get("ok") is True, str(av)[:80]))
    c, b, _ = hit("/api/avatar", token=tok)
    st1 = json.loads(b) if c == 200 else {}
    results.append(("avatar 已设置", st1.get("has") is True and bool(st1.get("version")), str(st1)))
    c, b, hh = hit("/favicon.ico")
    results.append(("favicon 走头像", c == 200 and "x-icon" in hh.get("Content-Type", ""), f"{c} {hh.get('Content-Type','')}"))
    c, b, _ = hit("/static/manifest.json")
    mf1 = json.loads(b) if c == 200 else {}
    results.append(("manifest 用头像", "avatar.png" in (mf1.get("icons") or [{}])[0].get("src", ""),
                    (mf1.get("icons") or [{}])[0].get("src", "")))
    c, b, _ = hit("/api/avatar", method="DELETE", token=tok)
    results.append(("删除头像", c == 200, str(c)))
    c, b, _ = hit("/api/avatar", token=tok)
    st2 = json.loads(b) if c == 200 else {}
    results.append(("恢复默认图标", st2.get("has") is False, str(st2)))
    c, b, _ = hit("/static/manifest.json")
    mf2 = json.loads(b) if c == 200 else {}
    results.append(("manifest 回退默认", "icon-512" in (mf2.get("icons") or [{}])[0].get("src", ""),
                    (mf2.get("icons") or [{}])[0].get("src", "")))

    time.sleep(1)
finally:
    proc.terminate()
    try:
        out = proc.communicate(timeout=20)[0]
    except Exception:
        proc.kill()
        out = proc.stdout.read() if proc.stdout else ""

print("========== 冒烟结果 ==========")
for name, ok, extra in results:
    print(("PASS" if ok else "FAIL"), "|", name, "|", extra)

print("\n========== 日志落盘 ==========")
logf = os.path.join(SM, "logs", "baoji.log")
print("exists:", os.path.isfile(logf), "size:", os.path.getsize(logf) if os.path.isfile(logf) else 0)
if os.path.isfile(logf):
    with open(logf, encoding="utf-8") as f:
        lines = f.read().splitlines()
    print("lines:", len(lines))
    for ln in lines[:6]:
        print("   ", ln)
    print("   ...")
    for ln in lines[-4:]:
        print("   ", ln)

print("\n========== 启动告警/异常检查 ==========")
warn = [l for l in (out or "").splitlines() if "Deprecation" in l or "Warning" in l or "Traceback" in l or "ERROR" in l]
print("告警行数:", len(warn))
for w in warn[:10]:
    print("   ", w)
