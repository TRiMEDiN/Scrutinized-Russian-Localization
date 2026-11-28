"""Installer 1.0.1: use the selected game's verified contents, not a stale receipt."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import struct
import tempfile
from contextlib import closing
from pathlib import Path

import installer as base

BUILD = "26499227"
MAGIC = b"SCRU-REV1\0"


def original_bytes(payload, patch, limit):
    if not patch.startswith(MAGIC):
        raise base.InstallError("Повреждены данные удаления.")
    pos, result = len(MAGIC), bytearray()
    while pos < len(patch):
        kind = patch[pos:pos + 1]
        pos += 1
        if kind == b"C" and pos + 8 <= len(patch):
            off, n = struct.unpack_from("<II", patch, pos)
            pos += 8
            if off + n > len(payload):
                raise base.InstallError("Неверная ссылка в данных удаления.")
            part = memoryview(payload)[off:off+n]
        elif kind == b"L" and pos + 4 <= len(patch):
            n, = struct.unpack_from("<I", patch, pos)
            pos += 4
            part = memoryview(patch)[pos:pos+n]
            pos += n
        else:
            raise base.InstallError("Повреждены данные удаления.")
        if not n or len(part) != n or len(result) + n > limit:
            raise base.InstallError("Неверная длина данных удаления.")
        result.extend(part)
    if len(result) != limit:
        raise base.InstallError("Неполные данные удаления.")
    return result


def steam_build(game):
    acf = game.parent.parent / "appmanifest_1384770.acf"
    if game.parent.name.lower() != "common" or not acf.is_file():
        return None
    data = acf.read_text(encoding="utf-8-sig")
    def field(name):
        found = re.findall(r'^\s*"' + name + r'"\s+"([^"]+)"\s*$', data, re.M | re.I)
        return found[0] if len(found) == 1 else None
    if field("appid") != "1384770" or (field("installdir") or "").casefold() != game.name.casefold():
        raise base.InstallError("Папка игры не совпадает с записью библиотеки Steam.")
    build = field("buildid")
    if build != BUILD:
        raise base.InstallError(f"Сборка Steam {build or '?'} не поддерживается. Нужна {BUILD}. Файлы не изменены.")
    return build


def run(action, game, package, manifest):
    if action not in ("install", "uninstall") or str(manifest.get("steam_build_id")) != BUILD or manifest.get("distribution_revision") != "gui-2":
        raise base.InstallError("Распакуйте весь новый ZIP в отдельную папку. Файлы разных версий смешаны.")
    removing = action == "uninstall"
    build = steam_build(game)
    files, db, patch = base.preflight(package, game, manifest)
    changes = []
    for item in files:
        rel = item["path"]
        target = base.safe_game_path(game, rel)
        actual = base.sha256_file(target)
        allowed = {item["original_sha256"], item["localized_sha256"]}
        # Old files which differ between game builds can only be migrated with
        # independent confirmation from this Steam library's current appmanifest.
        if actual not in allowed and not (build == BUILD and actual in item["legacy_sha256"]):
            raise base.InstallError(f"Неизвестная версия файла: {rel}\nSHA-256: {actual}\nНужна Steam-сборка {BUILD}. Файлы не изменены.")
        wanted = item["original_sha256" if removing else "localized_sha256"]
        if actual != wanted:
            changes.append((item, target, actual, wanted))
    updates = base.validate_sqlite_patch(patch)
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=rw", uri=True, timeout=10)) as cx:
        # One write reservation spans inspection, backups and guarded updates.
        # A second instance cannot plan against an obsolete state and commit it.
        cx.execute("BEGIN IMMEDIATE")
        base.quick_check(cx)
        base.validate_supported_schema(cx, patch["schema_sha256"])
        edits = []
        for r in updates:
            table, col = map(base.quote_identifier, (r["table"], r["column"]))
            row = cx.execute(f"SELECT {col} FROM {table} WHERE ID=?", (r["row_id"],)).fetchone()
            if row not in ((r["original"],), (r["translation"],)):
                raise base.InstallError(f"Неизвестный текст базы: {r['id']}. Ничего не заменено.")
            wanted = r["original" if removing else "translation"]
            if row != (wanted,):
                edits.append((table, col, wanted, r["row_id"], row[0]))
        if not changes and not edits:
            cx.rollback()
            print("Уже в нужном состоянии: изменений не требуется.")
            return
        required = sum(target.stat().st_size + int(item["original_size"]) for item, target, _, _ in changes)
        if edits:
            required += db.stat().st_size
        if shutil.disk_usage(package).free < required + 32*1024**2:
            raise base.InstallError("Недостаточно места рядом с установщиком для резервной копии.")
        root = package / "backup"
        root.mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix=action+"-", dir=root))
        print(f"Резервная копия: {backup}", flush=True)
        with tempfile.TemporaryDirectory(prefix="stage-", dir=backup) as tmp:
            staged, applied = [], []
            for i, (item, target, actual, wanted) in enumerate(changes):
                rel = item["path"]
                saved = base.safe_game_path(backup, rel)
                base.atomic_copy(target, saved, actual)
                source = base.safe_game_path(package / "payload", rel)
                if removing:
                    delta = base.safe_game_path(package / "reverse", rel+".rev")
                    if base.sha256_file(delta) != item["reverse_sha256"]:
                        raise base.InstallError(f"Повреждены данные удаления: {rel}")
                    original = original_bytes(source.read_bytes(), delta.read_bytes(), item["original_size"])
                    if base.sha256_bytes(original) != wanted:
                        raise base.InstallError(f"Не удалось точно восстановить оригинал: {rel}")
                    source = Path(tmp) / str(i)
                    source.write_bytes(original)
                    del original
                staged.append((target, saved, actual, source, wanted))
            if edits:
                saved_db = base.safe_game_path(backup, manifest["sqlite"]["path"])
                saved_db.parent.mkdir(parents=True, exist_ok=True)
                with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)) as src, closing(sqlite3.connect(saved_db)) as dst:
                    src.backup(dst)
                    base.quick_check(dst)
            try:
                for table, col, value, rowid, before in edits:
                    if cx.execute(f"UPDATE {table} SET {col}=? WHERE ID=? AND {col}=?", (value, rowid, before)).rowcount != 1:
                        raise base.InstallError("Данные игры изменились во время установки.")
                base.quick_check(cx)
                for target, saved, actual, source, wanted in staged:
                    if base.sha256_file(target) != actual:
                        raise base.InstallError(f"Файл изменился во время операции: {target.name}")
                    base.atomic_copy(source, target, wanted)
                    applied.append((target, saved, actual, wanted))
                cx.commit()
            except BaseException as error:
                cx.rollback()
                failures = []
                for target, saved, actual, wanted in reversed(applied):
                    try:
                        if base.sha256_file(target) != wanted:
                            raise base.InstallError("файл изменён извне")
                        base.atomic_copy(saved, target, actual)
                    except Exception as err:
                        failures.append(str(err))
                if failures:
                    raise base.InstallError(f"Нужен ручной откат. Копии в {backup}. " + "; ".join(failures)) from error
                raise
    print(f"Готово: файлов изменено {len(changes)}, строк базы {len(edits)}.")
