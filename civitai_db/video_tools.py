# -*- coding: utf-8 -*-
"""视频工作流转图片。

把视频容器里内嵌的 ``workflow`` / ``prompt`` 取出来，配视频首帧写成一张新的 PNG：

* 像素：视频首帧（可指定秒数，可限制最长边）；
* 元数据：与视频里的工作流保持一致 —— ``workflow`` 默认原样搬（字节一致），
  ``prompt`` 只在遇到 VideoHelperSuite 留下的双层编码时解一层；
* 不做模型解析：需要写 AIR 时由调用方传入 ``inject`` 的参数与模型库，
  本模块只负责"搬运"；没有注入需求时也能单独使用。

容器支持 mp4 / mov / mkv / webm（PyAV 能打开的都能读）。标签读取失败时会做
一次字节级兜底扫描，捞回被写进非标准键位的工作流。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

try:
    from . import core, inject
except ImportError:  # 允许在包外单独 import（单元测试）
    import core
    import inject

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi")
MODES = ("none", "inplace", "copy")

WORKFLOW_KEYS = ("workflow", "workflow_json", "comfy_workflow")
PROMPT_KEYS = ("prompt", "prompt_api", "api", "comfy_prompt")

SCAN_CHUNK = 4 * 1024 * 1024
SCAN_WINDOW = 3 * 1024 * 1024
# mp4 的 moov 常在文件头或尾，webm 的 Tags 在文件头；大文件只扫头尾，不读中间
SCAN_HEAD = 32 * 1024 * 1024
SCAN_TAIL = 32 * 1024 * 1024
SCAN_MARKERS = (b'"class_type"', b'\\"class_type\\"', b'"last_node_id"',
                b'\\"last_node_id\\"')


class _Skip(Exception):
    """内部用于提前结束单个视频的处理（已有输出 / 没有工作流）。"""


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------
def _require_av():
    try:
        import av
    except Exception as exc:  # pragma: no cover - 环境问题
        raise RuntimeError(
            "需要 PyAV 才能读视频：当前解释器 {} 里没有 av；"
            "装上即可：\"{}\" -m pip install av（{}）".format(
                sys.executable, sys.executable, exc))
    return av


def _require_pil():
    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover - 环境问题
        raise RuntimeError("需要 Pillow 才能写 PNG（ComfyUI 自带）：{}".format(exc))
    return Image


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------
def _parse_json_text(text):
    """返回 (对象, 是否双层编码)。

    VideoHelperSuite 会对已经是 JSON 字符串的 prompt 再 json.dumps 一次，
    容器里就变成了 ``"{\\"1\\": ...}"``；这里一并容忍。
    """
    if not isinstance(text, str):
        return None, False
    raw = text.strip()
    if not raw:
        return None, False
    try:
        first = json.loads(raw)
    except Exception:
        return None, False
    if isinstance(first, str):
        second, _double = _parse_json_text(first)
        return second, True
    if isinstance(first, (dict, list)):
        return first, False
    return None, False


def _looks_like_workflow(obj):
    return (isinstance(obj, dict) and isinstance(obj.get("nodes"), list)
            and isinstance(obj.get("links"), list))


def _looks_like_prompt(obj):
    if not isinstance(obj, dict) or not obj:
        return False
    for value in obj.values():
        if not isinstance(value, dict) or "class_type" not in value:
            return False
    return True


def _unescaped_quote_before(text, index):
    """找 index 之前最近的、没有被反斜杠转义的引号位置。"""
    pos = index - 1
    while pos >= 0:
        if text[pos] == '"':
            backslashes, probe = 0, pos - 1
            while probe >= 0 and text[probe] == "\\":
                backslashes += 1
                probe -= 1
            if backslashes % 2 == 0:
                return pos
        pos -= 1
    return -1


def _recover_object(text, marker_at):
    """从一段文本里把包含 marker 的 JSON 对象恢复出来。"""
    decoder = json.JSONDecoder()
    # 1) 明文 JSON：取 marker 之前最近的若干个 "{"，从最早的一个开始试，
    #    因为根对象总在最外层、position 最靠前。
    bounds = [i for i, ch in enumerate(text) if ch == "{" and i <= marker_at]
    if len(bounds) > 400:
        bounds = bounds[-400:]
    for start in bounds:
        try:
            obj, _end = decoder.raw_decode(text, start)
        except Exception:
            continue
        if isinstance(obj, dict) and (_looks_like_workflow(obj)
                                      or _looks_like_prompt(obj)):
            return obj
    # 2) 双层编码：内容在 JSON 字符串字面量里，先解出字符串再解析
    quote = _unescaped_quote_before(text, marker_at)
    if quote >= 0:
        try:
            literal, _end = decoder.raw_decode(text, quote)
        except Exception:
            literal = None
        if isinstance(literal, str):
            obj, _double = _parse_json_text(literal)
            if isinstance(obj, dict):
                return obj
    return None


def _scan_ranges(size):
    if size <= SCAN_HEAD + SCAN_TAIL:
        return [(0, size)]
    return [(0, SCAN_HEAD), (size - SCAN_TAIL, size)]


def _scan_file(path, cancel=None):
    """标签读不到时，按字节扫描容器，捞回内嵌的 workflow。"""
    size = os.path.getsize(path)
    with open(path, "rb") as handle:
        for range_start, range_end in _scan_ranges(size):
            offset = range_start
            while offset < range_end:
                core._check_cancel(cancel)
                handle.seek(offset)
                block = handle.read(min(SCAN_CHUNK, range_end - offset) + 64)
                if not block:
                    break
                hit = -1
                for marker in SCAN_MARKERS:
                    found = block.find(marker)
                    if found != -1 and (hit == -1 or found < hit):
                        hit = found
                if hit != -1:
                    start = max(0, offset + hit - SCAN_WINDOW)
                    end = min(size, offset + hit + SCAN_WINDOW)
                    handle.seek(start)
                    window = handle.read(end - start)
                    try:
                        text = window.decode("utf-8")
                    except UnicodeDecodeError:
                        text = window.decode("latin-1")
                    obj = _recover_object(text, offset + hit - start)
                    if _looks_like_workflow(obj):
                        return obj
                offset += SCAN_CHUNK
    return None


def read_metadata(path):
    """读容器里的 workflow / prompt。

    返回 dict：tags / workflow / prompt / *_text / *_double / workflow_source /
    error。读不到 workflow 时 workflow 为 None。
    """
    av = _require_av()
    result = {
        "tags": {}, "workflow": None, "prompt": None,
        "workflow_text": None, "prompt_text": None,
        "workflow_double": False, "prompt_double": False,
        "workflow_source": "", "error": "",
    }
    try:
        with av.open(path) as container:
            result["tags"] = {str(key): str(value)
                              for key, value in (container.metadata or {}).items()}
    except Exception as exc:
        result["error"] = "读取容器失败：{}".format(exc)

    for key, value in result["tags"].items():
        low = key.strip().lower()
        if low in WORKFLOW_KEYS and result["workflow_text"] is None:
            result["workflow_text"] = value
        elif low in PROMPT_KEYS and result["prompt_text"] is None:
            result["prompt_text"] = value

    for name in ("workflow", "prompt"):
        text = result[name + "_text"]
        if text is None:
            continue
        obj, double = _parse_json_text(text)
        if obj is None:
            continue
        result[name] = obj
        result[name + "_double"] = double
        result[name + "_source"] = "tag"

    if not _looks_like_workflow(result["workflow"]):
        scanned = _scan_file(path)
        if _looks_like_workflow(scanned):
            result["workflow"] = scanned
            result["workflow_text"] = None
            result["workflow_double"] = False
            result["workflow_source"] = "scan"
    return result


def _compact(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


def metadata_texts(meta):
    """决定写进 PNG 的 workflow / prompt 文本。

    workflow 优先原样搬运（保证与视频里的字节一致）；只有原串不是单层 JSON、
    或含非 latin-1 字符时才重新序列化。prompt 遇到双层编码必须解开一层，
    否则 Civitai 解析到的只是一个字符串。
    """
    texts = {}
    workflow = meta.get("workflow")
    if isinstance(workflow, dict):
        raw = meta.get("workflow_text")
        raw_ok = False
        if raw and not meta.get("workflow_double"):
            obj, double = _parse_json_text(raw)
            raw_ok = isinstance(obj, dict) and not double
        if raw_ok:
            try:
                raw.encode("latin-1")
                texts["workflow"] = raw
            except UnicodeEncodeError:
                texts["workflow"] = _compact(workflow)
        else:
            texts["workflow"] = _compact(workflow)

    prompt = meta.get("prompt")
    if isinstance(prompt, dict):
        raw = meta.get("prompt_text")
        if raw and not meta.get("prompt_double"):
            try:
                raw.encode("latin-1")
                texts["prompt"] = raw
            except UnicodeEncodeError:
                texts["prompt"] = _compact(prompt)
        else:
            texts["prompt"] = _compact(prompt)
    return texts


# ---------------------------------------------------------------------------
# 首帧
# ---------------------------------------------------------------------------
def _rotate(image, rotation):
    """按容器的 display matrix 摆正画面。

    PyAV 的 ``frame.rotation`` 是逆时针角度（和 ffmpeg 的 autorotate 一致），
    PIL 的 ``ROTATE_*`` 也是逆时针，所以同向映射即可。
    """
    Image = _require_pil()
    transpose = getattr(Image, "Transpose", Image)  # Pillow < 9.1 没有 Transpose
    rotation = int(rotation or 0) % 360
    if rotation == 90:
        return image.transpose(transpose.ROTATE_90)
    if rotation == 180:
        return image.transpose(transpose.ROTATE_180)
    if rotation == 270:
        return image.transpose(transpose.ROTATE_270)
    return image


def _frame_rotation(frame, stream):
    """读 display matrix；新 av 挂在帧上，老版本挂在 stream 的 side data 上。"""
    value = getattr(frame, "rotation", None)
    if value is None:
        try:
            sides = (getattr(stream, "side_data", None)
                     or getattr(stream.codec_context, "side_data", None) or [])
            for side in sides:
                if side.type.name == "DISPLAYMATRIX":
                    value = side.rotation
                    break
        except Exception:
            value = None
    try:
        return int(value or 0) % 360
    except Exception:
        return 0


def first_frame(path, at_seconds=0.0):
    """解码首帧（或指定秒数处的一帧），返回 (PIL.Image, meta dict)。"""
    av = _require_av()
    want = max(0.0, float(at_seconds or 0.0))
    with av.open(path) as container:
        if not container.streams.video:
            raise RuntimeError("文件里没有视频流")
        stream = container.streams.video[0]
        if want > 0:
            try:
                container.seek(int(want * 1_000_000), backward=True)
            except Exception:
                pass  # 容器不可 seek 时退回从头解码
        frame = None
        for candidate in container.decode(stream):
            frame = candidate
            if want <= 0 or float(candidate.time or 0) >= want:
                break
        if frame is None:
            raise RuntimeError("没有可解码的画面")
        image = frame.to_image()
        rotation = _frame_rotation(frame, stream)
        if rotation:
            image = _rotate(image, rotation)
        if image.mode not in ("RGB", "RGBA", "L"):
            image = image.convert("RGB")
        return image, {
            "width": image.width, "height": image.height,
            "rotation": rotation, "time": float(frame.time or 0.0),
        }


def _downscale(image, max_edge):
    if not max_edge or max_edge <= 0:
        return image
    if max(image.size) <= max_edge:
        return image
    Image = _require_pil()
    resample = getattr(Image, "Resampling", Image).LANCZOS
    copy = image.copy()
    copy.thumbnail((int(max_edge), int(max_edge)), resample)
    return copy


# ---------------------------------------------------------------------------
# PNG 拼装
# ---------------------------------------------------------------------------
def _text_chunk(key, text):
    """能放进 latin-1 就用 tEXt（兼容性最好），否则退回 iTXt。"""
    try:
        payload = text.encode("latin-1")
        return b"tEXt", key.encode("latin-1") + b"\x00" + payload
    except UnicodeEncodeError:
        return b"iTXt", inject.encode_text_chunk(b"iTXt", key, text, False)


def build_png(image, texts):
    """把图像和 workflow / prompt 组装成 PNG 字节。"""
    import io as _io

    buffer = _io.BytesIO()
    image.save(buffer, format="PNG", compress_level=6)
    chunks = list(inject.parse_png(buffer.getvalue()))
    extra = [_text_chunk(key, texts[key])
             for key in ("workflow", "prompt") if texts.get(key)]
    # 放在 IHDR 之后、IDAT 之前：所有解析器都会读到
    body = [chunks[0]] + extra + chunks[1:]
    return inject.build_png(body)


def _atomic_write(path, data):
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".video-png-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _verify_png(data, meta):
    """落盘前自检：块能重新解析，workflow / prompt 与源一致。"""
    texts = inject.collect_text(inject.parse_png(data))
    if "workflow" not in texts:
        raise RuntimeError("自检失败：PNG 里没有 workflow 块")
    if json.loads(texts["workflow"][1]) != meta["workflow"]:
        raise RuntimeError("自检失败：workflow 与视频不一致")
    if meta.get("prompt") is not None:
        if "prompt" not in texts:
            raise RuntimeError("自检失败：PNG 里没有 prompt 块")
        if json.loads(texts["prompt"][1]) != meta["prompt"]:
            raise RuntimeError("自检失败：prompt 与视频不一致")


# ---------------------------------------------------------------------------
# 批量转换
# ---------------------------------------------------------------------------
def _video_files(input_path, recursive=True):
    input_path = os.path.abspath(input_path)
    if os.path.isfile(input_path):
        if not input_path.lower().endswith(VIDEO_EXTS):
            raise ValueError("输入不是视频：{}".format(input_path))
        return input_path, [input_path]
    if not os.path.isdir(input_path):
        raise FileNotFoundError("输入不存在：{}".format(input_path))
    pattern = "**/*" if recursive else "*"
    files = [
        str(path) for path in Path(input_path).glob(pattern)
        if path.is_file() and path.name.lower().endswith(VIDEO_EXTS)
    ]
    return input_path, sorted(files, key=lambda value: value.lower())


def _dest_paths(src, input_path, output_dir, suffix):
    """返回 (保真 PNG, 注入版 PNG)。"""
    stem = os.path.splitext(os.path.basename(src))[0]
    if os.path.isfile(input_path):
        pure = (output_dir if output_dir.lower().endswith(".png")
                else os.path.join(output_dir, stem + ".png"))
    elif output_dir.lower().endswith(".png"):
        # 目录输入给了单个文件名：按目录处理，避免互相覆盖
        pure = os.path.join(output_dir, stem + ".png")
    else:
        rel = os.path.relpath(src, input_path)
        pure = os.path.join(output_dir, os.path.splitext(rel)[0] + ".png")
    pure = os.path.abspath(pure)
    injected = os.path.abspath(os.path.join(
        os.path.dirname(pure), stem + suffix + ".png"))
    return pure, injected


def _build_inject_opts(model_index, db, hash_cache, inject_opts, cancel):
    if model_index is None or db is None or hash_cache is None:
        raise ValueError("注入模式需要 model_index / db / hash_cache")
    opts = {
        "include_disabled": False,
        "kinds": "model,lora",
        "dry_run": False,
        "force": False,
        "allow_api": False,
        "api_base": core.API_BASE_DEFAULT,
        "timeout": 20,
        "retries": 3,
        "fix_prompt": True,
        "fix_values": True,
        "cancel": cancel,
        "log": None,
    }
    opts.update(inject_opts or {})
    opts["write"] = False
    opts["dry_run"] = False
    opts["cancel"] = cancel
    return opts


def convert_videos(input_path, output_dir=None, mode="copy", frame_seconds=0.0,
                   max_edge=0, overwrite=False, dry_run=False, suffix="_comfy",
                   model_index=None, db=None, hash_cache=None, inject_opts=None,
                   cancel=None, progress=None, log=None):
    """把视频转成 PNG。返回 dict：total / ok / skipped / errors / results / log。"""
    say = log or (lambda *_args: None)
    mode = (mode or "copy").strip().lower()
    if mode not in MODES:
        raise ValueError("未知模式：{}".format(mode))
    if mode != "none":
        _build_inject_opts(model_index, db, hash_cache, inject_opts, cancel)

    input_path, files = _video_files(input_path)
    if not files:
        raise RuntimeError("没有找到视频：{}".format(input_path))

    input_is_file = os.path.isfile(input_path)
    if output_dir:
        output_dir = os.path.abspath(output_dir)
    elif input_is_file:
        output_dir = os.path.dirname(input_path)
    else:
        output_dir = os.path.join(input_path, "add_data")
    suffix = suffix if suffix is not None else "_comfy"

    say("输入视频  : {}".format(input_path))
    say("输出目录  : {}".format(output_dir))
    say("转换模式  : {}".format({"none": "只转换", "inplace": "就地注入",
                                 "copy": "另存注入版"}.get(mode, mode)))
    say("取帧位置  : {}".format("首帧" if not frame_seconds
                                 else "{:.2f} 秒".format(float(frame_seconds))))
    say("待处理    : {} 个视频".format(len(files)))
    say("")

    results = []
    counter = {}
    unresolved_all = []
    for index, src in enumerate(files, 1):
        core._check_cancel(cancel)
        rel = (os.path.basename(src) if input_is_file
               else os.path.relpath(src, input_path))
        pure, injected = _dest_paths(src, input_path, output_dir, suffix)
        expected = [pure] if mode != "copy" else [pure, injected]
        row = {
            "kind": "video", "file": rel, "output": pure,
            "outputs": expected, "status": "ok", "reason": "",
            "workflow_nodes": 0, "prompt_nodes": 0,
            "width": 0, "height": 0, "rotation": 0, "frame_time": 0.0,
            "prompt_double": False, "source": "", "airs": [],
            "unresolved": [], "injected": False,
        }
        try:
            # 任一目标已存在就不动它：copy 模式只缺 _comfy 时也不覆盖保真图，
            # 避免把 VHS 生成的首帧 PNG 之类已有文件静默替换掉。
            exists = any(os.path.exists(path) for path in expected)
            if exists and not overwrite and not dry_run:
                row.update({"status": "skip",
                            "reason": "输出已存在，跳过（勾选覆盖可重做）"})
                raise _Skip()
            if exists and not overwrite:
                row["reason"] = "输出已存在，执行时会跳过（勾选覆盖可重做）"

            meta = read_metadata(src)
            if not _looks_like_workflow(meta.get("workflow")):
                row.update({
                    "status": "skip", "outputs": [],
                    "reason": meta.get("error") or "视频里没有内嵌 workflow",
                    "source": meta.get("workflow_source") or "",
                })
                raise _Skip()

            image, frame_meta = first_frame(src, frame_seconds)
            image = _downscale(image, max_edge)
            data = build_png(image, metadata_texts(meta))
            _verify_png(data, meta)
            row.update({
                "workflow_nodes": len(meta["workflow"].get("nodes") or []),
                "prompt_nodes": (len(meta["prompt"])
                                 if isinstance(meta.get("prompt"), dict) else 0),
                "width": frame_meta["width"], "height": frame_meta["height"],
                "rotation": frame_meta["rotation"],
                "frame_time": frame_meta["time"],
                "prompt_double": bool(meta.get("prompt_double")),
                "source": meta.get("workflow_source") or "tag",
                "size_before": os.path.getsize(src),
            })

            if mode == "none":
                if not dry_run:
                    _atomic_write(pure, data)
                row["size_after"] = (os.path.getsize(pure) if not dry_run
                                     else len(data))
                say("[转换] {} -> {}".format(rel, pure))
            else:
                opts = _build_inject_opts(model_index, db, hash_cache,
                                          inject_opts, cancel)
                try:
                    injected_result = inject.process_png_bytes(
                        data, injected, model_index, db, hash_cache, opts)
                except core.Cancelled:
                    raise
                except Exception as exc:
                    # 注入炸了也要把保真 PNG 留下
                    injected_result = {"status": "error",
                                       "reason": "注入失败：{}".format(exc)}
                airs = injected_result.get("airs") or []
                row.update({
                    "airs": airs,
                    "unresolved": injected_result.get("unresolved") or [],
                    "inject_status": injected_result.get("status"),
                    "prompt_fix": injected_result.get("prompt_fix"),
                })
                for name, why in row["unresolved"]:
                    unresolved_all.append((rel, name, why))
                injected_ok = (injected_result.get("status") == "ok"
                               and injected_result.get("data"))
                inject_failed = injected_result.get("status") == "error"

                if mode == "inplace":
                    final = injected_result.get("data") if injected_ok else data
                    if not dry_run:
                        _atomic_write(pure, final)
                    row["size_after"] = (os.path.getsize(pure) if not dry_run
                                         else len(final))
                    row["injected"] = bool(injected_ok)
                    row["outputs"] = [pure]
                    if not injected_ok:
                        row["reason"] = "已生成 PNG；未注入：{}".format(
                            injected_result.get("reason") or "没有可用 AIR")
                        if inject_failed:
                            row["status"] = "error"
                    say("[转换{}] {} -> {} (AIR {})".format(
                        "+注入" if injected_ok else "", rel, pure, len(airs)))
                else:
                    if not dry_run:
                        _atomic_write(pure, data)
                        if injected_ok:
                            _atomic_write(injected, injected_result["data"])
                    row["size_after"] = (os.path.getsize(pure) if not dry_run
                                         else len(data))
                    row["injected"] = bool(injected_ok)
                    row["outputs"] = [pure, injected] if injected_ok else [pure]
                    if not injected_ok:
                        row["reason"] = "已生成保真 PNG；未注入：{}".format(
                            injected_result.get("reason") or "没有可用 AIR")
                        if inject_failed:
                            row["status"] = "error"
                    else:
                        row["size_after_injected"] = (
                            os.path.getsize(injected) if not dry_run
                            else len(injected_result["data"]))
                    say("[转换{}] {} -> {} (AIR {})".format(
                        "" if injected_ok else "（未注入）", rel,
                        pure + (" / " + injected if injected_ok else ""),
                        len(airs)))
        except _Skip:
            pass
        except core.Cancelled:
            row.update({"status": "cancelled", "reason": "已取消"})
            raise
        except Exception as exc:
            row.update({"status": "error",
                        "reason": "{}: {}".format(type(exc).__name__, exc)})
            say("[失败] {}：{}".format(rel, row["reason"]))
        counter[row["status"]] = counter.get(row["status"], 0) + 1
        results.append(row)
        core._progress(progress, index, len(files), os.path.basename(src))

    summary = {
        "kind": "video", "mode": mode, "dry_run": bool(dry_run),
        "input": input_path, "output_dir": output_dir,
        "total": len(files),
        "ok": counter.get("ok", 0),
        "skipped": counter.get("skip", 0),
        "errors": counter.get("error", 0),
        "results": results,
        "unresolved": unresolved_all,
    }
    say("")
    say("统计: 完成 {}，跳过 {}，失败 {}".format(
        summary["ok"], summary["skipped"], summary["errors"]))
    if unresolved_all:
        say("有 {} 个模型没能解析（见结果表说明）".format(len(unresolved_all)))
    return summary
