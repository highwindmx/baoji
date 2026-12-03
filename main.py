"""宝记 后端：FastAPI + SQLite(WAL)。

局域网宝宝数据收集系统：喂养/睡眠/尿布/生长曲线(WHO 百分位)/体温/疫苗/用药/里程碑/提醒/导出。
启动：python main.py  （支持 --host / --port 0 自动分配 / --no-auth）
"""
import os
import re
import json
import shutil
import socket
import hashlib
import hmac
import base64
import uuid
import io
import logging
import logging.config
import queue
import asyncio
import time
import subprocess
import threading
from contextlib import asynccontextmanager
from datetime import datetime, date, timedelta, timezone

from fastapi import (
    FastAPI, Depends, HTTPException, UploadFile, File, APIRouter, Form, Header,
)
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response, HTMLResponse, JSONResponse
from fastapi import Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, func, and_, or_
from sqlalchemy.orm import Session

import database as db
from database import (
    Baby, FeedingSession, FeedingLog, Sleep, Diaper, Medication, Temperature,
    Vaccine, Growth, Milestone, Photo, Supplement, get_db, UPLOAD_DIR, BASE_DIR,
    ensure_default_baby, get_single_baby_id,
)
import schemas as s

# ---------------- 配置（环境变量优先） ----------------
from dotenv import load_dotenv
load_dotenv()

# ---------------- 日志：控制台 + logs/baoji.log（10MB × 5 轮转） ----------------
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "baoji.log")
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "access.log")   # 访问日志单独一份，避免与主日志抢同一文件轮转
LOG_LEVEL = os.environ.get("BABYWEB_LOG_LEVEL", "INFO").upper()
MAX_PAGE_SIZE = 1000      # 列表接口单次返回上限，防误传大 limit 拖垮内存

# 事件图片外部源目录：用户在此更新图片，由 watchdog 自动压缩导入到 uploads/宝宝名/event。
# 可用 .env 的 BABYWEB_EVENT_SOURCE 覆盖（默认一个通用示例路径，请按本机实际情况设置）。
EVENT_SOURCE_DIR = os.environ.get("BABYWEB_EVENT_SOURCE", r"D:/Pictures/baby/event").replace("\\", "/")

LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {"format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s"},
        # uvicorn 的 access 记录已把来源地址拼进 message，别再用 %(client_addr)s（会因缺 extra 报 KeyError）
        "access": {"format": "%(asctime)s [access] %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "default", "stream": "ext://sys.stdout"},
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "default", "filename": LOG_FILE,
            "maxBytes": 10 * 1024 * 1024, "backupCount": 5, "encoding": "utf-8",
        },
        "access_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "access", "filename": ACCESS_LOG_FILE,
            "maxBytes": 10 * 1024 * 1024, "backupCount": 5, "encoding": "utf-8",
        },
    },
    "loggers": {
        "baoji": {"level": LOG_LEVEL, "handlers": ["console", "file"], "propagate": False},
        "uvicorn": {"level": LOG_LEVEL, "handlers": ["console", "file"], "propagate": False},
        "uvicorn.error": {"level": LOG_LEVEL, "handlers": ["console", "file"], "propagate": False},
        "uvicorn.access": {"level": LOG_LEVEL, "handlers": ["access_file"], "propagate": False},
    },
    "root": {"level": LOG_LEVEL, "handlers": ["console", "file"]},
}
logging.config.dictConfig(LOG_CONFIG)
log = logging.getLogger("baoji")
SECRET = os.environ.get("BABYWEB_SECRET", "babyweb-local-secret")
NO_AUTH = os.environ.get("BABYWEB_NOAUTH", "0").lower() in ("1", "true", "yes")
DEFAULT_BABY_ID = 1  # 启动后由 ensure_default_baby 修正

APP_NAME = "宝记"
# 前端静态资源版本（改版后改此值即可强刷客户端缓存）。
# 真源优先级：① 环境变量 BABYWEB_VERSION ② static/VERSION 文件 ③ 代码内默认值。
# 走文件的目的是：改完版本号不必重启服务（旧进程内常量会停留在旧值，导致前端强刷死循环）。
APP_VERSION_FALLBACK = "1.0.17"
_VERSION_ENV = os.environ.get("BABYWEB_VERSION")
_VERSION_CACHE = {"mtime": -1.0, "val": None}


def app_version() -> str:
    """返回当前版本号：环境变量优先，其次读 static/VERSION（按 mtime 缓存）。"""
    if _VERSION_ENV:
        return _VERSION_ENV
    p = os.path.join(BASE_DIR, "static", "VERSION")
    try:
        mt = os.path.getmtime(p)
        if mt != _VERSION_CACHE["mtime"]:
            with open(p, "r", encoding="utf-8") as fh:
                _VERSION_CACHE["val"] = (fh.read().strip() or APP_VERSION_FALLBACK)
            _VERSION_CACHE["mtime"] = mt
        return _VERSION_CACHE["val"]
    except Exception:
        return APP_VERSION_FALLBACK


APP_VERSION = app_version()

# ---------------- 角色口令（多口令区分角色：管理员 / 父母只读 / 保姆可录不可见照片） ----------------
# 优先级：BABYWEB_ADMIN_PWD / BABYWEB_PARENT_PWD / BABYWEB_NANNY_PWD。
# 向后兼容：仅当未设 ADMIN_PWD 时，才沿用旧单口令 BABYWEB_PASSWORD 作为管理员口令；
# 一旦设置了 ADMIN_PWD，BABYWEB_PASSWORD 立即失效（登录一律 401），不要再改它。
ROLE_PASSWORDS = {}
for _r, _env in (("admin", "BABYWEB_ADMIN_PWD"), ("parent", "BABYWEB_PARENT_PWD"), ("nanny", "BABYWEB_NANNY_PWD")):
    _val = os.environ.get(_env)
    if _val:
        ROLE_PASSWORDS[_r] = hashlib.sha256((_val + SECRET).encode()).hexdigest()
if not ROLE_PASSWORDS.get("admin"):
    _old = os.environ.get("BABYWEB_PASSWORD", "baby1234")
    ROLE_PASSWORDS["admin"] = hashlib.sha256((_old + SECRET).encode()).hexdigest()
VALID_ROLES = ("admin", "parent", "nanny")

# 允许上传的媒体格式（照片墙/里程碑/尿布照片：图片 + 视频）
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic")
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".webm", ".avi", ".3gp")
MEDIA_EXTS = IMAGE_EXTS + VIDEO_EXTS

FEED_TYPE_LABEL = {"breast": "母乳", "formula": "奶粉", "mixed": "混合"}

# 中国免疫规划（0~24 月）参考接种计划，用于疫苗提醒。
# month = 应接种月龄（相对出生）；name 用于与用户接种记录匹配“已完成”。
VACCINE_SCHEDULE = [
    {"name": "卡介苗(BCG)", "month": 0},
    {"name": "乙肝第1针", "month": 0},
    {"name": "乙肝第2针", "month": 1},
    {"name": "脊灰第1剂", "month": 2},
    {"name": "脊灰第2剂", "month": 3},
    {"name": "百白破第1剂", "month": 3},
    {"name": "脊灰第3剂", "month": 4},
    {"name": "百白破第2剂", "month": 4},
    {"name": "百白破第3剂", "month": 5},
    {"name": "乙肝第3针", "month": 6},
    {"name": "A群流脑第1剂", "month": 6},
    {"name": "麻腮风第1剂", "month": 8},
    {"name": "乙脑减毒第1剂", "month": 8},
    {"name": "A群流脑第2剂", "month": 9},
    {"name": "百白破加强", "month": 18},
    {"name": "麻腮风加强", "month": 18},
    {"name": "甲肝疫苗", "month": 18},
    {"name": "乙脑加强", "month": 24},
]


def make_token(role: str = "admin") -> str:
    """签发带角色的 token：base64(role).hmac(role)，无状态、可离线校验。"""
    body = base64.urlsafe_b64encode(role.encode()).decode()
    sig = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def parse_token(tok: str | None) -> str | None:
    """校验 token 并返回角色；免验证模式恒返回 admin；非法返回 None。"""
    if NO_AUTH:
        return "admin"
    if not tok:
        return None
    try:
        body, sig = tok.rsplit(".", 1)
        exp = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(exp, sig):
            return None
        role = base64.urlsafe_b64decode(body.encode()).decode()
        return role if role in VALID_ROLES else None
    except Exception:
        return None


def require_token(x_token: str = Header(None)) -> str:
    """鉴权依赖：返回当前角色。免验证模式返回 admin。"""
    if NO_AUTH:
        return "admin"
    role = parse_token(x_token)
    if role:
        return role
    raise HTTPException(status_code=401, detail="未授权，请先登录")


def require_role(*roles: str):
    """按角色授权的依赖工厂：role 不在允许集合内返回 403。"""
    allowed = set(roles)

    def _chk(role: str = Depends(require_token)):
        if role not in allowed:
            raise HTTPException(status_code=403, detail="当前账号无此操作权限")
        return role

    return _chk


# ---------------- App & 中间件 ----------------
app = FastAPI(title="宝记 宝宝数据收集", version=APP_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Total-Count"],   # 前端可据此判断列表“还有更多”
)

api = APIRouter(dependencies=[Depends(require_token)])


# ---------------- 登录 / 配置（公开） ----------------
@app.post("/api/login")
def login(password: str = Form(...)):
    if NO_AUTH:
        return {"token": make_token("admin"), "role": "admin"}
    ph = hashlib.sha256((password + SECRET).encode()).hexdigest()
    for role, tok in ROLE_PASSWORDS.items():
        if ph == tok:
            return {"token": make_token(role), "role": role}
    raise HTTPException(status_code=401, detail="口令错误")


@app.get("/api/config")
def config():
    return {"app_name": APP_NAME, "auth_required": not NO_AUTH, "version": app_version()}


@app.get("/api/me")
def me(role: str = Depends(require_token)):
    return {"ok": True, "role": role}


# ---------------- 单宝宝（GET/PUT） ----------------
@api.get("/baby", response_model=s.BabyOut)
def get_baby(d: Session = Depends(get_db)):
    b = d.get(Baby, DEFAULT_BABY_ID)
    if not b:
        b = ensure_default_baby()
    return b


@api.put("/baby", response_model=s.BabyOut)
def update_baby(body: s.BabyCreate, d: Session = Depends(get_db)):
    b = d.get(Baby, DEFAULT_BABY_ID) or ensure_default_baby()
    for k, v in body.model_dump().items():
        setattr(b, k, v)
    d.commit()
    d.refresh(b)
    return b


# ---------------- 通用 CRUD 工厂 ----------------
MODELS = {
    "sleep": (Sleep, s.SleepCreate, s.SleepOut),
    "diaper": (Diaper, s.DiaperCreate, s.DiaperOut),
    "medication": (Medication, s.MedicationCreate, s.MedicationOut),
    "temperature": (Temperature, s.TemperatureCreate, s.TemperatureOut),
    "vaccine": (Vaccine, s.VaccineCreate, s.VaccineOut),
    "growth": (Growth, s.GrowthCreate, s.GrowthOut),
    "supplement": (Supplement, s.SupplementCreate, s.SupplementOut),  # 补剂（喂养页录入，与用药区分）
    # milestone 不走通用工厂：事件以文件系统为事实源，需专属 CRUD（见下方）
}


def register_crud(prefix, model, create_schema, out_schema):
    tag = prefix.capitalize()

    @api.get(f"/{prefix}s", response_model=list[out_schema], tags=[tag])
    def list_items(
        baby_id: int = None,
        from_: str = None,
        to_: str = None,
        limit: int = 0,
        offset: int = 0,
        d: Session = Depends(get_db),
        resp: Response = None,
    ):
        """列表查询。limit/offset 为服务端分页（limit<=0 表示不分页，保持旧行为）；
        响应头 X-Total-Count 始终返回过滤后的总条数，便于前端判断“还有更多”。
        """
        if baby_id is None:
            baby_id = DEFAULT_BABY_ID
        q = select(model).where(model.baby_id == baby_id)
        time_col = None
        for cand in ("start_time", "time", "record_date", "date", "created_at"):
            if hasattr(model, cand):
                time_col = getattr(model, cand)
                break
        if time_col is not None and from_:
            q = q.where(time_col >= from_)
        if time_col is not None and to_:
            q = q.where(time_col <= to_)
        if time_col is not None:
            q = q.order_by(time_col.desc())
        else:
            q = q.order_by(model.id.desc())

        total = d.scalar(select(func.count()).select_from(q.subquery())) or 0
        if resp is not None:
            resp.headers["X-Total-Count"] = str(total)
        if offset and offset > 0:
            q = q.offset(offset)
        if limit and limit > 0:
            q = q.limit(min(limit, MAX_PAGE_SIZE))
        return d.scalars(q).all()

    @api.post(f"/{prefix}s", response_model=out_schema, tags=[tag], dependencies=[Depends(require_role("admin", "nanny"))])
    def create_item(body: create_schema, d: Session = Depends(get_db)):
        data = body.model_dump()
        if data.get("baby_id") is None:
            data["baby_id"] = DEFAULT_BABY_ID
        obj = model(**data)
        d.add(obj)
        d.commit()
        d.refresh(obj)
        return obj

    @api.put(f"/{prefix}s/{{item_id}}", response_model=out_schema, tags=[tag], dependencies=[Depends(require_role("admin", "nanny"))])
    def update_item(item_id: int, body: create_schema, d: Session = Depends(get_db)):
        obj = d.get(model, item_id)
        if not obj:
            raise HTTPException(404, "记录不存在")
        data = body.model_dump()
        data.pop("baby_id", None)   # 不允许改动记录归属
        for k, val in data.items():
            setattr(obj, k, val)
        d.commit()
        d.refresh(obj)
        return obj

    @api.delete(f"/{prefix}s/{{item_id}}", tags=[tag], dependencies=[Depends(require_role("admin", "nanny"))])
    def delete_item(item_id: int, d: Session = Depends(get_db)):
        obj = d.get(model, item_id)
        if not obj:
            raise HTTPException(404, "记录不存在")
        if model is Diaper and obj.photo_filename:
            _remove_media(obj.photo_filename)
        d.delete(obj)
        d.commit()
        return {"ok": True}


@api.get("/supplements/history", tags=["Supplement"])
def supplement_history(baby_id: int = DEFAULT_BABY_ID, d: Session = Depends(get_db)):
    """该宝宝历史上录入过的去重药剂名（保留最近一次剂量/时间），供录入页快捷选择。"""
    rows = d.execute(
        select(Supplement.name, Supplement.dose, Supplement.time)
        .where(Supplement.baby_id == baby_id)
        .order_by(Supplement.time.desc())
    ).all()
    seen = {}
    for name, dose, t in rows:
        if name and name not in seen:
            seen[name] = {"name": name, "dose": dose or "", "time": t.isoformat() if t else ""}
    return list(seen.values())


for _p, (_m, _c, _o) in MODELS.items():
    register_crud(_p, _m, _c, _o)


# ---------------- 事件（里程碑）：子文件夹 + event.json 为事实源 ----------------
def _unique_event_folder(ev_root: str, want: str) -> str:
    folder, i = want, 2
    while os.path.isdir(os.path.join(ev_root, folder)):
        folder = f"{want}_{i}"
        i += 1
    return folder


@api.get("/milestones", response_model=list[s.MilestoneOut], tags=["Milestone"],
         dependencies=[Depends(require_role("admin", "parent"))])   # 保姆不可见事件页
def list_milestones(
    baby_id: int = None, from_: str = None, to_: str = None,
    d: Session = Depends(get_db),
):
    baby_id = baby_id or DEFAULT_BABY_ID
    q = select(Milestone).where(Milestone.baby_id == baby_id)
    if from_:
        q = q.where(Milestone.date >= from_)
    if to_:
        q = q.where(Milestone.date <= to_)
    return d.scalars(q.order_by(Milestone.date.desc(), Milestone.id.desc())).all()


@api.post("/milestones", response_model=s.MilestoneOut, tags=["Milestone"], dependencies=[Depends(require_role("admin", "nanny"))])
def create_milestone(body: s.MilestoneCreate, d: Session = Depends(get_db)):
    """新建事件：创建 event/<标题>/ 子文件夹并写入 event.json（文件系统为事实源）。"""
    baby = d.get(Baby, body.baby_id or DEFAULT_BABY_ID)
    name_dir = _safe_dir_name(baby.name if baby else "")
    ev_root = os.path.join(UPLOAD_DIR, name_dir, "event")
    title, detail = _split_content(body.content)
    folder = _unique_event_folder(ev_root, _safe_folder_name(title))
    folder_abs = os.path.join(ev_root, folder)
    os.makedirs(folder_abs, exist_ok=True)
    _write_event_json(folder_abs, title, detail, body.date.isoformat())
    obj = Milestone(baby_id=body.baby_id or DEFAULT_BABY_ID, date=body.date,
                    content=body.content.strip(), folder=folder)
    d.add(obj)
    d.commit()
    d.refresh(obj)
    return obj


@api.put("/milestones/{item_id}", response_model=s.MilestoneOut, tags=["Milestone"], dependencies=[Depends(require_role("admin", "nanny"))])
def update_milestone(item_id: int, body: s.MilestoneCreate, d: Session = Depends(get_db)):
    """编辑事件：回写 event.json；标题变化时同步重命名子文件夹（媒体随迁）。"""
    obj = d.get(Milestone, item_id)
    if not obj or not obj.folder:
        raise HTTPException(404, "事件不存在")
    baby = d.get(Baby, body.baby_id or obj.baby_id)
    name_dir = _safe_dir_name(baby.name if baby else "")
    old_abs = os.path.join(UPLOAD_DIR, name_dir, "event", obj.folder)
    title, detail = _split_content(body.content)
    meta = _read_event_json(old_abs) or {}
    if str(meta.get("title") or obj.folder) != title or (meta.get("detail") or "") != detail \
            or str(meta.get("date") or "") != body.date.isoformat():
        _write_event_json(old_abs, title, detail, body.date.isoformat())
    # 标题变化 → 重命名子文件夹（目标重名时保留原名，仅改 json）
    new_folder = _safe_folder_name(title)
    if new_folder != obj.folder:
        new_abs = os.path.join(UPLOAD_DIR, name_dir, "event", new_folder)
        if not os.path.isdir(new_abs):
            try:
                os.rename(old_abs, new_abs)
                old_prefix = f"{name_dir}/event/{obj.folder}/"
                new_prefix = f"{name_dir}/event/{new_folder}/"
                for p in d.scalars(select(Photo).where(Photo.event_key == obj.folder)).all():
                    if p.filename and p.filename.startswith(old_prefix):
                        p.filename = new_prefix + p.filename[len(old_prefix):]
                    p.event_key = new_folder
                obj.folder = new_folder
            except OSError as e:
                log.warning("事件重命名文件夹失败 %s → %s: %r", obj.folder, new_folder, e)
    obj.date = body.date
    obj.content = body.content.strip()
    d.commit()
    d.refresh(obj)
    return obj


@api.delete("/milestones/{item_id}", tags=["Milestone"], dependencies=[Depends(require_role("admin", "nanny"))])
def delete_milestone(item_id: int, d: Session = Depends(get_db)):
    """删除事件：仅摘除事件本身——媒体移入 event/Default/（「无事件」，照片墙仍可见），随后删除子文件夹。"""
    obj = d.get(Milestone, item_id)
    if not obj or not obj.folder:
        raise HTTPException(404, "事件不存在")
    baby = d.get(Baby, obj.baby_id)
    name_dir = _safe_dir_name(baby.name if baby else "")
    folder_abs = os.path.join(UPLOAD_DIR, name_dir, "event", obj.folder)
    default_abs = os.path.join(UPLOAD_DIR, name_dir, "event", DEFAULT_EVENT_FOLDER)
    # 媒体移入 Default（无事件）
    for p in d.scalars(select(Photo).where(Photo.event_key == obj.folder)).all():
        if p.filename and p.filename.startswith(f"{name_dir}/event/{obj.folder}/"):
            fname = os.path.basename(p.filename)
            new_rel = f"{name_dir}/event/{DEFAULT_EVENT_FOLDER}/{fname}"
            i = 2
            while os.path.isfile(os.path.join(UPLOAD_DIR, new_rel)):
                stem, ext = os.path.splitext(fname)
                new_rel = f"{name_dir}/event/{DEFAULT_EVENT_FOLDER}/{stem}_{i}{ext}"
                i += 1
            _move_media(p.filename, new_rel)
            p.filename = new_rel
        p.event_key = DEFAULT_EVENT_FOLDER
    # 清空并删除子文件夹（event.json 直接删除；其余遗留文件挪进 Default）
    if os.path.isdir(folder_abs):
        for n in os.listdir(folder_abs):
            src = os.path.join(folder_abs, n)
            if n == EVENT_JSON and os.path.isfile(src):
                try:
                    os.remove(src)
                except OSError:
                    pass
                continue
            dst = os.path.join(default_abs, n)
            if os.path.isfile(src) and not os.path.isfile(dst):
                try:
                    os.makedirs(default_abs, exist_ok=True)
                    shutil.move(src, dst)
                except OSError:
                    pass
        try:
            os.rmdir(folder_abs)
        except OSError:
            pass
    d.delete(obj)
    d.commit()
    # Default 夹 event.json：事件名 Default，日期取其中最新文件
    if os.path.isdir(default_abs) and any(
        os.path.splitext(n)[1].lower() in MEDIA_EXTS for n in os.listdir(default_abs)
    ):
        _write_event_json(default_abs, DEFAULT_EVENT_FOLDER,
                          "", _latest_media_date(default_abs).isoformat())
    return {"ok": True}


# ---------------- 喂养（一场 = 开始/结束/备注 + 多种奶量明细） ----------------
def _feeding_payload(sess_obj: "FeedingSession", d: Session) -> dict:
    logs = d.scalars(
        select(FeedingLog).where(FeedingLog.session_id == sess_obj.id).order_by(FeedingLog.id)
    ).all()
    return {
        "id": sess_obj.id, "baby_id": sess_obj.baby_id,
        "start_time": sess_obj.start_time, "end_time": sess_obj.end_time,
        "note": sess_obj.note or "", "created_at": sess_obj.created_at,
        "logs": [
            {"id": l.id, "feed_type": l.feed_type, "amount_ml": l.amount_ml}
            for l in logs
        ],
    }


@api.get("/feedings", response_model=list[s.FeedingSessionOut], tags=["Feeding"])
def list_feedings(
    baby_id: int = None, from_: str = None, to_: str = None,
    d: Session = Depends(get_db),
):
    baby_id = baby_id or DEFAULT_BABY_ID
    q = select(FeedingSession).where(FeedingSession.baby_id == baby_id)
    if from_:
        q = q.where(FeedingSession.start_time >= from_)
    if to_:
        q = q.where(FeedingSession.start_time <= to_)
    q = q.order_by(FeedingSession.start_time.desc())
    items = d.scalars(q).all()
    return [_feeding_payload(x, d) for x in items]


@api.post("/feedings", response_model=s.FeedingSessionOut, tags=["Feeding"])
def create_feeding(body: s.FeedingSessionCreate, d: Session = Depends(get_db)):
    data = body.model_dump()
    baby_id = data.pop("baby_id") or DEFAULT_BABY_ID
    logs = data.pop("logs") or []
    start_time = data.get("start_time")
    # 自动合并：相同宝宝 + 相同开始时间 → 并入已有会话，而非新建一条
    merged = False
    sess = None
    if start_time is not None:
        sess = d.scalars(
            select(FeedingSession).where(
                FeedingSession.baby_id == baby_id,
                FeedingSession.start_time == start_time,
            )
        ).first()
    if sess is not None:
        merged = True
        for l in logs:
            ft = l["feed_type"]; amt = l.get("amount_ml")
            existing = d.scalars(
                select(FeedingLog).where(
                    FeedingLog.session_id == sess.id, FeedingLog.feed_type == ft
                )
            ).first()
            if existing is not None and existing.amount_ml is not None and amt is not None:
                existing.amount_ml = (existing.amount_ml or 0) + amt   # 同类型且都有量 → 累加
            else:
                d.add(FeedingLog(session_id=sess.id, feed_type=ft, amount_ml=amt))
        if not sess.note and data.get("note"):   # 原会话无备注则补新备注
            sess.note = data["note"]
    else:
        sess = FeedingSession(baby_id=baby_id, **data)
        d.add(sess)
        d.flush()
        for l in logs:
            d.add(FeedingLog(session_id=sess.id, feed_type=l["feed_type"], amount_ml=l.get("amount_ml")))
    d.commit()
    d.refresh(sess)
    payload = _feeding_payload(sess, d)
    payload["merged"] = merged
    return payload


@api.put("/feedings/{item_id}", response_model=s.FeedingSessionOut, tags=["Feeding"])
def update_feeding(item_id: int, body: s.FeedingSessionCreate, d: Session = Depends(get_db)):
    sess = d.get(FeedingSession, item_id)
    if not sess:
        raise HTTPException(404, "记录不存在")
    data = body.model_dump()
    data.pop("baby_id", None)
    logs = data.pop("logs") or []
    for k, val in data.items():
        setattr(sess, k, val)
    # 奶量明细整体替换（以提交内容为准）
    for l in d.scalars(select(FeedingLog).where(FeedingLog.session_id == sess.id)).all():
        d.delete(l)
    for l in logs:
        d.add(FeedingLog(session_id=sess.id, feed_type=l["feed_type"], amount_ml=l.get("amount_ml")))
    d.commit()
    d.refresh(sess)
    return _feeding_payload(sess, d)


@api.delete("/feedings/{item_id}", tags=["Feeding"])
def delete_feeding(item_id: int, d: Session = Depends(get_db)):
    sess = d.get(FeedingSession, item_id)
    if not sess:
        raise HTTPException(404, "记录不存在")
    for l in d.scalars(select(FeedingLog).where(FeedingLog.session_id == sess.id)).all():
        d.delete(l)
    d.delete(sess)
    d.commit()
    return {"ok": True}


# ---------------- 照片 / 通用上传 ----------------
def _safe_dir_name(name: str) -> str:
    """宝宝名 → 安全目录名（去掉路径非法字符与空白）。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t ]+', "", (name or "").strip())
    return name[:20] or "宝宝"


def _remove_media(rel: str):
    """删除媒体文件（忽略不存在）。注：已不再产出同名 .json 说明文件，见 _purge_media_meta。"""
    try:
        os.remove(os.path.join(UPLOAD_DIR, rel))
    except OSError:
        pass


def _purge_media_meta(name_dir: str = None) -> int:
    """清理历史遗留的「媒体同名 .json」说明文件（event.json 除外）。返回删除数量。

    背景：早期版本为每个媒体写一个同名 .json 记录归属（kind/record_id），实际从不被读取，
    只在 uploads 里平添噪音。现已停止生成；此函数负责把已存在的清掉（幂等，可重复跑）。
    """
    n = 0
    root = os.path.join(UPLOAD_DIR, name_dir) if name_dir else UPLOAD_DIR
    if not os.path.isdir(root):
        return 0
    for dirpath, dirs, names in os.walk(root):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for fn in names:
            if not fn.endswith(".json") or fn == EVENT_JSON:
                continue
            try:
                os.remove(os.path.join(dirpath, fn))
                n += 1
            except OSError:
                pass
    return n


# ---------------- 上传即优化：图片压缩 / 视频后台转码 + faststart / 封面抽取 ----------------
# 目标：手机原图动辄 5~10MB、微信视频上百 MB，不处理会拖垮局域网浏览与磁盘。
UPLOAD_IMG_MAX_EDGE = 2000      # 图片长边上限（保留 2K 足够手机全屏与日后裁剪）
UPLOAD_IMG_QUALITY = 85
UPLOAD_IMG_MIN_BYTES = 800_000  # 小于 800KB 的原图不动
VID_MAX_SHORT_EDGE = 720        # 转码目标：横屏 1280x720 / 竖屏 720x1280
VID_MAX_LONG_EDGE = 1280
VID_CRF = 23
VID_PRESET = "veryfast"
VID_MAX_BITRATE_MBPS = 6        # 720p 下码率超过此值才重编码（幂等：不对已处理过的视频反复损伤画质）
POSTER_DIR = os.path.join(UPLOAD_DIR, ".posters")

_FFMPEG_EXE = None


def _ffmpeg() -> str:
    """定位 ffmpeg：环境变量 FFMPEG → PATH → imageio-ffmpeg 自带二进制；无则返回空串。"""
    global _FFMPEG_EXE
    if _FFMPEG_EXE is not None:
        return _FFMPEG_EXE
    exe = os.environ.get("FFMPEG") or ""
    if not (exe and os.path.isfile(exe)):
        exe = shutil.which("ffmpeg") or ""
    if not exe:
        try:
            import imageio_ffmpeg
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            exe = ""
    _FFMPEG_EXE = exe
    log.info("ffmpeg: %s", exe or "未找到（视频转码/封面抽取不可用）")
    return exe


def _ff(args: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    return subprocess.run([_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, errors="replace", timeout=timeout)


def _probe_video(path: str):
    """无 ffprobe 时也能拿到分辨率/时长：解析 ffmpeg -i 的输出。"""
    try:
        r = subprocess.run([_ffmpeg(), "-hide_banner", "-i", path],
                           capture_output=True, text=True, errors="replace", timeout=60)
    except Exception:
        return None, None, None
    txt = (r.stderr or "") + (r.stdout or "")
    w = h = None
    m = re.search(r"Stream #\d+:\d+.*?Video:.*? (\d{2,5})x(\d{2,5})", txt, re.S)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
    dur = None
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", txt)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return w, h, dur


def _compress_image_file(abs_path: str) -> tuple[int, int]:
    """上传落盘后就地压缩图片。返回 (原大小, 新大小)；未压缩则两者相等。"""
    try:
        old = os.path.getsize(abs_path)
    except OSError:
        return 0, 0
    if old < UPLOAD_IMG_MIN_BYTES:
        return old, old
    ext = os.path.splitext(abs_path)[1].lower()
    tmp = None
    pending = None      # (tmp, new_size, old_w, old_h, out_w, out_h)
    try:
        from PIL import Image
        with Image.open(abs_path) as img:
            img.load()
            w0, h0 = img.size
            if max(w0, h0) <= UPLOAD_IMG_MAX_EDGE and ext == ".png":
                return old, old
            out = img.copy() if max(img.size) > UPLOAD_IMG_MAX_EDGE else img
            if max(out.size) > UPLOAD_IMG_MAX_EDGE:
                out.thumbnail((UPLOAD_IMG_MAX_EDGE, UPLOAD_IMG_MAX_EDGE), Image.LANCZOS)
            tmp = abs_path + ".tmp"
            if ext in (".jpg", ".jpeg"):
                if out.mode not in ("RGB", "L"):
                    out = out.convert("RGB")
                kw = {"quality": UPLOAD_IMG_QUALITY, "optimize": True, "progressive": True}
                exif = img.getexif()
                if exif:
                    kw["exif"] = exif.tobytes()
                if img.info.get("icc_profile"):
                    kw["icc_profile"] = img.info["icc_profile"]
                out.save(tmp, "JPEG", **kw)
            elif ext == ".png":
                out.save(tmp, "PNG", optimize=True)
            else:
                return old, old
            pending = (tmp, os.path.getsize(tmp), w0, h0, out.size[0], out.size[1])
        # ---- 句柄释放后才能替换：with 块内 replace 在 Windows 上会 PermissionError ----
        if pending is None:
            return old, old
        tmp, new, w0, h0, ow, oh = pending
        if new >= old * 0.95:      # 没省下 5% 以上就别动，避免反复重编码掉画质
            os.remove(tmp)
            return old, old
        os.replace(tmp, abs_path)
        log.info("上传图片压缩 %s：%d → %d（%dx%d → %dx%d）",
                 os.path.basename(abs_path), old, new, w0, h0, ow, oh)
        return old, new
    except Exception as e:
        log.warning("上传图片压缩失败 %s：%r", abs_path, e)
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return old, old


def _make_poster(abs_path: str, rel: str) -> bool:
    """抽视频首帧当九宫格封面（存 .posters/），省掉浏览器加载整段视频抽帧。"""
    ff = _ffmpeg()
    if not ff:
        return False
    out = os.path.join(POSTER_DIR, os.path.splitext(rel)[0] + ".jpg")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    # 临时文件必须以 .jpg 结尾：ffmpeg 靠扩展名推断封装格式，xxx.jpg.tmp 会被当成未知格式
    tmp = out + ".tmp.jpg"
    try:
        r = _ff(["-ss", "0.2", "-i", abs_path, "-frames:v", "1", "-an",
                 "-vf", "scale=320:-2", "-q:v", "5", tmp], timeout=180)
        if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return True
    except Exception as e:
        log.warning("抽取封面失败 %s：%r", rel, e)
    try:
        os.remove(tmp)
    except OSError:
        pass
    return False


def _optimize_video_rel(rel: str):
    """后台任务：faststart remux（秒级）→ 必要时转码 720p → 抽封面。
    全程原子替换，失败则保留原文件，不影响已经能播的版本。"""
    abs_path = os.path.join(UPLOAD_DIR, rel)
    if not os.path.isfile(abs_path) or not _ffmpeg():
        return
    try:
        size = os.path.getsize(abs_path)
        w, h, dur = _probe_video(abs_path)
        # 目标：短边 ≤720 且长边 ≤1280（横屏 1280x720 / 竖屏 720x1280）
        resolution_ok = bool(w and h and min(w, h) <= VID_MAX_SHORT_EDGE
                             and max(w, h) <= VID_MAX_LONG_EDGE)
        # 720p 下 6Mbps 已足够清晰，码率达标就不重编码（幂等：不对已处理过的视频反复损伤画质）
        mbps = (size * 8 / 1_000_000 / dur) if dur and dur > 0 else 0.0
        bitrate_ok = mbps <= VID_MAX_BITRATE_MBPS or mbps == 0.0

        # 1) moov 前置：让浏览器边下边播（不重编码，几乎无损且快）
        if os.path.splitext(abs_path)[1].lower() == ".mp4":
            tmp = abs_path + ".mp4.part"
            r = _ff(["-i", abs_path, "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp])
            if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) <= size:
                os.replace(tmp, abs_path)
                size = os.path.getsize(abs_path)
            try:
                os.remove(tmp)
            except OSError:
                pass

        # 2) 分辨率超标或码率过高 → 转码 720p
        if not (resolution_ok and bitrate_ok):
            tmp = abs_path + ".trans.mp4"
            vf = (f"scale='min({VID_MAX_LONG_EDGE},iw)':'min({VID_MAX_SHORT_EDGE},ih)'"
                  f":force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2")
            r = _ff(["-i", abs_path, "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
                     "-c:v", "libx264", "-preset", VID_PRESET, "-crf", str(VID_CRF),
                     "-profile:v", "main", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "128k",
                     "-movflags", "+faststart", "-map_metadata", "0", tmp])
            if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) < size:
                new = os.path.getsize(tmp)
                os.replace(tmp, abs_path)
                log.info("视频转码完成 %s：%d → %d", rel, size, new)
            else:
                log.warning("视频转码无收益/失败，保留原文件：%s（%s）",
                            rel, (r.stderr or "").strip()[:120])
                try:
                    os.remove(tmp)
                except OSError:
                    pass

        _make_poster(abs_path, rel)
    except Exception as e:
        log.warning("视频后台优化异常 %s：%r", rel, e)


_video_queue: "queue.Queue[str]" = queue.Queue()


def _video_worker():
    while True:
        rel = _video_queue.get()
        try:
            _optimize_video_rel(rel)
        finally:
            _video_queue.task_done()


def _enqueue_video(rel: str):
    _video_queue.put(rel)


def _start_video_worker():
    t = threading.Thread(target=_video_worker, daemon=True, name="video-optimizer")
    t.start()


def _pending_tmp_names() -> set:
    """待落位清单里登记的产物文件名（启动时不能当垃圾清掉）。"""
    try:
        pend = json.loads(io.open(PENDING_FILE, encoding="utf-8").read())
    except (OSError, ValueError):
        return set()
    return {str(v.get("tmp", "")) for v in pend.values() if isinstance(v, dict)}


def _cleanup_media_temp():
    """清理上次异常退出残留的转码临时文件（保留待落位产物）。"""
    keep = _pending_tmp_names()
    n = 0
    for root, dirs, names in os.walk(UPLOAD_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for nm in names:
            if nm in keep:
                continue
            if nm.endswith((".mp4.part", ".trans.mp4", ".remux.mp4", ".tmp")):
                try:
                    os.remove(os.path.join(root, nm))
                    n += 1
                except OSError:
                    pass
    if n:
        log.info("清理残留临时文件 %d 个", n)


def _save_media(file: UploadFile, baby_name: str, kind: str, subfolder: str = None) -> str:
    """媒体归档保存：static/uploads/<宝宝名>/<event|diaper>[/<事件子文件夹>]/<uuid>.<ext>，返回相对路径（正斜杠）。

    落盘后：图片就地压缩（长边 2000 / q85），视频入后台队列转码 720p + faststart。
    """
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in MEDIA_EXTS:
        raise HTTPException(400, "仅支持图片/视频格式（jpg png gif webp heic mp4 mov m4v webm avi 3gp）")
    name_dir = _safe_dir_name(baby_name)
    kind_dir = kind if kind in ("event", "diaper") else "other"
    rel_segs = [name_dir, kind_dir]
    if subfolder:
        rel_segs.append(_safe_folder_name(subfolder))
    os.makedirs(os.path.join(UPLOAD_DIR, *rel_segs), exist_ok=True)
    rel = "/".join(rel_segs) + f"/{uuid.uuid4().hex}{ext}"
    with open(os.path.join(UPLOAD_DIR, rel), "wb") as f:
        f.write(file.file.read())
    abs_path = os.path.join(UPLOAD_DIR, *rel.split("/"))
    if ext in IMAGE_EXTS:
        _compress_image_file(abs_path)
    elif ext in VIDEO_EXTS:
        _enqueue_video(rel)          # 转码较慢，不阻塞上传响应
    return rel


# ---------------- 事件（文件系统为事实源：event/<子文件夹>/event.json + 媒体；DB 仅为缓存） ----------------
EVENT_JSON = "event.json"
# 「无事件」照片的默认归属：event/Default/ 子文件夹（事件名 Default，日期取其中最新文件）
DEFAULT_EVENT_FOLDER = "Default"


def _safe_folder_name(title: str) -> str:
    """事件标题 → 子文件夹名（去路径非法字符，取首行，限 50 字）。"""
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "", (title or "").strip().split("\n")[0]).strip()
    return name[:50] or "未命名事件"


def _split_content(content: str):
    """「标题\\n描述」→ (title, detail)。"""
    parts = (content or "").strip().split("\n", 1)
    return (parts[0].strip() or "未命名事件"), (parts[1].strip() if len(parts) > 1 else "")


def _read_event_json(folder_abs: str):
    try:
        with open(os.path.join(folder_abs, EVENT_JSON), "r", encoding="utf-8") as f:
            meta = json.load(f)
        return meta if isinstance(meta, dict) else None
    except (OSError, ValueError):
        return None


def _write_event_json(folder_abs: str, title: str, detail: str = "", date_str: str = None):
    data = {"title": title, "detail": detail or ""}
    if date_str:
        data["date"] = date_str
    with open(os.path.join(folder_abs, EVENT_JSON), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _move_media(rel_old: str, rel_new: str) -> bool:
    """移动媒体文件及其 .json；目标已存在时视为已迁移，直接返回 True。"""
    src = os.path.join(UPLOAD_DIR, rel_old)
    dst = os.path.join(UPLOAD_DIR, rel_new)
    if os.path.isfile(dst):
        _remove_media(rel_old)
        return True
    if not os.path.isfile(src):
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        shutil.move(src, dst)
    except OSError as e:
        log.warning("媒体移动失败 %s: %r", rel_old, e)
        return False
    return True


def _earliest_media_date(folder_abs: str):
    """文件夹内最早媒体修改时间的日期（作为自动建档的默认事件日期）。"""
    best = None
    try:
        for n in os.listdir(folder_abs):
            p = os.path.join(folder_abs, n)
            if os.path.isfile(p) and os.path.splitext(n)[1].lower() in MEDIA_EXTS:
                d = datetime.fromtimestamp(os.path.getmtime(p)).date()
                best = min(best, d) if best else d
    except OSError:
        pass
    return best or date.today()


def _latest_media_date(folder_abs: str):
    """文件夹内最新媒体修改时间的日期（Default「无事件」夹的默认事件日期）。"""
    best = None
    try:
        for n in os.listdir(folder_abs):
            p = os.path.join(folder_abs, n)
            if os.path.isfile(p) and os.path.splitext(n)[1].lower() in MEDIA_EXTS:
                d = datetime.fromtimestamp(os.path.getmtime(p)).date()
                best = max(best, d) if best else d
    except OSError:
        pass
    return best or date.today()


def sync_media(d: Session) -> dict:
    """全量对账：以 uploads/<宝宝>/event|diaper 目录为事实源同步数据库。

    1) 旧布局拍平：<宝宝>/<日期>/{event,diaper}/x → <宝宝>/{event,diaper}/x（幂等）
    2) 旧里程碑 → 事件子文件夹迁移（建 event.json，挂靠媒体移入）
    3) event/ 对账：散放媒体收进 Default（无事件夹）；子文件夹 ↔ milestones 缓存；
       媒体 ↔ photos（event_key 标注归属）
    4) diaper/ 对账：照片引用重挂 / 死链清理；孤儿 .json 清理
    """
    stats = {"flattened": 0, "events_migrated": 0, "json_created": 0, "json_removed": 0,
             "photos_added": 0, "photos_removed": 0, "photos_remapped": 0, "diapers_fixed": 0}
    baby = d.get(Baby, DEFAULT_BABY_ID)
    name_dir = _safe_dir_name(baby.name if baby else "")
    ev_root = os.path.join(UPLOAD_DIR, name_dir, "event")
    di_root = os.path.join(UPLOAD_DIR, name_dir, "diaper")
    os.makedirs(ev_root, exist_ok=True)
    os.makedirs(di_root, exist_ok=True)

    # ---- 1) 旧布局拍平（物理 + DB 指向） ----
    date_kind = re.compile(rf"^{re.escape(name_dir)}/\d{{4}}-\d{{2}}-\d{{2}}/(event|diaper)/(.+)$")
    for root, dirs, names in os.walk(os.path.join(UPLOAD_DIR, name_dir)):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for n in names:
            if os.path.splitext(n)[1].lower() not in MEDIA_EXTS:
                continue
            rel = os.path.relpath(os.path.join(root, n), UPLOAD_DIR).replace("\\", "/")
            m = date_kind.match(rel)
            if not m:
                continue
            new_rel = f"{name_dir}/{m.group(1)}/{m.group(2)}"
            if _move_media(rel, new_rel):
                stats["flattened"] += 1
    for p in d.scalars(select(Photo)).all():
        m = date_kind.match(p.filename or "")
        if m:
            p.filename = f"{name_dir}/{m.group(1)}/{m.group(2)}"
    for x in d.scalars(select(Diaper)).all():
        m = date_kind.match(x.photo_filename or "")
        if m:
            x.photo_filename = f"{name_dir}/{m.group(1)}/{m.group(2)}"
    # 清掉拍平后残留的空日期目录
    base_root = os.path.join(UPLOAD_DIR, name_dir)
    for dirpath, _dn, _fn in os.walk(base_root, topdown=False):
        rel = os.path.relpath(dirpath, UPLOAD_DIR).replace("\\", "/")
        if rel in (name_dir, f"{name_dir}/event", f"{name_dir}/diaper"):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass

    # ---- 2) 旧里程碑 → 子文件夹 + event.json ----
    for m_obj in d.scalars(select(Milestone).where(Milestone.folder.is_(None))).all():
        title, detail = _split_content(m_obj.content)
        folder = _safe_folder_name(title)
        base = os.path.join(ev_root, folder)
        i = 2
        while os.path.isdir(base) and _read_event_json(base) is not None:
            folder = f"{_safe_folder_name(title)}_{i}"
            base = os.path.join(ev_root, folder)
            i += 1
        os.makedirs(base, exist_ok=True)
        try:
            date_str = m_obj.date.isoformat() if m_obj.date else None
        except Exception:
            date_str = None
        _write_event_json(base, title, detail, date_str)
        stats["json_created"] += 1
        stats["events_migrated"] += 1
        m_obj.folder = folder
        # 旧单图关联的媒体移入文件夹
        ph = d.get(Photo, m_obj.photo_id) if m_obj.photo_id else None
        if ph and ph.filename and os.path.isfile(os.path.join(UPLOAD_DIR, ph.filename)):
            fname = os.path.basename(ph.filename)
            new_rel = f"{name_dir}/event/{folder}/{fname}"
            if _move_media(ph.filename, new_rel):
                ph.filename = new_rel
            ph.event_key = folder
    d.flush()  # autoflush=False：确保 folder 变更落库，避免 3a 重复建档

    # ---- 3) event/ 对账 ----
    # 3-0) event/ 根散放媒体 → 收进 Default（无事件夹）
    default_abs = os.path.join(ev_root, DEFAULT_EVENT_FOLDER)
    for n in os.listdir(ev_root):
        src = os.path.join(ev_root, n)
        if not os.path.isfile(src) or os.path.splitext(n)[1].lower() not in MEDIA_EXTS:
            continue
        rel = os.path.relpath(src, UPLOAD_DIR).replace("\\", "/")
        new_rel = f"{name_dir}/event/{DEFAULT_EVENT_FOLDER}/{n}"
        if _move_media(rel, new_rel):
            stats["photos_remapped"] += 1

    # 3a) 磁盘 → 里程碑缓存
    folders_disk = {}
    for n in os.listdir(ev_root):
        sub = os.path.join(ev_root, n)
        if os.path.isdir(sub) and not n.startswith("."):
            folders_disk[n] = sub
    for folder, sub_abs in folders_disk.items():
        has_media = any(
            os.path.splitext(n)[1].lower() in MEDIA_EXTS
            for n in os.listdir(sub_abs)
            if os.path.isfile(os.path.join(sub_abs, n))
        )
        if folder == DEFAULT_EVENT_FOLDER and not has_media:
            continue  # 空 Default 夹不建档、不展示
        meta = _read_event_json(sub_abs)
        if meta is None:
            dt = (_latest_media_date if folder == DEFAULT_EVENT_FOLDER else _earliest_media_date)(sub_abs)
            _write_event_json(sub_abs, folder, "", dt.isoformat())
            stats["json_created"] += 1
            meta = {"title": folder, "detail": "", "date": dt.isoformat()}
        title = str(meta.get("title") or folder)
        detail = str(meta.get("detail") or "")
        if folder == DEFAULT_EVENT_FOLDER:
            # Default「无事件」夹的日期始终跟踪最新媒体，并回填 event.json 保持同步。
            # 否则新增照片后 event.json 里的日期还是首次建档时的旧值（用户已踩到该 bug）。
            ev_date = _latest_media_date(sub_abs)
            if meta.get("date") != ev_date.isoformat():
                _write_event_json(sub_abs, title, detail, ev_date.isoformat())
        else:
            try:
                ev_date = date.fromisoformat(str(meta.get("date"))) if meta.get("date") else _earliest_media_date(sub_abs)
            except ValueError:
                ev_date = _earliest_media_date(sub_abs)
        content = title + (f"\n{detail}" if detail else "")
        m_obj = d.scalars(select(Milestone).where(Milestone.folder == folder)).first()
        if m_obj is None:
            m_obj = Milestone(baby_id=DEFAULT_BABY_ID, date=ev_date, content=content, folder=folder)
            d.add(m_obj)
        else:
            m_obj.date, m_obj.content = ev_date, content

    # 3b) 库里有、磁盘没了的文件夹 → 删缓存行（照片自动转无事件）
    for m_obj in d.scalars(select(Milestone).where(Milestone.folder.isnot(None))).all():
        if m_obj.folder not in folders_disk:
            for p in d.scalars(select(Photo).where(Photo.event_key == m_obj.folder)).all():
                p.event_key = None
            m_obj.folder = None
            d.delete(m_obj)

    # 3c) 磁盘媒体索引（event/ 下全部媒体：rel → event_key，None=event/ 根散放）
    disk_media = {}
    ev_prefix = f"{name_dir}/event/"
    for root, dirs, names in os.walk(ev_root):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for n in names:
            if os.path.splitext(n)[1].lower() not in MEDIA_EXTS:
                continue
            rel = os.path.relpath(os.path.join(root, n), UPLOAD_DIR).replace("\\", "/")
            rest = rel[len(ev_prefix):]
            disk_media[rel] = rest.split("/")[0] if "/" in rest else None

    # 3d) photos ↔ 磁盘对账（唯一键 = 完整相对路径 event/<子文件夹>/<文件名>，文件系统天然唯一）
    used = set()
    for p in d.scalars(select(Photo)).all():
        f = p.filename or ""
        if f in disk_media:
            if f in used:
                # 同一完整路径已有一条 Photo（历史遗留重复，如曾出现的 id 404/408）：
                # 保留首条、删除后续重复，强制唯一键。
                d.delete(p)
                stats["photos_removed"] += 1
                continue
            used.add(f)
            want = disk_media[f]
            if p.event_key != want:
                p.event_key = want
            continue
        # 存的完整路径在磁盘上已不存在 → 视为死链，直接删除该记录。
        # 不再按 basename 猜测续挂：否则会错挂到别的事件夹里同名但内容不同的照片。
        d.delete(p)
        stats["photos_removed"] += 1
    for rel, key in disk_media.items():
        if rel in used:
            continue
        # 幂等守卫：used 只覆盖本会话内已处理的路径，多实例/并发 sync 时另一会话可能已写入同一路径，
        # 直接收编会产出多条指向同一文件的 Photo（曾出现 id 404/408 重复）。落库前回查一次再决定。
        if d.scalar(select(func.count()).select_from(Photo).where(Photo.filename == rel)):
            used.add(rel)
            continue
        mt = datetime.fromtimestamp(os.path.getmtime(os.path.join(UPLOAD_DIR, rel)))
        d.add(Photo(baby_id=DEFAULT_BABY_ID, filename=rel, caption="", event_key=key, uploaded_at=mt))
        used.add(rel)
        stats["photos_added"] += 1

    # 4a) 重复引用检测：同一 filename 被多条 Photo 指向时仅上报，不自动删（避免误删用户数据）
    try:
        for fn, n in d.execute(select(Photo.filename, func.count(Photo.id)).group_by(Photo.filename)).all():
            if n > 1:
                stats["photos_dup_warn"] = stats.get("photos_dup_warn", 0) + (n - 1)
                log.warning("检测到重复 Photo 引用 x%d：%s（如需清理请手动处理）", n, fn)
    except Exception as e:  # 统计失败不影响主流程
        log.debug("重复引用检测跳过：%s", e)

    # ---- 4) diaper/ 对账 + 孤儿 json 清理 ----
    di_media = []
    if os.path.isdir(di_root):
        for n in os.listdir(di_root):
            if os.path.splitext(n)[1].lower() in MEDIA_EXTS:
                di_media.append(f"{name_dir}/diaper/{n}")
    di_by_base = {os.path.basename(r).lower(): r for r in di_media}
    for x in d.scalars(select(Diaper)).all():
        f = x.photo_filename or ""
        if not f:
            continue
        if os.path.isfile(os.path.join(UPLOAD_DIR, f)) and "/diaper/" in f:
            continue
        cand = di_by_base.get(os.path.basename(f).lower())
        if cand:
            x.photo_filename = cand
        else:
            x.photo_filename = ""
        stats["diapers_fixed"] += 1
    # 4b) 清理历史遗留的「媒体同名 .json」——新版已停止生成，这里一次性把存量清掉（event.json 保留）
    removed = _purge_media_meta(name_dir)
    if removed:
        stats["json_removed"] += removed
        log.info("已清理历史遗留的媒体同名 json %d 个（新版不再生成）", removed)

    d.commit()
    return stats


# ---------------- 图片派生尺寸（按需生成缓存；img 标签无法带 token，挂 app 根路径） ----------------
# thumb=九宫格小图；mid=全屏查看用（手机原图动辄 5~10MB，直出会白屏等半天）
SCALE_KINDS = {
    # 目录带 _v2 后缀：WebP 格式升级后旧 JPEG 缓存（.thumbs/.mid）自然失效，无需删除即可重建
    "thumb": {"size": (320, 320), "dir": os.path.join(UPLOAD_DIR, ".thumbs_v2"), "quality": 80, "max_age": 86400},
    "mid": {"size": (1280, 1280), "dir": os.path.join(UPLOAD_DIR, ".mid_v2"), "quality": 82, "max_age": 604800},
}
THUMB_SIZE = SCALE_KINDS["thumb"]["size"]
THUMB_DIR = SCALE_KINDS["thumb"]["dir"]


def _serve_scaled(f: str, kind: str, role: str = None):
    """按 kind 生成并返回派生图（WebP，比 JPEG 再小约 30%）；失败 404（前端 onerror 回退原图）。"""
    cfg = SCALE_KINDS[kind]
    rel = (f or "").replace("\\", "/").strip("/")
    parts = [p for p in rel.split("/") if p]
    if not parts or ".." in parts:
        raise HTTPException(404)
    # 保姆(nanny)不可见事件照片：event/ 路径下的派生图一律 403（尿布/健康照片不受影响）
    if role == "nanny" and "event" in parts:
        raise HTTPException(403, detail="当前账号不可见事件照片")
    if os.path.splitext(parts[-1])[1].lower() not in IMAGE_EXTS:
        raise HTTPException(404)
    src = os.path.join(UPLOAD_DIR, *parts)
    if not os.path.isfile(src):
        raise HTTPException(404)
    tp = os.path.join(cfg["dir"], *parts[:-1], os.path.splitext(parts[-1])[0] + ".webp")
    if not os.path.isfile(tp):
        try:
            from PIL import Image
            with Image.open(src) as img:
                img.load()
                if kind == "mid" and max(img.size) <= cfg["size"][0]:
                    # 中等尺寸不必放大：小图直接回源，省一次编码与缓存
                    mt = "image/webp" if os.path.splitext(src)[1].lower() == ".webp" else \
                         ("image/png" if os.path.splitext(src)[1].lower() == ".png" else "image/jpeg")
                    return FileResponse(src, media_type=mt,
                                        headers={"Cache-Control": f"public, max-age={cfg['max_age']}"})
                if img.mode in ("RGBA", "LA", "P"):
                    img = img.convert("RGBA")     # WebP 支持透明，不必压成黑底
                elif img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                img.thumbnail(cfg["size"])
                os.makedirs(os.path.dirname(tp), exist_ok=True)
                img.save(tp, "WEBP", quality=cfg["quality"], method=4)
        except Exception as e:
            log.warning("生成派生图失败(%s) %s: %r", kind, rel, e)
            raise HTTPException(404)   # 生成失败（如 HEIC 无解码器）：前端回退原图
    return FileResponse(tp, media_type="image/webp",
                        headers={"Cache-Control": f"public, max-age={cfg['max_age']}"})


def _role_from(x_token: str | None, tok: str | None) -> str | None:
    """派生图/封面走 <img src>，浏览器无法带自定义请求头，故 token 允许走 URL 查询参数 tok。"""
    return parse_token(x_token or tok)


@app.get("/media-thumb")
def media_thumb(f: str, tok: str = None, x_token: str = Header(None)):
    """九宫格缩略图 320px（WebP）。"""
    return _serve_scaled(f, "thumb", _role_from(x_token, tok))


@app.get("/media-mid")
def media_mid(f: str, tok: str = None, x_token: str = Header(None)):
    """全屏查看用中等图（长边 1280，WebP），避免手机直接拉几 MB 原图。"""
    return _serve_scaled(f, "mid", _role_from(x_token, tok))


@app.get("/media-poster")
def media_poster(f: str, tok: str = None, x_token: str = Header(None)):
    """视频首帧封面（320px JPEG）：九宫格用它代替加载整段视频抽帧，省流量、秒开。"""
    role = _role_from(x_token, tok)
    if role == "nanny":
        raise HTTPException(403, detail="当前账号不可见事件照片")
    rel = (f or "").replace("\\", "/").strip("/")
    parts = [p for p in rel.split("/") if p]
    if not parts or ".." in parts:
        raise HTTPException(404)
    if os.path.splitext(parts[-1])[1].lower() not in VIDEO_EXTS:
        raise HTTPException(404)
    src = os.path.join(UPLOAD_DIR, *parts)
    if not os.path.isfile(src):
        raise HTTPException(404)
    out = os.path.join(POSTER_DIR, os.path.splitext(rel)[0] + ".jpg")
    if not os.path.isfile(out) and not _make_poster(src, rel):
        raise HTTPException(404)       # 没有 ffmpeg 或抽帧失败：前端回退 <video> 抽帧
    return FileResponse(out, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})




@api.get("/media/large", dependencies=[Depends(require_role("admin"))])
def media_large(limit: int = 30, d: Session = Depends(get_db)):
    """大文件 Top 清单：按体积降序列出媒体文件，便于定点清理。

    返回每项：相对路径、大小、类型、所属事件夹、关联照片 id（可在照片墙定位/删除）。
    """
    rows, total, count = [], 0, 0
    for root, dirs, names in os.walk(UPLOAD_DIR):
        dirs[:] = [x for x in dirs if not x.startswith(".")]
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            if ext not in MEDIA_EXTS:
                continue
            p = os.path.join(root, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            rel = os.path.relpath(p, UPLOAD_DIR).replace("\\", "/")
            segs = rel.split("/")
            total += st.st_size
            count += 1
            rows.append({
                "filename": rel,
                "size": st.st_size,
                "kind": "video" if ext in VIDEO_EXTS else "image",
                "folder": segs[2] if len(segs) >= 4 else "",
            })
    rows.sort(key=lambda x: -x["size"])
    rows = rows[:max(1, min(limit, 100))]
    ids = {p.filename: p.id for p in d.scalars(select(Photo)).all()}
    for r in rows:
        r["photo_id"] = ids.get(r["filename"])
    return {"total_size": total, "total_count": count, "items": rows}


@api.post("/media/scan")
def media_scan(d: Session = Depends(get_db)):
    """全量对账：以 uploads/<宝宝>/event|diaper 为事实源同步数据库。
    补缺失 event.json / 收编手动拷入媒体 / 重挂移动文件 / 清死链 / 旧布局迁移。
    uploads 不再实时监视：平时由事件源导入触发即时对账 + 约 120s 周期对账兜底，
    此端点供手动全量兜底（如直接在 uploads 下拷入文件后点设置页「扫描媒体」）。"""
    return sync_media(d)


@api.post("/event-source/scan")
def event_source_scan(d: Session = Depends(get_db)):
    """手动全量重新导入事件源目录（由 .env 的 BABYWEB_EVENT_SOURCE 配置）。

    用途：当某批照片因「写入中/被占用」被自动跳过、而你想立刻拉取时，点一下立即补导入
    （已在后台线程执行，不阻塞请求）。导入后由周期对账同步到数据库。"""
    threading.Thread(target=_import_all_source, daemon=True).start()
    return {"ok": True, "msg": "已触发事件源全量重新导入（后台进行）"}


# ---------------- Excel 导入（追加写入，不覆盖现有数据） ----------------
@api.post("/import/excel", dependencies=[Depends(require_role("admin"))])
async def import_excel(file: UploadFile = File(...), d: Session = Depends(get_db)):
    """导入此前「导出 Excel」生成的文件：按自然键去重后追加写入（忽略 ID 列、不覆盖），
    用于换机迁移或向空库恢复，也可安全地重复导入。照片/视频文件不随 Excel 走，事件照片ID 置空。"""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(await file.read()), data_only=True)
    except Exception:
        raise HTTPException(400, "无法解析该文件，请使用本系统导出的 Excel")

    def pv(v):
        if isinstance(v, str):
            v = v.strip()
            return v if v not in ("", "—", "None") else None
        return v

    def col(r, i):
        """安全取第 i 列并清洗；行不够长时返回 None（openpyxl 行长度随实际数据浮动）。"""
        return pv(r[i]) if len(r) > i else None

    def pdt(v):
        v = pv(v)
        if v is None:
            return None
        if isinstance(v, datetime):
            return v
        if isinstance(v, date):
            return datetime(v.year, v.month, v.day)
        s = str(v).replace("T", " ")
        for fmt_ in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
            try:
                return datetime.strptime(s[:19], fmt_)
            except ValueError:
                pass
        return None

    def pdate(v):
        dt = pdt(v)
        if dt:
            return dt.date()
        v = pv(v)
        if isinstance(v, date):
            return v
        if v:
            try:
                return date.fromisoformat(str(v)[:10])
            except ValueError:
                pass
        return None

    def pnum(v):
        v = pv(v)
        if v is None:
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def pbool(v):
        return v in (True, 1, "1", "是", "true", "True", "TRUE")

    def rows(sheet):
        # 事件表兼容新旧名称（新版导出为「事件」，旧版导出文件仍叫「里程碑」）
        if sheet == "事件" and "事件" not in wb.sheetnames:
            sheet = "里程碑"
        if sheet not in wb.sheetnames:
            return []
        return [r for r in wb[sheet].iter_rows(min_row=2, values_only=True)
                if any(pv(c) is not None for c in r)]

    counts = {}
    skipped = {}
    bid = DEFAULT_BABY_ID
    label_type = {v: k for k, v in FEED_TYPE_LABEL.items()}

    def exist_keys(model, attrs):
        """库中已有记录的自然键集合（用于导入去重）。"""
        return {tuple(getattr(rec, a) for a in attrs)
                for rec in d.scalars(select(model)).all()}

    # 喂养：自然键 = 开始时间
    n = sk = 0
    seen = exist_keys(FeedingSession, ["start_time"])
    for r in rows("喂养"):   # [ID, 开始, 结束, 奶量明细, 总量ml, 备注]
        start = pdt(col(r, 1))
        if not start:
            continue
        if (start,) in seen:
            sk += 1
            continue
        seen.add((start,))
        sess = FeedingSession(baby_id=bid, start_time=start,
                              end_time=pdt(col(r, 2)), note=col(r, 5) or "")
        d.add(sess)
        d.flush()
        desc = col(r, 3) or ""
        for part in desc.split("+"):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"^(.*?)(?:\s*([\d.]+)\s*ml)?$", part)
            label = (m.group(1) or "").strip()
            if label in label_type:
                ft = label_type[label]
            elif "母乳" in label:
                ft = "breast"
            elif "奶粉" in label:
                ft = "formula"
            else:
                ft = "mixed"
            d.add(FeedingLog(session_id=sess.id, feed_type=ft,
                             amount_ml=float(m.group(2)) if m.group(2) else None))
        n += 1
    counts["喂养"] = n
    if sk:
        skipped["喂养"] = sk

    # 睡眠：自然键 = 开始时间
    n = sk = 0
    seen = exist_keys(Sleep, ["start_time"])
    for r in rows("睡眠"):   # [ID, 开始, 结束, 备注]
        start = pdt(col(r, 1))
        if not start:
            continue
        if (start,) in seen:
            sk += 1
            continue
        seen.add((start,))
        d.add(Sleep(baby_id=bid, start_time=start,
                    end_time=pdt(col(r, 2)), note=col(r, 3) or ""))
        n += 1
    counts["睡眠"] = n
    if sk:
        skipped["睡眠"] = sk

    # 尿布：自然键 = (时间, 类型)
    n = sk = 0
    seen = exist_keys(Diaper, ["time", "diaper_type"])
    for r in rows("尿布"):   # [ID, 类型, 便便描述, 照片, 备注, 时间]
        if col(r, 1) is None and col(r, 2) is None:
            continue
        t = pdt(col(r, 5))
        dtype = col(r, 1) or "wet"
        if (t, dtype) in seen:
            sk += 1
            continue
        seen.add((t, dtype))
        d.add(Diaper(baby_id=bid, diaper_type=dtype,
                     stool_desc=col(r, 2) or "", photo_filename=col(r, 3) or "",
                     note=col(r, 4) or "", time=t))
        n += 1
    counts["尿布"] = n
    if sk:
        skipped["尿布"] = sk

    # 体温：自然键 = (时间, 数值)
    n = sk = 0
    seen = exist_keys(Temperature, ["time", "value"])
    for r in rows("体温"):   # [ID, 体温℃, 时间, 备注]
        val = pnum(col(r, 1))
        t = pdt(col(r, 2))
        if val is None or not t:
            continue
        if (t, val) in seen:
            sk += 1
            continue
        seen.add((t, val))
        d.add(Temperature(baby_id=bid, value=val, time=t, note=col(r, 3) or ""))
        n += 1
    counts["体温"] = n
    if sk:
        skipped["体温"] = sk

    # 用药：自然键 = (时间, 药名)
    n = sk = 0
    seen = exist_keys(Medication, ["time", "med_name"])
    for r in rows("用药"):   # [ID, 药名, 剂量, 服药时间, 下次服药, 备注]
        name = col(r, 1)
        t = pdt(col(r, 3))
        if not name or not t:
            continue
        if (t, name) in seen:
            sk += 1
            continue
        seen.add((t, name))
        d.add(Medication(baby_id=bid, med_name=name, dose=col(r, 2) or "",
                         time=t, next_dose_at=pdt(col(r, 4)), note=col(r, 5) or ""))
        n += 1
    counts["用药"] = n
    if sk:
        skipped["用药"] = sk

    # 疫苗：自然键 = (名称, 接种日)
    n = sk = 0
    seen = exist_keys(Vaccine, ["name", "date"])
    for r in rows("疫苗"):   # [ID, 名称, 接种日, 应种日, 已种, 备注]
        name = col(r, 1)
        if not name:
            continue
        vd = pdate(col(r, 2))
        if (name, vd) in seen:
            sk += 1
            continue
        seen.add((name, vd))
        d.add(Vaccine(baby_id=bid, name=name, date=vd,
                      due_date=pdate(col(r, 3)), done=pbool(col(r, 4)),
                      note=col(r, 5) or ""))
        n += 1
    counts["疫苗"] = n
    if sk:
        skipped["疫苗"] = sk

    # 生长：自然键 = (日期, 体重, 身高, 头围)
    n = sk = 0
    seen = exist_keys(Growth, ["record_date", "weight_kg", "height_cm", "head_cm"])
    for r in rows("生长"):   # [ID, 日期, 体重kg, 身高cm, 头围cm, 备注]
        rd = pdate(col(r, 1))
        if not rd:
            continue
        wk, hc, cc = pnum(col(r, 2)), pnum(col(r, 3)), pnum(col(r, 4))
        if (rd, wk, hc, cc) in seen:
            sk += 1
            continue
        seen.add((rd, wk, hc, cc))
        d.add(Growth(baby_id=bid, record_date=rd, weight_kg=wk, height_cm=hc, head_cm=cc,
                     note=col(r, 5) or ""))
        n += 1
    counts["生长"] = n
    if sk:
        skipped["生长"] = sk

    # 事件：自然键 = (日期, 内容)；兼容旧表名「里程碑」
    n = sk = 0
    seen = exist_keys(Milestone, ["date", "content"])
    for r in rows("事件"):   # [ID, 日期, 内容, 照片ID]
        rd = pdate(col(r, 1))
        content = col(r, 2)
        if not rd or not content:
            continue
        if (rd, content) in seen:
            sk += 1
            continue
        seen.add((rd, content))
        d.add(Milestone(baby_id=bid, date=rd, content=content, photo_id=None))
        n += 1
    counts["事件"] = n
    if sk:
        skipped["事件"] = sk

    d.commit()
    return {"ok": True, "counts": counts, "skipped": skipped}


@api.post("/photos", response_model=s.PhotoOut, dependencies=[Depends(require_role("admin"))])
def upload_photo(
    baby_id: int = Form(None),
    caption: str = Form(""),
    folder: str = Form(""),
    file: UploadFile = File(...),
    d: Session = Depends(get_db),
):
    """上传事件媒体（仅管理员）。folder 非空时存入对应事件子文件夹并挂到该事件；否则进 Default（无事件）。"""
    baby = d.get(Baby, baby_id or DEFAULT_BABY_ID)
    folder = _safe_folder_name(folder) if folder else DEFAULT_EVENT_FOLDER
    if folder:
        os.makedirs(os.path.join(UPLOAD_DIR, _safe_dir_name(baby.name if baby else ""), "event", folder), exist_ok=True)
    rel = _save_media(file, baby.name if baby else "", "event", subfolder=folder)
    obj = Photo(baby_id=DEFAULT_BABY_ID, filename=rel, caption=caption, event_key=folder)
    d.add(obj)
    d.commit()
    d.refresh(obj)
    return obj


@api.get("/photos", response_model=list[s.PhotoOut], dependencies=[Depends(require_role("admin", "parent"))])
def list_photos(
    baby_id: int = None,
    limit: int = 0,
    offset: int = 0,
    q: str = None,
    d: Session = Depends(get_db),
    resp: Response = None,
):
    """照片墙。保姆(nanny)不可见事件照片 → 403。支持服务端分页（limit<=0 不分页）与 baby_id / q 过滤；
    q 同时匹配 caption 与 event_key（不区分大小写）；响应头返回 X-Total-Count（已计入 q 过滤）。"""
    qry = select(Photo)
    if baby_id:
        qry = qry.where(Photo.baby_id == baby_id)
    if q:
        ql = "%" + q.lower() + "%"
        qry = qry.where(or_(Photo.caption.ilike(ql), Photo.event_key.ilike(ql)))
    qry = qry.order_by(Photo.uploaded_at.desc())
    total = d.scalar(select(func.count()).select_from(qry.subquery())) or 0
    if resp is not None:
        resp.headers["X-Total-Count"] = str(total)
    if offset and offset > 0:
        qry = qry.offset(offset)
    if limit and limit > 0:
        qry = qry.limit(min(limit, MAX_PAGE_SIZE))
    return d.scalars(qry).all()


@api.put("/photos/{item_id}", response_model=s.PhotoOut, dependencies=[Depends(require_role("admin"))])
def update_photo(item_id: int, body: dict, d: Session = Depends(get_db)):
    """编辑照片/视频备注（仅管理员）。"""
    obj = d.get(Photo, item_id)
    if not obj:
        raise HTTPException(404, "记录不存在")
    if isinstance(body.get("caption"), str):
        obj.caption = body["caption"]
    d.commit()
    d.refresh(obj)
    return obj


@api.delete("/photos/{item_id}", tags=["Photo"], dependencies=[Depends(require_role("admin"))])
def delete_photo(item_id: int, d: Session = Depends(get_db)):
    obj = d.get(Photo, item_id)
    if not obj:
        raise HTTPException(404, "记录不存在")
    # 引用了该照片的里程碑改为无配图
    for m in d.scalars(select(Milestone).where(Milestone.photo_id == item_id)).all():
        m.photo_id = None
    _remove_media(obj.filename)
    d.delete(obj)
    d.commit()
    return {"ok": True}


@api.post("/upload", dependencies=[Depends(require_role("admin", "nanny"))])
def upload_file(file: UploadFile = File(...), d: Session = Depends(get_db)):
    """通用媒体上传（管理员/保姆）：按 宝宝名/diaper 归档，仅返回保存后的相对路径（尿布照片等用，不建数据库记录）。"""
    baby = d.get(Baby, DEFAULT_BABY_ID)
    rel = _save_media(file, baby.name if baby else "", "diaper")
    return {"filename": rel}


# ---------------- 概览汇总 ----------------
@api.get("/summary", response_model=s.SummaryOut)
def summary(baby_id: int = None, d: Session = Depends(get_db)):
    baby_id = baby_id or DEFAULT_BABY_ID
    today = date.today()
    start = datetime(today.year, today.month, today.day)
    end = start + timedelta(days=1)

    feed = d.execute(
        select(
            func.count(FeedingSession.id),
            func.coalesce(
                func.sum(
                    func.cast(
                        func.strftime("%s", FeedingSession.end_time) - func.strftime("%s", FeedingSession.start_time),
                        type_=db.Float,
                    ) / 60.0
                ),
                0,
            ),
        ).where(and_(FeedingSession.baby_id == baby_id, FeedingSession.start_time >= start, FeedingSession.start_time < end))
    ).first()
    feed_ml = d.execute(
        select(func.coalesce(func.sum(FeedingLog.amount_ml), 0))
        .select_from(FeedingLog)
        .join(FeedingSession, FeedingLog.session_id == FeedingSession.id)
        .where(and_(FeedingSession.baby_id == baby_id, FeedingSession.start_time >= start, FeedingSession.start_time < end))
    ).scalar()

    slp = d.execute(
        select(
            func.count(Sleep.id),
            func.coalesce(
                func.sum(
                    func.cast(
                        func.strftime("%s", Sleep.end_time) - func.strftime("%s", Sleep.start_time),
                        type_=db.Float,
                    ) / 60.0
                ),
                0,
            ),
        ).where(and_(Sleep.baby_id == baby_id, Sleep.start_time >= start, Sleep.start_time < end))
    ).first()

    dip = d.execute(
        select(
            func.count(Diaper.id),
            func.coalesce(func.sum(func.cast(Diaper.diaper_type == "poop", db.Integer)), 0),
            func.coalesce(func.sum(func.cast(Diaper.diaper_type == "wet", db.Integer)), 0),
        )
        .where(and_(Diaper.baby_id == baby_id, Diaper.created_at >= start, Diaper.created_at < end))
    ).first()

    # ---------- 概览六项 ----------
    week_start = start - timedelta(days=7)      # 前一周 = 从昨天往前 7 个自然日 [today-7, today)
    week_end = start                            # 上界不含今天
    yday_start = start - timedelta(days=1)      # 昨日 [start-1, start)

    baby_obj = d.get(Baby, baby_id)
    if baby_obj and baby_obj.birthday:
        lived = max(0, (today - baby_obj.birthday).days)   # 截至昨天的出生天数
        denom = max(1, min(7, lived))           # 新生儿不足 7 天按实际天数均摊
    else:
        denom = 7

    # 前一周每日总奶量 → 均值（无记录的天按 0 计，分母固定 7/实际天数）
    daily_ml = d.execute(
        select(
            func.strftime("%Y-%m-%d", FeedingSession.start_time),
            func.coalesce(func.sum(FeedingLog.amount_ml), 0),
        )
        .select_from(FeedingSession)
        .outerjoin(FeedingLog, FeedingLog.session_id == FeedingSession.id)
        .where(and_(FeedingSession.baby_id == baby_id,
                    FeedingSession.start_time >= week_start,
                    FeedingSession.start_time < week_end))
        .group_by(func.strftime("%Y-%m-%d", FeedingSession.start_time))
    ).all()
    week_feed_ml_avg = sum(float(v or 0) for _, v in daily_ml) / denom

    # 前一周每日睡眠时长(分) → 均值
    daily_slp = d.execute(
        select(
            func.strftime("%Y-%m-%d", Sleep.start_time),
            func.coalesce(
                func.sum(
                    func.cast(
                        func.strftime("%s", Sleep.end_time) - func.strftime("%s", Sleep.start_time),
                        type_=db.Float,
                    ) / 60.0
                ), 0,
            ),
        )
        .where(and_(Sleep.baby_id == baby_id,
                    Sleep.start_time >= week_start,
                    Sleep.start_time < week_end))
        .group_by(func.strftime("%Y-%m-%d", Sleep.start_time))
    ).all()
    week_sleep_min_avg = sum(float(v or 0) for _, v in daily_slp) / denom

    # 上一顿喂奶（全库最近一场，不限日期）
    last_feed_time = d.execute(
        select(FeedingSession.start_time)
        .where(FeedingSession.baby_id == baby_id)
        .order_by(FeedingSession.start_time.desc())
        .limit(1)
    ).scalar()

    # 上一觉起止（全库最近一条，进行中 end_time 为空）
    last_sleep = d.execute(
        select(Sleep.start_time, Sleep.end_time)
        .where(Sleep.baby_id == baby_id)
        .order_by(Sleep.start_time.desc())
        .limit(1)
    ).first()

    # 昨日睡眠次数（按入睡时间计）
    y_sleep = d.scalar(
        select(func.count(Sleep.id)).where(and_(
            Sleep.baby_id == baby_id,
            Sleep.start_time >= yday_start,
            Sleep.start_time < start,
        ))
    ) or 0

    # 昨日换尿布次数（按更换时间，空则创建时间）
    dip_ts = func.coalesce(Diaper.time, Diaper.created_at)
    y_diaper = d.scalar(
        select(func.count(Diaper.id)).where(and_(
            Diaper.baby_id == baby_id,
            dip_ts >= yday_start,
            dip_ts < start,
        ))
    ) or 0

    return s.SummaryOut(
        baby_id=baby_id,
        date=today,
        feeding_count=feed[0] or 0,
        feeding_total_ml=float(feed_ml or 0),
        feeding_total_min=int(feed[1] or 0),
        sleep_count=slp[0] or 0,
        sleep_total_min=int(slp[1] or 0),
        diaper_count=dip[0] or 0,
        diaper_poop=int(dip[1] or 0),
        diaper_wet=int(dip[2] or 0),
        week_feed_ml_avg=week_feed_ml_avg,
        week_sleep_min_avg=week_sleep_min_avg,
        last_feed_time=last_feed_time,
        last_sleep_start=last_sleep[0] if last_sleep else None,
        last_sleep_end=last_sleep[1] if last_sleep else None,
        yesterday_sleep_count=int(y_sleep),
        yesterday_diaper_count=int(y_diaper),
    )


def _norm_vax(name: str) -> str:
    """疫苗名称规范化：去空格/括号/「疫苗」字样，便于计划项与用户记录宽松匹配。
    例：「乙肝 疫苗第1针」与「乙肝第1针」匹配；数字保留，第1/第2不会混。"""
    import re
    return re.sub(r"[\s（）()·\-—_疫苗]", "", str(name or ""))


# ---------------- 提醒（疫苗 + 服药） ----------------
@api.get("/reminders")
def reminders(baby_id: int = None, d: Session = Depends(get_db)):
    baby_id = baby_id or DEFAULT_BABY_ID
    baby = d.get(Baby, baby_id)
    today = date.today()
    vaccines = []
    if baby:
        done_recs = d.scalars(select(Vaccine).where(Vaccine.baby_id == baby_id, Vaccine.done.is_(True))).all()
        done_map = {_norm_vax(v.name): v.id for v in done_recs}
        for item in VACCINE_SCHEDULE:
            due = baby.birthday + timedelta(days=int(round(item["month"] * 30.4375)))
            days_left = (due - today).days
            rec_id = done_map.get(_norm_vax(item["name"]))
            if rec_id:
                status = "已完成"
            elif days_left < 0:
                status = "已到/逾期"
            elif days_left <= 30:
                status = "即将到期"
            else:
                status = "未到"
            vaccines.append({
                "name": item["name"], "due_date": due.isoformat(),
                "days_left": days_left, "status": status,
                "record_id": rec_id,
            })
        # 用户自定义、且不在计划表中的待接种项（可就地删除）
        manual = d.scalars(select(Vaccine).where(Vaccine.baby_id == baby_id)).all()
        sched_norms = {_norm_vax(i["name"]) for i in VACCINE_SCHEDULE}
        for v in manual:
            if _norm_vax(v.name) not in sched_norms and not v.done:
                due = v.due_date or v.date
                days_left = (due - today).days if due else None
                vaccines.append({
                    "name": v.name + "（自定义）",
                    "due_date": due.isoformat() if due else None,
                    "days_left": days_left, "status": "自定义待办",
                    "record_id": v.id,
                })
        vaccines.sort(key=lambda x: (x["due_date"] is None, x["due_date"] or ""))

    meds = []
    now = datetime.now()
    for m in d.scalars(select(Medication).where(Medication.next_dose_at.isnot(None)).order_by(Medication.next_dose_at)).all():
        nd = m.next_dose_at
        if nd < now:
            status = "待服(逾期)"
        elif (nd - now).total_seconds() <= 86400:
            status = "24小时内"
        else:
            status = "计划中"
        meds.append({
            "id": m.id, "med_name": m.med_name, "dose": m.dose,
            "next_dose_at": nd.isoformat(), "status": status,
        })

    # 未来日期的「事件」（里程碑）自动转为提醒：date 晚于今天的都进入提醒列表
    events = []
    if baby:
        for m in d.scalars(select(Milestone).where(Milestone.baby_id == baby_id)).all():
            if m.date and m.date > today:
                events.append({
                    "name": (m.content or "").strip().splitlines()[0][:60] if m.content else "事件",
                    "date": m.date.isoformat(),
                    "days_left": (m.date - today).days,
                    "status": "事件提醒",
                })
        events.sort(key=lambda x: x["date"])
    return {"vaccines": vaccines, "medications": meds, "events": events}


# ---------------- 数据导出 ----------------
@api.get("/export/excel", dependencies=[Depends(require_role("admin"))])
def export_excel(d: Session = Depends(get_db)):
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    baby = d.get(Baby, DEFAULT_BABY_ID)

    def sheet(name, headers, rows):
        ws = wb.create_sheet(title=name)
        ws.append(headers)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            ws.append(r)
        return ws

    # 宝宝信息
    ws0 = wb.active
    ws0.title = "宝宝信息"
    ws0.append(["名称", "出生日期", "性别", "备注", "出生天数"])
    if baby:
        ws0.append([baby.name, str(baby.birthday), baby.gender, baby.note, (date.today() - baby.birthday).days])

    def rows_of(model, cols):
        items = d.scalars(select(model).order_by(model.id)).all()
        return [[getattr(x, c) for c in cols] for x in items]

    def feeding_rows():
        out = []
        for x in d.scalars(select(FeedingSession).order_by(FeedingSession.id)).all():
            logs = d.scalars(select(FeedingLog).where(FeedingLog.session_id == x.id).order_by(FeedingLog.id)).all()
            desc = " + ".join(
                FEED_TYPE_LABEL.get(l.feed_type, l.feed_type) + (f" {l.amount_ml}ml" if l.amount_ml is not None else "")
                for l in logs
            ) or "—"
            total = sum(l.amount_ml or 0 for l in logs)
            out.append([x.id, x.start_time, x.end_time, desc, round(total, 1), x.note])
        return out

    sheet("喂养", ["ID", "开始", "结束", "奶量明细", "总量ml", "备注"], feeding_rows())
    sheet("睡眠", ["ID", "开始", "结束", "备注"],
          rows_of(Sleep, ["id", "start_time", "end_time", "note"]))
    sheet("尿布", ["ID", "类型", "尿性质", "便形状", "奶瓣", "便便描述", "照片", "备注", "时间"],
          [[x.id, x.diaper_type, x.urine_nature, x.stool_shape or "", "有" if x.has_milk_curd else "无",
            x.stool_desc, x.photo_filename, x.note, x.created_at] for x in d.scalars(select(Diaper).order_by(Diaper.id)).all()])
    sheet("体温", ["ID", "体温℃", "时间", "备注"],
          rows_of(Temperature, ["id", "value", "time", "note"]))
    sheet("补剂", ["ID", "药剂", "剂量", "时间", "备注"],
          [[x.id, x.name, x.dose, x.time, x.note] for x in d.scalars(select(Supplement).order_by(Supplement.id)).all()])
    sheet("用药", ["ID", "药名", "剂量", "服药时间", "下次服药", "备注"],
          [[x.id, x.med_name, x.dose, x.time, x.next_dose_at, x.note] for x in d.scalars(select(Medication).order_by(Medication.id)).all()])
    sheet("疫苗", ["ID", "名称", "接种日", "应种日", "已种", "备注"],
          rows_of(Vaccine, ["id", "name", "date", "due_date", "done", "note"]))
    sheet("生长", ["ID", "日期", "体重kg", "身高cm", "头围cm", "备注"],
          rows_of(Growth, ["id", "record_date", "weight_kg", "height_cm", "head_cm", "note"]))
    sheet("事件", ["ID", "日期", "内容", "照片ID"],
          rows_of(Milestone, ["id", "date", "content", "photo_id"]))

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=baoji_export.xlsx"},
    )


@api.get("/export/pdf", dependencies=[Depends(require_role("admin"))])
def export_pdf(d: Session = Depends(get_db)):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    CN = "STSong-Light"
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="宝记 数据导出")
    styles = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=styles["Title"], fontName=CN, fontSize=18)
    body = ParagraphStyle("b", parent=styles["Normal"], fontName=CN, fontSize=9)
    elems = []

    baby = d.get(Baby, DEFAULT_BABY_ID)
    elems.append(Paragraph("宝记 · 宝宝成长数据", h))
    if baby:
        elems.append(Paragraph(
            f"姓名：{baby.name}　性别：{baby.gender}　出生：{baby.birthday}　出生第 {(date.today() - baby.birthday).days} 天", body))
    elems.append(Spacer(1, 6))

    def table(title, headers, rows):
        elems.append(Paragraph(title, body))
        data = [[Paragraph(str(c), body) for c in headers]]
        for r in rows:
            data.append([Paragraph("" if v is None else str(v), body) for v in r])
        t = Table(data, repeatRows=1, colWidths=[None] * len(headers))
        t.setStyle(TableStyle([
            ("FONTNAME", (0, 0), (-1, -1), CN),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8f1fb")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        elems.append(t)
        elems.append(Spacer(1, 8))

    def feeding_table_rows():
        out = []
        for x in d.scalars(select(FeedingSession).order_by(FeedingSession.id)).all():
            logs = d.scalars(select(FeedingLog).where(FeedingLog.session_id == x.id).order_by(FeedingLog.id)).all()
            desc = " + ".join(
                FEED_TYPE_LABEL.get(l.feed_type, l.feed_type) + (f" {l.amount_ml}ml" if l.amount_ml is not None else "")
                for l in logs
            ) or "—"
            out.append([x.start_time, x.end_time, desc, sum(l.amount_ml or 0 for l in logs), x.note])
        return out

    table("喂养记录", ["开始", "结束", "奶量明细", "总量ml", "备注"], feeding_table_rows())
    table("睡眠记录", ["开始", "结束", "备注"],
          [[x.start_time, x.end_time, x.note] for x in d.scalars(select(Sleep).order_by(Sleep.id)).all()])
    table("尿布记录", ["类型", "尿性质", "便形状", "奶瓣", "便便描述", "照片", "备注", "时间"],
          [[x.diaper_type, x.urine_nature, x.stool_shape or "", "有" if x.has_milk_curd else "无",
            x.stool_desc, x.photo_filename, x.note, x.created_at] for x in d.scalars(select(Diaper).order_by(Diaper.id)).all()])
    table("体温记录", ["体温℃", "时间", "备注"],
          [[x.value, x.time, x.note] for x in d.scalars(select(Temperature).order_by(Temperature.id)).all()])
    table("补剂记录", ["药剂", "剂量", "时间", "备注"],
          [[x.name, x.dose, x.time, x.note] for x in d.scalars(select(Supplement).order_by(Supplement.id)).all()])
    table("用药记录", ["药名", "剂量", "服药时间", "下次", "备注"],
          [[x.med_name, x.dose, x.time, x.next_dose_at, x.note] for x in d.scalars(select(Medication).order_by(Medication.id)).all()])
    table("疫苗记录", ["名称", "接种日", "应种日", "已种", "备注"],
          [[x.name, x.date, x.due_date, x.done, x.note] for x in d.scalars(select(Vaccine).order_by(Vaccine.id)).all()])
    table("生长记录", ["日期", "体重kg", "身高cm", "头围cm", "备注"],
          [[x.record_date, x.weight_kg, x.height_cm, x.head_cm, x.note] for x in d.scalars(select(Growth).order_by(Growth.id)).all()])
    table("事件记录", ["日期", "内容"],
          [[x.date, x.content] for x in d.scalars(select(Milestone).order_by(Milestone.id)).all()])

    doc.build(elems)
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=baoji_export.pdf"},
    )


# ---------------- 挂载路由 & 静态资源 ----------------
app.include_router(api, prefix="/api")


@app.get("/")
def index():
    """返回外壳 HTML，并把版本号注入到静态资源 URL（?v=）以便发版强刷缓存。"""
    p = os.path.join(BASE_DIR, "static", "index.html")
    with open(p, "r", encoding="utf-8") as fh:
        html = fh.read()
    html = html.replace("__APPVER__", app_version())
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


# ---------------- 宝宝头像：用作标签页图标 / PWA 图标 ----------------
AVATAR_PNG = os.path.join(BASE_DIR, "static", "avatar.png")     # 512 方形（apple-touch-icon、manifest）
AVATAR_ICO = os.path.join(BASE_DIR, "static", "avatar.ico")     # 16/32/48（标签页 favicon）
AVATAR_META = os.path.join(BASE_DIR, "static", "avatar.json")   # {"updated": 时间戳}
DEFAULT_ICO = os.path.join(BASE_DIR, "static", "icon-default.ico")
DEFAULT_PNG = os.path.join(BASE_DIR, "static", "icon-192.png")


def _avatar_updated() -> str:
    """头像版本号（用于缓存破坏 ?v=）。"""
    try:
        with open(AVATAR_META, "r", encoding="utf-8") as f:
            return str(json.load(f).get("updated", ""))
    except (OSError, ValueError):
        return ""


def _has_avatar() -> bool:
    return os.path.isfile(AVATAR_PNG)


@api.get("/avatar")
def get_avatar():
    """头像状态：是否已设置 + 版本号（前端用它拼缓存破坏参数）。"""
    return {"has": _has_avatar(), "version": _avatar_updated()}


@api.post("/avatar", dependencies=[Depends(require_role("admin"))])
async def upload_avatar(file: UploadFile = File(...)):
    """上传宝宝头像：居中裁正方形 → 512 PNG + 多尺寸 ICO，覆盖式（不进数据库、不占媒体库）。"""
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in IMAGE_EXTS:
        raise HTTPException(400, "请选择图片文件（jpg / png / webp 等）")
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "图片过大（>20MB）")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            w, h = im.size
            m = min(w, h)
            im = im.crop(((w - m) // 2, (h - m) // 2, (w - m) // 2 + m, (h - m) // 2 + m))
            im.resize((512, 512), Image.LANCZOS).save(AVATAR_PNG, "PNG")
            im.save(AVATAR_ICO, "ICO", sizes=[(16, 16), (32, 32), (48, 48)])
    except Exception as e:
        log.exception("头像处理失败: %r", e)
        raise HTTPException(400, "图片处理失败，请换一张试试")
    ver = str(int(datetime.now().timestamp()))
    try:
        with open(AVATAR_META, "w", encoding="utf-8") as f:
            json.dump({"updated": ver}, f)
    except OSError:
        pass
    log.info("头像已更新 v%s", ver)
    return {"ok": True, "version": ver, "url": f"/static/avatar.png?v={ver}"}


@api.delete("/avatar", dependencies=[Depends(require_role("admin"))])
def delete_avatar():
    """恢复默认图标。"""
    for p in (AVATAR_PNG, AVATAR_ICO, AVATAR_META):
        try:
            os.remove(p)
        except OSError:
            pass
    return {"ok": True}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """浏览器标签页图标：固定用专用宝宝图标（16/32/48 专为小尺寸绘制）。

    头像（剪纸/照片）细节多，缩到 16px 会糊成一团色块，故 favicon 不再跟随
    头像；头像仍用于 apple-touch-icon（192）与 PWA manifest（512）等大尺寸。
    """
    ico = DEFAULT_ICO
    if not os.path.isfile(ico):
        raise HTTPException(404)
    return FileResponse(ico, media_type="image/x-icon",
                        headers={"Cache-Control": "no-cache"})


@app.get("/apple-touch-icon", include_in_schema=False)
def apple_touch_icon():
    """iOS「添加到主屏」图标：有头像用头像，否则默认。"""
    p = AVATAR_PNG if _has_avatar() else DEFAULT_PNG
    if not os.path.isfile(p):
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-cache"})


@app.get("/static/manifest.json", include_in_schema=False)
def pwa_manifest():
    """动态 PWA 清单：有头像时用头像做图标（静态文件无法表达“有没有头像”）。"""
    ver = _avatar_updated()
    if _has_avatar():
        any_icon = f"/static/avatar.png?v={ver}" if ver else "/static/avatar.png"
    else:
        any_icon = "/static/icon-512.png"
    data = {
        "name": "宝记 · 宝宝成长记录",
        "short_name": "宝记",
        "description": "家庭宝宝成长记录：喂养 / 睡眠 / 尿布 / 生长曲线 / 疫苗 / 事件 / 照片墙",
        "lang": "zh-CN",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#e8f1fb",
        "theme_color": "#4a90d9",
        "icons": [
            {"src": any_icon, "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/apple-touch-icon", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return Response(content=json.dumps(data, ensure_ascii=False),
                    media_type="application/manifest+json",
                    headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    """PWA Service Worker：根作用域（Service-Worker-Allowed 允许提升到 /）。"""
    p = os.path.join(BASE_DIR, "static", "sw.js")
    return FileResponse(p, media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


# ---------------- 静态资源缓存（带 ?v= 版本的 URL 长缓存，避免远程每次重拉 app.js/style.css） ----------------
@app.middleware("http")
async def _static_cache(request: Request, call_next):
    # 兜底：/<img src>、<video src> 直连 uploads 原文件时无法带请求头，token 走查询参数 tok。
    # 派生图（/media-thumb 等）已单独判角色，这里补最后一道：保姆拿不到 event/ 下的原图与原视频。
    if not NO_AUTH and "/event/" in request.url.path and request.url.path.startswith("/static/uploads/"):
        role = _role_from(request.headers.get("x-token") or request.headers.get("x_token"),
                          request.query_params.get("tok"))
        if role == "nanny":
            return JSONResponse(status_code=403, content={"detail": "当前账号不可见事件照片"})
    resp = await call_next(request)
    if request.url.path.startswith("/static/") and "__APPVER__" not in request.url.query:
        resp.headers["Cache-Control"] = "public, max-age=86400, immutable"
    return resp


DATA_DIR = os.path.join(BASE_DIR, "data")
PENDING_FILE = os.path.join(DATA_DIR, "media_pending.json")


def _human(n) -> str:
    """字节数转易读字符串（仅用于日志）。"""
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "0B"
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f}B" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}TB"


def _apply_pending_once() -> int:
    """把 tools/media_optimize.py 因「目标文件被占用」而暂存的转码产物落位。

    云盘同步 / 在线播放 / 杀毒扫描都可能长时间锁住大视频，这时工具会把转码结果
    存成 <name>.mp4.part 并登记到 media_pending.json。这里定期探测目标文件是否
    可写，可写就用原子替换补上——不重跑 ffmpeg，代价极低。
    返回仍待落位的条目数。
    """
    global PENDING_FILE
    if not os.path.isfile(PENDING_FILE):
        return 0
    try:
        pend = json.loads(io.open(PENDING_FILE, encoding="utf-8").read())
    except (OSError, ValueError):
        return 0
    if not pend:
        return 0
    for rel in list(pend.keys()):
        rec = pend[rel]
        src = os.path.join(UPLOAD_DIR, rel)
        tmp = os.path.join(os.path.dirname(src), rec.get("tmp", ""))
        if not os.path.isfile(src):
            pend.pop(rel, None)
            continue
        if not os.path.isfile(tmp):
            pend.pop(rel, None)
            continue
        if not _probe_writable(src):          # 仍被占用：留到下一轮
            continue
        try:
            os.replace(tmp, src)
            pend.pop(rel, None)
            log.info("待落位媒体已补上 %s（%s → %s）", rel,
                     _human(rec.get("old_size", 0)), _human(rec.get("new_size", 0)))
        except OSError as e:
            log.warning("待落位媒体替换失败 %s：%r", rel, e)
    try:
        io.open(PENDING_FILE, "w", encoding="utf-8").write(
            json.dumps(pend, ensure_ascii=False, indent=1))
    except OSError:
        pass
    return len(pend)


def _probe_writable(path: str, timeout: float = 4.0) -> bool:
    """带超时地探测文件能否写打开（被占用时 open 会无限阻塞，不能用普通 try）。"""
    out: list = []

    def _t():
        try:
            with open(path, "r+b"):
                out.append(True)
        except OSError:
            out.append(False)

    th = threading.Thread(target=_t, daemon=True)
    th.start()
    th.join(timeout)
    return bool(out and out[0])


def _start_pending_worker(interval: float = 300.0, idle_cycles: int = 288):
    """每 5 分钟重试一次待落位媒体。

    无条件启动：服务可能先于工具启动，清单这会儿还是空的；
    连续 idle_cycles 轮（默认 24h）都没东西可处理才退出，避免空转线程常驻。
    """
    def loop():
        idle = 0
        while idle < idle_cycles:
            time.sleep(interval)
            try:
                left = _apply_pending_once()
            except Exception as e:
                log.warning("待落位处理异常: %r", e)
                left = 1
            idle = 0 if left > 0 else idle + 1
        log.info("待落位清单长期为空，停止重试")

    th = threading.Thread(target=loop, daemon=True, name="pending-apply")
    th.start()
    log.info("待落位重试线程已启动（每 %.0f 分钟）", interval / 60)


def _install_client_disconnect_filter():
    """过滤 Windows + uvicorn 的已知噪音日志。

    现象：手机切后台 / 换 Wi-Fi / 直接关页面时，客户端先发 RST，
    asyncio 在 `_ProactorBasePipeTransport._call_connection_lost()` 里调
    `sock.shutdown(SHUT_RDWR)` 就抛 `ConnectionResetError: [WinError 10054]`。
    与业务无关（响应已经发不出去，也不会动到数据库），但会刷满日志。
    这里只吞「连接被对端重置/中止」这一类，其它异常仍走默认处理器，不掩盖真问题。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:        # 没有运行中的事件循环（如被当库导入）→ 直接跳过
        return
    default_handler = loop.get_exception_handler() or loop.default_exception_handler

    def _handler(loop_, context):
        exc = context.get("exception")
        msg = str(context.get("message", ""))
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError)):
            return
        if exc is not None and ("10054" in str(exc) or "10053" in str(exc)):
            return
        if "_call_connection_lost" in msg:
            return
        default_handler(context)

    loop.set_exception_handler(_handler)


def _startup():
    global DEFAULT_BABY_ID
    _install_client_disconnect_filter()
    db.init_db()
    ensure_default_baby()
    DEFAULT_BABY_ID = get_single_baby_id()
    try:
        with db.SessionLocal() as d:
            stats = sync_media(d)
        if any(stats.values()):
            log.info("启动媒体同步完成：%s", stats)
    except Exception as e:
        log.exception("启动媒体同步失败: %r", e)
    _cleanup_media_temp()
    _start_video_worker()
    # uploads 不再实时监视：改为周期对账（约 120s）+ 手动 /media/scan 兜底
    _schedule_sync_sweep()
    log.info("uploads 周期对账已启动（间隔 %.0f 秒）；手动兜底见 /api/media/scan", _SYNC_INTERVAL)
    _start_event_source_watcher()
    _apply_pending_once()
    _start_pending_worker()
    # 启动后补一次全量导入（捕获服务停机期间新增的源图片），后台线程不阻塞启动
    threading.Thread(target=_import_all_source, daemon=True).start()


def _shutdown():
    """停掉周期对账与事件源观察者，避免 Ctrl+C 时线程残留。"""
    global _sync_timer, _SYNC_SWEEP_TIMER
    if _sync_timer:
        _sync_timer.cancel()
        _sync_timer = None
    if _SYNC_SWEEP_TIMER is not None:
        try:
            _SYNC_SWEEP_TIMER.cancel()
            _SYNC_SWEEP_TIMER = None
        except Exception:
            pass
    so = _SOURCE_OBSERVER
    if so is not None:
        try:
            so.stop()
            so.join(timeout=3)
            log.info("事件源监视已停止")
        except Exception as e:
            log.warning("停止事件源监视异常: %r", e)
    if _SOURCE_SWEEP_TIMER is not None:
        try:
            _SOURCE_SWEEP_TIMER.cancel()
            _SOURCE_SWEEP_TIMER = None
        except Exception:
            pass
    if _SOURCE_RETRY_TIMER is not None:
        try:
            _SOURCE_RETRY_TIMER.cancel()
            _SOURCE_RETRY_TIMER = None
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app_: FastAPI):
    """替代已弃用的 @app.on_event("startup")，并补上关停清理。"""
    _startup()
    try:
        yield
    finally:
        _shutdown()


app.router.lifespan_context = lifespan


# ---------------- 媒体对账（不再实时监视 uploads，改为周期对账 + 手动 /media/scan） ----------------
# 设计：uploads 的所有数据来源要么是前端网页上传（走 API 直接写库），要么是后台事件源
# watcher 导入（导入后显式调用 _schedule_sync 立刻对账一次）。因此 uploads 本身无需文件
# 事件实时监视。仅保留三层机制：①事件源导入后的去抖即时对账；②约 120s 一次周期全量
# 对账兜底；③手动 /media/scan 端点。
_sync_timer = None          # 事件源导入后的去抖即时对账
_SYNC_SWEEP_TIMER = None    # 周期全量对账兜底
_SYNC_INTERVAL = 120.0      # 周期对账间隔（秒）


def _run_sync_once():
    # 批量处理工具（tools/media_optimize.py）运行期间暂停同步，避免反复全量扫描
    if os.path.isfile(os.path.join(UPLOAD_DIR, ".optimizing")):
        return
    try:
        with db.SessionLocal() as d:
            sync_media(d)
    except Exception as e:
        log.warning("后台媒体同步失败: %r", e)


def _schedule_sync(delay: float = 2.0):
    """事件源 watcher 导入媒体后调用：去抖触发一次即时对账（非实时监视 uploads）。"""
    global _sync_timer
    if _sync_timer:
        _sync_timer.cancel()
    _sync_timer = threading.Timer(delay, _run_sync_once)
    _sync_timer.daemon = True
    _sync_timer.start()


def _sync_sweep_loop():
    global _SYNC_SWEEP_TIMER
    _run_sync_once()
    _schedule_sync_sweep()


def _schedule_sync_sweep(interval: float = _SYNC_INTERVAL):
    """启动周期全量对账（默认约 120s 一次），作为兜底捕获漏网改动。"""
    global _SYNC_SWEEP_TIMER
    if _SYNC_SWEEP_TIMER:
        _SYNC_SWEEP_TIMER.cancel()
    _SYNC_SWEEP_TIMER = threading.Timer(interval, _sync_sweep_loop)
    _SYNC_SWEEP_TIMER.daemon = True
    _SYNC_SWEEP_TIMER.start()


# ---------------- 事件源目录监视：外部图片 → 压缩导入 uploads/宝宝名/event ----------------
_SOURCE_OBSERVER = None
_SOURCE_SWEEP_TIMER = None
_SOURCE_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".heif")
_SOURCE_VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".avi", ".3gp")
_SOURCE_MEDIA_EXT = _SOURCE_IMG_EXT + _SOURCE_VIDEO_EXT
_SOURCE_IGNORE_EXT = (".tmp", ".part", ".crdownload", ".json", ".ini", ".db", ".log", ".txt")

# 因「写入中 / 被占用」而暂跳过的源文件进入重试队列，由短周期定时器再次尝试，避免永久丢失。
# （根因：新建子目录里的文件事件 Windows 上常被 watchdog 丢，2 秒延迟补扫又常撞上文件未完成写入；
#   原逻辑跳过即永久跳过，只等 5 分钟周期扫。改为 60 秒重试，最多 ~40 分钟仍失败才放弃。）
_SOURCE_RETRY = []            # [(src_abs, sub_name), ...] 待重试
_SOURCE_RETRY_SEEN = {}       # src_abs -> 已重试次数（用于上限判定）
_SOURCE_RETRY_TIMER = None
_SOURCE_RETRY_INTERVAL = 60.0
_SOURCE_RETRY_MAX = 40

# 同一源文件串行化：watchdog/on_created、2 秒延迟补扫、重试队列可能并发触发同一 src_abs，
# 而旧的去重守卫只查「未加后缀的原名」，碰撞改名循环却可能给 _N 后缀 —— TOCTOU 竞态把同一源文件
# 写成 base / base_1 / base_2 多份字节级副本（曾出现同一视频三份 sha256 完全相同）。
# 用 in-flight 集合保证同一 src_abs 同时只跑一个导入，从根上消除该竞态。
_SOURCE_IMPORTING = set()        # 正在导入的 src_abs
_SOURCE_IMPORTING_LOCK = threading.Lock()




def _baby_name_dir() -> str:
    """返回当前唯一宝宝的 uploads 子目录名（按数据库中宝宝姓名生成）。"""
    try:
        with db.SessionLocal() as d:
            baby = d.execute(select(Baby).where(Baby.id == DEFAULT_BABY_ID)).scalars().first()
            if baby and baby.name:
                return _safe_dir_name(baby.name)
    except Exception as e:
        log.warning("读取宝宝名失败: %r", e)
    return _safe_dir_name("")


def _target_event_subdir(sub_name: str) -> str:
    safe = _safe_folder_name(sub_name) or DEFAULT_EVENT_FOLDER
    return os.path.join(UPLOAD_DIR, _baby_name_dir(), "event", safe)


def _ensure_target_subfolder(sub_name: str):
    """在 uploads 下为源子文件夹建对应目录，并补一个 default event.json（之后用户自行编辑）。"""
    sub_dir = _target_event_subdir(sub_name)
    os.makedirs(sub_dir, exist_ok=True)
    if not os.path.isfile(os.path.join(sub_dir, EVENT_JSON)):
        _write_event_json(sub_dir, _safe_folder_name(sub_name) or DEFAULT_EVENT_FOLDER,
                          "", date.today().isoformat())


def _import_source_media(src_abs: str, sub_name: str) -> bool:
    """把源图片/视频压缩导入到目标事件子文件夹；成功返回 True。

    图片：复用上传压缩（长边 2000 / q85 / 保留 EXIF+ICC）。
    视频：先拷贝，再入队后台转码（720p + faststart + 抽封面），与前端上传同一条管线。

    去重：同一 src_abs 用 in-flight 集合串行化（watchdog/on_created、2 秒延迟补扫、重试队列可能并发触发），
    落盘前对「最终 dest（可能带 _N 后缀）」复查一次，已存在即视为已导入——避免旧逻辑只查原名导致的
    TOCTOU 竞态把同一源文件写成 base / base_1 / base_2 多份字节级副本。
    """
    # 串行化同一源文件的并发导入：已在别的线程导入中则交给它处理，直接跳过。
    with _SOURCE_IMPORTING_LOCK:
        if src_abs in _SOURCE_IMPORTING:
            return False
        _SOURCE_IMPORTING.add(src_abs)
    try:
        sub_dir = _target_event_subdir(sub_name)
        os.makedirs(sub_dir, exist_ok=True)
        if not os.path.isfile(os.path.join(sub_dir, EVENT_JSON)):
            _ensure_target_subfolder(sub_name)
        base = os.path.basename(src_abs)
        stem, ext = os.path.splitext(base)
        ext_l = ext.lower()
        if ext_l not in _SOURCE_MEDIA_EXT:
            return False
        # 写入稳定前先按原名快速短路（绝大多数重复会在这里被拦下）
        if os.path.isfile(os.path.join(sub_dir, base)):
            return False
        # 等待写入稳定，避免拷贝半截文件（源可能被网盘/同步占用）；不稳定则进重试队列，不永久丢弃
        try:
            s1 = os.path.getsize(src_abs)
            time.sleep(0.3)
            s2 = os.path.getsize(src_abs)
            if s1 != s2:
                _source_retry_add(src_abs, sub_name)
                return False
        except OSError:
            _source_retry_add(src_abs, sub_name)
            return False
        # 落盘前推导最终 dest（含 _N 后缀）并复查：这段期间另一路导入可能已把同名文件写出来，
        # 必须按「实际要写的路径」判定，而非只查原名——串行锁已保证同一 src_abs 不会并发写。
        dest = os.path.join(sub_dir, base)
        i = 1
        while os.path.isfile(dest):
            dest = os.path.join(sub_dir, f"{stem}_{i}{ext}")
            i += 1
        if os.path.isfile(dest):
            return False
        for attempt in range(4):
            try:
                shutil.copy2(src_abs, dest)
                break
            except (OSError, PermissionError) as e:
                if attempt == 3:
                    log.warning("事件源媒体拷贝失败 %s：%r", src_abs, e)
                    _source_retry_add(src_abs, sub_name)
                    return False
                time.sleep(0.6)
        rel = os.path.relpath(dest, UPLOAD_DIR).replace(os.sep, "/")
        try:
            if ext_l in _SOURCE_VIDEO_EXT:
                _enqueue_video(rel)   # 后台转码 720p + faststart + 抽封面
                log.info("事件源视频已导入（压缩排队中）：%s → %s", src_abs, dest)
            else:
                _compress_image_file(dest)   # 复用上传压缩：长边 2000 / q85 / 保留 EXIF+ICC
                log.info("事件源图片已导入：%s → %s", src_abs, dest)
        except Exception as e:
            log.warning("事件源媒体压缩失败 %s：%r", dest, e)
        return True
    finally:
        with _SOURCE_IMPORTING_LOCK:
            _SOURCE_IMPORTING.discard(src_abs)


def _import_all_source():
    """启动后全量补导入（捕获服务停机期间新增的源图片）；仅作增量，已有同名同体积跳过。"""
    src = EVENT_SOURCE_DIR
    if not src or not os.path.isdir(src):
        return
    try:
        for sub in sorted(os.listdir(src)):
            sub_abs = os.path.join(src, sub)
            if not os.path.isdir(sub_abs) or sub.startswith("."):
                continue
            _ensure_target_subfolder(sub)
            for n in sorted(os.listdir(sub_abs)):
                p = os.path.join(sub_abs, n)
                if os.path.isfile(p) and n.lower().endswith(_SOURCE_MEDIA_EXT):
                    try:
                        if _import_source_media(p, sub):
                            _schedule_sync()
                    except Exception as e:
                        log.warning("事件源初始同步单图失败 %s：%r", p, e)
        log.info("事件源初始同步完成：%s", src)
    except Exception as e:
        log.warning("事件源初始同步异常: %r", e)


def _source_sweep_loop():
    global _SOURCE_SWEEP_TIMER
    try:
        _import_all_source()
    except Exception as e:
        log.warning("事件源周期补扫异常: %r", e)
    _schedule_source_sweep()


def _schedule_source_sweep(interval: float = 300.0):
    global _SOURCE_SWEEP_TIMER
    if _SOURCE_SWEEP_TIMER:
        _SOURCE_SWEEP_TIMER.cancel()
    _SOURCE_SWEEP_TIMER = threading.Timer(interval, _source_sweep_loop)
    _SOURCE_SWEEP_TIMER.daemon = True
    _SOURCE_SWEEP_TIMER.start()


def _source_retry_add(src_abs: str, sub_name: str):
    """把因写入中/被占用而暂跳过的源文件加入重试队列（同一文件去重，并记录已重试次数）。"""
    if src_abs in _SOURCE_RETRY_SEEN and _SOURCE_RETRY_SEEN[src_abs] >= _SOURCE_RETRY_MAX:
        return   # 已达上限，放弃
    if any(s == src_abs for s, _ in _SOURCE_RETRY):
        return   # 本轮已在队列，避免重复
    _SOURCE_RETRY_SEEN[src_abs] = _SOURCE_RETRY_SEEN.get(src_abs, 0) + 1
    _SOURCE_RETRY.append((src_abs, sub_name))


def _source_retry_loop():
    global _SOURCE_RETRY_TIMER
    pending = _SOURCE_RETRY
    _SOURCE_RETRY[:] = []
    for src_abs, sub_name in pending:
        if _SOURCE_RETRY_SEEN.get(src_abs, 0) > _SOURCE_RETRY_MAX:
            continue
        try:
            if _import_source_media(src_abs, sub_name):
                _schedule_sync()
                _SOURCE_RETRY_SEEN.pop(src_abs, None)   # 成功：清除计数
        except Exception as e:
            log.warning("事件源重试单图失败 %s：%r", src_abs, e)
    _schedule_source_retry()


def _schedule_source_retry(interval: float = _SOURCE_RETRY_INTERVAL):
    global _SOURCE_RETRY_TIMER
    if _SOURCE_RETRY_TIMER:
        _SOURCE_RETRY_TIMER.cancel()
    _SOURCE_RETRY_TIMER = threading.Timer(interval, _source_retry_loop)
    _SOURCE_RETRY_TIMER.daemon = True
    _SOURCE_RETRY_TIMER.start()


def _start_event_source_watcher():
    global _SOURCE_OBSERVER
    src = EVENT_SOURCE_DIR
    if not src or not os.path.isdir(src):
        log.warning("事件源目录不存在，跳过监视：%s", src)
        return
    try:
        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler
    except ImportError:
        log.warning("未安装 watchdog，事件源监视停用")
        return

    class _H(FileSystemEventHandler):
        def on_created(self, event):
            self._handle(str(event.src_path).replace("\\", "/"), event.is_directory)

        def on_moved(self, event):
            # 文件/目录被移入源目录时，dest_path 才是最终位置
            self._handle(str(getattr(event, "dest_path", event.src_path)).replace("\\", "/"),
                         event.is_directory)

        @staticmethod
        def _reimport_sub(sub_name):
            """把源子文件夹里现有图片补导入一遍（幂等；防止新建目录时文件事件被合并丢失）。"""
            sub_abs = os.path.join(src, sub_name)
            if not os.path.isdir(sub_abs):
                return
            for n in os.listdir(sub_abs):
                fp = os.path.join(sub_abs, n)
                if os.path.isfile(fp) and n.lower().endswith(_SOURCE_MEDIA_EXT):
                    if _import_source_media(fp, sub_name):
                        _schedule_sync()

        def _reimport_sub_delayed(self, sub_name, delay: float = 2.0):
            """延迟一小段时间再补导入：错开「先建目录、紧跟着写文件」的竞态，
            此时 Windows 对新子目录的递归监视可能尚未就绪、文件事件会丢。"""
            t = threading.Timer(delay, lambda: self._reimport_sub(sub_name))
            t.daemon = True
            t.start()

        def _handle(self, p, is_dir):
            if not p:
                return
            # 大小写不敏感比较前缀（Windows 事件路径的盘符大小写可能与配置不一致）
            rel = p[len(src):].lstrip("/") if p.lower().startswith(src.lower()) else p
            parts = rel.split("/")
            # 源根下的子文件夹本身（len==1）：建脚手架 + 延迟补导入其中已有文件
            if len(parts) == 1 and parts[0]:
                if is_dir:
                    _ensure_target_subfolder(parts[0])
                    self._reimport_sub_delayed(parts[0])
                    _schedule_sync()
                return
            if len(parts) < 2:
                return
            sub_name, name = parts[0], parts[-1]
            if sub_name.startswith(".") or name.startswith("."):
                return
            if name.lower().endswith(_SOURCE_IGNORE_EXT):
                return          # 忽略临时文件与 event.json（占位 json 由本程序写，不从源同步）
            if is_dir:
                _ensure_target_subfolder(sub_name)
                self._reimport_sub_delayed(sub_name)
                _schedule_sync()
                return
            if name.lower().endswith(_SOURCE_MEDIA_EXT):
                if _import_source_media(p, sub_name):
                    _schedule_sync()
                self._reimport_sub_delayed(sub_name)   # 兜底：合并新建子目录竞态漏掉的同夹文件

    obs = Observer()
    obs.schedule(_H(), src, recursive=True)
    obs.daemon = True
    obs.start()
    _SOURCE_OBSERVER = obs
    # 兜底：每 5 分钟全量补扫一次，捕获因新建子目录竞态而漏掉的文件事件
    _schedule_source_sweep()
    # 启动「写入中/被占用」文件的短周期重试（60s 一次，最多 ~40 分钟）
    _schedule_source_retry()
    log.info("事件源监视已启动：%s", src)


def _is_port_occupied(host: str, port: int) -> bool:
    """单实例保护：探测本机 port 是否已被监听（任一回环地址可连通即视为占用）。

    host 可能形如 '::'（IPv6 双栈）/ '127.0.0.1' / '0.0.0.0'。
    """
    for probe in ("127.0.0.1", "::1", "0.0.0.0"):
        try:
            with socket.create_connection((probe, port), timeout=1.5):
                return True
        except OSError:
            continue
    return False


if __name__ == "__main__":
    import argparse
    import sys
    import uvicorn

    parser = argparse.ArgumentParser(description="宝记 局域网宝宝数据收集")
    parser.add_argument("--host", default=os.environ.get("BABYWEB_HOST", "::"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("BASEMAN_PORT") or os.environ.get("BABYWEB_PORT", "8000")),
                        help="端口；设为 0 由系统自动分配空闲端口（baseMan 托管时读 BASEMAN_PORT）")
    parser.add_argument("--no-auth", action="store_true", help="关闭访问口令验证（仅限可信局域网）")
    args = parser.parse_args()

    NO_AUTH = args.no_auth or NO_AUTH
    if args.port == 0:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("0.0.0.0", 0))
        port = sock.getsockname()[1]
        sock.close()
    else:
        port = args.port

    if NO_AUTH:
        log.warning("【宝记】已关闭访问验证，请确保仅在可信局域网内使用")
    # B) 单实例保护：--port 0 由系统分配空闲端口，跳过检查；指定端口若已占用说明
    # 已有实例在跑（手滑双开 / 上次未停干净），直接退出，避免两个实例并发导入外部源
    # 造成 10-07 那种「同一文件被拷 2/3/5 份」的重复。
    if port != 0 and _is_port_occupied(args.host, port):
        log.error(
            "【宝记】端口 %s 已被另一个宝记实例占用，拒绝重复启动。"
            "请先停止已有实例，或改用 --port 0 自动分配空闲端口。",
            port,
        )
        sys.exit(1)
    log.info("【宝记】已启动：http://%s:%s  （本机请用 http://localhost:%s）", args.host, port, port)
    # log_config=None：沿用模块顶部 dictConfig（文件轮转），不让 uvicorn 覆盖成纯控制台
    uvicorn.run(app, host=args.host, port=port, log_config=None)
