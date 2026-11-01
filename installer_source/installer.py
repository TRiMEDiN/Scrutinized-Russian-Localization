#!/usr/bin/env python3
"""Transparent installer/uninstaller for the Scrutinized Russian localization."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
STATE_NAME = "install_state.json"
EXPECTED_GAMESESSION_COLUMNS = [
    (0, "ID", "INTEGER", 0, None, 1),
    (1, "GameDateTime", "VARCHAR(8000)", 1, None, 0),
    (2, "GameDay", "INTEGER", 1, None, 0),
    (3, "DOSCoin", "DOUBLE", 1, None, 0),
    (4, "CurrentRootKitInstantCracks", "INTEGER", 1, None, 0),
    (5, "CurrentUpgrades", "VARCHAR(1000000)", 0, None, 0),
    (6, "CurrentCrackedPhonesCount", "INTEGER", 1, None, 0),
    (7, "GameMode", "VARCHAR(255)", 1, None, 0),
    (8, "Salted", "INTEGER", 1, None, 0),
]


class InstallError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_text(value: str) -> str:
    return sha256_bytes(value.encode("utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def load_json(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise InstallError(f"Не удалось прочитать {path}: {error}") from error
    if not isinstance(value, dict):
        raise InstallError(f"Ожидался JSON-объект: {path}")
    return value


def log(package: Path, message: str) -> None:
    line = f"{utc_now()} {message}"
    print(line)
    with (package / "install.log").open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


def game_running() -> bool:
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq Scrutinized.exe", "/NH"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return "Scrutinized.exe" in result.stdout


def safe_game_path(game: Path, relative: str) -> Path:
    normalized = relative.replace("\\", "/")
    candidate_relative = Path(normalized)
    if candidate_relative.is_absolute() or ".." in candidate_relative.parts:
        raise InstallError(f"Небезопасный относительный путь: {relative}")
    root = game.resolve()
    candidate = (root / candidate_relative).resolve()
    if candidate != root and root not in candidate.parents:
        raise InstallError(f"Путь выходит за каталог игры: {relative}")
    return candidate


def quote_identifier(value: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise InstallError(f"Некорректный SQLite-идентификатор: {value!r}")
    return '"' + value + '"'


def schema_entries(connection: sqlite3.Connection) -> list[dict[str, str]]:
    rows = connection.execute(
        "SELECT type, name, tbl_name, COALESCE(sql, '') "
        "FROM sqlite_master ORDER BY type, name, tbl_name, sql"
    )
    return [
        {"type": row[0], "name": row[1], "table": row[2], "sql": row[3]}
        for row in rows
    ]


def schema_entries_hash(value: list[dict[str, str]]) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + sha256_bytes(encoded)


def schema_hash(connection: sqlite3.Connection) -> str:
    return schema_entries_hash(schema_entries(connection))


def validate_supported_schema(connection: sqlite3.Connection, expected: object) -> None:
    """Accept the audited schema or its exact save-created GameSession extension."""

    entries = schema_entries(connection)
    if schema_entries_hash(entries) == expected:
        return
    gamesession_entries = [
        row for row in entries
        if row["name"] == "GameSession" or row["table"] == "GameSession"
    ]
    if len(gamesession_entries) != 1 or gamesession_entries[0]["type"] != "table":
        raise InstallError("Схема SQLite не совпадает с поддерживаемой версией")
    baseline = [row for row in entries if row not in gamesession_entries]
    if schema_entries_hash(baseline) != expected:
        raise InstallError("Схема SQLite не совпадает с поддерживаемой версией")
    columns = [tuple(row) for row in connection.execute("PRAGMA table_info(GameSession)")]
    if columns != EXPECTED_GAMESESSION_COLUMNS:
        raise InstallError("Структура GameSession не совпадает с поддерживаемой версией")


def quick_check(connection: sqlite3.Connection) -> None:
    result = [str(row[0]) for row in connection.execute("PRAGMA quick_check")]
    if result != ["ok"]:
        raise InstallError("SQLite quick_check: " + "; ".join(result))


def validate_sqlite_patch(patch: dict[str, object]) -> list[dict[str, object]]:
    if patch.get("version") != 1:
        raise InstallError("Неподдерживаемая версия SQLite-патча")
    allowed_raw = patch.get("allowed_targets")
    updates_raw = patch.get("updates")
    if not isinstance(allowed_raw, list) or not isinstance(updates_raw, list):
        raise InstallError("SQLite-патч не содержит allowed_targets/updates")
    allowed: set[tuple[str, str]] = set()
    for item in allowed_raw:
        # sqlite_localization.py writes the compact, audited form
        # "Table.Column".  Accept the older explicit-object form only for
        # backward compatibility, with the same identifier validation.
        if isinstance(item, str):
            parts = item.split(".")
            if len(parts) != 2:
                raise InstallError("Некорректный allowed_target")
            table, column = parts
        elif isinstance(item, dict):
            table, column = item.get("table"), item.get("column")
        else:
            raise InstallError("Некорректный allowed_target")
        if not isinstance(table, str) or not isinstance(column, str):
            raise InstallError("Некорректный allowed_target")
        quote_identifier(table)
        quote_identifier(column)
        allowed.add((table, column))

    updates: list[dict[str, object]] = []
    seen: set[tuple[str, str, int]] = set()
    for raw in updates_raw:
        if not isinstance(raw, dict):
            raise InstallError("Некорректная запись SQLite-патча")
        table, column, row_id = raw.get("table"), raw.get("column"), raw.get("row_id")
        update_id = raw.get("id")
        if not isinstance(update_id, str) or not update_id.strip():
            raise InstallError("Некорректный id записи SQLite-патча")
        if not isinstance(table, str) or not isinstance(column, str):
            raise InstallError("Некорректная цель SQLite-патча")
        if (table, column) not in allowed:
            raise InstallError(f"Цель вне allowlist: {table}.{column}")
        if isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
            raise InstallError("Некорректный row_id SQLite-патча")
        target = (table, column, row_id)
        if target in seen:
            raise InstallError(f"Дублирующаяся SQLite-цель: {target}")
        seen.add(target)
        original = raw.get("original")
        translation = raw.get("translation")
        if not isinstance(original, str) or not isinstance(translation, str) or not translation:
            raise InstallError(f"Пустой текст SQLite-патча: {target}")
        if raw.get("original_sha256") not in (
            sha256_text(original), "sha256:" + sha256_text(original)
        ):
            raise InstallError(f"Хеш оригинала не совпал: {target}")
        if raw.get("translation_sha256") not in (
            sha256_text(translation), "sha256:" + sha256_text(translation)
        ):
            raise InstallError(f"Хеш перевода не совпал: {target}")
        updates.append(raw)
    return updates


def inspect_sqlite(database: Path, patch: dict[str, object], reverse: bool) -> None:
    updates = validate_sqlite_patch(patch)
    connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    try:
        quick_check(connection)
        validate_supported_schema(connection, patch.get("schema_sha256"))
        for update in updates:
            table = quote_identifier(str(update["table"]))
            column = quote_identifier(str(update["column"]))
            row = connection.execute(
                f"SELECT {column} FROM {table} WHERE ID=?", (int(update["row_id"]),)
            ).fetchone()
            if row is None:
                raise InstallError(f"SQLite-строка отсутствует: {update['id']}")
            acceptable = {str(update["translation"])} if reverse else {str(update["original"])}
            if reverse:
                acceptable.add(str(update["original"]))
            if row[0] not in acceptable:
                raise InstallError(f"SQLite-текст неожиданно изменён: {update['id']}")
    finally:
        connection.close()


def apply_sqlite(database: Path, patch: dict[str, object], reverse: bool) -> int:
    updates = validate_sqlite_patch(patch)
    connection = sqlite3.connect(str(database), timeout=10)
    changed = 0
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        quick_check(connection)
        validate_supported_schema(connection, patch.get("schema_sha256"))
        connection.execute("BEGIN IMMEDIATE")
        for update in updates:
            table = quote_identifier(str(update["table"]))
            column = quote_identifier(str(update["column"]))
            row_id = int(update["row_id"])
            source = str(update["translation"] if reverse else update["original"])
            target = str(update["original"] if reverse else update["translation"])
            row = connection.execute(
                f"SELECT {column} FROM {table} WHERE ID=?", (row_id,)
            ).fetchone()
            if row is None:
                raise InstallError(f"SQLite-строка отсутствует: {update['id']}")
            if reverse and row[0] == target:
                continue
            if row[0] != source:
                raise InstallError(f"SQLite guard не совпал: {update['id']}")
            cursor = connection.execute(
                f"UPDATE {table} SET {column}=? WHERE ID=? AND {column}=?",
                (target, row_id, source),
            )
            if cursor.rowcount != 1:
                raise InstallError(f"SQLite UPDATE затронул {cursor.rowcount} строк: {update['id']}")
            changed += 1
        connection.commit()
        quick_check(connection)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return changed


def atomic_copy(source: Path, target: Path, expected_hash: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + f".russian-tmp-{os.getpid()}")
    try:
        shutil.copy2(source, temporary)
        if sha256_file(temporary) != expected_hash.lower():
            raise InstallError(f"Хеш временной копии не совпал: {target}")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()


def preflight(package: Path, game: Path, manifest: dict[str, object]) -> tuple[list[dict[str, object]], Path, dict[str, object]]:
    if manifest.get("manifest_version") != 1 or manifest.get("game") != "Scrutinized":
        raise InstallError("Некорректный manifest.json")
    if not (game / "Scrutinized.exe").is_file() or not (game / "Scrutinized_Data").is_dir():
        raise InstallError(f"Scrutinized не найдена: {game}")
    if game_running():
        raise InstallError("Сначала закройте Scrutinized")
    files = manifest.get("files")
    sqlite_info = manifest.get("sqlite")
    if not isinstance(files, list) or not isinstance(sqlite_info, dict):
        raise InstallError("Манифест не содержит files/sqlite")
    for item in files:
        if not isinstance(item, dict):
            raise InstallError("Некорректная запись files")
        target = safe_game_path(game, str(item.get("path", "")))
        payload = safe_game_path(package / "payload", str(item.get("path", "")))
        if not target.is_file() or not payload.is_file():
            raise InstallError(f"Отсутствует игровой или пакетный файл: {item.get('path')}")
        if sha256_file(payload) != str(item.get("localized_sha256", "")).lower():
            raise InstallError(f"Повреждён payload: {item.get('path')}")
    database = safe_game_path(game, str(sqlite_info.get("path", "")))
    if not database.is_file():
        raise InstallError(f"SQLite-база игры отсутствует: {database}")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(database) + suffix).exists():
            raise InstallError(
                f"Обнаружен активный SQLite sidecar: {database.name}{suffix}"
            )
    patch_path = safe_game_path(
        package, str(sqlite_info.get("patch", "sqlite_patch.json"))
    )
    patch = load_json(patch_path)
    if sha256_file(patch_path) != str(sqlite_info.get("patch_sha256", "")).lower():
        raise InstallError("Хеш SQLite-патча не совпал")
    return files, database, patch


def install(package: Path, game: Path, manifest: dict[str, object]) -> None:
    state_path = package / STATE_NAME
    if state_path.exists():
        raise InstallError("Русификатор уже установлен или остался install_state.json")
    files, database, patch = preflight(package, game, manifest)
    inspect_sqlite(database, patch, reverse=False)
    for item in files:
        target = safe_game_path(game, str(item["path"]))
        if sha256_file(target) != str(item["original_sha256"]).lower():
            raise InstallError(f"Версия файла не поддерживается: {item['path']}")

    backup = package / "backup" / datetime.now().strftime("%Y%m%d-%H%M%S")
    required = database.stat().st_size + sum(
        safe_game_path(game, str(item["path"])).stat().st_size for item in files
    )
    if shutil.disk_usage(package).free < required * 2:
        raise InstallError("Недостаточно места для резервной копии")
    backup.mkdir(parents=True, exist_ok=False)
    backed_up: list[dict[str, str]] = []
    for item in files:
        source = safe_game_path(game, str(item["path"]))
        destination = safe_game_path(backup, str(item["path"]))
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        digest = sha256_file(destination)
        if digest != str(item["original_sha256"]).lower():
            raise InstallError(f"Ошибка резервного копирования: {item['path']}")
        backed_up.append({"path": str(item["path"]), "sha256": digest})
    database_backup = safe_game_path(backup, str(manifest["sqlite"]["path"]))
    database_backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(database, database_backup)
    database_backup_hash = sha256_file(database_backup)

    sqlite_changed = 0
    installed_files: list[dict[str, str]] = []
    try:
        sqlite_changed = apply_sqlite(database, patch, reverse=False)
        for item in files:
            target = safe_game_path(game, str(item["path"]))
            payload = safe_game_path(package / "payload", str(item["path"]))
            localized_hash = str(item["localized_sha256"]).lower()
            atomic_copy(payload, target, localized_hash)
            installed_files.append({"path": str(item["path"]), "sha256": localized_hash})
        state = {
            "version": 1,
            "installed_utc": utc_now(),
            "game": str(game.resolve()),
            "manifest_sha256": sha256_file(package / "manifest.json"),
            "backup": str(backup.resolve()),
            "files": installed_files,
            "sqlite_changed": sqlite_changed,
            "sqlite_emergency_backup_sha256": database_backup_hash,
        }
        atomic_json(state_path, state)
    except Exception:
        try:
            apply_sqlite(database, patch, reverse=True)
        except Exception as rollback_error:
            log(package, f"ВНИМАНИЕ: автоматический откат SQLite не удался: {rollback_error}")
        for item in backed_up:
            source = safe_game_path(backup, item["path"])
            target = safe_game_path(game, item["path"])
            atomic_copy(source, target, item["sha256"])
        raise
    log(package, f"Установка завершена: файлов={len(files)}, SQLite-строк={sqlite_changed}")


def uninstall(package: Path, game: Path, manifest: dict[str, object]) -> None:
    state_path = package / STATE_NAME
    if not state_path.exists():
        raise InstallError("install_state.json отсутствует — автоматическое удаление невозможно")
    if game_running():
        raise InstallError("Сначала закройте Scrutinized")
    state = load_json(state_path)
    if Path(str(state.get("game", ""))).resolve() != game.resolve():
        raise InstallError("Путь игры не совпадает с install_state.json")
    if state.get("manifest_sha256") != sha256_file(package / "manifest.json"):
        raise InstallError("manifest.json изменился после установки")
    files, database, patch = preflight(package, game, manifest)
    backup = Path(str(state.get("backup", ""))).resolve()
    backup_root = (package / "backup").resolve()
    if backup_root not in backup.parents:
        raise InstallError("Путь резервной копии выходит за каталог package\\backup")
    if not backup.is_dir():
        raise InstallError("Каталог резервной копии отсутствует")
    inspect_sqlite(database, patch, reverse=True)
    for item in files:
        target = safe_game_path(game, str(item["path"]))
        current = sha256_file(target)
        if current not in {
            str(item["localized_sha256"]).lower(),
            str(item["original_sha256"]).lower(),
        }:
            raise InstallError(f"Файл изменён после установки: {item['path']}")
        saved = safe_game_path(backup, str(item["path"]))
        if sha256_file(saved) != str(item["original_sha256"]).lower():
            raise InstallError(f"Резервная копия повреждена: {item['path']}")

    sqlite_changed = apply_sqlite(database, patch, reverse=True)
    for item in files:
        target = safe_game_path(game, str(item["path"]))
        saved = safe_game_path(backup, str(item["path"]))
        atomic_copy(saved, target, str(item["original_sha256"]).lower())
    history = package / "uninstall_history.json"
    entries: list[object] = []
    if history.exists():
        existing = json.loads(history.read_text(encoding="utf-8"))
        if isinstance(existing, list):
            entries = existing
    entries.append({"uninstalled_utc": utc_now(), "state": state, "sqlite_changed": sqlite_changed})
    atomic_json(history, entries)
    state_path.unlink()
    log(package, f"Удаление завершено: файлов={len(files)}, SQLite-строк={sqlite_changed}")


def status(package: Path, game: Path, manifest: dict[str, object]) -> None:
    print(f"Игра: {game}")
    print(f"Состояние: {'установлен' if (package / STATE_NAME).exists() else 'не установлен'}")
    for item in manifest.get("files", []):
        target = safe_game_path(game, str(item["path"]))
        digest = sha256_file(target) if target.is_file() else "<нет>"
        print(f"{item['path']}: {digest}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "uninstall", "status"))
    parser.add_argument("--game", type=Path, required=True)
    parser.add_argument("--package", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    package = args.package.resolve()
    game = args.game.resolve()
    try:
        manifest = load_json(package / "manifest.json")
        if args.action == "install":
            install(package, game, manifest)
        elif args.action == "uninstall":
            uninstall(package, game, manifest)
        else:
            status(package, game, manifest)
    except (InstallError, OSError, sqlite3.Error, UnicodeError, json.JSONDecodeError) as error:
        print(f"ОШИБКА: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
