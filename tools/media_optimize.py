"""宝记媒体优化工具：原图归档 → 图片压缩 → 视频转码 → 抽取封面 → 清理派生缓存。

设计原则：**先归档，后压缩**。原图逐文件复制到归档目录并校验（大小 + 可选 SHA1），
只有该文件确认已归档，才允许就地压缩/转码，因此全过程可逆。

典型用法（先 --plan 看规模，确认后再执行）：

    .venv\\Scripts\\python.exe tools/media_optimize.py --plan
    .venv\\Scripts\\python.exe tools/media_optimize.py --archive          # 归档原图
    .venv\\Scripts\\python.exe tools/media_optimize.py --optimize         # 压缩 + 转码（须先归档）
    .venv\\Scripts\\python.exe tools/media_optimize.py --all              # 一条龙（归档后自动接着优化）

常用选项：
    --dest <目录>        归档根目录，默认 D:/Pictures/baby-archive（请改成你自己的目录）
    --only image|video  只处理一类
    --limit N            只处理前 N 个（调试用）
    --no-verify          归档后跳过 SHA1 校验（只比大小，快很多）
    --allow-unarchived   允许压缩尚未归档的文件（危险，不推荐）
    --dry-run            只打印将做什么，不落盘

说明：
- 图片：长边 > 2000px 或体积 > 1.5MB 才重编码（JPEG q85 / PNG 无损重压），
  且仅当新文件明显更小（< 原 95%）才替换；EXIF（含拍摄时间/方向）与 ICC 一并保留。
- 视频：目标 720p（长边 1280×720 上限）H.264 CRF23 + AAC 128k + `+faststart`（moov 前置，边下边播）；
  已经达标的小视频只做 remux，不重编码；转码后若没变小则保留原文件。
- 封面：每个视频抽首帧 320px 存 uploads/.posters/，九宫格不再靠浏览器抽帧。
- 处理期间会在 uploads 下放 `.optimizing` 标记，服务端周期对账（约 120s）见到就跳过本轮，避免疯狂全量扫描。
- 断点续跑：归档按「目标已存在且大小一致」跳过；压缩按「已小于阈值」跳过。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
UPLOAD_DIR = ROOT / "static" / "uploads"
POSTER_DIR = UPLOAD_DIR / ".posters"
MANIFEST = ROOT / "data" / "media_archive_manifest.json"
OPTIMIZING_FLAG = UPLOAD_DIR / ".optimizing"
DEFAULT_DEST = Path("D:/Pictures/baby-archive")

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".3gp"}

IMG_MAX_EDGE = 2000
IMG_MIN_BYTES = 1_500_000          # 小于 1.5MB 不动
IMG_QUALITY = 85
IMG_KEEP_RATIO = 0.95              # 新文件 ≥ 原文件 95% 就放弃替换
VID_MAX_EDGE = 720                 # 竖屏短边/横屏高 720，长边上限 1280
VID_MAX_LONG_EDGE = 1280
VID_CRF = 23
VID_PRESET = "veryfast"
VID_AUDIO_KBPS = 128
VID_REMUX_ONLY_MB = 40             # 小于 40MB 且分辨率已达标 → 只 remux
VID_MAX_BITRATE_MBPS = 6           # 720p 下码率超过此值才重编码（幂等：不对已转好的视频二次损伤画质）
VID_KEEP_RATIO = 0.98

LOG_LINES: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    LOG_LINES.append(msg)


def human(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}GB"


# ---------------- ffmpeg 定位 ----------------
def find_ffmpeg() -> str:
    env = os.environ.get("FFMPEG")
    if env and Path(env).is_file():
        return env
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # pip 安装的静态构建（无需管理员权限）
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as e:  # pragma: no cover
        raise SystemExit(f"未找到 ffmpeg（可 pip install imageio-ffmpeg，或设置 FFMPEG 环境变量）：{e!r}")


def sha1_of(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def probe_video(ff: str, path: Path):
    """用 ffmpeg -i 解析宽/高/时长（无 ffprobe 也能用）。"""
    r = subprocess.run([ff, "-hide_banner", "-i", str(path)],
                       capture_output=True, text=True, errors="replace")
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


def ff_run(ff: str, args: list[str], timeout: int = 7200) -> subprocess.CompletedProcess:
    return subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args],
                          capture_output=True, text=True, errors="replace", timeout=timeout)


# ---------------- 文件收集 ----------------
def collect(only: str = None):
    items = []
    for root, dirs, names in os.walk(UPLOAD_DIR):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            kind = "image" if ext in IMAGE_EXTS else ("video" if ext in VIDEO_EXTS else None)
            if not kind or (only and kind != only):
                continue
            p = Path(root) / n
            try:
                st = p.stat()
            except OSError:
                continue
            items.append({
                "rel": p.relative_to(UPLOAD_DIR).as_posix(),
                "path": p, "size": st.st_size, "kind": kind, "ext": ext,
            })
    items.sort(key=lambda x: -x["size"])
    return items


def load_manifest() -> dict:
    if MANIFEST.is_file():
        try:
            return json.loads(MANIFEST.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def save_manifest(m: dict) -> None:
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------- 待落位清单（目标文件被占用时暂存转码产物） ----------------
PENDING = ROOT / "data" / "media_pending.json"


def load_pending() -> dict:
    if PENDING.is_file():
        try:
            return json.loads(PENDING.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def save_pending(p: dict) -> None:
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    PENDING.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")


def add_pending(src: Path, tmp: Path, old_size: int, new_size: int, note: str) -> None:
    p = load_pending()
    p[src.relative_to(UPLOAD_DIR).as_posix()] = {
        "tmp": tmp.name,
        "old_size": old_size,
        "new_size": new_size,
        "note": note,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_pending(p)


def _writable(path: Path, timeout: float = 5.0) -> bool:
    """探测目标文件是否可写（带超时，避免被占用时无限阻塞）。"""
    out: list = []

    def _t():
        try:
            with open(path, "r+b"):
                out.append(True)
        except Exception:
            out.append(False)

    th = threading.Thread(target=_t, daemon=True)
    th.start()
    th.join(timeout)
    return bool(out and out[0])


def cmd_finalize(wait_minutes: float = 0) -> bool:
    """把待落位的转码产物补上（等目标文件解锁）。wait_minutes>0 时轮询等待。"""
    pend = load_pending()
    if not pend:
        log("待落位清单为空，无需处理")
        return True
    deadline = time.time() + wait_minutes * 60
    ok = True
    for rel, rec in list(pend.items()):
        src = UPLOAD_DIR / rel
        tmp = src.parent / rec["tmp"]
        if not src.is_file():
            pend.pop(rel, None)
            tmp.unlink(missing_ok=True)
            log(f"  - {rel} 源文件已不存在，丢弃产物")
            continue
        if not tmp.is_file():
            pend.pop(rel, None)
            log(f"  - {rel} 转码产物缺失，需重新转码")
            ok = False
            continue
        while True:
            if _writable(src):
                break
            if time.time() >= deadline:
                log(f"  - {rel} 仍被占用（{time.strftime('%H:%M:%S')}），下次再跑 --finalize 即可")
                ok = False
                break
            time.sleep(15)
        else:
            continue
        if _writable(src):
            if _replace_try(tmp, src):
                pend.pop(rel, None)
                log(f"  ✓ {rel}  {human(rec['old_size'])} → {human(rec['new_size'])}  已落位")
            else:
                log(f"  ✗ {rel} 落位失败")
                ok = False
    save_pending(pend)
    return ok


# ---------------- 阶段一：归档 ----------------
def cmd_archive(items, dest: Path, verify: bool = True, dry: bool = False):
    man = load_manifest()
    log(f"\n=== 归档原图 → {dest} ===")
    done = skip = fail = 0
    saved = 0
    t0 = time.time()
    for it in items:
        rel, src, size = it["rel"], it["path"], it["size"]
        dst = dest / rel
        rec = man.get(rel)
        if rec and dst.is_file() and rec.get("size") == size and dst.stat().st_size == size:
            skip += 1
            continue
        if dry:
            log(f"  [dry] 将归档 {rel}  ({human(size)})")
            saved += size
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            ok = dst.stat().st_size == size
            if ok and verify:
                ok = sha1_of(dst) == sha1_of(src)
            if not ok:
                raise IOError("复制后校验不一致")
            man[rel] = {
                "size": size,
                "sha1": sha1_of(src) if verify else None,
                "archived_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "dest": str(dst),
            }
            done += 1
            saved += size
            log(f"  ✓ {rel}  {human(size)}")
        except Exception as e:
            fail += 1
            log(f"  ✗ {rel}  归档失败：{e!r}")
    if not dry:
        save_manifest(man)
    log(f"归档完成：新增 {done}，跳过 {skip}，失败 {fail}，"
        f"共 {human(saved)}，用时 {time.time() - t0:.0f}s")
    return fail == 0


# ---------------- 阶段二：压缩 / 转码 ----------------
def _replace_try(tmp, dst, tries: int = 6, delay: float = 0.4, timeout: float = 8.0) -> bool:
    """把 tmp 落位到 dst：优先原子替换，失败则降级为原地覆写。

    Windows 上常遇到两种占用：
    1) 刚写出的文件被杀毒实时扫描短暂锁住 —— 重试几次即可；
    2) 目标文件正被别的进程流式读取（如手机正在线播放该视频）—— os.replace 会一直阻塞，
       这时退而求其次：直接 r+b 覆写内容（原图已在归档目录备份，风险可控）。
    """
    def _attempt():
        try:
            os.replace(tmp, dst)
            out.append(True)
        except PermissionError:
            out.append(False)
        except OSError:
            out.append(None)          # 其它 OS 错误（目标不存在等），不再重试

    for i in range(tries):
        out = []
        th = threading.Thread(target=_attempt, daemon=True)
        th.start()
        th.join(timeout=timeout)
        if out:
            if out[0] is True:
                return True
            if out[0] is None:
                return False
            time.sleep(delay * (i + 1))
            continue
        break                          # replace 卡住（目标被持续流式读取）→ 走降级
    # 降级：原地覆写
    try:
        data = tmp.read_bytes()
        with open(dst, "r+b") as g:
            g.seek(0)
            g.write(data)
            g.truncate()
        os.remove(tmp)
        return True
    except Exception as e:
        log(f"    覆写失败 {dst.name}：{e!r}")
        return False


def optimize_image(it: dict, dry: bool) -> tuple[int, int, str]:
    """返回 (原大小, 新大小, 结果说明)。新大小 == 原大小 表示未改动。"""
    src: Path = it["path"]
    size = it["size"]
    # 先算出结果并生成临时文件；替换必须在 Image.open 的 with 块之外做——
    # 否则源文件句柄还没释放，Windows 上 os.replace 必抛 PermissionError（MPO 等多帧图尤其明显）
    try:
        from PIL import Image
    except ImportError:
        return size, size, "Pillow 缺失"
    tmp = None
    try:
        with Image.open(src) as img:
            w0, h0 = img.size
            if max(w0, h0) <= IMG_MAX_EDGE and size < IMG_MIN_BYTES:
                return size, size, "skip(已达标)"
            img.load()
            exif = img.getexif()
            icc = img.info.get("icc_profile")
            out = img
            if max(img.size) > IMG_MAX_EDGE:
                out = img.copy()
                out.thumbnail((IMG_MAX_EDGE, IMG_MAX_EDGE), Image.LANCZOS)
            if out.mode not in ("RGB", "L"):
                out = out.convert("RGB" if out.mode in ("RGBA", "P", "LA") else out.mode)
            tmp = src.with_suffix(src.suffix + ".tmp")
            kw = {"optimize": True}
            if out.format == "JPEG" or src.suffix.lower() in (".jpg", ".jpeg"):
                kw.update({"quality": IMG_QUALITY, "progressive": True})
                if exif:
                    kw["exif"] = exif.tobytes()
                if icc:
                    kw["icc_profile"] = icc
                out.save(tmp, "JPEG", **kw)
            elif src.suffix.lower() == ".png":
                out.save(tmp, "PNG", optimize=True)
            else:
                out.save(tmp, **kw)
            new_size = tmp.stat().st_size
            ow, oh = out.size
        # ---- 句柄已释放，此时才能安全替换 ----
        if new_size >= size * IMG_KEEP_RATIO:
            tmp.unlink(missing_ok=True)
            return size, size, "skip(压缩无收益)"
        if dry:
            tmp.unlink(missing_ok=True)
            return size, new_size, f"dry({w0}x{h0}→{human(new_size)})"
        if not _replace_try(tmp, src):
            tmp.unlink(missing_ok=True)
            return size, size, "失败:文件被占用(稍后重试)"
        return size, new_size, f"{w0}x{h0} → {ow}x{oh}"
    except Exception as e:
        if tmp is not None:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return size, size, f"失败:{e.__class__.__name__}"


def optimize_video(it: dict, ff: str, dry: bool) -> tuple[int, int, str]:
    src: Path = it["path"]
    size = it["size"]
    w, h, dur = probe_video(ff, src)
    dim = f"{w}x{h}" if w else "?"
    # 目标：短边 ≤720 且长边 ≤1280（横屏 1280x720 / 竖屏 720x1280）
    resolution_ok = bool(w and h and min(w, h) <= VID_MAX_EDGE and max(w, h) <= VID_MAX_LONG_EDGE)
    # 720p 下 6Mbps 已足够清晰；码率达标就不重编码（幂等：重复执行不会对已转好的视频二次损伤画质）
    mbps = (size * 8 / 1_000_000 / dur) if dur and dur > 0 else 0.0
    bitrate_ok = mbps <= VID_MAX_BITRATE_MBPS or mbps == 0.0

    # 分辨率与码率都达标：只做 faststart remux（秒级，不重编码）
    if resolution_ok and bitrate_ok:
        if src.suffix.lower() != ".mp4":
            return size, size, f"skip(非 mp4 不 remux {dim})"
        tmp = src.with_suffix(".mp4.part")
        r = ff_run(ff, ["-i", str(src), "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)])
        if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size <= size:
            if dry:
                tmp.unlink(missing_ok=True)
                return size, tmp.stat().st_size, f"dry(remux {dim})"
            new_size = tmp.stat().st_size
            if not _replace_try(tmp, src):
                tmp.unlink(missing_ok=True)
                return size, size, "失败:文件被占用(稍后重试)"
            return size, new_size, f"remux+faststart {dim}"
        tmp.unlink(missing_ok=True)
        return size, size, f"skip(remux 无收益 {dim})"

    # 重编码到 720p
    # 临时文件用 .mp4.part：扩展名 .part 不属于媒体后缀，不会被服务端的媒体同步扫进相册
    tmp = src.with_suffix(".mp4.part")
    vf = (f"scale='min({VID_MAX_LONG_EDGE},iw)':'min({VID_MAX_EDGE},ih)'"
          f":force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2")
    args = ["-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?",
            "-vf", vf,
            "-c:v", "libx264", "-preset", VID_PRESET, "-crf", str(VID_CRF),
            "-profile:v", "main", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", f"{VID_AUDIO_KBPS}k",
            "-movflags", "+faststart", "-map_metadata", "0",
            "-f", "mp4", str(tmp)]          # -f 显式指定：临时后缀 .part 无法推断封装
    if dry:
        return size, 0, f"dry(转码 {dim} → 720p)"
    r = ff_run(ff, args)
    if r.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        return size, size, f"转码失败 {dim}: {(r.stderr or '').strip()[:80]}"
    new_size = tmp.stat().st_size
    if new_size >= size * VID_KEEP_RATIO:
        # 没变小：至少保留一份 faststart 版本，方便边下边播
        remux = src.with_suffix(".mp4.part")
        r2 = ff_run(ff, ["-i", str(src), "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(remux)])
        if r2.returncode == 0 and remux.is_file() and remux.stat().st_size <= size:
            new_size = remux.stat().st_size
            if not _replace_try(remux, src):
                remux.unlink(missing_ok=True)
                return size, size, "失败:文件被占用(稍后重试)"
            return size, new_size, f"转码无收益→仅 faststart {dim}"
        remux.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)
        return size, size, f"转码无收益，保留原文件 {dim}"
    if not _replace_try(tmp, src):
        # 目标被别的进程占用（云盘同步/在线播放/杀毒扫描）。转码很贵，产物留着，
        # 登记到待落位清单，由 `--finalize` 在文件解锁后补上（不重跑 ffmpeg）。
        add_pending(src, tmp, size, new_size, f"{dim} → 720p")
        return size, size, f"已转码待落位(文件被占用) {human(new_size)}"
    return size, new_size, f"{dim} → 720p"


def make_poster(it: dict, ff: str, dry: bool) -> bool:
    rel = Path(it["rel"])
    out = POSTER_DIR / rel.with_suffix(".jpg")
    if out.is_file():
        return True
    if dry:
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    # 注意：临时文件名必须以 .jpg 结尾——ffmpeg 靠扩展名推断封装格式，.jpg.tmp 会被当成未知格式
    tmp = out.with_suffix(".tmp.jpg")
    r = ff_run(ff, ["-ss", "0.2", "-i", str(it["path"]),
                    "-frames:v", "1", "-an",
                    "-vf", "scale=320:-2", "-q:v", "5", str(tmp)], timeout=300)
    if r.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
        os.replace(tmp, out)
        return True
    tmp.unlink(missing_ok=True)
    return False


def cmd_optimize(items, ff: str, dry: bool = False, allow_unarchived: bool = False,
                 make_posters: bool = True, workers: int = 1):
    man = load_manifest()
    log(f"\n=== 就地优化（图片压缩 / 视频转码 / 封面抽取）"
        f"{'[DRY-RUN]' if dry else ''} 并发 {workers} ===")
    before = after = 0
    changed = skipped = failed = 0
    posters = 0
    dirty = False
    t0 = time.time()

    def _is_archived(rec, it) -> bool:
        """归档判定：manifest 大小匹配，或归档目标存在且大小一致。

        第二种情况用于「上次跑到一半被中断、manifest 没来得及保存」——
        只要 D 盘那份原图还在且大小一致，就允许处理。
        """
        if not rec:
            return False
        if it["size"] in (rec.get("size"), rec.get("optimized_size")):
            return True
        dst = Path(rec.get("dest") or "")
        return bool(dst.is_file() and dst.stat().st_size == rec.get("size"))

    # 先筛出待处理项：未归档的跳过；已优化过且大小未变的也跳过（幂等，避免重复 IO）
    todo, pend, pre_done = [], [], []
    for it in items:
        rec = man.get(it["rel"])
        if not _is_archived(rec, it) and not allow_unarchived:
            pend.append(it["rel"])
            continue
        if rec and rec.get("optimized_size") == it["size"]:
            pre_done.append(it["rel"])
            continue
        todo.append((it, rec))
    for rel in pend:
        log(f"  - {rel} 跳过（未归档，先跑 --archive）")
    skipped += len(pend) + len(pre_done)

    def _run(pair):
        it, rec = pair
        if it["kind"] == "image":
            b, a, note = optimize_image(it, dry)
        else:
            b, a, note = optimize_video(it, ff, dry)
            if make_posters and not dry and make_poster(it, ff, dry):
                note += " +封面"
        return it, rec, b, a, note

    from concurrent.futures import ThreadPoolExecutor
    # 耗时主要在 ffmpeg 子进程（图片则是 PIL 解码），线程池能真正并行
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futures = [ex.submit(_run, pair) for pair in todo]
        for n, fu in enumerate(futures, 1):
            it, rec, b, a, note = fu.result()
            if "+封面" in note:
                posters += 1
                note = note.replace(" +封面", "")
            if a and a != b and rec is not None:
                rec["optimized_size"] = a
                rec["optimized_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                dirty = True
            before += b
            after += a if a else b
            if a and a < b:
                changed += 1
            elif "失败" in note:
                failed += 1
            else:
                skipped += 1
            log(f"  [{n}/{len(todo)}] {it['rel']}  {human(b)} → {human(a or b)}  {note}")
            if dirty:                      # 逐条落盘：进程随时可能被中断，进度不能丢
                save_manifest(man)
                dirty = False
    if dirty and not dry:
        save_manifest(man)
    log(f"优化完成：改动 {changed}，跳过 {skipped}，失败 {failed}，封面 {posters}；"
        f"{human(before)} → {human(after)}（省 {human(before - after)}，"
        f"{(before - after) / before * 100:.0f}%），用时 {time.time() - t0:.0f}s")
    return failed == 0


def clear_derived():
    """提示派生缓存状态。

    不做删除：缩略图/中等图改 WebP 后缓存目录已版本化（.thumbs_v2/.mid_v2），
    旧 JPEG 缓存自然失效；封面（.posters）取的是首帧，转码前后画面一致，无需重建。
    旧目录留着无害（同步逻辑会跳过点目录），想腾空间可手动删除。
    """
    stale = [d.name for d in (UPLOAD_DIR / ".thumbs", UPLOAD_DIR / ".mid") if d.is_dir()]
    if stale:
        log(f"注意：旧 JPEG 缓存目录 {stale} 已因 WebP 升级自动失效，"
            f"可自行删除释放空间（不影响功能，同步逻辑会跳过点目录）")


# ---------------- 阶段：报告 ----------------
def cmd_plan(items, dest: Path):
    img = [i for i in items if i["kind"] == "image"]
    vid = [i for i in items if i["kind"] == "video"]
    log("=== 媒体盘点 ===")
    log(f"文件总数 {len(items)}（图片 {len(img)} / 视频 {len(vid)}），合计 {human(sum(i['size'] for i in items))}")
    log(f"图片合计 {human(sum(i['size'] for i in img))}，视频合计 {human(sum(i['size'] for i in vid))}")
    log("\n体积 Top 10：")
    for it in items[:10]:
        log(f"  {human(it['size']):>8}  [{it['kind']}]  {it['rel']}")
    over = [i for i in img if i["size"] >= IMG_MIN_BYTES]
    log(f"\n预计需压缩图片 {len(over)} 张（≥{human(IMG_MIN_BYTES)} 或长边 >{IMG_MAX_EDGE}px），"
        f"占 {human(sum(i['size'] for i in over))}")
    big_vid = [i for i in vid if i["size"] > VID_REMUX_ONLY_MB * 1024 * 1024]
    log(f"大概率需转码视频 {len(big_vid)} 个（>{VID_REMUX_ONLY_MB}MB，通常分辨率或码率超标），"
        f"占 {human(sum(i['size'] for i in big_vid))}")
    if dest.exists():
        try:
            free = shutil.disk_usage(dest).free
            log(f"\n归档目标 {dest} 可用空间 {human(free)}，"
                f"{'充足' if free > sum(i['size'] for i in items) * 1.2 else '⚠ 可能不足'}")
        except OSError:
            log(f"\n归档目标 {dest} 存在")
    else:
        log(f"\n归档目标 {dest} 尚不存在（执行 --archive 时自动创建）")


def main():
    ap = argparse.ArgumentParser(description="宝记媒体优化：归档 + 压缩 + 转码 + 封面")
    ap.add_argument("--plan", action="store_true", help="只盘点，不动文件")
    ap.add_argument("--archive", action="store_true", help="归档原图到 --dest")
    ap.add_argument("--optimize", action="store_true", help="就地压缩/转码（须先归档）")
    ap.add_argument("--all", action="store_true", help="归档 + 优化 + 清缓存")
    ap.add_argument("--posters", action="store_true", help="只为所有视频补抽封面")
    ap.add_argument("--clear-cache", action="store_true", help="只清理派生缓存")
    ap.add_argument("--finalize", action="store_true",
                    help="把因文件被占用而未落位的转码产物补上（不重跑 ffmpeg）")
    ap.add_argument("--wait", type=float, default=0,
                    help="配合 --finalize：最多轮询等待解锁的分钟数")
    ap.add_argument("--dest", default=str(DEFAULT_DEST), help=f"归档根目录，默认 {DEFAULT_DEST}")
    ap.add_argument("--only", choices=("image", "video"), help="只处理一类")
    ap.add_argument("--limit", type=int, help="只处理前 N 个（按体积降序）")
    ap.add_argument("--no-verify", action="store_true", help="归档后跳过 SHA1 校验")
    ap.add_argument("--allow-unarchived", action="store_true", help="允许压缩未归档文件（不推荐）")
    ap.add_argument("--dry-run", action="store_true", help="只打印将做什么")
    ap.add_argument("--workers", type=int, default=0,
                    help="并发处理数（默认 min(2, CPU核数//2)；耗时在 ffmpeg 子进程，多线程有效）")
    args = ap.parse_args()

    if not any((args.plan, args.archive, args.optimize, args.all, args.posters,
                args.clear_cache, args.finalize)):
        ap.print_help()
        return 0

    if args.finalize:
        return 0 if cmd_finalize(wait_minutes=args.wait) else 1

    dest = Path(args.dest)
    items = collect(args.only)
    if args.limit:
        items = items[:args.limit]

    if args.plan:
        cmd_plan(items, dest)
        return 0

    if args.clear_cache:
        clear_derived()
        return 0

    ok = True
    if args.archive or args.all:
        ok = cmd_archive(items, dest, verify=not args.no_verify, dry=args.dry_run) and ok

    if args.posters or args.optimize or args.all:
        ff = find_ffmpeg()
        log(f"ffmpeg: {ff}")

    if args.posters:
        vids = [i for i in items if i["kind"] == "video"]
        n = sum(1 for v in vids if make_poster(v, ff, args.dry_run))
        log(f"封面抽取完成：{n}/{len(vids)}")
        return 0

    if args.optimize or args.all:
        if not args.dry_run:
            OPTIMIZING_FLAG.parent.mkdir(parents=True, exist_ok=True)
            OPTIMIZING_FLAG.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        try:
            # 先清派生缓存（原图马上要变，旧缩略图/封面必须作废），再处理并重建
            if not args.dry_run:
                clear_derived()
            workers = args.workers or max(1, min(2, (os.cpu_count() or 2) // 2))
            ok = cmd_optimize(items, ff, dry=args.dry_run,
                              allow_unarchived=args.allow_unarchived, workers=workers) and ok
        finally:
            if OPTIMIZING_FLAG.exists():
                OPTIMIZING_FLAG.unlink()

    log("\n全部完成 ✅" if ok else "\n完成，但有失败项（见上方 ✗）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
