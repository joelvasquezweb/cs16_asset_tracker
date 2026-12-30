"""Motor del tracker: carpetas del juego, detección, consulta al servidor y dependencias.

No depende de Flet, así se puede probar sin abrir la interfaz.
"""

import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import NamedTuple

VERSION = "1.0"
AUTHOR = "Joel Vasquez"
# Perfiles del autor: (nombre de usuario, sitio, enlace).
CREDITS: tuple[tuple[str, str, str], ...] = (
    ("pity alvarez", "GameBanana", "https://gamebanana.com/members/1778923"),
    ("joelvasquezweb", "GitHub", "https://github.com/joelvasquezweb/"),
)

# Reglas de qué se vigila y qué se ignora.
CATEGORIES_BY_EXT: dict[str, str] = {
    ".mdl": "model",
    ".bsp": "map",
    ".wad": "wad",
    ".wav": "sound",
    ".mp3": "sound",
    ".spr": "sprite",
    ".tga": "gfx",
    ".bmp": "gfx",
    ".txt": "script_txt",
    ".res": "resource_list",
}
WATCHED_FOLDERS: set[str] = {
    "models", "maps", "sound", "sprites", "gfx", "overviews", "events", "media", "resource",
}
# Archivos que el juego o los bots generan solos (no son descargas del servidor).
IGNORED_EXTS: set[str] = {".log", ".dem", ".tmp", ".nav", ".nod", ".nrp", ".ztmp"}
IGNORED_NAMES: set[str] = {"tempdecal.wad", "pldecal.wad"}
SKIPPED_FOLDERS: set[str] = {"logs", "addons", "save"}
# Un servidor no debería tocar esto: se avisa, pero nunca se respalda, limpia ni restaura.
SENSITIVE_EXTS: set[str] = {
    ".cfg", ".rc", ".dll", ".exe", ".asi", ".flt", ".bat", ".cmd", ".vbs", ".ps1", ".scr", ".lnk",
    ".com", ".pif", ".js", ".hta", ".msi",
}
SENSITIVE_FILES: set[str] = {"resource/gamemenu.res"}
# El juego reescribe estos archivos al cerrarse: el aviso se muestra como informativo.
SELF_WRITTEN: set[str] = {"config.cfg", "voice_ban.cfg", "banned.cfg", "listip.cfg"}

# Espera de la última revisión para confirmar que un archivo ya no está creciendo.
SETTLE_SECONDS = 1.5
Progress = Callable[[int, int], None]
FileKey = tuple[str, str]  # (carpeta raíz, ruta relativa)


# --------------------------------------------------------------------------- archivos


# Huella del contenido: sirve para saber si dos archivos son iguales aunque cambie la fecha.
def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


# Archivos ejecutables o de configuración que un servidor no debería modificar.
def is_sensitive(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in SENSITIVE_EXTS or rel.lower() in SENSITIVE_FILES


def is_asset(rel: str) -> bool:
    """Recurso que un servidor puede mandar: carpetas conocidas, o un .wad en la raíz."""
    path = PurePosixPath(rel)
    ext = path.suffix.lower()
    if ext in IGNORED_EXTS or path.name.lower() in IGNORED_NAMES or is_sensitive(rel):
        return False
    return path.parts[0].lower() in WATCHED_FOLDERS if len(path.parts) > 1 else ext == ".wad"


def safe_rel(rel: str) -> bool:
    """Solo rutas relativas simples: nada de '..', unidades ni barras invertidas."""
    parts = rel.split("/")
    # Windows ignora los puntos y espacios finales: ".. " sería ".." y "x.dll." sería "x.dll".
    return not any(not p or p[-1] in ". " or re.search(r'[\\:*?"<>|\x00-\x1f]', p) for p in parts)


# Convierte un texto (nombre de servidor o mapa) en un nombre válido para un archivo.
def safe_name(text: str) -> str:
    return re.sub(r"[^\w.-]+", "_", text).strip("._") or "sin_nombre"


# Tipo de recurso según la extensión; se usa para agrupar y elegir el ícono.
def detect_category(rel: str) -> str:
    if is_sensitive(rel):
        return "sensitive"
    return CATEGORIES_BY_EXT.get(PurePosixPath(rel).suffix.lower(), "other")


# --------------------------------------------------------------------------- formatos GoldSrc


def read_metadata(path: Path) -> dict[str, object]:
    """Datos legibles del archivo. 'truncated' indica que faltan bytes al final."""
    ext = path.suffix.lower()
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(256)
            if ext == ".mdl" and head[:4] == b"IDST" and len(head) >= 204:
                (declared,) = struct.unpack_from("<i", head, 72)
                fields = struct.unpack_from("<16i", head, 136)
                return {
                    "bones": fields[1], "sequences": fields[7], "textures": fields[11],
                    "truncated": declared > size,
                }
            if ext == ".bsp" and len(head) >= 124:
                lumps = struct.unpack_from("<30i", head, 4)
                end = max(lumps[i] + lumps[i + 1] for i in range(0, 30, 2))
                return {"version": struct.unpack_from("<i", head)[0], "truncated": end > size}
            if ext == ".spr" and head[:4] == b"IDSP" and len(head) >= 32:
                width, height, frames = struct.unpack_from("<3i", head, 20)
                return {"width": width, "height": height, "frames": frames}
            if ext == ".wad" and head[:3] == b"WAD" and len(head) >= 12:
                count, table = struct.unpack_from("<2i", head, 4)
                return {"entries": count, "truncated": table + count * 32 > size}
            if ext == ".wav" and head[:4] == b"RIFF":
                return _wav_meta(f)
    except (OSError, struct.error):
        pass
    return {}


# Canales, frecuencia y duración de un sonido WAV.
def _wav_meta(f) -> dict[str, object]:
    # Se leen los bloques a mano porque el módulo wave no acepta ADPCM, común en CS.
    f.seek(12)
    channels = rate = byte_rate = 0
    while len(chunk := f.read(8)) == 8:
        name, length = struct.unpack("<4sI", chunk)
        if name == b"fmt ":
            _, channels, rate, byte_rate = struct.unpack("<HHII", f.read(12))
            length -= 12
        elif name == b"data" and byte_rate:
            return {
                "channels": channels, "sample_rate": rate,
                "duration_sec": round(length / byte_rate, 2),
            }
        f.seek(length + length % 2, os.SEEK_CUR)
    return {}


# --------------------------------------------------------------------------- instalaciones


@dataclass(frozen=True)
class Game:
    """Una instalación: la carpeta del mod y las carpetas hermanas que el juego también lee."""

    mod_dir: Path

    @property
    def mod(self) -> str:
        return self.mod_dir.name

    @property
    def parent(self) -> Path:
        return self.mod_dir.parent

    @property
    def is_steam(self) -> bool:
        return "steamapps" in (p.lower() for p in self.mod_dir.parts)

    def roots(self) -> list[str]:
        """cstrike, cstrike_downloads, cstrike_latam, etc. Se relee siempre: pueden aparecer."""
        prefix = self.mod.lower() + "_"
        try:
            extra = sorted(
                p.name for p in self.parent.iterdir() if p.name.lower().startswith(prefix) and p.is_dir()
            )
        except OSError:
            extra = []
        return [self.mod, *extra]

    def path(self, root: str, rel: str) -> Path:
        return self.parent / root / rel

    def locate(self, root: str, rel: str) -> Path | None:
        """Ubica un registro; los de la v7 no guardaban en cuál carpeta estaba."""
        for name in [root, *self.roots()]:
            if (path := self.path(name, rel)).is_file():
                return path
        return None


def resolve_game(folder: Path) -> Game | None:
    """Acepta cstrike, su carpeta padre o una hermana como cstrike_latam."""
    # Forma única de la ruta: en Windows la misma carpeta puede llegar con otras mayúsculas.
    folder = Path(os.path.realpath(folder))
    if not folder.name:
        return None
    candidates = [folder / "cstrike"]
    if "_" in folder.name:
        candidates.append(folder.with_name(folder.name.split("_")[0]))
    candidates.append(folder)
    for path in candidates:
        if (path / "liblist.gam").is_file() or all((path / d).is_dir() for d in ("models", "maps")):
            return Game(path)
    return None


# Recorre las ubicaciones típicas de Steam y de copias No Steam.
def find_games() -> list[Game]:
    """Busca instalaciones de Steam y No Steam en los lugares habituales."""
    libraries: list[Path] = []
    folders: list[Path] = []
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                libraries.append(Path(winreg.QueryValueEx(key, "SteamPath")[0]))
        except OSError:
            pass
        for letter in "CDEFGH":
            drive = Path(f"{letter}:/")
            if not drive.exists():
                continue
            for base in ("", "Program Files (x86)", "Program Files", "Games", "Juegos"):
                for pattern in ("*Counter*Strike*", "*CS*1.6*", "Valve", "Half-Life", "SIERRA/Half-Life"):
                    try:
                        folders.extend((drive / base).glob(pattern))
                    except OSError:
                        pass
    else:
        home = Path.home()
        libraries += [
            home / ".steam/steam", home / ".local/share/Steam",
            home / "Library/Application Support/Steam",
        ]
    for steam in list(libraries):
        try:
            text = (steam / "steamapps/libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        libraries += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]
    folders = [lib / "steamapps/common/Half-Life" for lib in libraries] + folders
    games: dict[str, Game] = {}
    for folder in folders:
        if (folder / "cstrike").is_dir() and (game := resolve_game(folder)):
            games.setdefault(os.path.normcase(os.path.realpath(game.mod_dir)), game)
    return list(games.values())


ADDRESS_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::(\d{1,5}))?$")


# Separa 'host:puerto'. Sin puerto usa 27015; devuelve None si está mal escrito.
def parse_address(text: str) -> tuple[str, int] | None:
    match = ADDRESS_RE.match(text.strip())
    if not match or not 0 < (port := int(match[2] or 27015)) < 65536:
        return None
    return match[1], port


def resolve_address(address: str) -> str:
    """La dirección con IP numérica, como la escribe la consola. Vacía si no se pudo resolver."""
    target = parse_address(address)
    try:
        return f"{socket.gethostbyname(target[0])}:{target[1]}" if target else ""
    except (OSError, UnicodeError):
        return ""


def launch_game(game: Game, address: str) -> None:
    """Abre el juego con registro de consola y, si hay dirección válida, conecta al servidor."""
    target = parse_address(address)
    connect = ["+connect", f"{target[0]}:{target[1]}"] if target else []
    if game.is_steam:
        index = [p.lower() for p in game.mod_dir.parts].index("steamapps")
        steam = Path(*game.mod_dir.parts[:index])
        if sys.platform == "win32":
            import winreg

            # La biblioteca del juego puede estar en otro disco que steam.exe.
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                command = [str(winreg.QueryValueEx(key, "SteamExe")[0])]
        elif sys.platform == "darwin":
            command = ["open", "-a", "Steam", "--args"]
        else:
            command = ["steam"]
            steam = Path.home()
        app_id = {"czero": "80", "czeror": "100"}.get(game.mod.lower(), "10")
        subprocess.Popen(
            [*command, "-applaunch", app_id, "-condebug", *connect],
            cwd=steam if steam.is_dir() else None,
        )
        return
    for name in ("hl.exe", "cstrike.exe", "Counter-Strike.exe", "hl.sh"):
        if (exe := game.parent / name).is_file():
            subprocess.Popen(
                [str(exe), "-game", game.mod, "-console", "-condebug", *connect], cwd=game.parent
            )
            return
    raise FileNotFoundError(f"hl.exe: {game.parent}")


# --------------------------------------------------------------------------- escaneo


# Lo que se sabe de un archivo sin abrirlo: tamaño y fecha de modificación.
class Found(NamedTuple):
    size: int
    mtime_ns: int


# Recorre una carpeta y sus subcarpetas, salteando logs, addons y save.
def _walk(base: str, rel: str = "") -> Iterator[tuple[str, os.DirEntry[str]]]:
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        path = f"{rel}{entry.name}"
        if entry.is_dir(follow_symlinks=False):
            if rel or entry.name.lower() not in SKIPPED_FOLDERS:
                yield from _walk(entry.path, path + "/")
        else:
            yield path, entry


def scan(game: Game, roots: list[str] | None = None) -> dict[FileKey, Found]:
    """Recursos y archivos sensibles de la instalación, sin abrir ninguno."""
    found: dict[FileKey, Found] = {}
    for root in roots if roots is not None else game.roots():
        for rel, entry in _walk(str(game.parent / root)):
            if is_asset(rel) or is_sensitive(rel):
                try:
                    st = entry.stat()
                except OSError:
                    continue
                found[(root, rel)] = Found(st.st_size, st.st_mtime_ns)
    if roots is None:
        # Junto a hl.exe solo importan los ejecutables y las librerías.
        try:
            for entry in os.scandir(game.parent):
                if is_sensitive(entry.name) and entry.is_file():
                    st = entry.stat()
                    found[("", entry.name)] = Found(st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    return found


# Un archivo en la foto guardada: tamaño, fecha y huella del contenido.
class Known(NamedTuple):
    size: int
    mtime_ns: int
    sha256: str


# Un archivo detectado, tal como se guarda en el historial.
@dataclass
class Item:
    root: str
    rel_path: str
    category: str
    status: str  # new, modified, incomplete, present
    size_bytes: int
    sha256: str
    meta_json: str
    map_name: str = ""


class DownloadWatcher:
    """Compara la instalación con la última foto guardada y devuelve lo que cambió."""

    def __init__(self, game: Game, known: dict[FileKey, Known], stop: threading.Event) -> None:
        self.game = game
        self.known = known
        self.stop = stop
        self.pending: dict[FileKey, tuple[Found, str]] = {}
        # Lo que nació en esta detección sigue siendo "nuevo" aunque se reescriba.
        self.fresh: set[FileKey] = set()

    def prepare(self, progress: Progress) -> list[Item]:
        """Actualiza la foto. Devuelve lo que cambió mientras el programa estaba cerrado."""
        first_time = not self.known
        current = scan(self.game)
        for key in self.known.keys() - current.keys():
            del self.known[key]
        # Solo se calcula la huella de lo que cambió. La primera vez es todo, por eso tarda más.
        changed = [k for k, f in current.items() if not self._same(k, f)]
        items: list[Item] = []
        for index, key in enumerate(changed):
            if self.stop.is_set():
                break
            if index % 20 == 0:
                progress(index, len(changed))
            item = self._read(key, "")
            if item is None and key not in self.known:
                # En uso: se anota sin hash para no tomarlo después por una descarga.
                self.known[key] = Known(*current[key], "")
            if item and not first_time and key[1].lower() not in SELF_WRITTEN:
                items.append(item)
        self.fresh.clear()
        return items

    # Comparación rápida por tamaño y fecha, para no leer archivos que no cambiaron.
    def _same(self, key: FileKey, state: Found) -> bool:
        old = self.known.get(key)
        return old is not None and old[:2] == tuple(state)

    # Tamaño y fecha actuales del archivo; None si no se puede consultar.
    def _stat(self, key: FileKey) -> Found | None:
        try:
            st = os.stat(self.game.path(*key))
        except OSError:
            return None
        return Found(st.st_size, st.st_mtime_ns)

    def _read(self, key: FileKey, map_name: str, settled: bool = True) -> Item | None:
        """Calcula el hash y actualiza la foto. None si no cambió de verdad o no se pudo leer."""
        path = self.game.path(*key)
        before = self._stat(key)
        if before is None:
            return None
        try:
            digest = sha256_file(path)
        except OSError:
            return None  # Todavía en uso: se reintenta en la próxima revisión.
        if self._stat(key) != before and settled:
            return None
        old = self.known.get(key)
        self.known[key] = Known(before.size, before.mtime_ns, digest)
        if old and old.sha256 in ("", digest):
            return None
        meta = read_metadata(path)
        incomplete = bool(meta.pop("truncated", False)) or not settled
        if old is None:
            self.fresh.add(key)
        status = "incomplete" if incomplete else "new" if key in self.fresh else "modified"
        return Item(
            key[0], key[1], detect_category(key[1]), status, before.size, digest,
            json.dumps(meta), map_name,
        )

    def poll(self, map_name: str = "", final: bool = False) -> list[Item]:
        """Archivos nuevos o cambiados que ya terminaron de escribirse."""
        current = scan(self.game)
        # Un archivo borrado que se vuelve a descargar tiene que contar como nuevo.
        for key in self.known.keys() - current.keys():
            del self.known[key]
        ready: list[tuple[FileKey, str]] = []
        unsure: list[tuple[FileKey, str, Found]] = []
        for key, entry in current.items():
            if self._same(key, entry):
                continue
            # En Windows el listado puede traer un tamaño viejo; se consulta el archivo real.
            state = self._stat(key)
            if state is None or self._same(key, state):
                continue
            # Un archivo se da por completo cuando dos revisiones seguidas lo ven igual.
            previous, first_map = self.pending.get(key, (None, map_name))
            if previous == state:
                ready.append((key, first_map))
            elif final:
                unsure.append((key, first_map, state))
            else:
                self.pending[key] = (state, first_map)
        if unsure:
            time.sleep(SETTLE_SECONDS)
        results = [self._read(key, name) for key, name in ready]
        results += [self._read(key, name, self._stat(key) == state) for key, name, state in unsure]
        for key, _ in ready:
            self.pending.pop(key, None)
        return [item for item in results if item]

    def present(self, rels: list[str], map_name: str) -> list[Item]:
        """Recursos que el servidor pidió y ya estaban en el disco."""
        index = asset_index(self.known)
        keys = {index[r.lower()] for r in rels if r.lower() in index}
        return [
            Item(
                k[0], k[1], detect_category(k[1]), "present", self.known[k].size,
                self.known[k].sha256, json.dumps(read_metadata(self.game.path(*k))), map_name,
            )
            for k in sorted(keys)
        ]


def asset_index(files: dict[FileKey, Known] | dict[FileKey, Found]) -> dict[str, FileKey]:
    """Ruta en minúsculas -> archivo. Gana la carpeta principal si está repetido."""
    index: dict[str, FileKey] = {}
    for key in files:
        if is_asset(key[1]):
            index.setdefault(key[1].lower(), key)
    return index


# --------------------------------------------------------------------------- dependencias del mapa

# Pares "clave" "valor" del bloque de entidades de un mapa .bsp.
_ENTITY_RE = re.compile(r'"([^"]*)"\s+"([^"]*)"')
_ASSET_EXTS = tuple(CATEGORIES_BY_EXT)


def bsp_references(path: Path) -> set[str]:
    """Rutas que el mapa pide en su bloque de entidades (WAD, cielo, modelos, sonidos...)."""
    with path.open("rb") as f:
        header = f.read(124)
        if len(header) < 124:
            return set()
        offset, length = struct.unpack_from("<2i", header, 4)
        f.seek(max(offset, 0))
        text = f.read(max(length, 0)).decode("latin-1")
    refs: set[str] = set()
    for key, raw in _ENTITY_RE.findall(text):
        value = raw.replace("\\", "/").strip().lower()
        if key.lower() in ("wad", "_wad"):
            refs |= {name for p in value.split(";") if (name := p.rsplit("/", 1)[-1]).endswith(".wad")}
        elif key.lower() == "skyname" and value:
            refs |= {f"gfx/env/{value}{side}.tga" for side in ("up", "dn", "lf", "rt", "ft", "bk")}
        elif value.endswith((".mdl", ".spr")):
            refs.add(value)
        elif value.endswith((".wav", ".mp3")):
            value = value.lstrip("*#!)>^/")
            refs.add(value if value.startswith(("sound/", "media/")) else f"sound/{value}")
    return refs


# Rutas listadas en el archivo .res del mapa.
def res_references(path: Path) -> set[str]:
    refs: set[str] = set()
    for line in path.read_text(encoding="latin-1").splitlines():
        value = line.split("//")[0].strip().strip('"').replace("\\", "/").lower()
        if value.endswith(_ASSET_EXTS):
            refs.add(value)
    return refs


def map_dependencies(
    game: Game, map_name: str, files: dict[FileKey, Found] | None = None,
    base: dict[str, FileKey] | None = None,
) -> tuple[list[FileKey], list[str]]:
    """Todo lo que el mapa necesita: (lo que está en el disco, lo que falta).

    Lo que trae el juego base en valve/ no se incluye ni se cuenta como faltante.
    """
    index = asset_index(files if files is not None else scan(game))
    name = map_name.lower()
    bsp_key = index.get(f"maps/{name}.bsp")
    if bsp_key is None:
        return [], [f"maps/{name}.bsp"]
    required = {f"maps/{name}.bsp"} | bsp_references(game.path(*bsp_key))
    if res_key := index.get(f"maps/{name}.res"):
        required |= res_references(game.path(*res_key))
    optional = {
        f"maps/{name}.res", f"maps/{name}.txt", f"maps/{name}_detail.txt",
        *(f"overviews/{name}{ext}" for ext in (".txt", ".bmp", ".tga")),
    }
    if detail_key := index.get(f"maps/{name}_detail.txt"):
        for line in game.path(*detail_key).read_text(encoding="latin-1").splitlines():
            if len(words := line.split()) >= 2:
                optional.add(f"gfx/{words[1].lower()}.tga")
    for ref in required:
        if ref.endswith(".mdl"):
            stem = ref[:-4]
            optional |= {f"{stem}t.mdl", *(f"{stem}{n:02d}.mdl" for n in range(1, 10))}
    if base is None:
        base = asset_index(scan(Game(game.parent / "valve")))
    missing: list[str] = []
    for ref in sorted(required - index.keys() - base.keys()):
        # Los cielos pueden venir en .bmp en vez de .tga.
        alternative = ref[:-4] + ".bmp"
        if ref.startswith("gfx/env/") and (alternative in index or alternative in base):
            optional.add(alternative)
        else:
            missing.append(ref)
    return [index[r] for r in sorted(required | optional) if r in index], missing


# --------------------------------------------------------------------------- consola del juego

# Patrones para encontrar rutas y direcciones de servidor en la consola.
_PREFIXES = tuple(f"{name}/" for name in sorted(WATCHED_FOLDERS))
_PROCESSING_RE = re.compile(r"^\s*Processing\s+(.+?)\s*$", re.IGNORECASE)
_MAP_MISSING_RE = re.compile(r"Couldn't find map\s+([^\s,]+)", re.IGNORECASE)
_PATH_RE = re.compile(rf"(?:{'|'.join(sorted(WATCHED_FOLDERS))})/[^\s\"',;]+\.\w{{3}}\b", re.IGNORECASE)
_CONNECT_RE = re.compile(
    r"Connect(?:ing to|ed to|ion accepted by)\s+(\d{1,3}(?:\.\d{1,3}){3}:\d{1,5})", re.IGNORECASE
)


def parse_console(text: str) -> tuple[list[str], str]:
    """Rutas de recursos nombradas en la consola y último servidor al que se conectó."""
    found: dict[str, None] = {}
    for raw in text.splitlines():
        line = raw.strip().replace("\\", "/")
        if match := _PROCESSING_RE.match(line) or _MAP_MISSING_RE.search(line):
            found[match[1]] = None
        elif line.lower().startswith(_PREFIXES) and line.lower().endswith(_ASSET_EXTS):
            found[line] = None
        else:
            found.update(dict.fromkeys(_PATH_RE.findall(line)))
    servers = _CONNECT_RE.findall(text)
    return list(found), servers[-1] if servers else ""


@dataclass
class ConsoleTail:
    """Lee solo lo que se agregó a qconsole.log desde que empezó la detección."""

    game: Game
    offsets: dict[Path, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for path in (self.game.parent / "qconsole.log", self.game.mod_dir / "qconsole.log"):
            try:
                self.offsets[path] = path.stat().st_size
            except OSError:
                self.offsets[path] = 0

    def read_new(self) -> str:
        text = ""
        for path, offset in self.offsets.items():
            try:
                size = path.stat().st_size
                with path.open("rb") as f:
                    f.seek(offset if size >= offset else 0)
                    # Solo líneas completas: el juego puede estar escribiendo la última.
                    start = f.tell()
                    chunk = f.read()
                    chunk = chunk[:chunk.rfind(b"\n") + 1]
                    text += chunk.decode("latin-1")
                    self.offsets[path] = start + len(chunk)
            except OSError:
                continue
        return text


# --------------------------------------------------------------------------- consulta al servidor


# Respuesta del servidor: nombre, mapa y jugadores.
@dataclass
class ServerInfo:
    name: str
    map_name: str
    players: int
    max_players: int


def query_server(address: str, timeout: float = 2.0) -> ServerInfo | None:
    """Pregunta nombre y mapa por el protocolo A2S_INFO. None si no contesta."""
    target = parse_address(address)
    if target is None:
        return None
    request = b"\xff\xff\xff\xffTSource Engine Query\x00"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.connect(target)
            sock.send(request)
            for _ in range(4):
                data = sock.recv(4096)
                if data[4:5] == b"A":  # El servidor pide repetir la consulta con este código.
                    sock.send(request + data[5:9])
                elif info := parse_server_info(data):
                    return info
    except (OSError, ValueError):
        pass
    return None


# Interpreta la respuesta del servidor, en formato nuevo o en el de GoldSrc antiguo.
def parse_server_info(data: bytes) -> ServerInfo | None:
    kind, body = data[4:5], data[5:]
    if data[:4] != b"\xff\xff\xff\xff" or kind not in (b"I", b"m"):
        return None
    try:
        if kind == b"I":
            name, map_name, _, _, rest = body[1:].split(b"\x00", 4)
            players, maximum = rest[2], rest[3]
        else:  # Respuesta del GoldSrc antiguo, todavía usada por servidores No Steam.
            _, name, map_name, _, _, rest = body.split(b"\x00", 5)
            players, maximum = rest[0], rest[1]
    except (ValueError, IndexError):
        return None
    # Los nombres vienen en UTF-8 o en la codificación vieja del servidor.
    try:
        title = name.decode("utf-8")
    except UnicodeDecodeError:
        title = name.decode("latin-1")
    title = re.sub(r"[\x00-\x1f]", "", title).strip()
    map_text = map_name.decode("latin-1").replace("\\", "/").rsplit("/", 1)[-1]
    return ServerInfo(title, safe_name(map_text.removesuffix(".bsp")), players, maximum)
