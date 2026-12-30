"""Local model auditing and workflow reference snapshots."""
import base64
import copy
import zlib
from collections import defaultdict
import io
import json
import os
from pathlib import Path

if __package__:
    from . import core, inject, workflow_tools
else:
    import core
    import inject
    import workflow_tools


def duplicate_report(groups):
    reports = []
    for digest, paths in groups.items():
        if len(paths) < 2:
            continue
        stats = [os.stat(path) for path in paths]
        identities = {(s.st_dev, s.st_ino) for s in stats}
        size = stats[0].st_size
        reports.append(dict(paths=paths, sha256=digest, size=size,
                            copies=len(identities), extra=size * (len(identities) - 1)))
    return reports


def version_info(key, row):
    paths = row.get("paths") or []
    path = next((p for p in paths if os.path.isfile(p)), "")
    filename = os.path.basename(path) if path else next(iter(row.get("file") or []), "")
    return dict(key=key, id=row.get("modelVersionId"), name=row.get("versionName"),
                file=filename, path=path or next(iter(paths), ""), exists=bool(path))


def missing_metadata(row):
    return bool(row.get("AIR") and not row.get("ignored") and
                (not row.get("versionName") or not row.get("trainedWords")) and
                not row.get("metadataCheckedAt"))


def local_metadata(row):
    """Read only companion files next to this model. Never infer tags from prompts."""
    for path in row.get("paths") or []:
        if not os.path.isfile(path):
            continue
        for suffix in (".civitai.info", ".json"):
            sidecar = Path(path).with_suffix(suffix)
            try:
                if sidecar.stat().st_size > 8 << 20:
                    continue
                data = json.loads(sidecar.read_text("utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            version = data.get("modelVersionId") or data.get("id")
            if version and row.get("modelVersionId") and str(version) != str(row["modelVersionId"]):
                continue
            words = data.get("trainedWords") or data.get("activation text")
            if isinstance(words, str):
                words = words.split(",")
            if not isinstance(words, list):
                words = []
            name = data.get("versionName") or (data.get("name") if version else "")
            if words or name:
                return {"versionName": name if isinstance(name, str) else "",
                        "trainedWords": [w.strip() for w in words if isinstance(w, str) and w.strip()]}
    return {}


def fill_metadata(database, db, params, cancel, progress):
    """Collect metadata without holding the DB lock. Commit once, after rechecking."""
    config = database.config
    original_path = database.path
    selected = set(params.get("selected") or [])
    online = params.get("online") is True
    keys = [k for k, row in db.items() if (not selected or k in selected)
            and (missing_metadata(row) if online else not row.get("trainedWords") or not row.get("versionName"))]
    limit = max(0, int(params.get("limit") or 0))
    keys = keys[:limit or None]
    changes, failures = {}, []
    attempts = throttled = filled = 0
    for i, key in enumerate(keys, 1):
        core._check_cancel(cancel)
        core._progress(progress, i, len(keys), key)
        row = db[key]
        patch = {}
        local = local_metadata(row)
        if online:
            if attempts:
                core._sleep(float(config.get("query_delay", 1)), cancel)
            attempts += 1
            remote, error = core.query_by_autov2(
                key, api_base=config.get("api_base"), timeout=int(config.get("request_timeout", 20)),
                retries=int(config.get("query_retries", 3)), cancel=cancel)
            throttled = throttled + 1 if (error or {}).get("http") == 429 else 0
            if remote and row.get("modelVersionId") and str(remote.get("modelVersionId")) != str(row["modelVersionId"]):
                remote, error = None, {"message": "版本 ID 不一致"}
            if remote:
                patch["metadataCheckedAt"] = core.now_str()
            else:
                failures.append(f"{key} · {(error or {}).get('message', '查询失败')}")
        else:
            remote = None
        for field in ("versionName", "trainedWords"):
            if row.get(field):
                continue
            value = (remote or {}).get(field) or local.get(field)
            if value:
                patch[field] = value
                if field == "trainedWords":
                    patch["wordsSource"] = "Civitai" if (remote or {}).get(field) else "本地配套文件"
        filled += int(bool(patch.get("trainedWords") or patch.get("versionName")))
        if patch:
            changes[key] = patch
        if throttled >= int(config.get("max_consecutive_429") or 3):
            break
    core._check_cancel(cancel)
    if changes:
        with database.lock:
            database.reload(force=True)
            if database.corrupt or database.path != original_path or database.db != db:
                raise ValueError("数据库已变化，未写入，请重新补全")
            previous = database.db
            database.db = copy.deepcopy(db)
            for key, patch in changes.items():
                database.db[key].update(patch)
            try:
                database.save(backup=True)
            except Exception:
                database.db = previous
                raise
    return dict(metadata=True, filled=filled, checked=attempts if online else len(keys),
                total=len(keys), errors=failures)



def audit(db, files, cache, cancel=None, progress=None):
    groups = defaultdict(list)
    errors = []
    owners = {core.norm_key(p): key for key, row in db.items() for p in row.get("paths", [])}
    for n, path in enumerate(files, 1):
        core._check_cancel(cancel)
        core._progress(progress, n, len(files), path)
        try:
            digest = cache.compute(path, cancel=cancel)
            groups[digest].append(path)
        except OSError as exc:
            errors.append(str(exc))
    cache.save()
    prefixes = defaultdict(list)
    for digest in groups:
        prefixes[core.autov2(digest)].append(digest)
    updates = {}
    for key, digests in prefixes.items():
        if key not in db or len(digests) != 1:
            continue
        paths = db[key].get("paths") or []
        if any(os.path.isfile(p) for p in paths):
            continue
        candidates = groups[digests[0]]
        if len(candidates) == 1 and core.norm_key(candidates[0]) not in owners:
            updates[key] = candidates[0]
    reports = duplicate_report(groups)
    return {"groups": reports, "extra": sum(g["extra"] for g in reports),
            "moves": {key: {"name": db[key].get("modelName"), "old": db[key].get("paths", [])}
                      for key in updates},
            "duplicates": [v for v in groups.values() if len(v) > 1],
            "links": updates, "errors": errors, "count": len(files)}


def references(path):
    if path.suffix.lower() == ".png":
        meta = workflow_tools.read_text_chunks(path)
        prompt = json.loads(meta.get("prompt") or "null")
        workflow = json.loads(meta.get("workflow") or "null")
    else:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return []
        workflow = data if isinstance(data.get("nodes"), list) else data.get("workflow")
        prompt = data.get("prompt") if workflow else data.get("prompt", data)
    return inject.extract_resources(prompt or None, workflow)


def scan_usage(folder, files, db, cancel=None, progress=None):
    if not folder or not os.path.isdir(folder):
        raise ValueError("请选择包含工作流 JSON 或 PNG 的目录")
    local = defaultdict(set)
    owners = defaultdict(set)
    for path in files:
        local[os.path.basename(path).casefold()].add(core.norm_key(path))
    for key, entry in db.items():
        for path in entry.get("paths", []):
            owners[core.norm_key(path)].add(key)
    sources = [Path(root, name) for root, _, names in os.walk(folder)
               for name in names if name.lower().endswith((".json", ".png"))]
    rows, errors = [], []
    for n, path in enumerate(sources, 1):
        core._check_cancel(cancel)
        core._progress(progress, n, len(sources), str(path))
        try:
            refs = references(path)
        except (ValueError, OSError, zlib.error, TypeError, AttributeError, KeyError, IndexError) as exc:
            errors.append(f"{path} · {exc}")
            continue
        for name, kind in refs:
            wanted = name.replace("\\", "/").casefold()
            candidates = local.get(wanted.split("/")[-1], set())
            hits = [p for p in candidates if ("/" + p.replace("\\", "/").casefold()).endswith("/" + wanted)]
            keys = set().union(*(owners[p] for p in hits))
            if not hits:
                state = "路径变动" if candidates else "缺失"
            elif len(keys) > 1 or (len(hits) > 1 and any(not owners[p] for p in hits)):
                state = "重名待核对"
            else:
                state = "已匹配" if keys else "未登记"
            rows.append({"source": str(path), "model": name, "kind": kind, "state": state,
                         "key": next(iter(keys)) if state == "已匹配" else ""})
    return {"rows": rows, "count": len(sources), "errors": errors,
            "folder": folder, "time": core.now_str()}


def preview(entry):
    for path in entry.get("paths", []):
        for suffix in (".preview.png", ".png", ".jpg", ".webp"):
            sidecar = Path(path).with_suffix(suffix)
            if not sidecar.is_file():
                continue
            try:
                from PIL import Image
                with Image.open(sidecar) as image:
                    image.thumbnail((320, 320))
                    data = io.BytesIO()
                    image.convert("RGB").save(data, "JPEG")
                    return base64.b64encode(data.getvalue()).decode("ascii")
            except (ImportError, OSError, ValueError):
                continue
    return ""


def run(service, params, cancel, progress):
    mode = params.get("mode")
    database = service.database
    snapshot = Path(str(database.path) + ".usage.json")
    with database.lock:
        db = copy.deepcopy(database.db)
    if mode == "metadata":
        return fill_metadata(database, db, params, cancel, progress)
    if mode == "detail":
        key = params["key"]
        entry = db[key]
        versions = [version_info(k, row)
                    for k, row in db.items() if k == key or
                    (entry.get("modelId") and row.get("modelId") == entry["modelId"])]
        return dict(key=key, name=entry.get("modelName"), words=entry.get("trainedWords"),
                    image=preview(entry), versions=versions, source=entry.get("wordsSource"),
                    modelType=entry.get("type"), base=entry.get("baseModel"), url=core.model_url(entry),
                    checked=entry.get("metadataCheckedAt"),
                    history=json.loads(snapshot.read_text("utf8")) if snapshot.exists() else None)
    if mode == "history":
        if not snapshot.exists():
            raise ValueError("请先扫描作品目录")
        return json.loads(snapshot.read_text("utf8"))
    index = service.model_index(force=True)
    root = getattr(database.config, "comfyui_root", "")
    if root:
        for category in database.config.get("index_categories") or []:
            index.add_root(os.path.join(root, "models", category), category)
    files = {core.norm_key(p): p for p in index.files}
    for row in db.values():
        for path in row.get("paths", []):
            if os.path.isfile(path):
                files[core.norm_key(path)] = path
    paths = sorted(files.values())
    if mode == "usage":
        report = scan_usage(params.get("folder", "").strip(), paths, db, cancel, progress)
        core._check_cancel(cancel)
        workflow_tools._atomic_write(snapshot, json.dumps(report, ensure_ascii=False).encode())
        return report
    if mode not in ("audit", "link"):
        raise ValueError("未知资产操作")
    report = audit(db, paths, service.hash_cache(), cancel, progress)
    if mode == "link":
        if not report["links"] or report["links"] != params.get("links"):
            raise ValueError("候选路径已变化，请重新检查")
        for key, path in report["links"].items():
            core._check_cancel(cancel)
            if core.autov2(core.sha256_hex(path, cancel=cancel)) != key:
                raise ValueError("模型文件已变化，请重新检查")
        with database.lock:
            database.reload(force=True)
            if database.corrupt or database.db != db or Path(str(database.path) + ".usage.json") != snapshot:
                raise ValueError("数据库已变化，请重新检查")
            core._check_cancel(cancel)
            updated = dict(database.db)
            for key, path in report["links"].items():
                row = updated[key].copy()
                row["paths"] = [path] + list(row.get("paths") or [])
                row["file"] = list(dict.fromkeys([os.path.basename(path)] + list(row.get("file") or [])))
                updated[key] = row
            previous, database.db = database.db, updated
            try:
                database.save(backup=True)
            except Exception:
                database.db = previous
                raise
        report["linked"] = True
    return report
