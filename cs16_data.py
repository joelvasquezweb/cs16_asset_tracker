"""Historial en SQLite y respaldos (ZIP o carpeta), limpieza y restauración."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from cs16_core import (
    FileKey, Found, Game, Item, Known, Progress, is_asset, map_dependencies, asset_index, safe_name, safe_rel, scan,
    sha256_file,
)

MANIFEST = "cs16_respaldo.json"
UNKNOWN = "desconocido"  # Mismo valor que guardaba la v7.
SCHEMA_VERSION = 8
DAMAGED = (KeyError, FileNotFoundError, RuntimeError, zipfile.BadZipFile, zlib.error)


def data_dir() -> Path:
    """Junto al programa; si ahí no se puede escribir, en la carpeta de datos del usuario."""
    frozen = getattr(sys, "frozen", False)
    here = Path(sys.executable if frozen else __file__).resolve().parent
    try:
        with tempfile.TemporaryFile(dir=here):
            return here
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
        target = base / "CS16Tracker"
        target.mkdir(parents=True, exist_ok=True)
        return target


# --------------------------------------------------------------------------- historial


# Base SQLite. Tablas: sessions (servidor y mapa), downloads (archivos de cada sesión) y known (foto de la
# carpeta del juego).
class TrackerDB:
    # Abre o crea la base. Si es de la versión 7, guarda una copia y la convierte.
    def __init__(self, db_path: Path) -> None:
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        old = version < SCHEMA_VERSION and self._has_table("downloads")
        if old:
            with sqlite3.connect(str(db_path.with_name(f"{db_path.stem}_v7.db"))) as copy:
                self.conn.backup(copy)
            copy.close()
        # Todo en una transacción: si algo falla, la base v7 queda como estaba.
        with self.conn:
            self.conn.execute("BEGIN")
            if old:
                self.conn.execute("ALTER TABLE downloads RENAME TO downloads_v7")
                self.conn.execute("ALTER TABLE sessions ADD COLUMN server_name TEXT NOT NULL DEFAULT ''")
                self.conn.execute("ALTER TABLE sessions ADD COLUMN game_dir TEXT NOT NULL DEFAULT ''")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "created_at TEXT NOT NULL, server_addr TEXT NOT NULL, map_name TEXT NOT NULL, "
                "server_name TEXT NOT NULL DEFAULT '', game_dir TEXT NOT NULL DEFAULT '')"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS downloads (session_id INTEGER NOT NULL REFERENCES sessions(id), "
                "root TEXT NOT NULL, rel_path TEXT NOT NULL, category TEXT NOT NULL, status TEXT NOT NULL, "
                "size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, meta_json TEXT NOT NULL, "
                "PRIMARY KEY (session_id, root, rel_path))"
            )
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS known (game_dir TEXT NOT NULL, root TEXT NOT NULL, "
                "rel_path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
                "sha256 TEXT NOT NULL, PRIMARY KEY (game_dir, root, rel_path))"
            )
            if old:
                self.conn.execute(
                    "INSERT INTO downloads SELECT session_id, 'cstrike', rel_path, category, status, "
                    "size_bytes, sha256, meta_json FROM downloads_v7"
                )
                self.conn.execute("DROP TABLE downloads_v7")
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _has_table(self, name: str) -> bool:
        query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
        return self.conn.execute(query, (name,)).fetchone() is not None

    # Foto de la instalación

    # Lee la foto guardada de una instalación.
    def load_known(self, game: Game) -> dict[FileKey, Known]:
        rows = self.conn.execute(
            "SELECT root, rel_path, size, mtime_ns, sha256 FROM known WHERE game_dir = ?",
            (str(game.mod_dir),),
        )
        return {(r[0], r[1]): Known(r[2], r[3], r[4]) for r in rows}

    # Reemplaza la foto guardada por la actual.
    def save_known(self, game: Game, known: dict[FileKey, Known]) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM known WHERE game_dir = ?", (str(game.mod_dir),))
            self.add_known(game, known)

    def add_known(self, game: Game, known: dict[FileKey, Known]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT OR REPLACE INTO known VALUES (?, ?, ?, ?, ?, ?)",
                [(str(game.mod_dir), *key, *value) for key, value in known.items()],
            )

    def forget_known(self, game: Game, files: list["PackFile"]) -> None:
        """Lo que se limpió tiene que contar como nuevo si se vuelve a descargar."""
        with self.conn:
            self.conn.executemany(
                "DELETE FROM known WHERE game_dir = ? AND root = ? AND rel_path = ?",
                [(str(game.mod_dir), f.root, f.rel) for f in files],
            )

    # Sesiones

    # Una sesión es un servidor y un mapa dentro de una detección.
    def create_session(self, server_addr: str, server_name: str, map_name: str, game: Game) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO sessions (created_at, server_addr, map_name, server_name, game_dir) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    datetime.now().isoformat(timespec="seconds"), server_addr.strip() or UNKNOWN,
                    map_name.strip() or UNKNOWN, server_name.strip(), str(game.mod_dir),
                ),
            )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def edit_session(self, session_id: int, server_addr: str, server_name: str, map_name: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET server_addr = ?, server_name = ?, map_name = ? WHERE id = ?",
                (
                    server_addr.strip() or UNKNOWN, server_name.strip(), map_name.strip() or UNKNOWN,
                    session_id,
                ),
            )

    def delete_session(self, session_id: int) -> None:
        """Borra solo el registro; los archivos del juego no se tocan."""
        with self.conn:
            self.conn.execute("DELETE FROM downloads WHERE session_id = ?", (session_id,))
            self.conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    # Agrega archivos a una sesión. Un 'ya estaba' nunca pisa a un 'descargado'.
    def add_items(self, session_id: int, items: list[Item]) -> None:
        with self.conn:
            self.conn.executemany(
                "INSERT INTO downloads VALUES (:session_id, :root, :rel_path, :category, :status, "
                ":size_bytes, :sha256, :meta_json) ON CONFLICT DO UPDATE SET status = excluded.status, "
                "size_bytes = excluded.size_bytes, sha256 = excluded.sha256, "
                "meta_json = excluded.meta_json WHERE excluded.status != 'present'",
                [{**asdict(item), "session_id": session_id} for item in items],
            )

    # Todas las sesiones con su cantidad de archivos y tamaño, de la más nueva a la más vieja.
    def sessions(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT s.*, COUNT(d.rel_path) AS files, COALESCE(SUM(d.size_bytes), 0) AS bytes "
            "FROM sessions s LEFT JOIN downloads d ON d.session_id = s.id "
            "GROUP BY s.id ORDER BY s.id DESC"
        ).fetchall()

    # Archivos registrados, con filtro opcional por sesiones y por texto buscado.
    def files(self, session_ids: list[int] | None = None, search: str = "") -> list[sqlite3.Row]:
        sql = (
            "SELECT d.*, s.server_addr, s.server_name, s.map_name, s.game_dir FROM downloads d "
            "JOIN sessions s ON s.id = d.session_id WHERE 1=1"
        )
        params: list[object] = []
        if session_ids is not None:
            sql += f" AND s.id IN ({','.join('?' * len(session_ids))})"
            params += session_ids
        if text := search.strip():
            # "_" y "%" son comodines en LIKE, y casi todos los nombres de CS llevan "_".
            text = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            columns = ("d.rel_path", "s.server_addr", "s.server_name", "s.map_name")
            sql += f" AND ({' OR '.join(c + ' LIKE ? ESCAPE ' + chr(39) + chr(92) + chr(39) for c in columns)})"
            params += [f"%{text}%"] * len(columns)
        return self.conn.execute(sql + " ORDER BY d.rel_path, s.id DESC", params).fetchall()

    def conflicts(self) -> dict[str, list[str]]:
        """Rutas que dos servidores usan con contenido distinto -> servidores."""
        rows = self.conn.execute(
            "SELECT LOWER(d.rel_path) AS rel, COALESCE(NULLIF(s.server_name, ''), s.server_addr) AS server "
            "FROM downloads d JOIN sessions s ON s.id = d.session_id "
            "WHERE d.category != 'sensitive' AND d.status != 'incomplete' AND LOWER(d.rel_path) IN ("
            "  SELECT LOWER(d.rel_path) FROM downloads d JOIN sessions s ON s.id = d.session_id "
            "  WHERE d.category != 'sensitive' AND d.status != 'incomplete' "
            "  GROUP BY LOWER(d.rel_path) "
            "  HAVING COUNT(DISTINCT d.sha256) > 1 AND COUNT(DISTINCT s.server_addr) > 1) "
            "GROUP BY rel, server ORDER BY rel, server"
        )
        result: dict[str, list[str]] = {}
        for rel, server in rows:
            result.setdefault(rel, []).append(server)
        return result

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- respaldos


# Un archivo del disco que va a entrar en un respaldo o una limpieza.
@dataclass(frozen=True)
class PackFile:
    path: Path
    root: str
    rel: str
    size: int


@dataclass
class Selection:
    """Qué entra en un respaldo y qué quedó afuera, con su motivo."""

    files: list[PackFile] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # Ya no están en el disco.
    changed: list[str] = field(default_factory=list)  # Hoy tienen otro contenido.
    incomplete: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # El mapa los pide y no están.
    locked: list[str] = field(default_factory=list)  # Otro programa no deja leerlos.

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)


def select_for_backup(
    rows: list[dict], fallback: Game | None, with_existing: bool, progress: Progress
) -> Selection:
    """Revisa contra el disco los registros elegidos y, si se pide, suma lo que usa cada mapa."""
    result = Selection()
    chosen: dict[str, PackFile] = {}
    maps: set[tuple[Game, str]] = set()
    # El registro más nuevo de cada ruta manda.
    rows = sorted(rows, key=lambda r: -r["session_id"])
    seen: set[str] = set()
    for index, row in enumerate(rows):
        progress(index, len(rows))
        rel = row["rel_path"]
        game = Game(Path(row["game_dir"])) if row["game_dir"] else fallback
        if game is None:
            result.gone.append(rel)
            continue
        if row["map_name"] != UNKNOWN:
            maps.add((game, row["map_name"]))
        if row["category"] == "sensitive" or not is_asset(rel) or rel.lower() in seen:
            continue
        # Sin with_existing solo entra lo que el servidor agregó o cambió.
        if row["status"] == "present" and not with_existing:
            continue
        seen.add(rel.lower())
        if row["status"] == "incomplete":
            result.incomplete.append(rel)
            continue
        path = game.locate(row["root"], rel)
        if path is None:
            result.gone.append(rel)
        else:
            try:
                if sha256_file(path) != row["sha256"]:
                    result.changed.append(rel)
                else:
                    chosen[rel.lower()] = PackFile(path, path.parents[rel.count("/")].name, rel, path.stat().st_size)
            except OSError:
                result.locked.append(rel)
    if with_existing:
        # Cada instalación se recorre una sola vez, aunque haya muchos mapas.
        scans: dict[Game, tuple[dict[FileKey, Found], dict[str, FileKey]]] = {}
        for game, map_name in sorted(maps, key=lambda m: m[1]):
            if game not in scans:
                scans[game] = scan(game), asset_index(scan(Game(game.parent / "valve")))
            try:
                found, missing = map_dependencies(game, map_name, *scans[game])
            except OSError:
                result.locked.append(f"maps/{map_name}.bsp")
                continue
            result.missing += [m for m in missing if m not in result.missing]
            for root, rel in found:
                if rel.lower() not in chosen and rel.lower() not in seen:
                    path = game.path(root, rel)
                    try:
                        chosen[rel.lower()] = PackFile(path, root, rel, path.stat().st_size)
                    except OSError:
                        result.locked.append(rel)
    result.files = sorted(chosen.values(), key=lambda f: f.rel.lower())
    return result


class BackupError(Exception):
    """La clave identifica el texto que muestra la interfaz."""

    def __init__(self, key: str, detail: str = "") -> None:
        super().__init__(f"{key}: {detail}")
        self.key, self.detail = key, detail


# Nombre del respaldo: servidor, mapa, fecha y hora.
def backup_name(*parts: str) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return "_".join([safe_name(p)[:60] for p in parts if p] + [stamp])


def write_backup(
    files: list[PackFile], target: Path, *, as_zip: bool, kind: str, mod: str, server: str,
    map_name: str, progress: Progress, skipped: list[str] | None = None,
) -> Path:
    """Escribe el respaldo, lo vuelve a leer para comprobarlo y recién ahí le da su nombre final.

    Con kind='backup' todo queda bajo la carpeta del mod, listo para copiar en cualquier
    instalación. Con kind='clean' se conserva la carpeta de origen de cada archivo.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    total = sum(f.size for f in files)
    if shutil.disk_usage(target.parent).free < total + 10_000_000:
        raise BackupError("err_space")
    final = target.with_name(target.name + ".zip") if as_zip else target
    partial = final.with_name(final.name + ".parcial")
    entries: list[dict[str, object]] = []
    done = 0
    try:
        archive = zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) if as_zip else None
        try:
            for item in files:
                root = item.root if kind == "clean" else mod
                name = f"{root}/{item.rel}"
                digest = hashlib.sha256()
                # Se lee antes de crear la copia: un archivo bloqueado no deja entradas a medias.
                try:
                    source = item.path.open("rb")
                    try:
                        chunk = source.read(1 << 20)
                    except OSError:
                        source.close()
                        raise
                except OSError:
                    if skipped is None:
                        raise
                    skipped.append(item.rel)
                    continue
                with source:
                    if archive is None:
                        (partial / name).parent.mkdir(parents=True, exist_ok=True)
                        out = (partial / name).open("wb")
                    else:
                        info = zipfile.ZipInfo.from_file(item.path, name, strict_timestamps=False)
                        info.compress_type = zipfile.ZIP_DEFLATED  # from_file lo deja sin comprimir.
                        out = archive.open(info, "w")
                    with out:
                        while chunk:
                            digest.update(chunk)
                            out.write(chunk)
                            done += len(chunk)
                            progress(done, total * 2)
                            chunk = source.read(1 << 20)
                entries.append(
                    {"root": root, "rel": item.rel, "size": item.size, "sha256": digest.hexdigest()}
                )
            if files and not entries:
                raise BackupError("err_locked")
            manifest = json.dumps(
                {
                    "app": "cs16-tracker", "version": 1, "kind": kind, "mod": mod, "server": server,
                    "map": map_name, "created_at": datetime.now().isoformat(timespec="seconds"),
                    "files": entries,
                },
                ensure_ascii=False, indent=1,
            )
            if archive:
                archive.writestr(MANIFEST, manifest)
            else:
                partial.mkdir(parents=True, exist_ok=True)
                (partial / MANIFEST).write_text(manifest, encoding="utf-8")
        finally:
            if archive:
                archive.close()
        _verify(partial, entries, as_zip, lambda n: progress(total + n, total * 2))
        partial.rename(final)
    except BaseException:
        if partial.is_dir():
            shutil.rmtree(partial, ignore_errors=True)
        else:
            partial.unlink(missing_ok=True)
        raise
    return final


# Vuelve a leer la copia y compara huellas, para no confiar en un respaldo dañado.
def _verify(target: Path, entries: list[dict], as_zip: bool, progress) -> None:
    archive = zipfile.ZipFile(target) if as_zip else None
    done = 0
    try:
        for entry in entries:
            name = f"{entry['root']}/{entry['rel']}"
            with archive.open(name) if archive else (target / name).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != entry["sha256"]:  # pyright: ignore[reportArgumentType]
                    raise BackupError("err_verify", name)
            done += entry["size"]
            progress(done)
    except DAMAGED as exc:
        raise BackupError("err_verify", str(exc)) from exc
    finally:
        if archive:
            archive.close()


# --------------------------------------------------------------------------- limpieza


def downloaded_by(rows: list[dict], others: list[dict], game: Game, progress: Progress) -> tuple[Selection, int]:
    """Lo que agregaron esos servidores y sigue igual. Conserva lo que también usa otro servidor."""
    shared = {r["rel_path"].lower() for r in others}
    here = os.path.normcase(game.mod_dir)
    own = [r for r in rows if r["status"] == "new" and os.path.normcase(r["game_dir"]) in (os.path.normcase(""), here)]
    kept = [r for r in own if r["rel_path"].lower() not in shared]
    skipped = len({r["rel_path"].lower() for r in own} & shared)
    return select_for_backup(kept, game, False, progress), skipped


def in_downloads_folder(game: Game) -> Selection:
    """Todo lo que Steam guardó aparte en cstrike_downloads."""
    roots = [r for r in game.roots() if r.lower() == f"{game.mod.lower()}_downloads"]
    return _to_selection(game, scan(game, roots))


def not_in_clean_copy(game: Game, clean: Game) -> Selection:
    """Recursos que no existen en una copia limpia. Solo compara carpetas que ambas tengan."""
    clean_roots = {r.lower() for r in clean.roots()}
    downloads = f"{game.mod.lower()}_downloads"
    roots = [r for r in game.roots() if r.lower() in clean_roots or r.lower() == downloads]
    original = {(root.lower(), rel.lower()) for root, rel in scan(clean, clean.roots())}
    found = scan(game, roots)
    return _to_selection(
        game, {k: v for k, v in found.items() if (k[0].lower(), k[1].lower()) not in original}
    )


# Convierte el resultado de un escaneo en la lista de archivos a limpiar.
def _to_selection(game: Game, found: dict[FileKey, Found]) -> Selection:
    files = [PackFile(game.path(*k), *k, f.size) for k, f in found.items() if is_asset(k[1])]
    return Selection(sorted(files, key=lambda f: f.rel.lower()))


def clean_files(files: list[PackFile], target: Path, game: Game, progress: Progress) -> tuple[Path, list[str]]:
    """Guarda un ZIP verificado y después borra. Devuelve el ZIP y lo que no se pudo borrar."""
    before = {f: (st.st_size, st.st_mtime_ns) for f in files if (st := f.path.stat())}
    # Primero el respaldo verificado: si falla, sale con error y no se borra nada.
    archive = write_backup(
        files, target, as_zip=True, kind="clean", mod=game.mod, server="", map_name="", progress=progress
    )
    failed: list[str] = []
    for item in files:
        try:
            st = item.path.stat()
            if (st.st_size, st.st_mtime_ns) != before[item]:
                raise OSError  # Cambió después de copiarse: no se toca.
            item.path.unlink()
        except OSError:
            failed.append(item.rel)
            continue
        # Quita las subcarpetas que quedaron vacías, pero nunca models/, sound/, etc.
        folder = item.path.parent
        for _ in range(item.rel.count("/") - 1):
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent
    return archive, failed


# --------------------------------------------------------------------------- restauración


# Ficha de un respaldo ya creado.
@dataclass
class BackupInfo:
    path: Path
    kind: str
    server: str
    map_name: str
    mod: str
    created_at: str
    files: list[dict]

    @property
    def size(self) -> int:
        return sum(int(f["size"]) for f in self.files)


def read_backup(path: Path) -> BackupInfo | None:
    """Lee la ficha de un respaldo. None si el archivo no es de este programa."""
    try:
        if path.is_dir():
            data = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
        else:
            with zipfile.ZipFile(path) as archive:
                data = json.loads(archive.read(MANIFEST))
        if data["app"] != "cs16-tracker":
            return None
        files = [
            {"root": str(f["root"]), "rel": str(f["rel"]), "size": int(f["size"]), "sha256": str(f["sha256"])}
            for f in data["files"]
        ]
        return BackupInfo(
            path, str(data["kind"]), str(data["server"]), str(data["map"]), str(data["mod"]),
            str(data["created_at"]), files,
        )
    except (*DAMAGED, OSError, TypeError, ValueError):
        return None


# Respaldos de la carpeta elegida, el más nuevo primero.
def list_backups(folder: Path) -> list[BackupInfo]:
    try:
        paths = [p for p in folder.iterdir() if p.suffix.lower() == ".zip" or (p / MANIFEST).is_file()]
    except OSError:
        return []
    found = [info for p in paths if (info := read_backup(p))]
    return sorted(found, key=lambda b: b.created_at, reverse=True)


# Resumen de una restauración: qué se copió, qué ya estaba y qué se rechazó.
@dataclass
class RestoreResult:
    restored: dict[FileKey, Known] = field(default_factory=dict)
    same: int = 0
    different: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    damaged: list[str] = field(default_factory=list)
    replaced_backup: Path | None = None


def restore_backup(
    info: BackupInfo, game: Game, replace: bool, backups: Path, progress: Progress
) -> RestoreResult:
    """Copia el respaldo a la instalación. Lo que ya existe y es distinto no se pisa sin permiso."""
    result = RestoreResult()
    pending: list[tuple[dict, str, Path]] = []
    replaced: list[PackFile] = []
    for index, entry in enumerate(info.files):
        progress(index, len(info.files) * 2)
        source_root, rel = entry["root"], entry["rel"]
        # Un ZIP puede venir de otra persona: solo se aceptan recursos dentro del mod.
        suffix = source_root[len(info.mod):]
        valid_root = source_root.startswith(info.mod) and (not suffix or suffix[0] == "_")
        root = game.mod + suffix
        if not valid_root or "/" in root or not safe_rel(root) or not safe_rel(rel) or not is_asset(rel):
            result.rejected.append(f"{source_root}/{rel}")
            continue
        path = game.path(root, rel)
        if path.exists():
            if path.is_file() and sha256_file(path) == entry["sha256"]:
                result.same += 1
                continue
            if not replace or not path.is_file():
                result.different.append(rel)
                continue
            replaced.append(PackFile(path, root, rel, path.stat().st_size))
        pending.append((entry, root, path))
    if replaced:
        result.replaced_backup = write_backup(
            replaced, backups / backup_name("antes_de_restaurar"), as_zip=True, kind="clean",
            mod=game.mod, server=info.server, map_name=info.map_name, progress=lambda *_: None,
        )
    archive = zipfile.ZipFile(info.path) if info.path.is_file() else None
    try:
        for index, (entry, root, path) in enumerate(pending):
            progress(len(info.files) + index, len(info.files) + len(pending))
            name = f"{entry['root']}/{entry['rel']}"
            path.parent.mkdir(parents=True, exist_ok=True)
            partial = path.with_name(path.name + ".tmp")
            try:
                with (
                    archive.open(name) if archive else (info.path / name).open("rb") as source,
                    partial.open("wb") as out,
                ):
                    shutil.copyfileobj(source, out)
                if sha256_file(partial) != entry["sha256"]:
                    raise zipfile.BadZipFile(name)
                partial.replace(path)
            except DAMAGED:
                result.damaged.append(entry["rel"])
                continue
            finally:
                partial.unlink(missing_ok=True)
            st = path.stat()
            result.restored[(root, entry["rel"])] = Known(st.st_size, st.st_mtime_ns, entry["sha256"])
    finally:
        if archive:
            archive.close()
    return result
