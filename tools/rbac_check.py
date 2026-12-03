# -*- coding: utf-8 -*-
"""RBAC 端到端自检：验证三种角色的登录、/api/me 角色、以及关键接口的读写边界。

用法（服务需已启动，默认 http://127.0.0.1:8000）：
    .venv/Scripts/python tools/rbac_check.py [base_url]

口令从 .env 读取，不落命令行、不入库。只读操作全部使用 GET；
写入测试选用 milestones（创建后立刻删除），不触碰真实记录以外的既有数据。
"""
import os
import sys
import json
import urllib.request
import urllib.parse
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

PWD = {
    "admin": os.environ.get("BABYWEB_ADMIN_PWD") or os.environ.get("BABYWEB_PASSWORD"),
    "parent": os.environ.get("BABYWEB_PARENT_PWD"),
    "nanny": os.environ.get("BABYWEB_NANNY_PWD"),
}
MISSING = [r for r, p in PWD.items() if not p]
if MISSING:
    print(f"[FATAL] .env 缺少角色口令: {MISSING}")
    sys.exit(1)


def req(method, path, token=None, data=None, raw=False, json_body=None):
    """发一次 HTTP 请求，返回 (status, body)。data=表单；json_body=JSON 请求体。"""
    url = BASE + path
    body = None
    hdrs = {}
    if json_body is not None:
        body = json.dumps(json_body).encode()
        hdrs["Content-Type"] = "application/json"
    elif data is not None:
        body = urllib.parse.urlencode(data).encode()
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        hdrs["x-token"] = token
    r = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, (resp.read() if raw else json.loads(resp.read() or b"null"))
    except urllib.error.HTTPError as e:
        raw_body = e.read()
        if e.code == 204:
            return e.code, None
        try:
            return e.code, json.loads(raw_body or b"null")
        except Exception:
            return e.code, raw_body[:120].decode("utf-8", "ignore")


def login(pwd):
    st, b = req("POST", "/api/login", data={"password": pwd})
    return (b or {}).get("token") if isinstance(b, dict) else None, (b or {}).get("role") if isinstance(b, dict) else None, st


print("=" * 74)
print("1) 三口令登录 → /api/me 角色")
print("=" * 74)
TOK = {}
for role in ("admin", "parent", "nanny"):
    tok, r, st = login(PWD[role])
    TOK[role] = tok
    st_me, me = req("GET", "/api/me", tok)
    got = me.get("role") if isinstance(me, dict) else me
    ok = "OK " if (r == role and got == role) else "FAIL"
    print(f"  [{ok}] {role:<7} login HTTP {st}, login.role={r}, /api/me.role={got}")

st, _ = req("POST", "/api/login", data={"password": "definitely-wrong-pwd"})
print(f"  [{'OK ' if st == 401 else 'FAIL'}] 错误口令 -> HTTP {st}（期望 401）")

print()
print("=" * 74)
print("2) 写操作边界（POST /milestones：仅 admin + nanny 允许，parent 应 403）")
print("=" * 74)
created = {}
for role in ("admin", "parent", "nanny"):
    st, b = req("POST", "/api/milestones", TOK[role],
                json_body={"baby_id": 1, "date": "2026-10-01", "content": f"[RBAC自检-{role}]"})
    if isinstance(b, dict) and b.get("id"):
        created[role] = b["id"]
    expect = 403 if role == "parent" else 200
    ok = "OK " if st == expect else "FAIL"
    print(f"  [{ok}] {role:<7} POST /milestones -> HTTP {st}（期望 {expect}）")
    # 清理测试记录，避免污染真实数据
    if role in created:
        d_st, _ = req("DELETE", f"/api/milestones/{created[role]}", TOK["admin"])
        print(f"         清理测试记录 id={created[role]} -> HTTP {d_st}")

print()
print("=" * 74)
print("2b) 事件页可见性（GET /milestones：nanny 应 403，admin/parent 应可读）")
print("=" * 74)
for role in ("admin", "parent", "nanny"):
    st, b = req("GET", "/api/milestones?baby_id=1&from_=2000-01-01&to_=2100-01-01", TOK[role])
    n = len(b) if isinstance(b, list) else "-"
    expect = 403 if role == "nanny" else 200
    ok = "OK " if st == expect else "FAIL"
    print(f"  [{ok}] {role:<7} GET /milestones -> HTTP {st}（期望 {expect}）条数={n}")

print()
print("=" * 74)
print("3) 照片读权限（GET /photos：nanny 应 403，admin/parent 应可读）")
print("=" * 74)
for role in ("admin", "parent", "nanny"):
    st, b = req("GET", "/api/photos?baby_id=1", TOK[role])
    n = len(b) if isinstance(b, list) else "-"
    expect = 403 if role == "nanny" else 200
    ok = "OK " if st == expect else "FAIL"
    print(f"  [{ok}] {role:<7} GET /photos -> HTTP {st}（期望 {expect}）条数={n}")

print()
print("=" * 74)
print("4) 照片写权限（POST /photos：仅 admin；DELETE 同）")
print("=" * 74)
for role in ("admin", "parent", "nanny"):
    st, b = req("DELETE", "/api/photos/999999", TOK[role])
    # 记录不存在时 admin 返回 404（权限通过），无权限者返回 403
    expect = 403 if role != "admin" else 404
    ok = "OK " if st == expect else "FAIL"
    detail = (b or {}).get("detail") if isinstance(b, dict) else b
    print(f"  [{ok}] {role:<7} DELETE /photos/999999 -> HTTP {st}（期望 {expect}） detail={detail}")

print()
print("=" * 74)
print("5) 导出 / 头像 / 媒体统计（仅 admin）")
print("=" * 74)
for role in ("admin", "parent", "nanny"):
    st, _ = req("GET", "/api/export/excel", TOK[role], raw=True)
    expect = 403 if role != "admin" else 200
    ok = "OK " if st == expect else "FAIL"
    print(f"  [{ok}] {role:<7} GET /export/excel -> HTTP {st}（期望 {expect}）")
for role in ("admin", "parent", "nanny"):
    st, _ = req("GET", "/api/media/large?limit=1", TOK[role])
    expect = 403 if role != "admin" else 200
    ok = "OK " if st == expect else "FAIL"
    print(f"  [{ok}] {role:<7} GET /media/large -> HTTP {st}（期望 {expect}）")

print()
print("=" * 74)
print("6) 派生图 / 原图对保姆的拦截（event 路径应 403，diaper 路径应放行）")
print("=" * 74)
SAMPLE_EVENT = None
SAMPLE_DIAPER = None
import glob  # noqa: E402
base_up = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "uploads")
for p in glob.glob(os.path.join(base_up, "*", "event", "**", "*"), recursive=True):
    if os.path.splitext(p)[1].lower() in (".jpg", ".jpeg", ".png", ".webp"):
        SAMPLE_EVENT = os.path.relpath(p, base_up).replace(os.sep, "/")
        break
for p in glob.glob(os.path.join(base_up, "*", "diaper", "*")):
    if os.path.splitext(p)[1].lower() in (".jpg", ".jpeg", ".png", ".webp"):
        SAMPLE_DIAPER = os.path.relpath(p, base_up).replace(os.sep, "/")
        break

if SAMPLE_EVENT:
    rel = urllib.parse.quote(SAMPLE_EVENT, safe="/")
    for role in ("admin", "nanny"):
        st, _ = req("GET", f"/media-thumb?f={rel}&tok={TOK[role]}", None, raw=True)
        expect = 403 if role == "nanny" else 200
        ok = "OK " if st == expect else "FAIL"
        print(f"  [{ok}] {role:<7} /media-thumb (event) -> HTTP {st}（期望 {expect}）")
        st2, _ = req("GET", f"/static/uploads/{rel}?tok={TOK[role]}", None, raw=True)
        expect2 = 403 if role == "nanny" else 200
        ok2 = "OK " if st2 == expect2 else "FAIL"
        print(f"  [{ok2}] {role:<7} /static/uploads (event 原图) -> HTTP {st2}（期望 {expect2}）")
else:
    print("  [跳过] 未找到 event 样例图片")

if SAMPLE_DIAPER:
    rel = urllib.parse.quote(SAMPLE_DIAPER, safe="/")
    st, _ = req("GET", f"/media-thumb?f={rel}&tok={TOK['nanny']}", None, raw=True)
    ok = "OK " if st == 200 else "FAIL"
    print(f"  [{ok}] nanny   /media-thumb (diaper) -> HTTP {st}（期望 200，尿布照片仍可见）")
else:
    print("  [跳过] 未找到 diaper 样例图片")

print()
print("=" * 74)
print("7) 旧单口令 BABYWEB_PASSWORD 是否仍可用（向后兼容位）")
print("=" * 74)
old = os.environ.get("BABYWEB_PASSWORD")
has_admin = bool(os.environ.get("BABYWEB_ADMIN_PWD"))
if not old:
    print("  [跳过] .env 未设置 BABYWEB_PASSWORD")
elif has_admin:
    _, r, st = login(old)
    # 已设 BABYWEB_ADMIN_PWD 时，旧口令被完全覆盖，应当登录失败
    ok = "OK " if st == 401 else "WARN"
    print(f"  [{ok}] 已设 ADMIN_PWD → 旧口令被覆盖，登录 HTTP {st}（期望 401，即旧口令已失效）")
    print("         提示：旧口令此时是「沉睡值」，一旦误删 ADMIN_PWD 行它会重新生效，")
    print("             若它是弱口令（如 3 位），建议把这行删掉或改强。")
else:
    _, r, st = login(old)
    ok = "OK " if (st == 200 and r == "admin") else "FAIL"
    print(f"  [{ok}] 未设 ADMIN_PWD → 旧口令兜底为管理员，登录 HTTP {st} role={r}（期望 200/admin）")

print()
print("检查完毕。若出现 FAIL，请对照上面期望值排查。")
