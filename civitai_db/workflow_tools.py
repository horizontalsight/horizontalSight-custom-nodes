# -*- coding: utf-8 -*-
"""工作流整备：PNG 元数据清洗，以及把一张图的 prompt/workflow 成对写进另一张图。

只处理 PNG。清洗只删除文本/EXIF 块，IDAT 像素块原样保留；调换同时复制
``prompt`` 与 ``workflow`` 两个块，避免 ComfyUI 和 Civitai 读到互相矛盾的数据。
"""

from __future__ import annotations

import os
import struct
import tempfile
import zlib
from pathlib import Path

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_TYPES = (b"tEXt", b"zTXt", b"iTXt")
STRIP_TYPES = TEXT_TYPES + (b"eXIf",)
PAIR_KEYS = ("prompt", "workflow")


def read_png(path):
    """Return [(chunk_type, payload), ...] for a PNG file."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != PNG_SIGNATURE:
        raise ValueError("{}: 不是 PNG".format(path))
    chunks = []
    pos = 8
    while pos < len(data):
        if pos + 8 > len(data):
            raise ValueError("{}: PNG 块头不完整".format(path))
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        ctype = data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > len(data):
            raise ValueError("{}: PNG 块长度越界".format(path))
        payload = data[pos + 8:pos + 8 + length]
        chunks.append((ctype, payload))
        pos = end
    if not chunks or chunks[0][0] != b"IHDR":
        raise ValueError("{}: PNG 结构异常，IHDR 不在开头".format(path))
    if not any(ctype == b"IEND" for ctype, _ in chunks):
        raise ValueError("{}: PNG 缺少 IEND".format(path))
    return chunks


def pack_chunk(ctype, payload):
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


def _atomic_write(path, data):
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".workflow-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _write_chunks(chunks, out_path):
    data = PNG_SIGNATURE + b"".join(pack_chunk(*chunk) for chunk in chunks)
    _atomic_write(out_path, data)


def decode_text(ctype, payload):
    if ctype == b"tEXt":
        key, _, raw = payload.partition(b"\x00")
    elif ctype == b"iTXt":
        key, _, rest = payload.partition(b"\x00")
        rest = rest[2:]  # compression flag + method
        for _ in range(2):  # language tag, translated keyword
            _, _, rest = rest.partition(b"\x00")
        raw = rest
    else:
        key, _, rest = payload.partition(b"\x00")
        raw = zlib.decompress(rest[1:])
    try:
        return key.decode("ascii"), raw.decode("utf-8")
    except UnicodeDecodeError:
        return key.decode("ascii", "replace"), raw.decode("latin-1")


def encode_text(key, text):
    return b"tEXt", key.encode("ascii") + b"\x00" + text.encode("ascii")


def read_text_chunks(image_path):
    chunks = {}
    for ctype, payload in read_png(image_path):
        if ctype in TEXT_TYPES:
            key, value = decode_text(ctype, payload)
            chunks[key] = value
    return chunks


def strip_png(input_path, output_path):
    """Delete text/EXIF chunks while keeping every pixel chunk untouched."""
    chunks = read_png(input_path)
    cleaned = [(ctype, payload) for ctype, payload in chunks if ctype not in STRIP_TYPES]
    _write_chunks(cleaned, output_path)


def write_workflow(target_path, source_path, output_path):
    """Copy prompt + workflow from source into target, preserving target pixels."""
    source_text = read_text_chunks(source_path)
    if "workflow" not in source_text:
        raise ValueError("{}: 没有 workflow 元数据".format(source_path))
    updates = {key: source_text[key] for key in PAIR_KEYS if source_text.get(key)}
    if "workflow" not in updates:
        raise ValueError("{}: 拿不到 workflow 元数据".format(source_path))

    body = []
    done = set()
    for ctype, payload in read_png(target_path):
        if ctype in TEXT_TYPES:
            key = decode_text(ctype, payload)[0]
            if key in updates:
                if key not in done:
                    body.append(encode_text(key, updates[key]))
                    done.add(key)
                continue
        body.append((ctype, payload))

    missing = [encode_text(k, v) for k, v in updates.items() if k not in done]
    if missing:
        at = 1
        for i, (ctype, _) in enumerate(body):
            if ctype in TEXT_TYPES:
                at = i + 1
        body[at:at] = missing
    _write_chunks(body, output_path)


def _is_within(path, root):
    try:
        path = os.path.normcase(os.path.abspath(path))
        root = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([path, root]) == root
    except (ValueError, OSError):
        return False


def _png_files(input_path, recursive):
    input_path = os.path.abspath(input_path)
    if os.path.isfile(input_path):
        if not input_path.lower().endswith(".png"):
            raise ValueError("输入不是 PNG：{}".format(input_path))
        return input_path, [input_path]
    if not os.path.isdir(input_path):
        raise FileNotFoundError("输入不存在：{}".format(input_path))
    pattern = "**/*" if recursive else "*"
    files = [
        str(path) for path in Path(input_path).glob(pattern)
        if path.is_file() and path.name.lower().endswith(".png")
    ]
    return input_path, sorted(files, key=lambda value: value.lower())


def _strip_dest(src, input_path, input_is_file, output, in_place):
    if in_place:
        return src
    if input_is_file:
        if not output:
            return os.path.join(os.path.dirname(src),
                                os.path.splitext(os.path.basename(src))[0] + "_clean.png")
        output = os.path.abspath(output)
        if output.lower().endswith(".png") and not os.path.isdir(output):
            return output
        return os.path.join(output, os.path.basename(src))
    out_root = os.path.abspath(output) if output else input_path + "_clean"
    rel = os.path.relpath(src, input_path)
    return os.path.join(out_root, rel)


def strip_images(input_path, output="", in_place=False, overwrite=False,
                 recursive=True, cancel=None, progress=None, log=None):
    """Strip every PNG in input_path. Returns a job result dictionary."""
    log = log or (lambda _message: None)
    input_path, files = _png_files(input_path, recursive)
    input_is_file = os.path.isfile(input_path)
    if not files:
        raise RuntimeError("没有找到 PNG：{}".format(input_path))

    out_root = None
    if not in_place and output:
        out_root = os.path.abspath(output) if not (
            input_is_file and output.lower().endswith(".png") and not os.path.isdir(output)
        ) else None
        if not input_is_file:
            out_root = os.path.abspath(output)
        if out_root and _is_within(out_root, input_path):
            files = [f for f in files if not _is_within(f, out_root)]

    results = []
    total = len(files)
    for index, src in enumerate(files, 1):
        if cancel and cancel.is_set():
            break
        dst = None
        try:
            dst = _strip_dest(src, input_path, input_is_file, output, in_place)
            if dst != src and os.path.exists(dst) and not overwrite:
                results.append({
                    "kind": "strip", "file": src, "output": dst,
                    "status": "skip", "reason": "输出已存在，跳过",
                })
                log("[清洗跳过] {}：输出已存在".format(dst))
                if progress:
                    progress(index, total, os.path.basename(src))
                continue
            if dst == src and not in_place and not overwrite:
                raise FileExistsError("原地覆盖需要勾选「原地覆盖」：{}".format(dst))
            before = os.path.getsize(src)
            strip_png(src, dst)
            after = os.path.getsize(dst)
            results.append({
                "kind": "strip", "file": src, "output": dst,
                "status": "ok", "size_before": before, "size_after": after,
                "reason": "已删除文本/EXIF 块，像素块保留",
            })
            log("[清洗] {} -> {}".format(src, dst))
        except Exception as exc:
            results.append({
                "kind": "strip", "file": src, "output": dst or "",
                "status": "error", "reason": str(exc),
            })
            log("[清洗失败] {}：{}".format(src, exc))
        if progress:
            progress(index, total, os.path.basename(src))

    return {
        "kind": "strip", "total": total,
        "ok": sum(1 for row in results if row["status"] == "ok"),
        "skipped": sum(1 for row in results if row["status"] == "skip"),
        "errors": sum(1 for row in results if row["status"] == "error"),
        "results": results,
    }


def _swap_dest(target, source, output, in_place):
    if in_place:
        return target
    if not output:
        return os.path.join(os.path.dirname(target),
                            os.path.splitext(os.path.basename(target))[0] + "_workflow.png")
    output = os.path.abspath(output)
    if os.path.isdir(output) or output.endswith(("/", "\\")):
        return os.path.join(output, os.path.basename(target))
    return output


def swap_workflow(source, target, output="", in_place=False, overwrite=False):
    """Copy prompt+workflow from source into a copy of target (or target in place)."""
    source = os.path.abspath(source)
    target = os.path.abspath(target)
    if source == target:
        raise ValueError("源图和目标图不能相同")
    for path, name in ((source, "源图"), (target, "目标图")):
        if not os.path.isfile(path):
            raise FileNotFoundError("{}不存在：{}".format(name, path))
        if not path.lower().endswith(".png"):
            raise ValueError("{}不是 PNG：{}".format(name, path))
    dest = _swap_dest(target, source, output, in_place)
    if dest == source:
        raise ValueError("输出不能覆盖源图")
    if os.path.exists(dest) and dest != target and not overwrite:
        raise FileExistsError("输出已存在：{}".format(dest))
    if dest == target and not in_place and not overwrite:
        raise FileExistsError("原地覆盖目标图需要勾选「原地覆盖」")
    before = os.path.getsize(target)
    write_workflow(target, source, dest)
    after = os.path.getsize(dest)
    return {
        "kind": "swap", "total": 1, "ok": 1, "skipped": 0, "errors": 0,
        "results": [{
            "kind": "swap", "file": target, "source": source, "output": dest,
            "status": "ok", "size_before": before, "size_after": after,
            "reason": "已写入 prompt + workflow，目标图像素块保留",
        }],
    }
